import base64
from email.utils import formatdate
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import threading
import time
import urllib.parse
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
# 迅雷 CDN (vod*-vip-lixian.xunlei.com) 下载专用 User-Agent（与设备型号 M2004J7AC 匹配，避免 403）
_DOWNLOAD_USER_AGENT = "AndroidDownloadManager/11 (Linux; U; Android 11; M2004J7AC)"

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


def _calc_xunlei_gcid(data: bytes) -> str:
    """计算迅雷云盘标准 gcid（分块 SHA1 摘要再做外层 SHA1，大写十六进制）。"""
    size = len(data)
    if size == 0:
        return hashlib.sha1(b"").hexdigest().upper()
    block_size = 0x40000  # 256 KiB
    while size / block_size > 0x200 and block_size < 0x200000:
        block_size <<= 1
    outer = hashlib.sha1()
    for offset in range(0, size, block_size):
        outer.update(hashlib.sha1(data[offset : offset + block_size]).digest())
    return outer.hexdigest().upper()


def _calc_xunlei_gcid_file(local_path: str) -> str:
    """流式计算本地文件的迅雷 gcid，支持 200MB 级视频/压缩包且内存占用不超过 2MB。"""
    size = os.path.getsize(local_path)
    if size == 0:
        return hashlib.sha1(b"").hexdigest().upper()
    block_size = 0x40000  # 256 KiB
    while size / block_size > 0x200 and block_size < 0x200000:
        block_size <<= 1
    outer = hashlib.sha1()
    with open(local_path, "rb") as fh:
        while True:
            chunk = fh.read(block_size)
            if not chunk:
                break
            outer.update(hashlib.sha1(chunk).digest())
    return outer.hexdigest().upper()


