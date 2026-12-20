import hashlib
import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from src.clients.base_client import BasePanClient

logger = logging.getLogger(__name__)

# ============================================================================
# 迅雷 Android 移动端签名体系与算法
# ============================================================================
_CLIENT_ID = "Xp6vsxz_7IYVw2BB"
_CLIENT_SECRET = "Xp6vsy4tN9toTVdMSpomVdXpRmES"
_CLIENT_VERSION = "8.31.0.9726"
_PACKAGE_NAME = "com.xunlei.downloadprovider"
_DEVICE_ID = "c24ecadc44c643637d127fb847dbe36d"
_USER_AGENT = (
    "ANDROID-com.xunlei.downloadprovider/8.31.0.9726 netWorkType/5G appid/40 "
    "deviceName/Xiaomi_M2004j7ac deviceModel/M2004J7AC OSVersion/12 "
    "protocolVersion/301 platformVersion/10 sdkVersion/512000 Oauth2Client/0.9 "
    "(Linux 4_14_186-perf-gddfs8vbb238b) (JAVA 0)"
)

# 10 轮固定的 MD5 盐值算法
_ALGORITHMS = [
    "9uJNVj/wLmdwKrJaVj/omlQ",
    "Oz64Lp0GigmChHMf/6TNfxx7O9PyopcczMsnf",
    "Eb+L7Ce+Ej48u",
    "jKY0",
    "ASr0zCl6v8W4aidjPK5KHd1Lq3t+vBFf41dqv5+fnOd",
    "wQlozdg6r1qxh0eRmt3QgNXOvSZO6q/GXK",
    "gmirk+ciAvIgA/cxUUCema47jr/YToixTT+Q6O",
    "5IiCoM9B1/788ntB",
    "P07JH0h6qoM6TSUAK2aL9T5s2QBVeY9JWvalf",
    "+oK0AN",
]

# 全局缓存，避免频繁刷新 Token 触发风控
# 结构: {refresh_token: {"access_token": str, "user_id": str, "expires_at": float}}
_XUNLEI_ACCESS_TOKEN_CACHE: Dict[str, Dict[str, Any]] = {}
# 结构: {(device_id, action): {"captcha_token": str, "expires_at": float}}
_XUNLEI_CAPTCHA_TOKEN_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}
# 按账号/令牌维度的并发刷新锁，避免过期瞬间多线程拿同一旧 refresh_token 互撞作废
_XUNLEI_LOCK_GUARD = threading.Lock()
_XUNLEI_TOKEN_LOCKS: Dict[str, threading.Lock] = {}
_XUNLEI_ACCOUNT_LATEST_RT: Dict[int, str] = {}
# 记录各账号已由本进程轮换淘汰的旧 refresh_token；仅当传入令牌命中旧集时才快进，防止覆盖后台新换的凭证
_XUNLEI_SUPERSEDED_RT: Dict[int, Set[str]] = {}


def _get_xunlei_token_lock(lock_key: str) -> threading.Lock:
    with _XUNLEI_LOCK_GUARD:
        lock = _XUNLEI_TOKEN_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _XUNLEI_TOKEN_LOCKS[lock_key] = lock
        return lock


def invalidate_xunlei_account_cache(account_id: Optional[int]) -> None:
    """在后台更新/删除迅雷账号凭证时清理内存轮换缓存，避免旧失效令牌覆盖新凭证。"""
    if account_id is None:
        return
    acc_id = int(account_id)
    with _XUNLEI_LOCK_GUARD:
        old_latest = _XUNLEI_ACCOUNT_LATEST_RT.pop(acc_id, None)
        old_superseded = _XUNLEI_SUPERSEDED_RT.pop(acc_id, set())
    for rt in ({old_latest} if old_latest else set()) | set(old_superseded):
        if rt:
            _XUNLEI_ACCESS_TOKEN_CACHE.pop(rt, None)


def _derive_device_id(refresh_token: str) -> str:
    """根据 refresh_token 派生稳定独立的 32 位设备标识"""
    return hashlib.md5(f"{refresh_token}xlrefresh".encode("utf-8")).hexdigest()


def _calc_captcha_sign(client_id: str, client_version: str, package_name: str, device_id: str, ts: str) -> str:
    """基于 Android 客户端逆向盐值算法动态计算验证码签名"""
    s = f"{client_id}{client_version}{package_name}{device_id}{ts}"
    for salt in _ALGORITHMS:
        s = hashlib.md5((s + salt).encode("utf-8")).hexdigest()
    return f"1.{s}"


