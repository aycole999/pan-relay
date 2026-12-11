"""分享链接转化数据采集与汇总服务。"""

import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from src.db.accounts import get_all_accounts
from src.db.logs import insert_system_log
from src.db.share_metrics import (
    get_resource_metrics_history,
    get_share_metrics_summary,
    list_resources_for_metrics_sync,
    save_resource_metrics_batch,
)
from src.services.account_pool_manager import AccountPoolManager

logger = logging.getLogger(__name__)

# 支持拉取分享转化数据的网盘白名单
METRICS_SUPPORTED_CLOUDS = ("百度网盘", "迅雷网盘", "夸克网盘")

_sync_lock = threading.Lock()
_last_sync_ts = 0.0
MIN_MANUAL_SYNC_INTERVAL_SEC = 15.0


def extract_share_key(url: str, cloud_name: str = "") -> str:
    """从分享链接提取归一化分享键（用于将网盘返回的分享记录精准匹配到 resources 行）。"""
    if not url:
        return ""
    match = re.search(r"/s/([^?#/]+)", str(url).strip())
    if not match:
        return ""
    raw_key = match.group(1).strip()
    if cloud_name == "百度网盘" and raw_key.startswith("1") and len(raw_key) > 10:
        # 百度 share/record 的 shorturl 往往带前缀 1，部分来源可能省略，统一提供主匹配键
        return raw_key
    return raw_key


def _candidate_share_keys(share_key: str, cloud_name: str) -> List[str]:
    """为百度 shorturl 兼容带/不带前导 '1' 的双键匹配。"""
    key = (share_key or "").strip()
    if not key:
        return []
    keys = [key]
    if cloud_name == "百度网盘":
        if key.startswith("1") and len(key) > 10:
            keys.append(key[1:])
        elif not key.startswith("1"):
            keys.append("1" + key)
    return keys


def sync_share_metrics(
    account_id: Optional[int] = None,
    limit_per_account: int = 200,
    force: bool = False,
) -> Dict[str, Any]:
    """
    按账号批量拉取网盘分享转化指标，并回填匹配的库内资源记录。
    """
    global _last_sync_ts

    start = time.time()
    with _sync_lock:
        now = time.time()
        if not force and account_id is None and (now - _last_sync_ts) < MIN_MANUAL_SYNC_INTERVAL_SEC:
            wait = int(MIN_MANUAL_SYNC_INTERVAL_SEC - (now - _last_sync_ts)) + 1
            return {
                "skipped": True,
                "message": f"刚刚已同步过，请 {wait} 秒后再试",
                "accounts_checked": 0,
                "fetched_records": 0,
                "matched_resources": 0,
                "updated_resources": 0,
                "errors": [],
            }

        pool_mgr = AccountPoolManager.get_instance()
        all_accounts = get_all_accounts()
        target_accounts = [
            acc for acc in all_accounts
            if acc.get("is_active")
            and acc.get("is_valid")
            and acc.get("cloud_name") in METRICS_SUPPORTED_CLOUDS
            and (account_id is None or int(acc["id"]) == int(account_id))
        ]

        resources = list_resources_for_metrics_sync(account_id=account_id)
        # 建立 (cloud_name, share_key) -> [resource] 索引（优先精确匹配 account_id，同时兼容历史未填 account_id 的记录）
        index_by_account: Dict[Tuple[int, str], List[Dict[str, Any]]] = {}
        index_by_cloud: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for res in resources:
            cname = str(res.get("cloud_name") or "")
            skey = extract_share_key(res.get("share_link") or "", cname)
            if not skey:
                continue
            acc_ref = res.get("account_id")
            for k in _candidate_share_keys(skey, cname):
                if acc_ref is not None:
                    index_by_account.setdefault((int(acc_ref), k), []).append(res)
                else:
                    index_by_cloud.setdefault((cname, k), []).append(res)

        updates: List[Dict[str, Any]] = []
        matched_ids = set()
        fetched_total = 0
        errors: List[str] = []

        for acc in target_accounts:
            aid = int(acc["id"])
            cname = str(acc.get("cloud_name") or "")
            try:
                client = pool_mgr.create_client_for_account(acc)
                if not client or not hasattr(client, "list_share_metrics"):
                    continue
                # 同步分享转化时顺手对齐该账号最新真实空间配额
                pool_mgr.refresh_account_space(aid, client=client, async_mode=False)
                records = client.list_share_metrics(limit=limit_per_account)
                fetched_total += len(records)
                for rec in records:
                    rkey = str(rec.get("share_key") or "").strip()
                    if not rkey:
                        continue
                    candidates: List[Dict[str, Any]] = []
                    for k in _candidate_share_keys(rkey, cname):
                        candidates.extend(index_by_account.get((aid, k), []))
                        candidates.extend(index_by_cloud.get((cname, k), []))
                    for res in candidates:
                        rid = int(res["id"])
                        if rid in matched_ids:
                            continue
                        matched_ids.add(rid)
                        updates.append(
                            {
                                "resource_id": rid,
                                "account_id": aid,
                                "cloud_name": cname,
                                "view_count": rec.get("view_count"),
                                "save_count": rec.get("save_count"),
                                "download_count": rec.get("download_count"),
                            }
                        )
            except Exception as exc:
                msg = f"{cname}(账号#{aid}) 拉取失败: {exc}"
                logger.warning("同步分享转化指标异常 - %s", msg)
                errors.append(msg)

        updated_count = save_resource_metrics_batch(updates)
        _last_sync_ts = time.time()
        duration_ms = int((_last_sync_ts - start) * 1000)

        try:
            insert_system_log(
                log_type="audit",
                action="share_metrics.sync",
                query_text=f"accounts={len(target_accounts)} fetched={fetched_total}",
                status_code=200 if not errors else 207,
                error_message="; ".join(errors) if errors else None,
                duration_ms=duration_ms,
                result_count=updated_count,
            )
        except Exception:
            pass

        return {
            "skipped": False,
            "accounts_checked": len(target_accounts),
            "fetched_records": fetched_total,
            "matched_resources": len(matched_ids),
            "updated_resources": updated_count,
            "duration_ms": duration_ms,
            "errors": errors,
        }


def scheduled_share_metrics_sync_job():
    """定时任务：静默同步所有支持网盘的分享转化指标。"""
    try:
        res = sync_share_metrics(force=True)
        logger.info(
            "定时同步分享转化数据完成: 检查 %d 个账号，抓取 %d 条分享，更新 %d 条资源",
            res.get("accounts_checked", 0),
            res.get("fetched_records", 0),
            res.get("updated_resources", 0),
        )
    except Exception as exc:
        logger.error("定时同步分享转化数据异常: %s", exc)


def get_metrics_summary(days: int = 7, top_limit: int = 10) -> Dict[str, Any]:
    return get_share_metrics_summary(days=days, top_limit=top_limit)


def get_resource_metrics_detail(resource_id: int, limit: int = 60) -> Optional[Dict[str, Any]]:
    return get_resource_metrics_history(resource_id=resource_id, limit=limit)
