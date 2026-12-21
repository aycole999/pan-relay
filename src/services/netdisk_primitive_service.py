"""纯网盘原子操作服务层（供 REST API v1、CLI 与 Muse MCP Skills 自由编排）。

设计原则（能力层与编排层解耦）：
- 本模块不预设、不强绑任何固定目录结构或业务整理流程；
- 只将百度、迅雷等网盘的核心底层原子能力（透视外部源分享、浏览自有目录、
  精准转存指定子项到目标目录、新建目录/重命名/移动/复制、创建永久分享链接）
  统一封装为无侵入、可自由组合的服务接口。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from src.db.accounts import get_account_by_id, get_accounts_by_cloud
from src.db.resources import get_resource_by_id, insert_resource, update_share_link
from src.services.account_pool_manager import AccountPoolManager
from src.services.ad_filter_service import match_ad_keywords
from src.services.system_config_service import (
    get_ad_filter_config,
    get_custom_ad_injection_config,
    get_site_name,
    save_custom_ad_injection_config,
)
from src.utils.netdisk_utils import match_netdisk_link, parse_netdisk_names

logger = logging.getLogger(__name__)

CLOUD_TO_DISK_KEY: Dict[str, str] = {
    "百度网盘": "baidu",
    "迅雷网盘": "xunlei",
    "夸克网盘": "quark",
    "阿里云盘": "aliyun",
    "UC网盘": "uc",
    "移动云盘": "caiyun",
    "光鸭云盘": "guangya",
    "悟空网盘": "wukong",
}


def normalize_cloud_name(raw_cloud: str = "", share_url: str = "") -> str:
    """将中文名/简称或外部链接规整为标准网盘全称（如 百度网盘、迅雷网盘）。"""
    text = str(raw_cloud or "").strip()
    if text:
        parsed = parse_netdisk_names([text])
        if parsed:
            return next(iter(parsed))
        lower_map = {
            "baidu": "百度网盘",
            "bd": "百度网盘",
            "百度": "百度网盘",
            "xunlei": "迅雷网盘",
            "xl": "迅雷网盘",
            "迅雷": "迅雷网盘",
            "quark": "夸克网盘",
            "夸克": "夸克网盘",
            "aliyun": "阿里云盘",
            "alipan": "阿里云盘",
            "阿里": "阿里云盘",
            "uc": "UC网盘",
            "caiyun": "移动云盘",
            "mobile": "移动云盘",
            "guangya": "光鸭云盘",
            "wukong": "悟空网盘",
        }
        if text.lower() in lower_map:
            return lower_map[text.lower()]
    if share_url:
        matched = match_netdisk_link(share_url)
        if matched and matched != "其他":
            return matched
    return text


def _resolve_account_and_client(
    *,
    cloud_name: str = "",
    account_id: Optional[int] = None,
    share_url: str = "",
    allow_ad_source_fallback: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[Any], str]:
    """按 account_id（支持主号与引流小号）或 cloud_name 路由出对应网盘账号与客户端实例。"""
    pool_mgr = AccountPoolManager.get_instance()

    if account_id is not None:
        acc = get_account_by_id(int(account_id))
        if not acc:
            return None, None, f"账号不存在 (account_id={account_id})"
        client = pool_mgr.create_client_for_account(acc)
        if not client:
            return None, None, f"无法初始化账号 {acc.get('account_name') or account_id} 的网盘客户端"
        return acc, client, ""

    resolved_cloud = normalize_cloud_name(cloud_name, share_url=share_url)
    if not resolved_cloud:
        return None, None, "请提供 cloud_name、account_id 或可识别网盘类型的分享链接"

    candidates = pool_mgr.get_candidate_accounts(resolved_cloud)
    if not candidates and allow_ad_source_fallback:
        candidates = get_accounts_by_cloud(resolved_cloud, only_active=True, only_valid=False, account_role=None)

    if not candidates:
        return None, None, f"{resolved_cloud} 暂无可用网盘账号，请先在「网盘账号池」中配置并启用"

    acc = candidates[0]
    client = pool_mgr.create_client_for_account(acc)
    if not client:
        return None, None, f"{resolved_cloud} 账号 {acc.get('account_name') or acc.get('id')} 客户端初始化失败"
    return acc, client, ""


def inspect_external_share(
    url: str,
    *,
    password: str = "",
    cloud_name: str = "",
    account_id: Optional[int] = None,
    max_depth: int = 2,
) -> Dict[str, Any]:
    """透视外部网盘分享链接内的文件与子目录树（不转存、不写入网盘）。"""
    clean_url = str(url or "").strip()
    if not clean_url:
        return {"success": False, "message": "缺少必填参数: url"}

    acc, client, err = _resolve_account_and_client(
        cloud_name=cloud_name,
        account_id=account_id,
        share_url=clean_url,
        allow_ad_source_fallback=True,
    )
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    res = client.inspect_share(clean_url, password=password.strip() or None, max_depth=max_depth)
    res.setdefault("cloud_name", acc.get("cloud_name") or "")
    res["account_id"] = int(acc["id"])
    res["account_name"] = acc.get("account_name") or ""
    return res


def list_account_directory(
    *,
    cloud_name: str = "",
    account_id: Optional[int] = None,
    dir_path: str = "",
    resource_id: Optional[int] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """浏览自有网盘（主转存号或引流小号）指定目录的真实文件与子目录列表。"""
    resource_meta: Optional[Dict[str, Any]] = None
    eff_cloud = str(cloud_name or "").strip()
    eff_account_id = account_id
    eff_dir = str(dir_path or "").strip()

    if resource_id is not None:
        ok, msg, res_row = get_resource_by_id(int(resource_id))
        if not ok or not res_row:
            return {"success": False, "message": msg or f"资源不存在 (resource_id={resource_id})"}
        resource_meta = {
            "id": res_row.get("id"),
            "name": res_row.get("name") or "",
            "cloud_name": res_row.get("cloud_name") or "",
            "file_id": res_row.get("file_id") or "",
            "share_link": res_row.get("share_link") or "",
            "account_id": res_row.get("account_id"),
        }
        if not eff_cloud:
            eff_cloud = str(res_row.get("cloud_name") or "")
        if eff_account_id is None and res_row.get("account_id"):
            eff_account_id = int(res_row["account_id"])
        if not eff_dir and res_row.get("file_id"):
            raw_fid = str(res_row["file_id"]).strip()
            parsed_fids: List[str] = []
            if raw_fid.startswith("["):
                try:
                    arr = json.loads(raw_fid)
                    if isinstance(arr, list):
                        parsed_fids = [str(x).strip() for x in arr if str(x).strip()]
                except Exception:
                    parsed_fids = []
            elif "," in raw_fid and not raw_fid.startswith("/"):
                parsed_fids = [seg.strip() for seg in raw_fid.split(",") if seg.strip()]
            else:
                parsed_fids = [raw_fid] if raw_fid else []
            resource_meta["file_ids"] = parsed_fids
            eff_dir = parsed_fids[0] if parsed_fids else raw_fid

    acc, client, err = _resolve_account_and_client(
        cloud_name=eff_cloud,
        account_id=eff_account_id,
    )
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    disk_key = CLOUD_TO_DISK_KEY.get(acc.get("cloud_name") or "", "")
    if not eff_dir:
        eff_dir = "/" if disk_key == "baidu" else ""

    res = client.list_dir(eff_dir, limit=max(1, min(int(limit or 100), 200)))
    ad_cfg = get_ad_filter_config()
    enriched_items = []
    for item in res.get("items") or []:
        name = str(item.get("name") or "")
        matched = match_ad_keywords(name, config=ad_cfg)
        enriched_items.append({
            **item,
            "ad_matched": bool(matched),
            "matched_keywords": matched,
        })

    out: Dict[str, Any] = {
        "success": bool(res.get("success")),
        "message": res.get("message") or ("ok" if res.get("success") else "列目录失败"),
        "cloud_name": acc.get("cloud_name") or "",
        "disk_key": disk_key,
        "account_id": int(acc["id"]),
        "account_name": acc.get("account_name") or "",
        "account_role": acc.get("account_role") or "transfer",
        "dir": res.get("dir", eff_dir),
        "items": enriched_items,
        "total": len(enriched_items),
    }
    if resource_meta:
        out["resource"] = resource_meta
    return out


def transfer_external_share_items(
    url: str,
    to_dir: str = "",
    *,
    cloud_name: str = "",
    account_id: Optional[int] = None,
    password: str = "",
    file_ids: Optional[List[str]] = None,
    source_dir: str = "",
    exclude_keywords: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """纯原子精准转存：将外部链接中指定文件/子目录转存到自有账号的指定目录。"""
    clean_url = str(url or "").strip()
    if not clean_url:
        return {"success": False, "message": "缺少必填参数: url"}

    acc, client, err = _resolve_account_and_client(
        cloud_name=cloud_name,
        account_id=account_id,
        share_url=clean_url,
    )
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    disk_key = CLOUD_TO_DISK_KEY.get(acc.get("cloud_name") or "", "")
    target_dir = str(to_dir or "").strip()
    if not target_dir and disk_key == "baidu":
        target_dir = "/"

    res = client.transfer_share_items(
        clean_url,
        target_dir,
        file_ids=file_ids,
        source_dir=str(source_dir or "").strip(),
        exclude_keywords=exclude_keywords,
        password=password.strip() or None,
    )
    if res.get("success"):
        AccountPoolManager.get_instance().refresh_account_space(
            int(acc["id"]), client=client, async_mode=True
        )
    res.setdefault("cloud_name", acc.get("cloud_name") or "")
    res["account_id"] = int(acc["id"])
    res["account_name"] = acc.get("account_name") or ""
    return res


def operate_account_file(
    action: str,
    *,
    cloud_name: str = "",
    account_id: Optional[int] = None,
    target: Any = None,
    dest_dir: str = "",
    new_name: str = "",
    dir_name: str = "",
    parent_dir: str = "",
) -> Dict[str, Any]:
    """对自有网盘执行纯原子文件管理操作：mkdir / rename / move / copy。"""
    op = str(action or "").strip().lower()
    if op not in ("mkdir", "rename", "move", "copy"):
        return {"success": False, "message": f"不支持的网盘操作 action='{action}'，仅支持 mkdir / rename / move / copy"}

    acc, client, err = _resolve_account_and_client(
        cloud_name=cloud_name,
        account_id=account_id,
    )
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    if op == "mkdir":
        res = client.mkdir(parent_dir=str(parent_dir or "").strip(), dir_name=str(dir_name or new_name or "").strip())
    elif op == "rename":
        target_str = str(target[0] if isinstance(target, list) and target else (target or "")).strip()
        res = client.rename_file(target_str, str(new_name or "").strip())
    elif op == "move":
        res = client.move_file(target, str(dest_dir or "").strip())
    else:
        res = client.copy_file_op(target, str(dest_dir or "").strip(), new_name=str(new_name or "").strip())

    res["action"] = op
    res["cloud_name"] = acc.get("cloud_name") or ""
    res["account_id"] = int(acc["id"])
    res["account_name"] = acc.get("account_name") or ""
    return res


def create_account_share(
    file_ids: List[str],
    *,
    cloud_name: str = "",
    account_id: Optional[int] = None,
    title: str = "",
    update_resource_id: Optional[int] = None,
    save_as_resource: bool = False,
    remark: str = "",
    apply_as_ad_source: bool = False,
    enable_injection: bool = False,
) -> Dict[str, Any]:
    """对自有网盘指定文件或目录生成永久分享链接（可选写入资源库、更新已有资源或设为引流源）。"""
    clean_targets = [str(x).strip() for x in (file_ids or []) if str(x).strip()]
    if not clean_targets:
        return {"success": False, "message": "请提供至少一个文件 ID 或网盘路径 (file_ids)"}

    eff_cloud = str(cloud_name or "").strip()
    eff_account_id = account_id
    if update_resource_id is not None and (not eff_cloud or eff_account_id is None):
        ok, _, existing = get_resource_by_id(int(update_resource_id))
        if ok and existing:
            if not eff_cloud:
                eff_cloud = str(existing.get("cloud_name") or "")
            if eff_account_id is None and existing.get("account_id"):
                eff_account_id = int(existing["account_id"])

    acc, client, err = _resolve_account_and_client(
        cloud_name=eff_cloud,
        account_id=eff_account_id,
    )
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    cloud_display = acc.get("cloud_name") or ""
    disk_key = CLOUD_TO_DISK_KEY.get(cloud_display, "")
    clean_title = str(title or "").strip() or f"{get_site_name()}资源分享"

    share_url = client.create_share_for_files(clean_targets, title=clean_title)
    if not share_url:
        return {
            "success": False,
            "cloud_name": cloud_display,
            "account_id": int(acc["id"]),
            "message": getattr(client, "last_error", "") or "创建永久分享链接失败",
        }

    stored_fid = clean_targets[0] if len(clean_targets) == 1 else json.dumps(clean_targets, ensure_ascii=False)
    updated_resource_id = None
    created_resource_id = None
    applied_ad_source = False

    if update_resource_id is not None:
        update_share_link(
            int(update_resource_id),
            share_url,
            stored_fid,
            account_id=int(acc["id"]),
            origin_type="relay",
        )
        updated_resource_id = int(update_resource_id)
    elif save_as_resource:
        created_resource_id = insert_resource({
            "file_id": stored_fid,
            "name": clean_title,
            "share_link": share_url,
            "share_url": share_url,
            "cloud_name": cloud_display,
            "type": "",
            "remarks": str(remark or "由 MCP/API 创建分享并入库"),
            "account_id": int(acc["id"]),
            "is_replaced": 1,
            "health_status": "ok",
        })

    warning_msg = ""
    if apply_as_ad_source and disk_key:
        cur_cfg = get_custom_ad_injection_config()
        merged_urls = dict(cur_cfg.get("ad_share_urls") or {})
        merged_urls[disk_key] = share_url
        save_custom_ad_injection_config({
            "enabled": True if enable_injection else bool(cur_cfg.get("enabled", False)),
            "ad_share_url": "",
            "ad_share_urls": merged_urls,
        })
        applied_ad_source = True
        if str(acc.get("account_role") or "transfer") != "ad_source":
            warning_msg = (
                f"当前账号 [{acc.get('account_name') or acc['id']}] 角色为主转存号(transfer)，"
                "百度/迅雷同号自转存容易受平台限制，建议改用 account_role='ad_source' 的引流专用小号生成引流源链接。"
            )

    result_payload: Dict[str, Any] = {
        "success": True,
        "message": "永久分享链接已生成",
        "cloud_name": cloud_display,
        "disk_key": disk_key,
        "account_id": int(acc["id"]),
        "account_name": acc.get("account_name") or "",
        "account_role": acc.get("account_role") or "transfer",
        "file_ids": clean_targets,
        "title": clean_title,
        "share_url": share_url,
        "updated_resource_id": updated_resource_id,
        "created_resource_id": created_resource_id,
        "applied_as_ad_source": applied_ad_source,
    }
    if warning_msg:
        result_payload["warning"] = warning_msg
    return result_payload