class XunleiPanClient(BasePanClient):
    """迅雷网盘客户端 (基于 Android 移动端签名体系)"""

    client_id = _CLIENT_ID
    client_secret = _CLIENT_SECRET
    client_version = _CLIENT_VERSION
    package_name = _PACKAGE_NAME
    user_agent = _USER_AGENT

    def __init__(self, credential: Dict[str, str], account_id: Optional[int] = None) -> None:
        self.account_id = int(account_id) if account_id is not None else None
        self.refresh_token = (credential.get("refresh_token") or "").strip()
        self.last_auth_error = ""
        self.last_error = ""
        self._sync_refresh_token_from_rotation_cache()
        self.user_id = str(credential.get("user_id") or "").strip()
        self.client_id = credential.get("client_id") or _CLIENT_ID
        self.client_secret = credential.get("client_secret") or _CLIENT_SECRET
        self.device_id = credential.get("device_id") or (_derive_device_id(self.refresh_token) if self.refresh_token else _DEVICE_ID)
        if self.client_id == "YBJdb1UyFQJwh_nS":
            self.client_version = "5.80.5"
            self.package_name = "com.xunlei.macthunder"
            self.user_agent = "Thunder/5.80.5 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "*/*",
                "Content-Type": "application/json",
                "User-Agent": self.user_agent,
                "x-client-id": self.client_id,
                "x-device-id": self.device_id,
            }
        )
        self.access_token = ""

    def _sync_refresh_token_from_rotation_cache(self) -> None:
        """仅当当前持有的是并发轮换前的旧令牌时才快进至最新令牌；若数据库已换新凭证则尊重并清掉旧缓存。"""
        if self.account_id is None or not self.refresh_token:
            return
        with _XUNLEI_LOCK_GUARD:
            latest = _XUNLEI_ACCOUNT_LATEST_RT.get(self.account_id)
            if not latest or self.refresh_token == latest:
                return
            superseded = _XUNLEI_SUPERSEDED_RT.get(self.account_id, set())
            if self.refresh_token in superseded:
                self.refresh_token = latest
            else:
                # 传入了全新令牌（例如管理员在后台重新授权），主动淘汰陈旧的内存轮换态
                _XUNLEI_ACCOUNT_LATEST_RT.pop(self.account_id, None)
                _XUNLEI_SUPERSEDED_RT.pop(self.account_id, None)
                _XUNLEI_ACCESS_TOKEN_CACHE.pop(latest, None)

    def store(
        self, share_url: str, to_dir: str = "", password: Optional[str] = None
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """执行完整转存换链流程：解析分享 -> 转存 -> 轮询等待任务完成 -> 创建专属分享"""
        share_id, pwd = self._parse_share_url(share_url, password=password)
        if not share_id:
            logger.error("迅雷网盘链接解析失败: %s", share_url)
            return None, None, None

        access_token = self._get_access_token()
        if not access_token:
            logger.error("迅雷网盘获取 access_token 失败，无法继续转存")
            return None, None, None

        # 1. 获取分享详情 (GET /drive/v1/share)
        detail = self._request_pan(
            "GET",
            "https://api-pan.xunlei.com/drive/v1/share",
            params={
                "share_id": share_id,
                "pass_code": pwd,
                "limit": 100,
                "pass_code_token": "",
                "page_token": "",
                "thumbnail_size": "SIZE_SMALL",
            },
            action="GET:/drive/v1/share",
        )
        if not detail or detail.get("error_code"):
            err_msg = (detail or {}).get("error_description") or (detail or {}).get("error_code") or "未知错误"
            logger.error("迅雷网盘获取分享信息失败: %s (share_id=%s)", err_msg, share_id)
            return None, None, None

        share_status = detail.get("share_status")
        if share_status and share_status != "OK":
            if share_status == "SENSITIVE_RESOURCE":
                logger.error("迅雷网盘分享内容涉及侵权或敏感违规，已被官方屏蔽: share_id=%s", share_id)
            else:
                status_text = detail.get("share_status_text") or share_status
                logger.error("迅雷网盘分享状态异常: %s (share_id=%s)", status_text, share_id)
            return None, None, None

        from src.services.ad_filter_service import is_ad_filename

        raw_files = detail.get("files", [])
        files = [item for item in raw_files if not is_ad_filename(item.get("name", ""))]
        if not files:
            logger.warning("迅雷网盘分享内容全为广告，已终止转存与分享: share_id=%s", share_id)
            return None, None, None

        file_ids = [item["id"] for item in files if item.get("id")]
        pass_code_token = detail.get("pass_code_token", "")
        if not file_ids or not pass_code_token:
            logger.error("迅雷网盘分享详情缺少必要字段: file_ids=%s, pass_code_token=%s", file_ids, bool(pass_code_token))
            return None, None, None

        # 2. 提交转存请求 (POST /drive/v1/share/restore)
        target_dir = "" if to_dir in ("/", "\\", "", "0", "root", None) else to_dir
        restore_result = self._request_pan(
            "POST",
            "https://api-pan.xunlei.com/drive/v1/share/restore",
            payload={
                "parent_id": target_dir,
                "share_id": share_id,
                "pass_code_token": pass_code_token,
                "ancestor_ids": [],
                "specify_parent_id": True,
                "file_ids": file_ids,
            },
            action="POST:/drive/v1/share/restore",
        )
        if not restore_result or restore_result.get("error_code"):
            err_msg = (restore_result or {}).get("error_description") or (restore_result or {}).get("error_code") or "转存接口异常"
            logger.error("迅雷网盘转存失败: %s", err_msg)
            return None, None, None

        task_id = restore_result.get("restore_task_id")
        if not task_id:
            logger.error("迅雷网盘转存接口未返回 restore_task_id")
            return None, None, None

        # 3. 轮询等待转存异步任务完成
        task_result = self._wait_task(task_id)
        is_task_done = False
        if task_result:
            p_val = task_result.get("progress")
            s_val = str(task_result.get("status") or "").upper()
            ph_val = str(task_result.get("phase") or "").upper()
            if p_val == 100 or str(p_val) == "100" or "COMPLETE" in s_val or "COMPLETE" in ph_val or "SUCCESS" in s_val:
                is_task_done = True

        if not task_result or not is_task_done:
            err_msg = (task_result or {}).get("message") or "转存任务未完成或超时"
            logger.error("迅雷网盘转存任务失败: %s", err_msg)
            return None, None, None

        # 4. 解析转存后的新文件 ID (支持多种响应格式兼容解析)
        trace_file_ids: List[str] = []
        params_obj = task_result.get("params") or {}
        raw_trace = params_obj.get("trace_file_ids") or ""
        if raw_trace:
            try:
                parsed = json.loads(raw_trace) if isinstance(raw_trace, str) else raw_trace
                if isinstance(parsed, dict):
                    trace_file_ids = [str(v) for v in parsed.values() if v]
                elif isinstance(parsed, list):
                    trace_file_ids = [str(v) for v in parsed if v]
            except Exception:
                trace_file_ids = []

        if not trace_file_ids and isinstance(params_obj.get("file_ids"), list):
            trace_file_ids = [str(v) for v in params_obj["file_ids"] if v]

        if not trace_file_ids and task_result.get("file_id"):
            trace_file_ids = [str(task_result["file_id"])]

        if not trace_file_ids:
            logger.error("迅雷网盘未解析出转存后的文件 ID (task params: %s)", params_obj)
            return None, None, None

        # 先执行广告文件净化（支持文件夹内部子文件扫描清理），再植入个人引流广告，避免误删自身引流文件
        cleaned_file_ids = self._clean_ad_files_and_folders(trace_file_ids)
        if not cleaned_file_ids:
            logger.warning("迅雷网盘转存内容经广告净化后无剩余有效文件，已终止创建分享")
            return None, None, None

        # 尝试植入个人自定义引流广告 (若已配置并启用，仅向文件夹植入)
        for fid in cleaned_file_ids:
            try:
                self.add_ad(fid)
            except Exception as exc:
                logger.warning("迅雷网盘植入自定义广告异常 (fid=%s): %s", fid, exc)

        # 5. 创建站长专属新分享链接 (POST /drive/v1/share)
        share_title = detail.get("title") or detail.get("share_name") or (files[0].get("name") if files else "云盘资源分享")
        share_result = self._request_pan(
            "POST",
            "https://api-pan.xunlei.com/drive/v1/share",
            payload={
                "file_ids": cleaned_file_ids,
                "share_to": "copy",
                "params": {
                    "subscribe_push": "false",
                    "WithPassCodeInLink": "true",
                },
                "title": share_title,
                "restore_limit": "-1",
                "expiration_days": "-1",
            },
            action="POST:/drive/v1/share",
        )
        if not share_result or share_result.get("error_code") or not share_result.get("share_url"):
            err_msg = (share_result or {}).get("error_description") or (share_result or {}).get("error_code") or "创建分享失败"
            logger.error("迅雷网盘创建分享失败: %s", err_msg)
            return None, None, None

        final_url = share_result["share_url"]
        if share_result.get("pass_code"):
            final_url = f"{final_url}?pwd={share_result['pass_code']}"

        first_fid = cleaned_file_ids[0] if len(cleaned_file_ids) == 1 else ",".join(cleaned_file_ids)
        return first_fid, share_title, final_url

    def del_file(self, file_ids: Any) -> bool:
        """从个人网盘中删除转存的临时文件 (实现 BasePanClient 抽象接口)"""
        self.last_error = ""
        if not file_ids:
            self.last_error = "迅雷网盘删除操作未提供 file_ids"
            logger.warning("迅雷网盘删除操作未提供 file_ids")
            return False

        if isinstance(file_ids, list):
            normalized_ids = [
                part.strip()
                for x in file_ids
                for part in str(x).split(",")
                if part.strip()
            ]
        elif isinstance(file_ids, str):
            normalized_ids = [item.strip() for item in file_ids.split(",") if item.strip()]
        else:
            normalized_ids = [str(file_ids).strip()]

        if not normalized_ids:
            self.last_error = "迅雷网盘删除操作未解析出有效 file_id"
            return False

        success_count = 0
        errors: List[str] = []
        for fid in normalized_ids:
            result = self._request_pan(
                "DELETE",
                f"https://api-pan.xunlei.com/drive/v1/files/{fid}",
                action=f"DELETE:/drive/v1/files/{fid}",
            )
            if result is not None and not result.get("error_code"):
                success_count += 1
            elif result is not None and str(result.get("error_code")) == "5":
                logger.info("迅雷网盘文件已不存在，按删除成功处理 (%s)", fid)
                success_count += 1
            else:
                err_msg = (
                    (result or {}).get("error_description")
                    or (result or {}).get("error_code")
                    or self.last_error
                    or self.last_auth_error
                    or "未知原因"
                )
                errors.append(f"{fid}: {err_msg}")
                logger.warning("迅雷网盘删除文件失败 (%s): %s", fid, err_msg)

        if errors:
            self.last_error = "; ".join(errors)
        return success_count == len(normalized_ids)

    def _list_folder_children(self, folder_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """列出迅雷网盘指定文件夹下的活跃子文件/子目录（排除回收站项）。"""
        res = self._request_pan(
            "GET",
            "https://api-pan.xunlei.com/drive/v1/files",
            params={
                "parent_id": folder_id,
                "limit": limit,
                "filters": '{"trashed":{"eq":false}}',
            },
            action="GET:/drive/v1/files",
        )
        return (res or {}).get("files") or []

    def _clean_folder_ads_recursive(
        self, folder_id: str, ad_cfg: Dict[str, Any], depth: int = 1, max_depth: int = 2
    ) -> Tuple[int, bool]:
        """递归扫描迅雷文件夹内部子文件/子目录并清理广告，返回 (清理数量, 目录是否因全为广告而变空)。"""
        from src.services.ad_filter_service import is_ad_filename

        children = self._list_folder_children(folder_id)
        if not children:
            return 0, False

        ad_child_ids: List[str] = []
        remaining_count = 0
        deleted_total = 0

        for child in children:
            cid = str(child.get("id") or "").strip()
            cname = str(child.get("name") or "")
            ckind = str(child.get("kind") or "")
            if not cid:
                continue
            if cname and is_ad_filename(cname, config=ad_cfg):
                logger.info("迅雷网盘检测到目录内广告文件，标记清理: %s (fid=%s, parent=%s)", cname, cid, folder_id)
                ad_child_ids.append(cid)
            elif ckind == "drive#folder" and depth < max_depth:
                sub_del, sub_empty = self._clean_folder_ads_recursive(
                    cid, ad_cfg, depth=depth + 1, max_depth=max_depth
                )
                deleted_total += sub_del
                if sub_empty:
                    logger.info("迅雷网盘子目录 %s 内容全为广告，一并清理 (fid=%s)", cname, cid)
                    ad_child_ids.append(cid)
                else:
                    remaining_count += 1
            else:
                remaining_count += 1

        if ad_child_ids:
            del_ok = self.del_file(ad_child_ids)
            if del_ok:
                deleted_total += len(ad_child_ids)
                logger.info("迅雷网盘已在目录 %s 内清理 %d 项广告文件", folder_id, len(ad_child_ids))
            else:
                logger.warning("迅雷网盘清理目录 %s 内广告文件失败: %s", folder_id, self.last_error or "未知原因")

        return deleted_total, (remaining_count == 0 and len(ad_child_ids) > 0)

    def _clean_ad_files_and_folders(self, file_ids: List[str], max_depth: int = 2) -> List[str]:
        """扫描迅雷网盘转存后的顶层项与文件夹内部子文件，智能清理广告/引流文件。"""
        from src.services.ad_filter_service import is_ad_filename
        from src.services.system_config_service import get_ad_filter_config

        ad_cfg = get_ad_filter_config()
        if not ad_cfg.get("enabled", False):
            return list(file_ids)

        valid_ids: List[str] = []
        ad_ids: List[str] = []
        sub_cleaned_total = 0

        for fid in file_ids:
            try:
                info = self._request_pan(
                    "GET",
                    f"https://api-pan.xunlei.com/drive/v1/files/{fid}",
                    action=f"GET:/drive/v1/files/{fid}",
                )
                name = (info or {}).get("name") or ""
                kind = (info or {}).get("kind") or ""
                if name and is_ad_filename(name, config=ad_cfg):
                    logger.info("迅雷网盘转存顶层项命中广告关键词，标记清理: %s (fid=%s)", name, fid)
                    ad_ids.append(fid)
                    continue

                if kind == "drive#folder":
                    sub_del, became_empty = self._clean_folder_ads_recursive(fid, ad_cfg, depth=1, max_depth=max_depth)
                    sub_cleaned_total += sub_del
                    if became_empty:
                        logger.warning("迅雷网盘目录 %s (%s) 内容全为广告，准备删除空目录", name, fid)
                        ad_ids.append(fid)
                        continue

                valid_ids.append(fid)
            except Exception as exc:
                logger.warning("迅雷网盘检测文件信息异常 (fid=%s): %s", fid, exc)
                valid_ids.append(fid)

        top_deleted = 0
        if ad_ids:
            try:
                if self.del_file(ad_ids):
                    top_deleted = len(ad_ids)
                    logger.info("迅雷网盘已清理顶层广告/空目录 %d 项: %s", len(ad_ids), ad_ids)
                else:
                    logger.warning("迅雷网盘清理顶层广告文件失败: %s", self.last_error or "未知原因")
            except Exception as exc:
                logger.error("迅雷网盘清理顶层广告文件异常: %s", exc)

        total_cleaned = top_deleted + sub_cleaned_total
        if total_cleaned > 0:
            logger.info("迅雷网盘广告净化完成: 共清理 %d 项广告文件/目录", total_cleaned)

        return valid_ids

    def add_ad(self, target_dir_id: str, ad_share_url: Optional[str] = None) -> bool:
        """向迅雷网盘指定的转存文件夹植入个人自定义引流文件（需配置其他迅雷小号的永久分享链接）。"""
        target_url = (ad_share_url or "").strip()
        if not target_url:
            from src.services.system_config_service import get_ad_share_url_for_disk
            target_url = get_ad_share_url_for_disk("xunlei")
        if not target_url:
            return False

        share_id, pwd = self._parse_share_url(target_url)
        if not share_id:
            logger.warning("迅雷网盘广告植入链接无效: %s", target_url)
            return False

        try:
            # 仅向文件夹植入，跳过单个文件（避免服务端报错）
            if target_dir_id:
                target_info = self._request_pan(
                    "GET",
                    f"https://api-pan.xunlei.com/drive/v1/files/{target_dir_id}",
                    action=f"GET:/drive/v1/files/{target_dir_id}",
                )
                target_kind = (target_info or {}).get("kind") or ""
                if target_kind and target_kind != "drive#folder":
                    logger.info("迅雷网盘目标 %s 非文件夹 (%s)，跳过引流植入", target_dir_id, target_kind)
                    return False

            detail = self._request_pan(
                "GET",
                "https://api-pan.xunlei.com/drive/v1/share",
                params={
                    "share_id": share_id,
                    "pass_code": pwd,
                    "limit": 20,
                    "pass_code_token": "",
                    "page_token": "",
                    "thumbnail_size": "SIZE_SMALL",
                },
                action="GET:/drive/v1/share",
            )
            if not detail or detail.get("error_code"):
                err_msg = (detail or {}).get("error_description") or (detail or {}).get("error_code") or "获取分享详情失败"
                logger.warning("迅雷网盘引流链接解析失败 (share_id=%s): %s", share_id, err_msg)
                return False

            share_status = detail.get("share_status")
            if share_status and share_status != "OK":
                logger.warning("迅雷网盘引流链接状态异常 (share_id=%s): %s", share_id, share_status)
                return False

            ad_files = detail.get("files") or []
            pass_code_token = detail.get("pass_code_token") or ""
            if not ad_files or not pass_code_token:
                logger.warning("迅雷网盘引流链接缺少可转存文件或 pass_code_token (share_id=%s)", share_id)
                return False

            first_item = ad_files[0]
            first_fid = str(first_item.get("id") or "").strip()
            first_name = str(first_item.get("name") or "")
            if not first_fid:
                return False

            restore_res = self._request_pan(
                "POST",
                "https://api-pan.xunlei.com/drive/v1/share/restore",
                payload={
                    "parent_id": target_dir_id or "",
                    "share_id": share_id,
                    "pass_code_token": pass_code_token,
                    "ancestor_ids": [],
                    "specify_parent_id": True,
                    "file_ids": [first_fid],
                },
                action="POST:/drive/v1/share/restore",
            )
            if not restore_res or restore_res.get("error_code"):
                err_msg = (restore_res or {}).get("error_description") or (restore_res or {}).get("error_code") or "转存引流文件失败"
                logger.warning(
                    "迅雷网盘植入引流文件失败 (share_id=%s, 若使用主号链接请改为其他迅雷小号分享): %s",
                    share_id,
                    err_msg,
                )
                return False

            task_id = restore_res.get("restore_task_id")
            if task_id:
                task_res = self._wait_task(task_id, retries=15)
                if not task_res:
                    logger.warning("迅雷网盘植入引流文件任务超时 (task_id=%s)", task_id)
                    return False
                p_val = task_res.get("progress")
                s_val = str(task_res.get("status") or "").upper()
                ph_val = str(task_res.get("phase") or "").upper()
                if not (p_val == 100 or str(p_val) == "100" or "COMPLETE" in s_val or "COMPLETE" in ph_val or "SUCCESS" in s_val):
                    logger.warning("迅雷网盘植入引流文件任务未完成 (task_id=%s): %s", task_id, task_res.get("message"))
                    return False

            logger.info("迅雷网盘已向目录 %s 成功植入引流文件 '%s' (share_id=%s)", target_dir_id, first_name, share_id)
            return True
        except Exception as exc:
            logger.error("迅雷网盘植入自定义广告异常: %s", exc)
            return False

    def get_or_create_dir(self, dir_name: str, parent_id: str = "") -> str:
        """获取或创建迅雷网盘目标目录"""
        if not dir_name or dir_name.strip() in ("", "/", "0"):
            return ""
        clean_name = dir_name.strip().strip("/")
        normalized_parent = "" if parent_id in ("0", "/", "root", None) else parent_id
        try:
            # 1. 查找是否存在同名目录
            list_res = self._request_pan(
                "GET",
                "https://api-pan.xunlei.com/drive/v1/files",
                params={"parent_id": normalized_parent, "limit": 100},
                action="GET:/drive/v1/files",
            )
            files = (list_res or {}).get("files", [])
            for f in files:
                if f.get("name") == clean_name and f.get("kind") == "drive#folder":
                    return str(f.get("id"))

            # 2. 不存在则创建
            create_res = self._request_pan(
                "POST",
                "https://api-pan.xunlei.com/drive/v1/files",
                payload={
                    "kind": "drive#folder",
                    "name": clean_name,
                    "parent_id": normalized_parent,
                },
                action="POST:/drive/v1/files",
            )
            new_id = (create_res or {}).get("file", {}).get("id") or (create_res or {}).get("id")
            if new_id:
                return str(new_id)
        except Exception as exc:
            logger.error("迅雷网盘获取或创建目录异常: %s", exc)

        return normalized_parent

    def _persist_rotated_refresh_token(self, new_refresh_token: str) -> None:
        """按 account_id 精准持久化轮换后的迅雷 refresh_token，避免多账号池互相覆盖。"""
        clean_rt = str(new_refresh_token or "").strip()
        if not clean_rt:
            return
        if self.account_id is not None:
            from src.db.accounts import get_account_by_id, update_account_credential

            acc = get_account_by_id(self.account_id)
            raw = (acc or {}).get("credential") or ""
            payload: Dict[str, Any] = {}
            if raw.strip().startswith("{"):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        payload = parsed
                except Exception:
                    payload = {}
            payload["refresh_token"] = clean_rt
            if self.client_id and not payload.get("client_id"):
                payload["client_id"] = self.client_id
            if self.device_id and not payload.get("device_id"):
                payload["device_id"] = self.device_id
            if self.user_id and not payload.get("user_id"):
                payload["user_id"] = self.user_id
            update_account_credential(self.account_id, json.dumps(payload, ensure_ascii=False))
            return

        # 仅在未绑定 account_id 的遗留单号调用路径下回退旧函数
        from src.db.credentials import update_xunlei_refresh_token
        update_xunlei_refresh_token(clean_rt)

    def _get_access_token(self) -> str:
        """使用 refresh_token 换取 access_token（含并发互斥锁、double-check 与按账号精准轮换）。"""
        global _XUNLEI_ACCESS_TOKEN_CACHE

        self._sync_refresh_token_from_rotation_cache()

        now = time.time()
        cached = _XUNLEI_ACCESS_TOKEN_CACHE.get(self.refresh_token)
        if cached and cached.get("access_token") and now < cached.get("expires_at", 0) - 60:
            self.access_token = cached["access_token"]
            if cached.get("user_id"):
                self.user_id = cached["user_id"]
            return self.access_token

        lock_key = f"acc:{self.account_id}" if self.account_id is not None else f"rt:{self.refresh_token}"
        with _get_xunlei_token_lock(lock_key):
            self._sync_refresh_token_from_rotation_cache()
            now = time.time()
            cached = _XUNLEI_ACCESS_TOKEN_CACHE.get(self.refresh_token)
            if cached and cached.get("access_token") and now < cached.get("expires_at", 0) - 60:
                self.access_token = cached["access_token"]
                if cached.get("user_id"):
                    self.user_id = cached["user_id"]
                return self.access_token

            data: Dict[str, Any] = {}
            try:
                payload = {
                    "client_id": self.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                }
                if self.client_id == _CLIENT_ID and self.client_secret:
                    payload["client_secret"] = self.client_secret

                response = requests.post(
                    "https://xluser-ssl.xunlei.com/v1/auth/token",
                    json=payload,
                    headers={
                        "Content-Type": "application/json",
                        "User-Agent": self.user_agent,
                        "x-client-id": self.client_id,
                        "x-device-id": self.device_id,
                    },
                    timeout=20,
                )
                status_code = getattr(response, "status_code", 200)
                if status_code >= 400:
                    err_detail = ""
                    try:
                        err_json = response.json()
                        if isinstance(err_json, dict):
                            err_detail = (
                                err_json.get("error_description")
                                or err_json.get("error_msg")
                                or err_json.get("error")
                                or str(err_json.get("error_code") or "")
                            )
                    except Exception:
                        err_detail = (getattr(response, "text", "") or "")[:200]
                    self.last_auth_error = f"HTTP {status_code}: {err_detail or 'Bad Request'}"
                    logger.error(
                        "迅雷网盘获取 access_token 失败 (account_id=%s, HTTP %s): %s",
                        self.account_id,
                        status_code,
                        err_detail or getattr(response, "text", "")[:200],
                    )
                    # 鉴权明确拒绝时剔除该失效令牌的进程内缓存，防止继续毒化后续请求
                    if status_code in (400, 401, 403):
                        _XUNLEI_ACCESS_TOKEN_CACHE.pop(self.refresh_token, None)
                        if self.account_id is not None:
                            with _XUNLEI_LOCK_GUARD:
                                if _XUNLEI_ACCOUNT_LATEST_RT.get(self.account_id) == self.refresh_token:
                                    _XUNLEI_ACCOUNT_LATEST_RT.pop(self.account_id, None)
                    return ""
                response.raise_for_status()
                data = response.json()
            except Exception as exc:
                self.last_auth_error = str(exc)
                logger.error("迅雷网盘获取 access_token 请求异常: %s", exc)
                return ""

            if not data:
                self.last_auth_error = "空响应"
                logger.error("迅雷网盘获取 access_token 返回空响应")
                return ""

            token_data = data.get("data") if isinstance(data.get("data"), dict) else data
            access_token = token_data.get("access_token", "")
            if not access_token:
                err_msg = data.get("error_description") or data.get("msg") or data.get("code") or "未知认证错误"
                self.last_auth_error = str(err_msg)
                logger.error("迅雷网盘 refresh_token 认证失败: %s", err_msg)
                return ""

            self.last_auth_error = ""
            self.access_token = access_token
            self.user_id = str(token_data.get("user_id") or token_data.get("sub") or self.user_id or "")
            expires_in = int(token_data.get("expires_in", 7200))
            new_refresh_token = token_data.get("refresh_token")

            # 缓存 Access Token
            old_rt = self.refresh_token
            _XUNLEI_ACCESS_TOKEN_CACHE[old_rt] = {
                "access_token": self.access_token,
                "user_id": self.user_id,
                "expires_at": now + expires_in,
            }

            # 轮换机制：若返回新的 refresh_token，按账号精准持久化并标记旧令牌已淘汰
            if new_refresh_token and new_refresh_token != old_rt:
                logger.info("迅雷网盘返回新的 refresh_token，正在执行自动轮换持久化 (account_id=%s)...", self.account_id)
                try:
                    self._persist_rotated_refresh_token(new_refresh_token)
                    _XUNLEI_ACCESS_TOKEN_CACHE[new_refresh_token] = _XUNLEI_ACCESS_TOKEN_CACHE.pop(old_rt)
                    self.refresh_token = new_refresh_token
                    if self.account_id is not None:
                        with _XUNLEI_LOCK_GUARD:
                            superseded = _XUNLEI_SUPERSEDED_RT.setdefault(self.account_id, set())
                            if len(superseded) >= 32:
                                superseded.clear()
                            superseded.add(old_rt)
                            superseded.discard(new_refresh_token)
                            _XUNLEI_ACCOUNT_LATEST_RT[self.account_id] = new_refresh_token
                    if not self.device_id:
                        self.device_id = _derive_device_id(self.refresh_token)
                except Exception as exc:
                    logger.warning("迅雷网盘持久化新 refresh_token 异常 (account_id=%s): %s", self.account_id, exc)

            return self.access_token

    def _get_captcha_token(self, action: str) -> str:
        """获取验证码令牌 (自动生成时间戳与多轮迭代签名)"""
        global _XUNLEI_CAPTCHA_TOKEN_CACHE

        now = time.time()
        cache_key = (self.device_id, action)
        cached = _XUNLEI_CAPTCHA_TOKEN_CACHE.get(cache_key)
        if cached and cached.get("captcha_token") and now < cached.get("expires_at", 0) - 10:
            return cached["captcha_token"]

        # 优先检测本地 Mac Thunder 生成的系统级高防令牌 (若存在且未过期)
        meta_fallback = None
        try:
            import os, sqlite3
            local_cap_db = os.path.expanduser(f"~/Library/Application Support/Thunder/Account/captcha/2rvk4e3gkdnl7u1kl0k/{self.client_id}/data.db")
            if os.path.exists(local_cap_db):
                conn = sqlite3.connect(local_cap_db)
                cur = conn.cursor()
                cur.execute("SELECT captcha_token_info, expires_at FROM captcha_token_info ORDER BY expires_at DESC LIMIT 1")
                row = cur.fetchone()
                conn.close()
                if row:
                    info_dict = json.loads(row[0])
                    exp_at = float(row[1] or 0)
                    token = info_dict.get("captcha_token")
                    if token and exp_at > now + 10:
                        _XUNLEI_CAPTCHA_TOKEN_CACHE[cache_key] = {
                            "captcha_token": token,
                            "expires_at": exp_at,
                        }
                        return token
                    meta_fallback = info_dict.get("meta")
        except Exception:
            pass

        req_client_id = self.client_id
        req_device_id = self.device_id
        req_user_agent = self.user_agent

        if self.client_id == "YBJdb1UyFQJwh_nS" and meta_fallback:
            meta = meta_fallback
        else:
            # 降级为 Android 移动端签名体系，严格保持 device_id 与主会话请求头一致，避免 device not match
            req_client_id = _CLIENT_ID
            req_device_id = self.device_id or _DEVICE_ID
            req_user_agent = _USER_AGENT
            ts = str(int(now * 1000))
            sign = _calc_captcha_sign(_CLIENT_ID, _CLIENT_VERSION, _PACKAGE_NAME, req_device_id, ts)
            meta = {
                "client_version": _CLIENT_VERSION,
                "package_name": _PACKAGE_NAME,
                "user_id": self.user_id or "",
                "timestamp": ts,
                "captcha_sign": sign,
            }

        try:
            response = requests.post(
                "https://xluser-ssl.xunlei.com/v1/shield/captcha/init",
                json={
                    "action": action,
                    "captcha_token": "",
                    "client_id": req_client_id,
                    "device_id": req_device_id,
                    "redirect_uri": "xlaccsdk01://xunlei.com/callback?state=harbor",
                    "meta": meta,
                },
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": req_user_agent,
                    "x-client-id": req_client_id,
                    "x-device-id": req_device_id,
                },
                timeout=20,
            )
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            logger.error("迅雷网盘获取 captcha_token 异常: %s", exc)
            return ""

        captcha_token = data.get("captcha_token") or data.get("data", {}).get("captcha_token", "")
        expires_in = int(data.get("expires_in") or data.get("data", {}).get("expires_in", 300))
        if captcha_token:
            _XUNLEI_CAPTCHA_TOKEN_CACHE[cache_key] = {
                "captcha_token": captcha_token,
                "expires_at": now + expires_in,
            }

        return captcha_token

    def _wait_task(self, task_id: str, retries: int = 30) -> Optional[Dict[str, Any]]:
        """等待转存异步任务完成"""
        if not task_id:
            return None
        for _ in range(retries):
            result = self._request_pan(
                "GET",
                f"https://api-pan.xunlei.com/drive/v1/tasks/{task_id}",
                action="GET:/drive/v1/tasks",
            )
            if result and not result.get("error_code"):
                progress = result.get("progress")
                status = str(result.get("status") or "").upper()
                phase = str(result.get("phase") or "").upper()
                if progress == 100 or str(progress) == "100" or "COMPLETE" in status or "COMPLETE" in phase:
                    return result
            time.sleep(1)
        return result if "result" in locals() else None

    def _request_pan(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        action: str = "GET:/drive/v1/share",
    ) -> Optional[Dict[str, Any]]:
        """统一发送网盘 API 请求"""
        access_token = self._get_access_token()
        if not access_token:
            self.last_error = self.last_auth_error or "迅雷网盘获取 access_token 失败"
            return None
        captcha_token = self._get_captcha_token(action)
        if not captcha_token:
            self.last_error = "迅雷网盘获取 captcha_token 失败"
            return None

        headers = dict(self.session.headers)
        headers["Authorization"] = f"Bearer {access_token}"
        headers["x-captcha-token"] = captcha_token

        try:
            response = self.session.request(
                method,
                url,
                json=payload if payload is not None else None,
                params=params,
                headers=headers,
                timeout=20,
            )
            raw_text = (getattr(response, "text", "") or "").strip()
            if response.ok and not raw_text:
                return {}
            try:
                data = response.json()
            except ValueError:
                data = {"error_description": raw_text[:200]} if not response.ok else {}
            if not response.ok:
                err_msg = (
                    (data.get("error_description") if isinstance(data, dict) else None)
                    or (data.get("error") if isinstance(data, dict) else None)
                    or raw_text[:200]
                    or f"HTTP {response.status_code}"
                )
                self.last_error = f"HTTP {response.status_code}: {err_msg}"
                logger.error("迅雷网盘接口响应异常 (%s %s): %s", response.status_code, url, err_msg)
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            self.last_error = f"迅雷网盘接口调用网络异常: {exc}"
            logger.error("迅雷网盘接口调用网络异常 (%s): %s", url, exc)
            return None

    def get_user_and_space_info(self) -> Dict[str, Any]:
        """
        获取迅雷网盘用户信息与空间容量配额。
        """
        info = {
            "username": f"UID:{self.user_id}" if self.user_id else "",
            "vip_status": 0,
        }
        token = self._get_access_token()
        if not token:
            return info

        try:
            about_resp = self._request_pan("GET", "https://api-pan.xunlei.com/drive/v1/about", action="GET:/drive/v1/about")
            if about_resp:
                quota = about_resp.get("quota") or {}
                space = about_resp.get("space") or {}
                # 配额缺失时保留上次成功的读数；实际返回的零用量仍需同步。
                total = int(quota.get("limit") or space.get("total") or space.get("total_bytes") or 0)
                used = quota.get("usage")
                if used is None:
                    used = space.get("used", space.get("used_bytes"))
                if total > 0 and used is not None:
                    used = int(used)
                    if used >= 0:
                        info.update(total_space_bytes=total, used_space_bytes=used)
                user = about_resp.get("user") or {}
                name = user.get("name") or user.get("nickname") or ""
                if name:
                    info["username"] = name
        except Exception as e:
            logger.warning(f"迅雷网盘获取空间信息异常: {e}")

        return info

    def list_share_metrics(self, limit: int = 100) -> List[Dict[str, Any]]:
        """批量拉取迅雷网盘账号下分享记录的浏览量与状态（平台未公开转存数时返回 None）。"""
        results: List[Dict[str, Any]] = []
        target = max(1, int(limit or 100))
        page_token = ""
        while len(results) < target:
            page_size = min(100, target - len(results))
            params: Dict[str, Any] = {"limit": page_size}
            if page_token:
                params["page_token"] = page_token
            resp = self._request_pan(
                "GET",
                "https://api-pan.xunlei.com/drive/v1/share/list",
                params=params,
                action="GET:/drive/v1/share/list",
            )
            if not isinstance(resp, dict) or resp.get("error_code"):
                logger.warning("迅雷网盘获取分享统计失败: %s", resp)
                break
            rows = resp.get("data") or []
            if not rows:
                break
            for item in rows:
                share_id = str(item.get("share_id") or "").strip()
                if not share_id:
                    continue
                share_url = str(item.get("share_url") or f"https://pan.xunlei.com/s/{share_id}").strip()
                raw_status = str(item.get("share_status") or "").upper()
                if raw_status == "OK":
                    status = "ok"
                elif raw_status in ("DELETED", "CANCELED", "EXPIRED"):
                    status = "deleted"
                else:
                    status = "unknown"
                results.append(
                    {
                        "share_key": share_id,
                        "share_url": share_url,
                        "title": str(item.get("title") or ""),
                        "view_count": _safe_non_neg_int(item.get("view_count")),
                        "save_count": _safe_non_neg_int(item.get("restore_count")),
                        "download_count": None,
                        "status": status,
                    }
                )
            page_token = str(resp.get("next_page_token") or "").strip()
            if not page_token:
                break
        return results

    @staticmethod
    def _parse_share_url(url: str, password: Optional[str] = None) -> Tuple[str, str]:
        if not url:
            return "", ""
        share_match = re.search(r"/s/([^?#/]+)", url)
        pwd = (password or "").strip()
        if not pwd:
            pwd_match = re.search(r"(?:[?&]pwd=|提取码[:：=\s]*|密码[:：=\s]*)([a-zA-Z0-9]{4,6})", url, re.IGNORECASE)
            if not pwd_match:
                pwd_match = re.search(r"pwd=([a-zA-Z0-9]+)", url)
            pwd = pwd_match.group(1) if pwd_match else ""
        return (
            share_match.group(1) if share_match else "",
            pwd,
        )


def _safe_non_neg_int(val: Any) -> Optional[int]:
    try:
        num = int(val)
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None