def _sign_aliyun_oss_put(
    *,
    access_key_id: str,
    access_key_secret: str,
    security_token: str,
    bucket: str,
    key: str,
    content_type: str,
    date_str: str,
) -> str:
    """计算阿里云 OSS V1 PUT 直传 Authorization 签名。"""
    clean_key = key.lstrip("/")
    canon_oss = f"x-oss-security-token:{security_token}\n" if security_token else ""
    canon_resource = f"/{bucket}/{clean_key}"
    string_to_sign = f"PUT\n\n{content_type}\n{date_str}\n{canon_oss}{canon_resource}"
    digest = hmac.new(
        access_key_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    signature = base64.b64encode(digest).decode("ascii")
    return f"OSS {access_key_id}:{signature}"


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
        self._last_http_status: Optional[int] = None
        self.last_share_detail: Dict[str, Any] = {}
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
        self._last_ad_injected_names: List[str] = []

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
        self,
        folder_id: str,
        ad_cfg: Dict[str, Any],
        depth: int = 1,
        max_depth: int = 2,
        extra_keywords: Optional[List[str]] = None,
        skipped_collector: Optional[List[str]] = None,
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
            if cname and is_ad_filename(cname, extra_keywords=extra_keywords, config=ad_cfg):
                logger.info("迅雷网盘检测到目录内广告文件，标记清理: %s (fid=%s, parent=%s)", cname, cid, folder_id)
                ad_child_ids.append(cid)
                if skipped_collector is not None:
                    skipped_collector.append(cname)
            elif ckind == "drive#folder" and depth < max_depth:
                sub_del, sub_empty = self._clean_folder_ads_recursive(
                    cid,
                    ad_cfg,
                    depth=depth + 1,
                    max_depth=max_depth,
                    extra_keywords=extra_keywords,
                    skipped_collector=skipped_collector,
                )
                deleted_total += sub_del
                if sub_empty:
                    logger.info("迅雷网盘子目录 %s 内容全为广告，一并清理 (fid=%s)", cname, cid)
                    ad_child_ids.append(cid)
                    if skipped_collector is not None and cname:
                        skipped_collector.append(cname)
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

    def _clean_ad_files_and_folders(
        self,
        file_ids: List[str],
        max_depth: int = 2,
        extra_keywords: Optional[List[str]] = None,
        skipped_collector: Optional[List[str]] = None,
    ) -> List[str]:
        """扫描迅雷网盘转存后的顶层项与文件夹内部子文件，智能清理广告/引流文件。"""
        from src.services.ad_filter_service import is_ad_filename, normalize_extra_keywords
        from src.services.system_config_service import get_ad_filter_config

        ad_cfg = get_ad_filter_config()
        extra_kws = normalize_extra_keywords(extra_keywords)
        if not ad_cfg.get("enabled", False) and not extra_kws:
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
                if name and is_ad_filename(name, extra_keywords=extra_kws, config=ad_cfg):
                    logger.info("迅雷网盘转存顶层项命中广告关键词，标记清理: %s (fid=%s)", name, fid)
                    ad_ids.append(fid)
                    if skipped_collector is not None:
                        skipped_collector.append(name)
                    continue

                if kind == "drive#folder":
                    sub_del, became_empty = self._clean_folder_ads_recursive(
                        fid,
                        ad_cfg,
                        depth=1,
                        max_depth=max_depth,
                        extra_keywords=extra_kws,
                        skipped_collector=skipped_collector,
                    )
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
        """向迅雷网盘指定的转存文件夹完整植入个人自定义引流内容（支持分享内全部顶层项）。"""
        self._last_ad_injected_names = []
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

            ad_fids = [str(item.get("id") or "").strip() for item in ad_files if str(item.get("id") or "").strip()]
            ad_names = [str(item.get("name") or "").strip() for item in ad_files if str(item.get("name") or "").strip()]
            if not ad_fids:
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
                    "file_ids": ad_fids,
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

            self._last_ad_injected_names = ad_names
            logger.info(
                "迅雷网盘已向目录 %s 成功植入 %d 项引流内容 %s (share_id=%s)",
                target_dir_id,
                len(ad_fids),
                ad_names[:5],
                share_id,
            )
            return True
        except Exception as exc:
            logger.error("迅雷网盘植入自定义广告异常: %s", exc)
            return False

    def _create_unique_folder(self, parent_id: str, dir_name: str) -> Optional[str]:
        """在迅雷网盘指定父目录下创建全新外层目录（不复用已有同名目录，避免资源串混）。"""
        clean_name = str(dir_name or "").strip().strip("/") or "精选资源"
        normalized_parent = "" if parent_id in ("0", "/", "root", None) else str(parent_id).strip()
        for candidate in (clean_name, f"{clean_name}({int(time.time()) % 10000})"):
            try:
                create_res = self._request_pan(
                    "POST",
                    "https://api-pan.xunlei.com/drive/v1/files",
                    payload={
                        "kind": "drive#folder",
                        "name": candidate,
                        "parent_id": normalized_parent,
                    },
                    action="POST:/drive/v1/files",
                )
                if create_res and not create_res.get("error_code"):
                    new_id = (create_res.get("file") or {}).get("id") or create_res.get("id")
                    if new_id:
                        return str(new_id)
            except Exception as exc:
                logger.warning("迅雷网盘创建整理外层目录异常 (%s): %s", candidate, exc)
        return None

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

    def upload_file(
        self,
        local_path: str,
        target_dir: str,
        remote_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        将本地文件流式上传至迅雷云盘指定目录（流式计算 gcid + 申请上传任务 + 阿里云 OSS STS 流式直传）。
        支持 200MB 级视频/压缩包且低内存占用；target_dir 传入目录 ID（或空串表示根目录）。
        """
        self.last_error = ""
        if not local_path or not os.path.isfile(local_path):
            self.last_error = f"本地文件不存在: {local_path}"
            return None

        size = os.path.getsize(local_path)
        if size <= 0:
            self.last_error = "不能上传空文件"
            return None

        clean_name = (remote_name or os.path.basename(local_path)).strip()
        normalized_parent = "" if target_dir in ("0", "/", "root", None) else str(target_dir).strip()
        ext = os.path.splitext(clean_name)[1].lstrip(".").lower()
        gcid = _calc_xunlei_gcid_file(local_path)

        try:
            create_res = self._request_pan(
                "POST",
                "https://api-pan.xunlei.com/drive/v1/files",
                payload={
                    "kind": "drive#file",
                    "parent_id": normalized_parent,
                    "name": clean_name,
                    "size": str(size),
                    "hash": gcid,
                    "upload_type": "UPLOAD_TYPE_RESUMABLE",
                    "file_extension": ext,
                    "space": "",
                },
                action="POST:/drive/v1/files",
            )
            if not create_res or create_res.get("error_code"):
                err_msg = (create_res or {}).get("error_description") or (create_res or {}).get("error_code") or "创建上传任务失败"
                self.last_error = f"迅雷网盘创建上传任务失败: {err_msg}"
                logger.error("%s (%s)", self.last_error, create_res)
                return None

            file_obj = create_res.get("file") or {}
            file_id = str(file_obj.get("id") or create_res.get("id") or "").strip()
            if not file_id:
                self.last_error = f"迅雷网盘未返回上传文件 ID: {create_res}"
                logger.error("%s", self.last_error)
                return None

            # 秒传命中（文件已存在云端，直接完成）
            if (
                create_res.get("upload_type") == "UPLOAD_TYPE_UNKNOWN"
                or file_obj.get("phase") == "PHASE_TYPE_COMPLETE"
            ):
                logger.info("迅雷网盘文件秒传完成: %s (id=%s)", clean_name, file_id)
                return {"file_id": file_id, "name": clean_name, "path": file_id}

            resumable = create_res.get("resumable") or {}
            params = resumable.get("params") or {}
            ak = str(params.get("access_key_id") or "").strip()
            sk = str(params.get("access_key_secret") or "").strip()
            sts_token = str(params.get("security_token") or "").strip()
            bucket = str(params.get("bucket") or "").strip()
            endpoint = str(params.get("endpoint") or "").strip()
            obj_key = str(params.get("key") or "").strip().lstrip("/")
            if not (ak and sk and bucket and endpoint and obj_key):
                self.last_error = f"迅雷网盘上传响应缺少 OSS 参数: {list(params.keys())}"
                logger.error("%s", self.last_error)
                return None

            content_type = mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
            date_str = formatdate(usegmt=True)
            auth_header = _sign_aliyun_oss_put(
                access_key_id=ak,
                access_key_secret=sk,
                security_token=sts_token,
                bucket=bucket,
                key=obj_key,
                content_type=content_type,
                date_str=date_str,
            )

            endpoint_host = endpoint.replace("https://", "").replace("http://", "").strip("/")
            host = endpoint_host if endpoint_host.startswith(f"{bucket}.") else f"{bucket}.{endpoint_host}"
            upload_url = f"https://{host}/{urllib.parse.quote(obj_key, safe='/')}"

            oss_headers = {
                "Date": date_str,
                "Content-Type": content_type,
                "Content-Length": str(size),
                "Authorization": auth_header,
            }
            if sts_token:
                oss_headers["x-oss-security-token"] = sts_token

            with open(local_path, "rb") as up_fh:
                put_resp = requests.put(upload_url, data=up_fh, headers=oss_headers, timeout=300)
            if not (200 <= put_resp.status_code < 300):
                self.last_error = f"迅雷网盘 OSS 上传失败: HTTP {put_resp.status_code} {put_resp.text[:200]}"
                logger.error("%s", self.last_error)
                return None

            logger.info("迅雷网盘上传文件成功: %s (id=%s)", clean_name, file_id)
            return {"file_id": file_id, "name": clean_name, "path": file_id}
        except Exception as exc:
            self.last_error = f"迅雷网盘上传文件异常: {exc}"
            logger.error("迅雷网盘上传文件异常 (%s): %s", clean_name, exc)
            return None

    @staticmethod
    def _extract_file_flag(raw: Dict[str, Any]) -> Tuple[bool, str, str]:
        """解析迅雷文件对象上的审核/状态标记，返回 (is_flagged, status, reason)。"""
        audit = raw.get("audit")
        if isinstance(audit, dict):
            st = str(audit.get("status") or "").strip()
            msg = str(audit.get("message") or audit.get("title") or "").strip()
            if st and st.upper() not in ("STATUS_OK", "OK", "NORMAL"):
                return True, st, msg or f"审核状态异常 ({st})"
            if not st and msg and any(k in msg for k in ("违规", "不可分享", "禁止", "屏蔽", "敏感", "侵权", "受限")):
                return True, "AUDIT_FLAGGED", msg

        phase = str(raw.get("phase") or "").strip()
        if phase and phase.upper() != "PHASE_TYPE_COMPLETE":
            return True, phase, f"文件未完成 ({phase})"

        params = raw.get("params")
        if isinstance(params, dict):
            ban_type = params.get("ban_type") or params.get("forbidden")
            if ban_type:
                return True, f"BAN:{ban_type}", "文件被标记不可分享"

        return False, "STATUS_OK", ""

    @staticmethod
    def _classify_share_error(
        *,
        http_status: Optional[int],
        upstream_code: Any,
        upstream_error: str,
        upstream_message: str,
        upstream_details: Any = None,
        flagged_files: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, str]:
        """根据迅雷上游错误码/文案与目录审核扫描结果，归类标准化 block_type 与中文标签。"""
        flagged = flagged_files or []
        combined = " ".join([
            str(upstream_code or ""),
            str(upstream_error or ""),
            str(upstream_message or ""),
            json.dumps(upstream_details, ensure_ascii=False) if upstream_details else "",
        ]).lower()

        if "未完成" in combined or "incomplete" in combined or any(
            str(f.get("status") or "").upper().startswith("PHASE_TYPE_") for f in flagged
        ):
            return "file_incomplete", "文件未上传/转码完成"

        if http_status == 401 or any(k in combined for k in ("unauthenticated", "invalid_token", "token已过期", "登录失效", "unauthorized")):
            return "auth_expired", "账号登录态或凭证失效"

        if http_status == 404 or any(k in combined for k in ("not_found", "不存在", "已删除")):
            return "not_found", "目标文件或目录不存在"

        if http_status == 429 or any(k in combined for k in ("too_many", "rate", "频繁", "次数超限", "上限", "captcha")):
            return "rate_limited", "分享操作频繁或触发风控限流"

        if any(k in combined for k in ("标题", "名称", "文件名", "敏感词", "关键词", "title", "name_invalid", "sensitive_word")):
            return "title_keyword", "标题/文件名关键词拦截"

        if flagged:
            return "file_flagged", "文件被网盘标记不可分享"

        if any(k in combined for k in ("文件不可分享", "违规文件", "违规内容", "版权", "侵权", "audit", "banned", "forbid_file")):
            return "file_flagged", "文件被网盘标记不可分享"

        if upstream_error == "share_illegal_files" or str(upstream_code) == "14":
            return "title_keyword_or_flagged", "目录/文件名命中敏感词或隐性违规拦截（迅雷 share_illegal_files / code=14，未检出显式审核异常文件）"

        if any(k in combined for k in ("暂无法分享", "无法分享", "禁止分享", "share_forbid", "forbidden", "违规", "敏感")):
            return "title_keyword_or_flagged", "疑似目录/文件名关键词或隐性内容拦截（未在目录内检出显式审核标记文件）"

        return "unknown", "未知分享失败原因"

    @staticmethod
    def _parse_share_error_files(raw_resp: Dict[str, Any]) -> List[Dict[str, Any]]:
        """解析迅雷 POST /drive/v1/share 原生返回的 share_error_files 不可分享文件列表。"""
        raw_list = raw_resp.get("share_error_files") or raw_resp.get("error_files") or []
        if not isinstance(raw_list, list):
            return []
        parsed: List[Dict[str, Any]] = []
        for entry in raw_list:
            if isinstance(entry, dict):
                fid = str(entry.get("id") or entry.get("file_id") or "").strip()
                name = str(entry.get("name") or entry.get("file_name") or fid).strip()
                path = str(entry.get("path") or (f"/{name}" if name else "")).strip()
                reason = str(
                    entry.get("message")
                    or entry.get("error_description")
                    or entry.get("reason")
                    or ((entry.get("audit") or {}).get("message") if isinstance(entry.get("audit"), dict) else "")
                    or "迅雷分享接口标记该文件不可分享 (share_error_files)"
                ).strip()
                status = str(
                    entry.get("error")
                    or entry.get("status")
                    or ((entry.get("audit") or {}).get("status") if isinstance(entry.get("audit"), dict) else "")
                    or "share_error_files"
                ).strip()
                parsed.append({
                    "file_id": fid,
                    "name": name,
                    "path": path,
                    "is_dir": entry.get("kind") == "drive#folder",
                    "status": status,
                    "reason": reason,
                })
            elif isinstance(entry, str) and entry.strip():
                fid = entry.strip()
                parsed.append({
                    "file_id": fid,
                    "name": fid,
                    "path": fid,
                    "is_dir": False,
                    "status": "share_error_files",
                    "reason": "迅雷分享接口标记该文件不可分享 (share_error_files)",
                })
        return parsed

    def scan_flagged_files(
        self,
        file_ids: List[Any],
        *,
        max_depth: int = 4,
        max_dirs: int = 30,
    ) -> Dict[str, Any]:
        """递归扫描待分享迅雷文件/目录（带 with_audit=true），找出所有被标记不可分享或未完成的子文件。"""
        clean_ids = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
        flagged: List[Dict[str, Any]] = []
        seen_flag_ids: Set[str] = set()
        visited_dirs: Set[str] = set()
        queue: List[Tuple[str, str, int]] = []
        scanned_dirs = 0
        truncated = False

        def _record(item_id: str, name: str, path: str, is_dir: bool, status: str, reason: str) -> None:
            if not item_id or item_id in seen_flag_ids:
                return
            seen_flag_ids.add(item_id)
            flagged.append({
                "file_id": item_id,
                "name": name,
                "path": path,
                "is_dir": is_dir,
                "status": status,
                "reason": reason,
            })

        # 1) 先查顶层目标自身的元数据（单文件接口始终返回完整 audit）
        target_items: List[Dict[str, Any]] = []
        for fid in clean_ids:
            try:
                meta = self._request_pan(
                    "GET",
                    f"https://api-pan.xunlei.com/drive/v1/files/{fid}",
                    action="GET:/drive/v1/files",
                )
            except Exception:
                meta = None
            if not isinstance(meta, dict) or meta.get("error_code") or not meta.get("id"):
                continue
            name = str(meta.get("name") or fid)
            is_dir = meta.get("kind") == "drive#folder"
            rel_path = f"/{name}"
            target_items.append({
                "file_id": fid,
                "name": name,
                "path": rel_path,
                "is_dir": is_dir,
            })
            is_flag, st, reason = self._extract_file_flag(meta)
            if is_flag:
                _record(fid, name, rel_path, is_dir, st, reason)
            if is_dir and fid not in visited_dirs:
                visited_dirs.add(fid)
                queue.append((fid, rel_path, 1))

        # 2) BFS 递归扫描子目录（带 with_audit=true）
        while queue:
            if scanned_dirs >= max_dirs:
                truncated = True
                break
            cur_id, cur_path, depth = queue.pop(0)
            scanned_dirs += 1
            page_token = ""
            for _ in range(3):
                params: Dict[str, Any] = {
                    "parent_id": cur_id,
                    "limit": 200,
                    "with_audit": "true",
                    "filters": json.dumps({"trashed": {"eq": False}}),
                }
                if page_token:
                    params["page_token"] = page_token
                try:
                    res = self._request_pan(
                        "GET",
                        "https://api-pan.xunlei.com/drive/v1/files",
                        params=params,
                        action="GET:/drive/v1/files",
                    )
                except Exception:
                    break
                if not isinstance(res, dict) or res.get("error_code"):
                    break
                for raw in res.get("files") or []:
                    if raw.get("trashed"):
                        continue
                    cid = str(raw.get("id") or "")
                    cname = str(raw.get("name") or "")
                    cis_dir = raw.get("kind") == "drive#folder"
                    cpath = f"{cur_path.rstrip('/')}/{cname}" if cname else cur_path
                    is_flag, st, reason = self._extract_file_flag(raw)
                    if is_flag:
                        _record(cid, cname, cpath, cis_dir, st, reason)
                    if cis_dir and cid and depth < max_depth and cid not in visited_dirs:
                        visited_dirs.add(cid)
                        queue.append((cid, cpath, depth + 1))
                page_token = str(res.get("next_page_token") or "").strip()
                if not page_token:
                    break

        return {
            "flagged_files": flagged,
            "scanned_dirs": scanned_dirs,
            "scan_truncated": truncated,
            "target_items": target_items,
        }

    def diff_share_hidden_files(
        self,
        file_ids: List[Any],
        share_url: str,
        *,
        max_depth: int = 4,
        max_dirs: int = 25,
    ) -> Dict[str, Any]:
        """
        将盘内待分享目录树与刚生成的迅雷分享页目录树做同步 BFS 差集比对，
        精准找出被迅雷静默隐藏、在分享页无法展示的子文件/子目录（如 368.mov）。
        """
        clean_ids = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
        if not clean_ids or not share_url:
            return {"hidden_files": [], "compared_dirs": 0, "truncated": False}

        share_id, pwd = self._parse_share_url(share_url)
        if not share_id:
            return {"hidden_files": [], "compared_dirs": 0, "truncated": False}

        # 1) 获取分享顶层列表与 pass_code_token
        share_root = self._request_pan(
            "GET",
            "https://api-pan.xunlei.com/drive/v1/share",
            params={
                "share_id": share_id,
                "pass_code": pwd,
                "limit": 200,
                "pass_code_token": "",
                "page_token": "",
                "thumbnail_size": "SIZE_SMALL",
            },
            action="GET:/drive/v1/share",
        ) or {}
        if (
            not isinstance(share_root, dict)
            or share_root.get("error_code")
            or share_root.get("share_status") != "OK"
            or not isinstance(share_root.get("files"), list)
        ):
            return {"hidden_files": [], "compared_dirs": 0, "truncated": False}

        pass_code_token = str(share_root.get("pass_code_token") or "")
        share_root_files = share_root.get("files") or []
        share_root_by_id = {str(f.get("id") or ""): f for f in share_root_files if f.get("id")}

        hidden: List[Dict[str, Any]] = []
        seen_hidden: Set[str] = set()
        queue: List[Tuple[str, str, int]] = []  # (dir_id, rel_path, depth)
        visited: Set[str] = set()
        compared_dirs = 0
        truncated = False

        def _add_hidden(fid: str, name: str, path: str, is_dir: bool) -> None:
            if not fid or fid in seen_hidden:
                return
            seen_hidden.add(fid)
            hidden.append({
                "file_id": fid,
                "name": name,
                "path": path,
                "is_dir": is_dir,
                "status": "hidden_in_share",
                "reason": "文件在网盘目录中存在，但在生成的分享页中被迅雷隐藏不可展示",
            })

        # 2) 比对顶层目标（仅在分享顶层未分页截断时做顶层差集）
        root_truncated = bool(share_root.get("next_page_token"))
        for fid in clean_ids:
            try:
                meta = self._request_pan(
                    "GET",
                    f"https://api-pan.xunlei.com/drive/v1/files/{fid}",
                    action="GET:/drive/v1/files",
                )
            except Exception:
                meta = None
            if not isinstance(meta, dict) or meta.get("error_code") or not meta.get("id"):
                continue
            name = str(meta.get("name") or fid)
            is_dir = meta.get("kind") == "drive#folder"
            rel_path = f"/{name}"
            if fid not in share_root_by_id:
                if not root_truncated:
                    _add_hidden(fid, name, rel_path, is_dir)
                continue
            if is_dir and fid not in visited:
                visited.add(fid)
                queue.append((fid, rel_path, 1))

        # 3) 同步 BFS 逐层比对盘内子项 vs 分享页子项（任一侧异常或分页超限时跳过该目录避免误报）
        while queue:
            if compared_dirs >= max_dirs:
                truncated = True
                break
            cur_id, cur_path, depth = queue.pop(0)
            compared_dirs += 1

            # 3a) 拉取盘内子项（最多翻 5 页 = 1000 项）
            disk_items: List[Dict[str, Any]] = []
            disk_ok = True
            disk_more = False
            pt = ""
            for _ in range(5):
                params: Dict[str, Any] = {
                    "parent_id": cur_id,
                    "limit": 200,
                    "filters": json.dumps({"trashed": {"eq": False}}),
                }
                if pt:
                    params["page_token"] = pt
                try:
                    d_res = self._request_pan(
                        "GET",
                        "https://api-pan.xunlei.com/drive/v1/files",
                        params=params,
                        action="GET:/drive/v1/files",
                    )
                except Exception:
                    disk_ok = False
                    break
                if not isinstance(d_res, dict) or d_res.get("error_code"):
                    disk_ok = False
                    break
                for raw in d_res.get("files") or []:
                    if not raw.get("trashed"):
                        disk_items.append(raw)
                pt = str(d_res.get("next_page_token") or "").strip()
                if not pt:
                    break
            else:
                if pt:
                    disk_more = True

            if not disk_ok or disk_more:
                if disk_more:
                    truncated = True
                continue

            # 3b) 拉取分享页同目录子项（GET /drive/v1/share/detail，最多翻 5 页 = 1000 项）
            share_items: List[Dict[str, Any]] = []
            share_ok = True
            share_more = False
            spt = ""
            for _ in range(5):
                s_params: Dict[str, Any] = {
                    "share_id": share_id,
                    "parent_id": cur_id,
                    "pass_code_token": pass_code_token,
                    "limit": 200,
                    "page_token": spt,
                    "thumbnail_size": "SIZE_SMALL",
                }
                try:
                    s_res = self._request_pan(
                        "GET",
                        "https://api-pan.xunlei.com/drive/v1/share/detail",
                        params=s_params,
                        action="GET:/drive/v1/share/detail",
                    )
                except Exception:
                    share_ok = False
                    break
                if not isinstance(s_res, dict) or s_res.get("error_code"):
                    share_ok = False
                    break
                share_items.extend(s_res.get("files") or [])
                spt = str(s_res.get("next_page_token") or "").strip()
                if not spt:
                    break
            else:
                if spt:
                    share_more = True

            if not share_ok or share_more:
                if share_more:
                    truncated = True
                continue

            share_by_id = {str(x.get("id") or ""): x for x in share_items if x.get("id")}
            for raw in disk_items:
                cid = str(raw.get("id") or "")
                cname = str(raw.get("name") or "")
                cis_dir = raw.get("kind") == "drive#folder"
                cpath = f"{cur_path.rstrip('/')}/{cname}" if cname else cur_path
                if not cid:
                    continue
                if cid not in share_by_id:
                    _add_hidden(cid, cname, cpath, cis_dir)
                elif cis_dir and depth < max_depth and cid not in visited:
                    visited.add(cid)
                    queue.append((cid, cpath, depth + 1))

        return {
            "hidden_files": hidden,
            "compared_dirs": compared_dirs,
            "truncated": truncated,
        }

    def create_share_for_files(self, file_ids: List[Any], title: str = "") -> Optional[str]:
        """将一个或多个迅雷文件 ID 直接打包生成永久有效分享链接（expiration_days=-1），并完整保留上游响应与拦截详情。"""
        self.last_error = ""
        self.last_share_detail = {}
        clean_ids = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
        if not clean_ids:
            self.last_error = "未提供有效的迅雷文件 ID"
            self.last_share_detail = {
                "success": False,
                "share_url": None,
                "upstream_http_status": None,
                "upstream_code": None,
                "upstream_error": "invalid_params",
                "upstream_message": self.last_error,
                "upstream_details": None,
                "block_type": "invalid_params",
                "block_type_label": "参数缺失",
                "flagged_files": [],
            }
            return None

        try:
            share_result = self._request_pan(
                "POST",
                "https://api-pan.xunlei.com/drive/v1/share",
                payload={
                    "file_ids": clean_ids,
                    "share_to": "copy",
                    "params": {
                        "subscribe_push": "false",
                        "WithPassCodeInLink": "true",
                    },
                    "title": (title or "资源说明").strip(),
                    "restore_limit": "-1",
                    "expiration_days": "-1",
                },
                action="POST:/drive/v1/share",
            )
            http_status = getattr(self, "_last_http_status", None)
            res_dict = share_result if isinstance(share_result, dict) else {}
            native_error_files = self._parse_share_error_files(res_dict)
            if not res_dict or res_dict.get("error_code") or not res_dict.get("share_url"):
                upstream_code = res_dict.get("error_code") if res_dict.get("error_code") is not None else http_status
                upstream_error = str(res_dict.get("error") or "").strip()
                upstream_msg = str(
                    res_dict.get("error_description")
                    or res_dict.get("message")
                    or upstream_error
                    or self.last_error
                    or "创建分享失败"
                ).strip()
                upstream_details = res_dict.get("error_details")
                if upstream_details is None:
                    extra_keys = {
                        k: v for k, v in res_dict.items()
                        if k not in ("error_code", "error", "error_description", "message") and v not in (None, "", [], {})
                    }
                    upstream_details = extra_keys or None

                block_type, block_label = self._classify_share_error(
                    http_status=http_status,
                    upstream_code=upstream_code,
                    upstream_error=upstream_error,
                    upstream_message=upstream_msg,
                    upstream_details=upstream_details,
                    flagged_files=native_error_files,
                )
                code_suffix = f" (code={upstream_code})" if upstream_code is not None else ""
                self.last_error = f"迅雷网盘创建分享失败: {upstream_msg}{code_suffix}"
                self.last_share_detail = {
                    "success": False,
                    "share_url": None,
                    "upstream_http_status": http_status,
                    "upstream_code": upstream_code,
                    "upstream_error": upstream_error,
                    "upstream_message": upstream_msg,
                    "upstream_details": upstream_details,
                    "block_type": block_type,
                    "block_type_label": block_label,
                    "flagged_files": native_error_files,
                }
                logger.error("%s | raw=%s", self.last_error, res_dict)
                return None

            final_url = str(res_dict["share_url"]).strip()
            pass_code = str(res_dict.get("pass_code") or "").strip()
            if pass_code and "pwd=" not in final_url:
                final_url = f"{final_url}?pwd={pass_code}"
            parsed_sid, _ = self._parse_share_url(final_url)
            share_id_val = str(res_dict.get("share_id") or parsed_sid or "").strip()
            self.last_share_detail = {
                "success": True,
                "share_url": final_url,
                "share_id": share_id_val,
                "upstream_http_status": http_status or 200,
                "upstream_code": 0,
                "upstream_error": "",
                "upstream_message": "ok",
                "upstream_details": None,
                "block_type": "file_flagged" if native_error_files else "",
                "block_type_label": "部分文件被迅雷标记不可分享 (share_error_files)" if native_error_files else "",
                "flagged_files": native_error_files,
            }
            return final_url
        except Exception as exc:
            self.last_error = f"迅雷网盘创建分享异常: {exc}"
            self.last_share_detail = {
                "success": False,
                "share_url": None,
                "upstream_http_status": getattr(self, "_last_http_status", None),
                "upstream_code": None,
                "upstream_error": "exception",
                "upstream_message": str(exc),
                "upstream_details": None,
                "block_type": "unknown",
                "block_type_label": "请求异常",
                "flagged_files": [],
            }
            logger.error("迅雷网盘创建分享异常: %s", exc)
            return None

    def cancel_share(self, share_id_or_url: str) -> bool:
        """撤销一条迅雷网盘分享链接（POST /drive/v1/share:batchDelete）。"""
        self.last_error = ""
        raw = str(share_id_or_url or "").strip()
        if not raw:
            self.last_error = "缺少迅雷 share_id"
            return False
        if raw.startswith("http"):
            sid, _ = self._parse_share_url(raw)
        else:
            sid = raw
        if not sid:
            self.last_error = f"无法解析迅雷 share_id: {raw}"
            return False
        try:
            res = self._request_pan(
                "POST",
                "https://api-pan.xunlei.com/drive/v1/share:batchDelete",
                payload={"ids": [sid]},
                action="POST:/drive/v1/share:batchDelete",
            )
            if isinstance(res, dict) and res.get("error_code"):
                err_msg = res.get("error_description") or res.get("error") or res.get("error_code")
                self.last_error = f"撤销迅雷分享失败: {err_msg}"
                logger.warning("%s (share_id=%s)", self.last_error, sid)
                return False
            logger.info("已撤销迅雷网盘分享: share_id=%s", sid)
            return True
        except Exception as exc:
            self.last_error = f"撤销迅雷分享异常: {exc}"
            logger.warning("%s", self.last_error)
            return False

    def get_download_info(self, file_id: str, *, prefer_http: bool = True) -> Dict[str, Any]:
        """复用当前迅雷账号凭证获取单个文件的下载直链与元数据（GET /drive/v1/files/{id}?usage=FETCH）。"""
        self.last_error = ""
        fid = str(file_id or "").strip()
        if not fid:
            self.last_error = "请提供迅雷文件 file_id"
            return {"success": False, "message": self.last_error}

        try:
            info = self._request_pan(
                "GET",
                f"https://api-pan.xunlei.com/drive/v1/files/{fid}",
                params={"space": "", "usage": "FETCH"},
                action="GET:/drive/v1/files/{id}",
            )
        except Exception as exc:
            self.last_error = f"查询迅雷文件下载信息异常: {exc}"
            return {"success": False, "message": self.last_error}

        if not isinstance(info, dict) or info.get("error_code"):
            err_msg = (info or {}).get("error_description") or (info or {}).get("error") or "获取迅雷文件信息失败"
            self.last_error = f"获取迅雷下载直链失败: {err_msg}"
            return {
                "success": False,
                "message": self.last_error,
                "upstream_code": (info or {}).get("error_code") if isinstance(info, dict) else None,
            }

        if info.get("kind") == "drive#folder":
            self.last_error = f"目标是文件夹而非单个文件，无法直接下载: {info.get('name') or fid}"
            return {"success": False, "message": self.last_error}

        links = info.get("links") if isinstance(info.get("links"), dict) else {}
        oct_url = str(((links.get("application/octet-stream") or {}) if isinstance(links.get("application/octet-stream"), dict) else {}).get("url") or "").strip()
        raw_url = str(info.get("web_content_link") or oct_url).strip()
        if not raw_url:
            self.last_error = f"迅雷接口未返回有效下载直链（文件可能被禁止下载或未完成上传）: {info.get('name') or fid}"
            return {"success": False, "message": self.last_error}

        http_url = "http://" + raw_url[len("https://"):] if raw_url.startswith("https://") else raw_url
        https_url = raw_url if raw_url.startswith("https://") else ("https://" + raw_url[len("http://"):] if raw_url.startswith("http://") else raw_url)
        cdn_host = urllib.parse.urlparse(raw_url).netloc
        download_url = http_url if prefer_http else https_url
        fallback_url = https_url if prefer_http else http_url

        return {
            "success": True,
            "message": "ok",
            "file_id": str(info.get("id") or fid),
            "name": str(info.get("name") or "").strip(),
            "path": str(info.get("id") or fid),
            "parent_dir": str(info.get("parent_id") or "").strip(),
            "size_bytes": int(info.get("size") or 0),
            "download_url": download_url,
            "fallback_url": fallback_url,
            "cdn_host": cdn_host,
            "recommended_headers": {"User-Agent": _DOWNLOAD_USER_AGENT},
            "requires_account_cookie": False,
            "note": "迅雷直链下载无需额外 Cookie，但必须携带 recommended_headers 中的 User-Agent；优先走 http 协议以避免边缘节点 TLS 断连。",
        }

    def download_file(
        self,
        file_id: str,
        local_path: str,
        *,
        max_size_bytes: Optional[int] = None,
        max_node_switches: int = 6,
        slow_window_sec: float = 4.0,
        min_speed_bps: int = 250 * 1024,
        timeout: int = 180,
        prefetched_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """复用当前迅雷账号凭证流式下载单个文件到本地（自动切换慢速/断连 CDN 节点 + HTTP Range 断点续传）。"""
        self.last_error = ""
        info = (
            prefetched_info
            if isinstance(prefetched_info, dict) and prefetched_info.get("success") and prefetched_info.get("download_url")
            else self.get_download_info(file_id, prefer_http=True)
        )
        if not info.get("success"):
            return info

        def _cleanup_partial() -> None:
            try:
                if local_path and os.path.isfile(local_path):
                    os.remove(local_path)
            except OSError:
                pass

        expected_size = int(info.get("size_bytes") or 0)
        if max_size_bytes and expected_size > int(max_size_bytes):
            limit_mb = int(max_size_bytes) / (1024 * 1024)
            actual_mb = expected_size / (1024 * 1024)
            self.last_error = f"文件体积 {actual_mb:.1f} MB 超过服务端单文件上限 ({limit_mb:.0f} MB)"
            return {"success": False, "message": self.last_error, "size_bytes": expected_size}

        parent_local = os.path.dirname(os.path.abspath(local_path))
        if parent_local:
            os.makedirs(parent_local, exist_ok=True)

        total_t0 = time.time()
        deadline = total_t0 + max(30, int(timeout or 180))
        offset = 0
        seen_slow_hosts: Set[str] = set()
        node_switches = 0
        last_host = str(info.get("cdn_host") or "")
        last_attempt_err = ""
        max_attempts = max(1, int(max_node_switches or 6))

        try:
            with open(local_path, "wb") as fh:
                for attempt in range(1, max_attempts + 1):
                    if time.time() >= deadline:
                        last_attempt_err = f"下载总耗时超过上限 ({timeout}s)"
                        break

                    if attempt > 1:
                        node_switches += 1
                        # 尝试刷新 usage=FETCH 拿到不同 CDN 边缘节点，避开已标记的慢节点
                        refreshed = None
                        for _pick in range(2):
                            cand = self.get_download_info(file_id, prefer_http=True)
                            if cand.get("success"):
                                refreshed = cand
                                if cand.get("cdn_host") not in seen_slow_hosts:
                                    break
                                time.sleep(0.25)
                        if refreshed and refreshed.get("success"):
                            info = refreshed

                    is_last_attempt = attempt >= max_attempts
                    cdn_host = str(info.get("cdn_host") or "")
                    last_host = cdn_host
                    # 优先 http 协议避免边缘节点 TLS 断连；若前面 http 断连且到最后一轮则允许尝试 https 兜底
                    target_url = str(info["download_url"])
                    if is_last_attempt and last_attempt_err and info.get("fallback_url") and cdn_host in seen_slow_hosts:
                        target_url = str(info["fallback_url"])

                    req_headers = {"User-Agent": _DOWNLOAD_USER_AGENT}
                    if offset > 0:
                        req_headers["Range"] = f"bytes={offset}-"

                    attempt_t0 = time.time()
                    attempt_bytes = 0
                    switched_for_slow = False
                    last_attempt_err = ""

                    try:
                        read_timeout = 8 if not is_last_attempt else max(20, int(deadline - time.time()))
                        with requests.get(
                            target_url,
                            headers=req_headers,
                            stream=True,
                            timeout=(6, read_timeout),
                            allow_redirects=True,
                        ) as resp:
                            if offset > 0 and resp.status_code == 200:
                                # 服务器忽略 Range 从头下发，重置文件指针从 0 覆盖
                                fh.seek(0)
                                fh.truncate(0)
                                offset = 0
                            elif offset > 0 and resp.status_code == 206:
                                # 核验 Content-Range 起始偏移，防止异常 CDN 节点返回错位分片污染文件
                                cr_hdr = str((getattr(resp, "headers", None) or {}).get("Content-Range") or "").strip()
                                if cr_hdr:
                                    cr_low = cr_hdr.lower()
                                    if cr_low.startswith("bytes 0-"):
                                        fh.seek(0)
                                        fh.truncate(0)
                                        offset = 0
                                    elif not cr_low.startswith(f"bytes {offset}-"):
                                        last_attempt_err = f"Content-Range 起始偏移不匹配 (expected={offset}, got={cr_hdr})"
                                        seen_slow_hosts.add(cdn_host)
                                        continue
                            elif resp.status_code not in (200, 206):
                                last_attempt_err = f"HTTP {resp.status_code} ({cdn_host})"
                                seen_slow_hosts.add(cdn_host)
                                continue

                            for chunk in resp.iter_content(chunk_size=64 * 1024):
                                if not chunk:
                                    continue
                                if max_size_bytes and (offset + len(chunk)) > int(max_size_bytes):
                                    self.last_error = f"下载体积超过上限 ({int(max_size_bytes) // (1024 * 1024)} MB)，已中止"
                                    fh.close()
                                    _cleanup_partial()
                                    return {"success": False, "message": self.last_error}
                                fh.write(chunk)
                                offset += len(chunk)
                                attempt_bytes += len(chunk)

                                now = time.time()
                                if now >= deadline:
                                    last_attempt_err = f"下载总耗时超过上限 ({timeout}s)"
                                    break

                                # 慢节点自动切换检测：前 slow_window_sec 秒均速低于 min_speed_bps 且剩余超过 1MB
                                if not is_last_attempt and slow_window_sec > 0 and min_speed_bps > 0:
                                    elapsed_cur = now - attempt_t0
                                    remaining = (expected_size - offset) if expected_size > 0 else (2 * 1024 * 1024)
                                    if elapsed_cur >= slow_window_sec and remaining > 1024 * 1024:
                                        cur_bps = attempt_bytes / max(elapsed_cur, 0.001)
                                        if cur_bps < min_speed_bps:
                                            logger.info(
                                                "迅雷慢节点探测触发换节点: host=%s speed=%.1f KB/s offset=%d/%d",
                                                cdn_host,
                                                cur_bps / 1024.0,
                                                offset,
                                                expected_size,
                                            )
                                            seen_slow_hosts.add(cdn_host)
                                            switched_for_slow = True
                                            break
                    except Exception as exc:
                        last_attempt_err = f"{type(exc).__name__}: {str(exc)[:120]}"
                        if cdn_host:
                            seen_slow_hosts.add(cdn_host)
                        continue

                    if switched_for_slow:
                        continue

                    # 判断是否已完整下载
                    if expected_size > 0:
                        if offset >= expected_size:
                            break
                        last_attempt_err = f"连接提前结束 ({offset}/{expected_size} 字节)"
                        continue
                    if offset > 0:
                        break
        except Exception as exc:
            _cleanup_partial()
            self.last_error = f"迅雷网盘流式下载写入异常: {exc}"
            return {"success": False, "message": self.last_error}

        if offset <= 0:
            _cleanup_partial()
            self.last_error = f"迅雷网盘下载失败: {last_attempt_err or '未收到文件内容'}"
            return {"success": False, "message": self.last_error, "cdn_host": last_host, "node_switches": node_switches}
        if expected_size > 0 and offset != expected_size:
            _cleanup_partial()
            self.last_error = (
                f"迅雷网盘下载不完整: 预期 {expected_size} 字节，实际 {offset} 字节"
                f"{' (' + last_attempt_err + ')' if last_attempt_err else ''}"
            )
            return {"success": False, "message": self.last_error, "cdn_host": last_host, "node_switches": node_switches}

        elapsed = max(time.time() - total_t0, 0.001)
        speed_mbps = round(offset / (1024 * 1024) / elapsed, 2)
        return {
            "success": True,
            "message": "ok",
            "file_id": info["file_id"],
            "name": info["name"],
            "path": info["path"],
            "parent_dir": info["parent_dir"],
            "size_bytes": offset,
            "local_path": local_path,
            "duration_sec": round(elapsed, 2),
            "speed_mbps": speed_mbps,
            "cdn_host": last_host,
            "node_switches": node_switches,
        }

    def list_dir(self, dir_id_or_path: str = "", limit: int = 100) -> Dict[str, Any]:
        """列出迅雷云盘指定目录 ID 下的直接子文件夹与文件（带 with_audit=true 审核状态，过滤已删除项）。"""
        self.last_error = ""
        norm_id = "" if dir_id_or_path in ("0", "/", "root", None) else str(dir_id_or_path).strip()
        try:
            res = self._request_pan(
                "GET",
                "https://api-pan.xunlei.com/drive/v1/files",
                params={
                    "parent_id": norm_id,
                    "limit": max(1, min(int(limit or 100), 200)),
                    "with_audit": "true",
                    "filters": json.dumps({"trashed": {"eq": False}}),
                },
                action="GET:/drive/v1/files",
            )
            if not res or res.get("error_code"):
                err_msg = (res or {}).get("error_description") or (res or {}).get("error_code") or "迅雷网盘列目录失败"
                self.last_error = f"迅雷网盘列目录失败: {err_msg}"
                return {"success": False, "dir": norm_id, "items": [], "message": self.last_error}

            items: List[Dict[str, Any]] = []
            for raw in res.get("files") or []:
                if raw.get("trashed"):
                    continue
                mod = str(raw.get("modified_time") or raw.get("created_time") or "")
                updated = mod[:16].replace("T", " ") if len(mod) >= 16 else mod
                fid = str(raw.get("id") or "")
                is_flag, audit_st, audit_msg = self._extract_file_flag(raw)
                items.append({
                    "id": fid,
                    "path": fid,
                    "name": str(raw.get("name") or ""),
                    "is_dir": raw.get("kind") == "drive#folder",
                    "size_bytes": int(raw.get("size") or 0),
                    "updated_at": updated,
                    "phase": str(raw.get("phase") or ""),
                    "shareable": not is_flag,
                    "flagged": is_flag,
                    "audit_status": audit_st,
                    "audit_message": audit_msg,
                })
            items.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
            return {"success": True, "dir": norm_id, "items": items, "message": "ok"}
        except Exception as exc:
            self.last_error = f"迅雷网盘列目录异常: {exc}"
            return {"success": False, "dir": norm_id, "items": [], "message": self.last_error}

    def _list_share_subdir(
        self,
        share_id: str,
        parent_id: str,
        pass_code_token: str,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """列出迅雷分享链接指定子目录内容（必须使用 GET /drive/v1/share/detail，/drive/v1/share 会忽略 parent_id 返回根目录）。"""
        pid_str = str(parent_id or "").strip()
        if not pid_str:
            return []
        sub_detail = self._request_pan(
            "GET",
            "https://api-pan.xunlei.com/drive/v1/share/detail",
            params={
                "share_id": share_id,
                "parent_id": pid_str,
                "pass_code_token": pass_code_token,
                "limit": max(1, min(int(limit or 100), 200)),
                "page_token": "",
                "thumbnail_size": "SIZE_SMALL",
            },
            action="GET:/drive/v1/share/detail",
        ) or {}
        if sub_detail.get("error_code"):
            logger.warning(
                "迅雷分享子目录列表失败 (share_id=%s, parent_id=%s): %s",
                share_id,
                pid_str,
                sub_detail.get("error_description") or sub_detail.get("error_code"),
            )
            return []
        files = sub_detail.get("files") or []
        # 兜底过滤，防止异常响应回退根目录导致父节点出现在自身子列表中
        return [f for f in files if str(f.get("id") or "").strip() != pid_str]

    def inspect_share(
        self,
        share_url: str,
        password: Optional[str] = None,
        max_depth: int = 2,
    ) -> Dict[str, Any]:
        """转存前透视外部迅雷分享链接内的文件与子目录树（含静态广告词命中标注）。"""
        from src.services.ad_filter_service import match_ad_keywords
        from src.services.system_config_service import get_ad_filter_config

        self.last_error = ""
        share_id, pwd = self._parse_share_url(share_url, password=password)
        if not share_id:
            self.last_error = f"无法解析迅雷分享链接: {share_url}"
            return {"success": False, "cloud_name": "迅雷网盘", "items": [], "summary": {}, "message": self.last_error}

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
            err_msg = (detail or {}).get("error_description") or (detail or {}).get("error_code") or "获取迅雷分享失败"
            self.last_error = str(err_msg)
            return {"success": False, "cloud_name": "迅雷网盘", "items": [], "summary": {}, "message": self.last_error}

        share_status = detail.get("share_status")
        if share_status and share_status != "OK":
            self.last_error = str(detail.get("share_status_text") or share_status)
            return {"success": False, "cloud_name": "迅雷网盘", "items": [], "summary": {}, "message": self.last_error}

        pass_code_token = str(detail.get("pass_code_token") or "")
        ad_cfg = get_ad_filter_config()
        depth_limit = max(1, min(int(max_depth or 2), 3))
        stats = {"total_items": 0, "ad_matched_count": 0, "dir_count": 0, "expanded_dirs": 0}
        visited_dirs: Set[str] = set()

        def _build_nodes(raw_list: List[Dict[str, Any]], depth: int) -> List[Dict[str, Any]]:
            nodes: List[Dict[str, Any]] = []
            for raw in raw_list:
                fid = str(raw.get("id") or "")
                name = str(raw.get("name") or "").strip()
                is_dir = raw.get("kind") == "drive#folder"
                matched_kws = match_ad_keywords(name, config=ad_cfg)
                node: Dict[str, Any] = {
                    "id": fid,
                    "name": name,
                    "path": fid,
                    "is_dir": is_dir,
                    "size_bytes": int(raw.get("size") or 0),
                    "ad_matched": bool(matched_kws),
                    "matched_keywords": matched_kws,
                }
                stats["total_items"] += 1
                if matched_kws:
                    stats["ad_matched_count"] += 1
                if is_dir:
                    stats["dir_count"] += 1
                    if depth < depth_limit and fid and fid not in visited_dirs and stats["expanded_dirs"] < 10:
                        visited_dirs.add(fid)
                        stats["expanded_dirs"] += 1
                        sub_files = self._list_share_subdir(share_id, fid, pass_code_token, limit=100)
                        node["children"] = _build_nodes(sub_files, depth + 1)
                nodes.append(node)
            return nodes

        items = _build_nodes(detail.get("files") or [], 1)
        return {
            "success": True,
            "cloud_name": "迅雷网盘",
            "share_id": share_id,
            "title": str(detail.get("title") or detail.get("share_name") or ""),
            "items": items,
            "summary": stats,
            "message": "ok",
        }

    def rename_file(self, file_id: str, new_name: str) -> Dict[str, Any]:
        """重命名迅雷网盘中的文件或目录（PATCH /drive/v1/files/{id}）。"""
        from src.services.ad_filter_service import sanitize_resource_folder_name

        self.last_error = ""
        fid = str(file_id or "").strip()
        clean_new = sanitize_resource_folder_name(new_name, fallback="")
        if not fid or not clean_new:
            self.last_error = "文件 ID 或目标名称无效"
            return {"success": False, "message": self.last_error}
        try:
            res = self._request_pan(
                "PATCH",
                f"https://api-pan.xunlei.com/drive/v1/files/{fid}",
                payload={"name": clean_new},
                action=f"PATCH:/drive/v1/files/{fid}",
            )
            if res is not None and not res.get("error_code"):
                return {
                    "success": True,
                    "file_id": fid,
                    "new_name": clean_new,
                    "message": "重命名成功",
                }
            err_msg = (res or {}).get("error_description") or (res or {}).get("error_code") or self.last_error or "重命名失败"
            self.last_error = str(err_msg)
            return {"success": False, "message": self.last_error}
        except Exception as exc:
            self.last_error = f"迅雷网盘重命名异常: {exc}"
            return {"success": False, "message": self.last_error}

    def mkdir(self, parent_dir: str = "", dir_name: str = "") -> Dict[str, Any]:
        """在迅雷网盘指定父目录 ID 下创建新文件夹。"""
        from src.services.ad_filter_service import sanitize_resource_folder_name

        self.last_error = ""
        clean_name = sanitize_resource_folder_name(dir_name, fallback="")
        if not clean_name:
            self.last_error = "目录名称不能为空"
            return {"success": False, "id": "", "path": "", "name": "", "message": self.last_error}

        normalized_parent = "" if parent_dir in ("0", "/", "root", None) else str(parent_dir).strip()
        try:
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
            if create_res and not create_res.get("error_code"):
                new_id = str((create_res.get("file") or {}).get("id") or create_res.get("id") or "").strip()
                if new_id:
                    return {
                        "success": True,
                        "id": new_id,
                        "path": new_id,
                        "name": clean_name,
                        "message": "创建目录成功",
                    }
            err_msg = (create_res or {}).get("error_description") or (create_res or {}).get("error_code") or self.last_error or "创建目录失败"
            self.last_error = str(err_msg)
            return {"success": False, "id": "", "path": "", "name": clean_name, "message": self.last_error}
        except Exception as exc:
            self.last_error = f"迅雷网盘创建目录异常: {exc}"
            return {"success": False, "id": "", "path": "", "name": clean_name, "message": self.last_error}

    @staticmethod
    def _is_task_succeeded(task_res: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(task_res, dict) or task_res.get("error_code"):
            return False
        p_val = task_res.get("progress")
        s_val = str(task_res.get("status") or "").upper()
        ph_val = str(task_res.get("phase") or "").upper()
        if any(bad in s_val or bad in ph_val for bad in ("ERROR", "FAIL", "CANCEL")):
            return False
        return bool(
            p_val == 100
            or str(p_val) == "100"
            or "COMPLETE" in s_val
            or "COMPLETE" in ph_val
            or "SUCCESS" in s_val
        )

    def move_file(self, file_ids_or_paths: Any, dest_dir: str) -> Dict[str, Any]:
        """将迅雷网盘内一个或多个文件/文件夹移动到目标目录 ID（POST /drive/v1/files:batchMove）。"""
        self.last_error = ""
        raw_list = file_ids_or_paths if isinstance(file_ids_or_paths, list) else [file_ids_or_paths]
        ids = [str(x).strip() for x in raw_list if str(x).strip()]
        if not ids:
            self.last_error = "缺少有效的源文件 ID"
            return {"success": False, "message": self.last_error}

        dest_id = "" if dest_dir in ("0", "/", "root", None) else str(dest_dir).strip()
        try:
            res = self._request_pan(
                "POST",
                "https://api-pan.xunlei.com/drive/v1/files:batchMove",
                payload={"ids": ids, "to": {"parent_id": dest_id}},
                action="POST:/drive/v1/files:batchMove",
            )
            if res is not None and not res.get("error_code"):
                task_id = res.get("task_id")
                if task_id:
                    task_res = self._wait_task(task_id, retries=15)
                    if not self._is_task_succeeded(task_res):
                        err_msg = (task_res or {}).get("message") or (task_res or {}).get("error_description") or "迅雷异步移动任务未完成或失败"
                        self.last_error = str(err_msg)
                        return {"success": False, "dest_dir": dest_id, "message": self.last_error}
                return {"success": True, "dest_dir": dest_id, "moved_ids": ids, "message": "移动成功"}
            err_msg = (res or {}).get("error_description") or (res or {}).get("error_code") or self.last_error or "移动失败"
            self.last_error = str(err_msg)
            return {"success": False, "message": self.last_error}
        except Exception as exc:
            self.last_error = f"迅雷网盘移动文件异常: {exc}"
            return {"success": False, "message": self.last_error}

    def copy_file_op(self, file_ids_or_paths: Any, dest_dir: str, new_name: str = "") -> Dict[str, Any]:
        """在迅雷网盘内部复制一个或多个文件/文件夹到目标目录 ID（POST /drive/v1/files:batchCopy）。"""
        self.last_error = ""
        raw_list = file_ids_or_paths if isinstance(file_ids_or_paths, list) else [file_ids_or_paths]
        ids = [str(x).strip() for x in raw_list if str(x).strip()]
        if not ids:
            self.last_error = "缺少有效的源文件 ID"
            return {"success": False, "message": self.last_error}

        dest_id = "" if dest_dir in ("0", "/", "root", None) else str(dest_dir).strip()
        try:
            res = self._request_pan(
                "POST",
                "https://api-pan.xunlei.com/drive/v1/files:batchCopy",
                payload={"ids": ids, "to": {"parent_id": dest_id}},
                action="POST:/drive/v1/files:batchCopy",
            )
            if res is not None and not res.get("error_code"):
                task_id = res.get("task_id")
                if task_id:
                    task_res = self._wait_task(task_id, retries=15)
                    if not self._is_task_succeeded(task_res):
                        err_msg = (task_res or {}).get("message") or (task_res or {}).get("error_description") or "迅雷异步复制任务未完成或失败"
                        self.last_error = str(err_msg)
                        return {"success": False, "dest_dir": dest_id, "message": self.last_error}
                return {"success": True, "dest_dir": dest_id, "copied_ids": ids, "message": "复制成功"}
            err_msg = (res or {}).get("error_description") or (res or {}).get("error_code") or self.last_error or "复制失败"
            self.last_error = str(err_msg)
            return {"success": False, "message": self.last_error}
        except Exception as exc:
            self.last_error = f"迅雷网盘复制文件异常: {exc}"
            return {"success": False, "message": self.last_error}

    def transfer_share_items(
        self,
        share_url: str,
        to_dir: str = "",
        *,
        file_ids: Optional[List[str]] = None,
        source_dir: str = "",
        exclude_keywords: Optional[List[str]] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        纯原子转存：将外部迅雷分享链接中的全部或指定 file_ids（支持根目录或 source_dir 子目录 ID）
        精准转存到指定目标目录 ID to_dir，不自动生成分享、不改写目录结构。
        """
        from src.services.ad_filter_service import is_ad_filename, normalize_extra_keywords

        self.last_error = ""
        share_id, pwd = self._parse_share_url(share_url, password=password)
        if not share_id:
            self.last_error = f"无法解析迅雷分享链接: {share_url}"
            return {"success": False, "transferred_ids": [], "transferred_names": [], "skipped_names": [], "message": self.last_error}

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
            err_msg = (detail or {}).get("error_description") or (detail or {}).get("error_code") or "获取迅雷分享失败"
            self.last_error = str(err_msg)
            return {"success": False, "transferred_ids": [], "transferred_names": [], "skipped_names": [], "message": self.last_error}

        share_status = detail.get("share_status")
        if share_status and share_status != "OK":
            self.last_error = str(detail.get("share_status_text") or share_status)
            return {"success": False, "transferred_ids": [], "transferred_names": [], "skipped_names": [], "message": self.last_error}

        pass_code_token = str(detail.get("pass_code_token") or "")
        if not pass_code_token:
            self.last_error = "迅雷分享响应缺少 pass_code_token"
            return {"success": False, "transferred_ids": [], "transferred_names": [], "skipped_names": [], "message": self.last_error}

        src_parent = str(source_dir or "").strip()
        if src_parent:
            candidate_files = self._list_share_subdir(share_id, src_parent, pass_code_token, limit=100)
        else:
            candidate_files = detail.get("files") or []

        name_by_id = {str(item.get("id") or ""): str(item.get("name") or "") for item in candidate_files if item.get("id")}
        explicit_ids = [str(fid).strip() for fid in (file_ids or []) if str(fid).strip()]
        extra_kws = normalize_extra_keywords(exclude_keywords)

        selected_ids: List[str] = []
        selected_names: List[str] = []
        skipped_names: List[str] = []

        if explicit_ids:
            for fid in explicit_ids:
                fname = name_by_id.get(fid, "")
                if extra_kws and fname and is_ad_filename(fname, extra_keywords=extra_kws, config={"enabled": False}):
                    skipped_names.append(fname)
                    continue
                selected_ids.append(fid)
                if fname:
                    selected_names.append(fname)
        else:
            for item in candidate_files:
                fid = str(item.get("id") or "").strip()
                fname = str(item.get("name") or "")
                if not fid:
                    continue
                if extra_kws and is_ad_filename(fname, extra_keywords=extra_kws, config={"enabled": False}):
                    skipped_names.append(fname)
                    continue
                selected_ids.append(fid)
                selected_names.append(fname)

        norm_to_dir = "" if to_dir in ("/", "\\", "", "0", "root", None) else str(to_dir).strip()
        if not selected_ids:
            self.last_error = "过滤后无可转存的文件项"
            return {
                "success": False,
                "to_dir": norm_to_dir,
                "transferred_ids": [],
                "transferred_names": [],
                "skipped_names": skipped_names,
                "message": self.last_error,
            }

        restore_result = self._request_pan(
            "POST",
            "https://api-pan.xunlei.com/drive/v1/share/restore",
            payload={
                "parent_id": norm_to_dir,
                "share_id": share_id,
                "pass_code_token": pass_code_token,
                "ancestor_ids": [src_parent] if src_parent else [],
                "specify_parent_id": True,
                "file_ids": selected_ids,
            },
            action="POST:/drive/v1/share/restore",
        )
        if not restore_result or restore_result.get("error_code"):
            err_msg = (restore_result or {}).get("error_description") or (restore_result or {}).get("error_code") or "转存失败"
            self.last_error = str(err_msg)
            return {
                "success": False,
                "to_dir": norm_to_dir,
                "transferred_ids": [],
                "transferred_names": [],
                "skipped_names": skipped_names,
                "message": self.last_error,
            }

        new_ids: List[str] = []
        task_id = restore_result.get("restore_task_id")
        if task_id:
            task_res = self._wait_task(task_id, retries=20)
            if not task_res:
                self.last_error = "迅雷精准转存任务超时"
                return {
                    "success": False,
                    "to_dir": norm_to_dir,
                    "transferred_ids": [],
                    "transferred_names": [],
                    "skipped_names": skipped_names,
                    "message": self.last_error,
                }
            params_obj = task_res.get("params") or {}
            raw_trace = params_obj.get("trace_file_ids") or ""
            if raw_trace:
                try:
                    parsed = json.loads(raw_trace) if isinstance(raw_trace, str) else raw_trace
                    if isinstance(parsed, dict):
                        new_ids = [str(v) for v in parsed.values() if v]
                    elif isinstance(parsed, list):
                        new_ids = [str(v) for v in parsed if v]
                except Exception:
                    new_ids = []
            if not new_ids and isinstance(params_obj.get("file_ids"), list):
                new_ids = [str(v) for v in params_obj["file_ids"] if v]
            if not new_ids and task_res.get("file_id"):
                new_ids = [str(task_res["file_id"])]

        return {
            "success": True,
            "cloud_name": "迅雷网盘",
            "to_dir": norm_to_dir,
            "transferred_ids": new_ids or selected_ids,
            "transferred_names": selected_names,
            "skipped_names": skipped_names,
            "message": f"已精准转存 {len(selected_ids)} 项",
        }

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
            self._last_http_status = int(getattr(response, "status_code", 0) or 0)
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
                err_code = data.get("error_code") if isinstance(data, dict) else None
                self.last_error = f"HTTP {response.status_code}: {err_msg}"
                logger.error(
                    "迅雷网盘接口响应异常 (%s %s, error_code=%s): %s | body=%s",
                    response.status_code,
                    url,
                    err_code,
                    err_msg,
                    raw_text[:300],
                )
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
