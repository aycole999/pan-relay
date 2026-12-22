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
import os
import posixpath
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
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

DEFAULT_REPACK_MAX_FILE_MB = max(10, min(int(os.environ.get("PAN_REPACK_MAX_FILE_MB") or 500), 1024))
DEFAULT_QUARANTINE_DIR = "/__AY_待清理隔离区"
SUPPORTED_REPACK_FORMATS = ("7z", "zip", "dzip")
REPACK_MAX_CONCURRENCY = max(1, min(int(os.environ.get("PAN_REPACK_MAX_CONCURRENCY") or 2), 4))
_REPACK_SEMAPHORE = threading.BoundedSemaphore(REPACK_MAX_CONCURRENCY)
_REPACK_ACQUIRE_TIMEOUT = 15.0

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

    flagged_in_dir = [
        {
            "file_id": str(it.get("id") or ""),
            "name": str(it.get("name") or ""),
            "path": str(it.get("path") or ""),
            "is_dir": bool(it.get("is_dir")),
            "status": str(it.get("audit_status") or ""),
            "reason": str(it.get("audit_message") or ""),
        }
        for it in enriched_items
        if it.get("flagged")
    ]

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
        "flagged_files": flagged_in_dir,
        "flagged_count": len(flagged_in_dir),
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
    abort_if_flagged: bool = False,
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

    def _safe_scan_flagged(max_dirs: int = 30) -> Dict[str, Any]:
        scan_fn = getattr(client, "scan_flagged_files", None)
        if not callable(scan_fn):
            return {"flagged_files": [], "scanned_dirs": 0, "scan_truncated": False, "target_items": []}
        try:
            scan_res = scan_fn(clean_targets, max_depth=4, max_dirs=max_dirs)
            if isinstance(scan_res, dict) and isinstance(scan_res.get("flagged_files"), list):
                return {
                    "flagged_files": scan_res["flagged_files"],
                    "scanned_dirs": int(scan_res.get("scanned_dirs") or 0),
                    "scan_truncated": bool(scan_res.get("scan_truncated", False)),
                    "target_items": list(scan_res.get("target_items") or []) if isinstance(scan_res.get("target_items"), list) else [],
                }
        except Exception:
            pass
        return {"flagged_files": [], "scanned_dirs": 0, "scan_truncated": False, "target_items": []}

    def _safe_diff_hidden(created_url: str, max_dirs: int = 25) -> Dict[str, Any]:
        diff_fn = getattr(client, "diff_share_hidden_files", None)
        if not callable(diff_fn) or not created_url:
            return {"hidden_files": [], "compared_dirs": 0, "truncated": False}
        try:
            diff_res = diff_fn(clean_targets, created_url, max_depth=4, max_dirs=max_dirs)
            if isinstance(diff_res, dict) and isinstance(diff_res.get("hidden_files"), list):
                return {
                    "hidden_files": diff_res["hidden_files"],
                    "compared_dirs": int(diff_res.get("compared_dirs") or 0),
                    "truncated": bool(diff_res.get("truncated", False)),
                }
        except Exception:
            pass
        return {"hidden_files": [], "compared_dirs": 0, "truncated": False}

    share_url = client.create_share_for_files(clean_targets, title=clean_title)
    raw_detail = getattr(client, "last_share_detail", None)
    detail: Dict[str, Any] = dict(raw_detail) if isinstance(raw_detail, dict) else {}
    native_flagged: List[Dict[str, Any]] = list(detail.get("flagged_files") or []) if isinstance(detail.get("flagged_files"), list) else []

    def _merge_flagged(*groups: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        seen: set = set()
        for grp in groups:
            for item in grp or []:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("file_id") or item.get("path") or item.get("name") or "")
                if not key or key in seen:
                    continue
                seen.add(key)
                merged.append(item)
        return merged

    if not share_url:
        block_type = str(detail.get("block_type") or "unknown")
        block_label = str(detail.get("block_type_label") or "未知分享失败原因")
        scan_info = (
            {"flagged_files": [], "scanned_dirs": 0, "scan_truncated": False, "target_items": []}
            if block_type in ("auth_expired", "not_found", "invalid_params")
            else _safe_scan_flagged(max_dirs=30)
        )
        target_items: List[Dict[str, Any]] = list(scan_info.get("target_items") or [])
        flagged_files: List[Dict[str, Any]] = _merge_flagged(scan_info["flagged_files"], native_flagged)
        if flagged_files:
            if any(str(f.get("status") or "").upper().startswith("PHASE_TYPE_") for f in flagged_files):
                block_type = "file_incomplete"
                block_label = "文件未上传/转码完成"
            elif block_type in ("title_keyword_or_flagged", "unknown", ""):
                block_type = "file_flagged"
                block_label = "文件被网盘标记不可分享"
        elif len(target_items) == 1 and block_type in ("file_flagged", "title_keyword", "title_keyword_or_flagged"):
            t0 = target_items[0]
            up_tag = str(detail.get("upstream_error") or f"code:{detail.get('upstream_code')}")
            up_msg = str(detail.get("upstream_message") or "不可分享")
            if not t0.get("is_dir"):
                flagged_files = [{
                    **t0,
                    "status": up_tag,
                    "reason": f"单文件创建分享被网盘直接拒绝 ({up_msg})",
                }]
                if block_type == "title_keyword_or_flagged":
                    block_type = "file_flagged"
                    block_label = "单文件被网盘标记不可分享"
            else:
                flagged_files = [{
                    **t0,
                    "status": up_tag,
                    "reason": f"顶层目录创建分享被网盘拒绝 ({up_msg})，常见原因为目录名命中敏感词或目录内无可分享文件",
                }]

        hint_map = {
            "title_keyword": "标题或目录/文件名命中网盘敏感词，建议脱敏重命名目录或分享标题后重试。",
            "file_incomplete": "目标目录中存在尚未上传或转码完成的文件，请等待完成后再创建分享。",
            "rate_limited": "触发网盘分享频控或账号风控，请稍后再试或检查账号风控状态。",
            "auth_expired": "网盘账号登录态已失效，请更新凭证后重试。",
            "not_found": "目标文件或目录不存在，请先核对路径/file_id。",
            "title_keyword_or_flagged": "目录内未检出显式审核异常文件，很可能是待分享的目录/文件名命中敏感词（迅雷只卡目录/文件名不卡 title）或触发隐性内容限制，建议先脱敏重命名待分享目录/文件后重试。",
        }
        if block_type == "file_flagged":
            if flagged_files:
                sample_names = "、".join(f["name"] for f in flagged_files[:5] if f.get("name"))
                hint = (
                    f"检测到 {len(flagged_files)} 个被标记不可分享的文件（{sample_names}），"
                    "建议将问题文件打包加密压缩替换或排除后再创建分享。"
                )
            else:
                hint = "上游判定文件内容违规/禁止分享，但目录接口未暴露显式单文件标记；建议排查敏感音视频/压缩包或拆分目录定位。"
        else:
            hint = hint_map.get(block_type, "请查看 upstream_code 与 upstream_message 进一步排查。")

        return {
            "success": False,
            "cloud_name": cloud_display,
            "disk_key": disk_key,
            "account_id": int(acc["id"]),
            "account_name": acc.get("account_name") or "",
            "file_ids": clean_targets,
            "target_items": target_items,
            "title": clean_title,
            "message": getattr(client, "last_error", "") or detail.get("upstream_message") or "创建永久分享链接失败",
            "upstream_http_status": detail.get("upstream_http_status"),
            "upstream_code": detail.get("upstream_code"),
            "upstream_error": detail.get("upstream_error") or "",
            "upstream_message": detail.get("upstream_message") or "",
            "upstream_details": detail.get("upstream_details"),
            "block_type": block_type,
            "block_type_label": block_label,
            "flagged_files": flagged_files,
            "flagged_count": len(flagged_files),
            "scanned_dirs": scan_info["scanned_dirs"],
            "scan_truncated": scan_info["scan_truncated"],
            "hint": hint,
        }

    # 建分享成功后轻扫显式审核标记，并同步做「盘内目录树 vs 分享页目录树」差集比对，捕获静默隐藏文件（如 368.mov）
    post_scan = _safe_scan_flagged(max_dirs=25)
    diff_info = _safe_diff_hidden(share_url, max_dirs=25)
    post_flagged: List[Dict[str, Any]] = _merge_flagged(
        diff_info["hidden_files"],
        post_scan["flagged_files"],
        native_flagged,
    )

    if post_flagged and abort_if_flagged:
        share_id_to_cancel = str(
            detail.get("share_id")
            or ((detail.get("upstream_details") or {}).get("shareid") if isinstance(detail.get("upstream_details"), dict) else "")
            or share_url
            or ""
        ).strip()
        cancelled = False
        cancel_fn = getattr(client, "cancel_share", None)
        if callable(cancel_fn) and share_id_to_cancel:
            try:
                cancelled = bool(cancel_fn(share_id_to_cancel))
            except Exception as cancel_exc:
                logger.warning("abort_if_flagged 撤销残缺分享异常: %s", cancel_exc)
        sample_names = "、".join(f["name"] for f in post_flagged[:5] if f.get("name"))
        return {
            "success": False,
            "message": (
                f"检测到 {len(post_flagged)} 个不可分享文件（{sample_names}），"
                f"已按 abort_if_flagged=True {'自动撤回' if cancelled else '尝试撤回（请确认）'}残缺分享链接"
            ),
            "cloud_name": cloud_display,
            "disk_key": disk_key,
            "account_id": int(acc["id"]),
            "account_name": acc.get("account_name") or "",
            "account_role": acc.get("account_role") or "transfer",
            "file_ids": clean_targets,
            "title": clean_title,
            "aborted_incomplete_share": True,
            "cancelled_share": cancelled,
            "aborted_share_url": share_url,
            "block_type": "file_flagged",
            "block_type_label": "检测到不可分享文件，已自动撤回残缺分享",
            "flagged_files": post_flagged,
            "flagged_count": len(post_flagged),
            "scanned_dirs": post_scan["scanned_dirs"],
            "scan_truncated": post_scan["scan_truncated"],
            "hint": (
                "请对 flagged_files 逐个调用 pan_repack_netdisk_file 在服务端加密打包替换原文件后再重新建分享；"
                "若希望保留原分享链接不换链，也可将 abort_if_flagged 设为 False，直接原地加密替换后原目录分享会自动同步生效。"
            ),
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

    warnings: List[str] = []
    if warning_msg:
        warnings.append(warning_msg)
    if post_flagged:
        sample_names = "、".join(f["name"] for f in post_flagged[:5] if f.get("name"))
        warnings.append(
            f"分享链接已生成，但检测到 {len(post_flagged)} 个被网盘标记不可分享的文件"
            f"（{sample_names}），这些文件在分享页可能无法展示。"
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
        "flagged_files": post_flagged,
        "flagged_count": len(post_flagged),
        "scanned_dirs": post_scan["scanned_dirs"],
        "scan_truncated": post_scan["scan_truncated"],
    }
    if post_flagged:
        result_payload["block_type"] = "file_flagged"
        result_payload["block_type_label"] = "部分文件被网盘标记不可分享（分享页可能无法展示）"
        result_payload["hint"] = (
            "百度与迅雷的目录分享均支持实时动态同步：可直接对 flagged_files 调用 pan_repack_netdisk_file "
            "原地加密打包并替换原文件，原分享链接将自动同步更新，无需更换链接。"
        )
    if warnings:
        result_payload["warning"] = "；".join(warnings)
    return result_payload


def get_account_download_link(
    target: str,
    *,
    cloud_name: str = "",
    account_id: Optional[int] = None,
    prefer_http: bool = True,
) -> Dict[str, Any]:
    """复用自有网盘账号凭证获取单个文件的下载直链与推荐请求头（绝不回显账号 Cookie 或 Token）。"""
    clean_target = str(target or "").strip()
    if not clean_target:
        return {"success": False, "message": "缺少必填参数: target（百度传完整路径或 fs_id，迅雷传 file_id）"}

    acc, client, err = _resolve_account_and_client(
        cloud_name=cloud_name,
        account_id=account_id,
        allow_ad_source_fallback=True,
    )
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    get_info_fn = getattr(client, "get_download_info", None)
    if not callable(get_info_fn):
        return {
            "success": False,
            "message": f"{acc.get('cloud_name') or '当前网盘'} 暂不支持下载直链接口",
            "cloud_name": acc.get("cloud_name") or "",
            "account_id": int(acc["id"]),
        }

    disk_key = CLOUD_TO_DISK_KEY.get(acc.get("cloud_name") or "", "")
    if disk_key == "xunlei":
        res = get_info_fn(clean_target, prefer_http=bool(prefer_http))
    else:
        res = get_info_fn(clean_target)

    res["cloud_name"] = acc.get("cloud_name") or ""
    res["disk_key"] = disk_key
    res["account_id"] = int(acc["id"])
    res["account_name"] = acc.get("account_name") or ""
    res["account_role"] = acc.get("account_role") or "transfer"
    return res


def _sanitize_archive_filename(raw_name: str, fallback: str) -> str:
    """清理输出压缩包或归档内文件名，剔除路径穿越、非法字符及 7z 特殊前缀（- / @）。"""
    cleaned = str(raw_name or "").replace("\\", "/").split("/")[-1].strip()
    for bad in ("\x00", "\r", "\n", ":", "*", "?", '"', "<", ">", "|"):
        cleaned = cleaned.replace(bad, "_")
    while cleaned and cleaned[0] in (".", "-", "@"):
        cleaned = cleaned[1:].strip()
    return cleaned or fallback


def _validate_archive_password(raw_password: Any) -> str:
    """校验压缩包密码合法性（拒绝控制字符与过长输入）。"""
    pwd = "" if raw_password is None else str(raw_password)
    if any(ch in pwd for ch in ("\x00", "\r", "\n")):
        raise ValueError("压缩密码不能包含换行符或空字符")
    if len(pwd) > 128:
        raise ValueError("压缩密码长度不能超过 128 个字符")
    return pwd


def _normalize_quarantine_dir(raw_dir: str, src_parent: str = "") -> str:
    """校验并规范化软删隔离目录，阻断 .. 路径穿越、根目录与原共享目录重合。"""
    raw = str(raw_dir or DEFAULT_QUARANTINE_DIR).replace("\\", "/").strip()
    if not raw or ".." in [seg for seg in raw.split("/") if seg]:
        raise ValueError(f"非法的隔离目录路径: {raw_dir}")
    norm = posixpath.normpath("/" + raw.lstrip("/"))
    if norm in ("", "/", "."):
        raise ValueError("隔离目录不能为网盘根目录 '/'")
    clean_parent = posixpath.normpath("/" + str(src_parent or "").replace("\\", "/").lstrip("/")) if src_parent else ""
    if clean_parent and clean_parent != "/" and (norm == clean_parent or norm.startswith(clean_parent + "/")):
        raise ValueError(f"隔离目录 {norm} 不能与源文件所在目录 {clean_parent} 重合或其子目录")
    return norm


def _redact_secret(text: str, secret: str) -> str:
    """避免外部命令错误输出意外回显压缩密码。"""
    if not text or not secret:
        return text
    return text.replace(secret, "***")


def _build_repack_archive(
    src_path: str,
    archive_path: str,
    *,
    archive_format: str = "dzip",
    password: str = "",
    dzip_container: str = "7z",
    inner_name: str = "",
) -> Dict[str, Any]:
    """使用仅存储不压缩（Store/-mx=0）+ 可选 AES-256 加密将本地单个文件秒级打包为 dzip / 7z / zip。"""
    fmt = str(archive_format or "dzip").strip().lower().lstrip(".")
    if fmt not in SUPPORTED_REPACK_FORMATS:
        raise ValueError(f"不支持的打包格式 '{archive_format}'，仅支持 {', '.join(SUPPORTED_REPACK_FORMATS)}")

    container = str(dzip_container or "7z").strip().lower().lstrip(".") if fmt == "dzip" else fmt
    if container not in ("7z", "zip"):
        raise ValueError(f"不支持的 dzip 底层容器格式 '{dzip_container}'，仅支持 7z 或 zip")

    pwd = _validate_archive_password(password)
    src_abs = os.path.abspath(src_path)
    src_dir = os.path.dirname(src_abs)
    orig_base = os.path.basename(src_abs)
    safe_inner = _sanitize_archive_filename(inner_name or orig_base, fallback=orig_base or "file.bin")

    # 若归档内文件名与实际文件名不同，在同目录重命名后再打包，确保包内不包含多余目录层级
    pack_input_name = orig_base
    if safe_inner != orig_base:
        renamed_src = os.path.join(src_dir, safe_inner)
        if not os.path.exists(renamed_src):
            os.replace(src_abs, renamed_src)
            pack_input_name = safe_inner

    out_abs = os.path.abspath(archive_path)
    out_dir = os.path.dirname(out_abs)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    if os.path.exists(out_abs):
        os.remove(out_abs)

    # 先按真实容器后缀生成临时归档再重命名，避免不同版本 7z 自动追加 .7z/.zip 后缀
    staged_out = out_abs if fmt != "dzip" else f"{out_abs}.{container}"
    if os.path.exists(staged_out):
        os.remove(staged_out)

    seven_zip = shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")
    t0 = time.time()

    if container == "7z":
        if not seven_zip:
            raise RuntimeError("当前运行环境缺少 7z/7zz 命令（请在容器/系统安装 7zip 包）")
        cmd = [seven_zip, "a", "-t7z", "-mx=0", "-mmt=on", "-y"]
        if pwd:
            cmd.extend([f"-p{pwd}", "-mhe=on"])
        cmd.extend([staged_out, pack_input_name])
        proc = subprocess.run(cmd, cwd=src_dir, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0 or not os.path.isfile(staged_out):
            err_tail = _redact_secret((proc.stderr or proc.stdout or "").strip()[-300:], pwd)
            raise RuntimeError(f"7z 加密打包失败 (exit={proc.returncode}): {err_tail}")
        method = "store_aes256_mhe" if pwd else "store_7z"
    else:
        if pwd:
            if not seven_zip:
                raise RuntimeError("加密 ZIP 打包需要系统安装 7z/7zz 命令（7zip 包）")
            cmd = [seven_zip, "a", "-tzip", "-mx=0", "-mmt=on", "-mem=AES256", f"-p{pwd}", "-y", staged_out, pack_input_name]
            proc = subprocess.run(cmd, cwd=src_dir, capture_output=True, text=True, timeout=180)
            if proc.returncode != 0 or not os.path.isfile(staged_out):
                err_tail = _redact_secret((proc.stderr or proc.stdout or "").strip()[-300:], pwd)
                raise RuntimeError(f"zip AES256 加密打包失败 (exit={proc.returncode}): {err_tail}")
            method = "store_zip_aes256"
        else:
            with zipfile.ZipFile(staged_out, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                zf.write(os.path.join(src_dir, pack_input_name), arcname=pack_input_name)
            method = "store_zip_plain"

    if staged_out != out_abs:
        os.replace(staged_out, out_abs)

    if not os.path.isfile(out_abs) or os.path.getsize(out_abs) <= 0:
        raise RuntimeError("打包输出文件为空或未生成")

    return {
        "archive_format": fmt,
        "container": container,
        "encrypted": bool(pwd),
        "method": method,
        "inner_name": pack_input_name,
        "size_bytes": os.path.getsize(out_abs),
        "duration_sec": round(max(time.time() - t0, 0.001), 2),
    }


def repack_account_file(
    target: str,
    *,
    cloud_name: str = "",
    account_id: Optional[int] = None,
    archive_format: str = "dzip",
    password: str = "888",
    output_name: str = "",
    inner_name: str = "",
    dest_dir: str = "",
    delete_source: bool = True,
    quarantine_on_delete_risk: bool = True,
    quarantine_dir: str = DEFAULT_QUARANTINE_DIR,
    dzip_container: str = "7z",
    max_size_mb: Optional[int] = None,
) -> Dict[str, Any]:
    """
    服务端一站式规避改包原语：
    复用账号凭证拉回云盘单文件 -> 秒级 Store(-mx=0)+AES256 加密打成 .dzip（默认）/ .7z / .zip
    -> 流式回传原目录（或指定 dest_dir）-> 可选删除原违规文件（百度遇 errno=132 自动 move 移入隔离目录）
    -> 立即清理服务器临时文件。
    """
    total_t0 = time.time()
    clean_target = str(target or "").strip()
    if not clean_target:
        return {"success": False, "message": "缺少必填参数: target（百度传完整路径或 fs_id，迅雷传 file_id）"}

    fmt = str(archive_format or "dzip").strip().lower().lstrip(".")
    if fmt not in SUPPORTED_REPACK_FORMATS:
        return {
            "success": False,
            "message": f"不支持的 archive_format='{archive_format}'，仅支持 {', '.join(SUPPORTED_REPACK_FORMATS)}",
        }
    dzip_cont = str(dzip_container or "7z").strip().lower().lstrip(".")
    if dzip_cont not in ("7z", "zip"):
        return {"success": False, "message": f"不支持的 dzip_container='{dzip_container}'，仅支持 7z 或 zip"}

    try:
        clean_password = _validate_archive_password(password)
    except ValueError as exc:
        return {"success": False, "message": str(exc)}

    if max_size_mb is not None:
        if int(max_size_mb) <= 0 or int(max_size_mb) > 1024:
            return {"success": False, "message": "max_size_mb 必须为 1 ~ 1024 之间的整数"}
        eff_max_mb = int(max_size_mb)
    else:
        eff_max_mb = DEFAULT_REPACK_MAX_FILE_MB
    max_bytes = eff_max_mb * 1024 * 1024

    acc, client, err = _resolve_account_and_client(
        cloud_name=cloud_name,
        account_id=account_id,
        allow_ad_source_fallback=True,
    )
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    cloud_display = acc.get("cloud_name") or ""
    disk_key = CLOUD_TO_DISK_KEY.get(cloud_display, "")
    if not callable(getattr(client, "download_file", None)) or not callable(getattr(client, "upload_file", None)):
        return {
            "success": False,
            "message": f"{cloud_display or '当前网盘'} 暂不支持服务端下载与回传改包",
            "cloud_name": cloud_display,
            "account_id": int(acc["id"]),
        }

    # 并发护栏：避免多路大文件同时写 /tmp 打满磁盘或触发迅雷单账号并发限速
    if not _REPACK_SEMAPHORE.acquire(timeout=_REPACK_ACQUIRE_TIMEOUT):
        return {
            "success": False,
            "stage": "busy",
            "busy": True,
            "message": f"服务端加密改包并发队列已满（上限 {REPACK_MAX_CONCURRENCY} 路），请稍后重试",
            "cloud_name": cloud_display,
            "account_id": int(acc["id"]),
        }

    try:
        return _repack_account_file_locked(
            acc=acc,
            client=client,
            cloud_display=cloud_display,
            disk_key=disk_key,
            clean_target=clean_target,
            fmt=fmt,
            dzip_cont=dzip_cont,
            clean_password=clean_password,
            output_name=output_name,
            inner_name=inner_name,
            dest_dir=dest_dir,
            delete_source=delete_source,
            quarantine_on_delete_risk=quarantine_on_delete_risk,
            quarantine_dir=quarantine_dir,
            eff_max_mb=eff_max_mb,
            max_bytes=max_bytes,
            total_t0=total_t0,
        )
    finally:
        _REPACK_SEMAPHORE.release()


def _repack_account_file_locked(
    *,
    acc: Dict[str, Any],
    client: Any,
    cloud_display: str,
    disk_key: str,
    clean_target: str,
    fmt: str,
    dzip_cont: str,
    clean_password: str,
    output_name: str,
    inner_name: str,
    dest_dir: str,
    delete_source: bool,
    quarantine_on_delete_risk: bool,
    quarantine_dir: str,
    eff_max_mb: int,
    max_bytes: int,
    total_t0: float,
) -> Dict[str, Any]:
    # 1. 前置元数据检查（避免大文件或目录白白拉流，后续下载复用此次直链不重复请求）
    meta_info = (
        client.get_download_info(clean_target, prefer_http=True)
        if disk_key == "xunlei"
        else client.get_download_info(clean_target)
    )
    if not meta_info.get("success"):
        return {
            "success": False,
            "message": meta_info.get("message") or "获取源文件下载信息失败",
            "cloud_name": cloud_display,
            "disk_key": disk_key,
            "account_id": int(acc["id"]),
            "account_name": acc.get("account_name") or "",
        }

    orig_name = str(meta_info.get("name") or "").strip() or "file.bin"
    orig_size = int(meta_info.get("size_bytes") or 0)
    src_file_id = str(meta_info.get("file_id") or clean_target)
    src_path = str(meta_info.get("path") or clean_target)
    src_parent = str(meta_info.get("parent_dir") or ("/" if disk_key == "baidu" else ""))

    norm_quarantine_dir = DEFAULT_QUARANTINE_DIR
    if delete_source and disk_key == "baidu" and quarantine_on_delete_risk:
        try:
            norm_quarantine_dir = _normalize_quarantine_dir(quarantine_dir, src_parent=src_parent)
        except ValueError as q_exc:
            return {
                "success": False,
                "message": str(q_exc),
                "cloud_name": cloud_display,
                "disk_key": disk_key,
                "account_id": int(acc["id"]),
            }

    if orig_size > max_bytes:
        return {
            "success": False,
            "message": f"源文件 {orig_name} 体积 {orig_size / (1024 * 1024):.1f} MB 超过单文件上限 ({eff_max_mb} MB)",
            "cloud_name": cloud_display,
            "disk_key": disk_key,
            "account_id": int(acc["id"]),
            "source": {"file_id": src_file_id, "name": orig_name, "path": src_path, "size_bytes": orig_size},
        }

    # 磁盘剩余空间检查（需同时容纳下载原文件 + 打包归档 + 安全余量）
    required_free = max(int(orig_size * 2.3) + 100 * 1024 * 1024, 200 * 1024 * 1024)
    try:
        disk_free = shutil.disk_usage(tempfile.gettempdir()).free
        if disk_free < required_free:
            return {
                "success": False,
                "message": (
                    f"服务器临时目录可用空间不足（当前 {disk_free / (1024 * 1024):.0f} MB，"
                    f"至少需要 {required_free / (1024 * 1024):.0f} MB）"
                ),
                "cloud_name": cloud_display,
                "account_id": int(acc["id"]),
            }
    except Exception:
        pass

    # 推导输出归档文件名（若与原文件同名则自动加 _repack 防止上传冲突覆盖）
    stem = os.path.splitext(orig_name)[0] or orig_name
    ext = f".{fmt}"
    if str(output_name or "").strip():
        cand_name = _sanitize_archive_filename(output_name, fallback=f"{stem}{ext}")
        if not cand_name.lower().endswith(ext):
            cand_name = f"{cand_name}{ext}"
    else:
        cand_name = _sanitize_archive_filename(f"{stem}{ext}", fallback=f"repack{ext}")
    if cand_name == orig_name:
        base_no_ext = os.path.splitext(cand_name)[0]
        cand_name = f"{base_no_ext}_repack{ext}"

    eff_dest_dir = str(dest_dir or "").strip() or src_parent
    if disk_key == "baidu":
        eff_dest_dir = "/" + eff_dest_dir.strip("/") if eff_dest_dir.strip("/") else "/"

    with tempfile.TemporaryDirectory(prefix="pan_repack_") as tmp_dir:
        src_dir = os.path.join(tmp_dir, "src")
        out_dir = os.path.join(tmp_dir, "out")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(out_dir, exist_ok=True)

        safe_src_base = _sanitize_archive_filename(orig_name, fallback="source.bin")
        local_src = os.path.join(src_dir, safe_src_base)
        local_out = os.path.join(out_dir, cand_name)

        # 2. 流式下载源文件到临时目录（复用 meta_info 避免重复请求上游直链）
        try:
            dl_res = client.download_file(
                clean_target,
                local_src,
                max_size_bytes=max_bytes,
                prefetched_info=meta_info,
            )
        except TypeError:
            dl_res = client.download_file(clean_target, local_src, max_size_bytes=max_bytes)
        if not dl_res.get("success"):
            return {
                "success": False,
                "stage": "download",
                "message": dl_res.get("message") or "从网盘拉取源文件失败",
                "cloud_name": cloud_display,
                "disk_key": disk_key,
                "account_id": int(acc["id"]),
                "account_name": acc.get("account_name") or "",
                "source": {"file_id": src_file_id, "name": orig_name, "path": src_path, "size_bytes": orig_size},
                "download_stats": {
                    k: dl_res.get(k) for k in ("cdn_host", "node_switches", "http_status") if dl_res.get(k) is not None
                },
            }

        # 3. 秒级仅存储 + 加密打包
        try:
            pack_stats = _build_repack_archive(
                local_src,
                local_out,
                archive_format=fmt,
                password=clean_password,
                dzip_container=dzip_cont,
                inner_name=str(inner_name or "").strip() or safe_src_base,
            )
        except Exception as pack_exc:
            return {
                "success": False,
                "stage": "pack",
                "message": f"服务端加密打包失败: {pack_exc}",
                "cloud_name": cloud_display,
                "disk_key": disk_key,
                "account_id": int(acc["id"]),
                "source": {"file_id": src_file_id, "name": orig_name, "path": src_path, "size_bytes": orig_size},
            }

        # 打包完成后立即删除本地源文件，提前释放一半磁盘占用
        for left_src in os.listdir(src_dir):
            try:
                os.remove(os.path.join(src_dir, left_src))
            except OSError:
                pass

        # 4. 流式回传打包后的新文件到网盘原目录（或指定 dest_dir）
        up_t0 = time.time()
        uploaded = client.upload_file(local_out, target_dir=eff_dest_dir, remote_name=cand_name)
        up_elapsed_raw = max(time.time() - up_t0, 0.001)
        up_elapsed = round(up_elapsed_raw, 2)
        if not uploaded or not isinstance(uploaded, dict):
            return {
                "success": False,
                "stage": "upload",
                "message": getattr(client, "last_error", "") or f"上传重打包文件 {cand_name} 失败（原云盘文件未被改动）",
                "cloud_name": cloud_display,
                "disk_key": disk_key,
                "account_id": int(acc["id"]),
                "source": {"file_id": src_file_id, "name": orig_name, "path": src_path, "size_bytes": orig_size},
                "pack_stats": pack_stats,
            }

    # 5. 上传已确认成功后，按需删除或软删隔离原违规文件（失败不推翻整体成功，返回结构化 warning/risk_control）
    source_cleanup: Dict[str, Any] = {
        "requested": bool(delete_source),
        "status": "skipped",
        "message": "按配置保留原云盘文件",
    }
    warning_msg = ""
    if delete_source:
        if disk_key == "baidu" and quarantine_on_delete_risk and callable(getattr(client, "soft_delete_or_quarantine", None)):
            q_res = client.soft_delete_or_quarantine(
                [src_path],
                quarantine_dir=norm_quarantine_dir,
                allow_delete=True,
            )
            source_cleanup = {
                "requested": True,
                "status": str(q_res.get("mode") or ("deleted" if q_res.get("success") else "failed")),
                "quarantine_dir": q_res.get("quarantine_dir") or "",
                "moved_paths": q_res.get("moved_paths") or [],
                "risk_control": q_res.get("risk_control"),
                "message": q_res.get("message") or "",
            }
            if source_cleanup["status"] == "quarantined":
                warning_msg = source_cleanup["message"]
            elif not q_res.get("success"):
                warning_msg = f"新加密包已上传成功，但清理原文件失败：{source_cleanup['message']}"
        else:
            del_target = [src_path] if disk_key == "baidu" else [src_file_id]
            del_ok = bool(client.del_file(del_target))
            risk_ctrl = getattr(client, "last_risk_control", None)
            if del_ok:
                source_cleanup = {
                    "requested": True,
                    "status": "deleted",
                    "message": "原云盘违规文件已删除",
                }
            else:
                del_err = getattr(client, "last_error", "") or "删除原文件失败"
                source_cleanup = {
                    "requested": True,
                    "status": "failed",
                    "risk_control": risk_ctrl,
                    "message": del_err,
                }
                warning_msg = f"新加密包已上传成功，但删除原文件失败：{del_err}"

    AccountPoolManager.get_instance().refresh_account_space(
        int(acc["id"]), client=client, async_mode=True
    )

    total_sec = round(max(time.time() - total_t0, 0.001), 2)
    out_file_id = str(uploaded.get("file_id") or "")
    out_path = str(uploaded.get("path") or (f"{eff_dest_dir.rstrip('/')}/{cand_name}" if disk_key == "baidu" else out_file_id))
    result: Dict[str, Any] = {
        "success": True,
        "message": f"已完成加密改包并上传至目标目录: {cand_name}",
        "cloud_name": cloud_display,
        "disk_key": disk_key,
        "account_id": int(acc["id"]),
        "account_name": acc.get("account_name") or "",
        "source": {
            "file_id": src_file_id,
            "name": orig_name,
            "path": src_path,
            "parent_dir": src_parent,
            "size_bytes": orig_size,
        },
        "output": {
            "file_id": out_file_id,
            "name": str(uploaded.get("name") or cand_name),
            "path": out_path,
            "dest_dir": eff_dest_dir,
            "size_bytes": pack_stats["size_bytes"],
            "archive_format": pack_stats["archive_format"],
            "container": pack_stats["container"],
            "encrypted": pack_stats["encrypted"],
            "password_set": bool(clean_password),
            "inner_name": pack_stats["inner_name"],
        },
        "download_stats": {
            "duration_sec": dl_res.get("duration_sec"),
            "speed_mbps": dl_res.get("speed_mbps"),
            "cdn_host": dl_res.get("cdn_host") or "",
            "node_switches": int(dl_res.get("node_switches") or 0),
        },
        "pack_stats": {
            "duration_sec": pack_stats["duration_sec"],
            "method": pack_stats["method"],
        },
        "upload_stats": {
            "duration_sec": up_elapsed,
            "speed_mbps": round(pack_stats["size_bytes"] / (1024 * 1024) / up_elapsed_raw, 2),
        },
        "source_cleanup": source_cleanup,
        "total_duration_sec": total_sec,
        "hint": "若原目录已经对外分享，分享链接将自动同步显示新加密包；可调用 pan_inspect_share 或重新校验分享完整性。",
    }
    if warning_msg:
        result["warning"] = warning_msg
    return result
