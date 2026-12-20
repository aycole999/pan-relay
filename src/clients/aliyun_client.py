import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from src.clients.base_client import BasePanClient

logger = logging.getLogger(__name__)

# 全局缓存，避免频繁刷新 Token 触发风控
# 结构: {refresh_token: {"access_token": str, "drive_id": str, "expires_at": float}}
_ALIYUN_ACCESS_TOKEN_CACHE: Dict[str, Dict[str, Any]] = {}
_ALIYUN_LOCK_GUARD = threading.Lock()
_ALIYUN_TOKEN_LOCKS: Dict[str, threading.Lock] = {}
_ALIYUN_ACCOUNT_LATEST_RT: Dict[int, str] = {}
# 记录已轮换淘汰的旧 refresh_token，仅对旧令牌快进，绝不覆盖后台新提交的凭证
_ALIYUN_SUPERSEDED_RT: Dict[int, Set[str]] = {}


def _get_aliyun_token_lock(lock_key: str) -> threading.Lock:
    with _ALIYUN_LOCK_GUARD:
        lock = _ALIYUN_TOKEN_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _ALIYUN_TOKEN_LOCKS[lock_key] = lock
        return lock


def invalidate_aliyun_account_cache(account_id: Optional[int]) -> None:
    """在后台更新/删除阿里云盘账号凭证时清理内存轮换缓存。"""
    if account_id is None:
        return
    acc_id = int(account_id)
    with _ALIYUN_LOCK_GUARD:
        old_latest = _ALIYUN_ACCOUNT_LATEST_RT.pop(acc_id, None)
        old_superseded = _ALIYUN_SUPERSEDED_RT.pop(acc_id, set())
    for rt in ({old_latest} if old_latest else set()) | set(old_superseded):
        if rt:
            _ALIYUN_ACCESS_TOKEN_CACHE.pop(rt, None)


class AliyunPanClient(BasePanClient):
    def __init__(self, refresh_token: str, account_id: Optional[int] = None) -> None:
        self.account_id = int(account_id) if account_id is not None else None
        self.refresh_token = refresh_token.strip()
        self._sync_refresh_token_from_rotation_cache()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": "https://www.alipan.com",
                "Referer": "https://www.alipan.com/",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36"
                ),
                "X-Canary": "client=web,app=share,version=v2.3.1",
            }
        )
        self.access_token = ""
        self.drive_id = ""
        self.last_error = ""
        self._refresh_access_token()

    def store(
        self, share_url: str, to_dir: str = "root", password: Optional[str] = None
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        share_id, pwd, folder_id = self._parse_share_url(share_url, password=password)
        if not share_id:
            logger.error("阿里云盘链接解析失败: %s", share_url)
            return None, None, None

        anon_payload: Dict[str, Any] = {"share_id": share_id}
        if pwd:
            anon_payload["share_pwd"] = pwd
        share_info = self._post_anonymous(
            "https://api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous",
            anon_payload,
        )
        if not share_info or not share_info.get("file_infos"):
            err_msg = (share_info or {}).get("message") or (share_info or {}).get("code") or "分享链接无效或已过期"
            logger.error("阿里云盘获取分享信息失败: %s (share_id=%s)", err_msg, share_id)
            return None, None, None

        token_payload: Dict[str, Any] = {"share_id": share_id}
        if pwd:
            token_payload["share_pwd"] = pwd
        share_token_data = self._request(
            "POST",
            "https://api.aliyundrive.com/v2/share_link/get_share_token",
            token_payload,
        )
        share_token = (share_token_data or {}).get("share_token")
        if not share_token:
            err_msg = (share_token_data or {}).get("message") or "获取 share_token 失败"
            logger.error("阿里云盘获取 share_token 失败: %s (share_id=%s)", err_msg, share_id)
            return None, None, None

        from src.services.ad_filter_service import is_ad_filename

        raw_file_infos = share_info["file_infos"]
        file_infos = [f for f in raw_file_infos if not is_ad_filename(f.get("name", ""))]
        if not file_infos:
            logger.warning("阿里云盘分享内容全为广告，已终止转存与分享")
            return None, None, None

        title = share_info.get("share_name") or file_infos[0].get("name") or "阿里云盘资源"

        requests_payload = []
        for idx, file_info in enumerate(file_infos):
            requests_payload.append(
                {
                    "body": {
                        "auto_rename": True,
                        "file_id": file_info["file_id"],
                        "share_id": share_id,
                        "to_drive_id": self.drive_id,
                        "to_parent_file_id": to_dir or "root",
                    },
                    "headers": {"Content-Type": "application/json"},
                    "id": str(idx),
                    "method": "POST",
                    "url": "/file/copy",
                }
            )

        batch_result = self._request(
            "POST",
            "https://api.aliyundrive.com/adrive/v4/batch",
            {"requests": requests_payload, "resource": "file"},
            extra_headers={"X-Share-Token": share_token},
        )
        responses = (batch_result or {}).get("responses") or []
        if not responses:
            err_msg = (batch_result or {}).get("message") or "批量转存无响应"
            logger.error("阿里云盘批量转存失败: %s", err_msg)
            return None, None, None

        new_file_ids: List[str] = []
        for item in responses:
            body = item.get("body") or {}
            if body.get("code"):
                logger.error("阿里云盘单个文件转存返回错误: %s (%s)", body.get("message") or body.get("code"), body)
                return None, None, None
            if body.get("file_id"):
                new_file_ids.append(body["file_id"])

        if not new_file_ids:
            logger.error("阿里云盘未返回转存后的 file_id")
            return None, None, None

        # 先执行广告过滤与净化（含文件夹内部子文件），再植入个人自定义引流广告，避免误删自身引流文件
        cleaned_file_ids = self._clean_ad_files_and_folders(new_file_ids)
        if not cleaned_file_ids:
            logger.warning("阿里云盘转存内容经广告净化后无剩余有效文件，终止分享")
            return None, None, None

        # 尝试植入个人自定义引流广告 (若已配置并启用)
        for fid in cleaned_file_ids:
            try:
                self.add_ad(fid)
            except Exception as exc:
                logger.warning("阿里云盘植入自定义广告异常 (fid=%s): %s", fid, exc)

        share_result = self._request(
            "POST",
            "https://api.aliyundrive.com/adrive/v2/share_link/create",
            {
                "drive_id": self.drive_id,
                "expiration": "",
                "share_pwd": "",
                "file_id_list": cleaned_file_ids,
            },
        )
        share_url_new = (share_result or {}).get("share_url")
        if not share_url_new:
            err_msg = (share_result or {}).get("message") or (share_result or {}).get("code") or "创建分享失败"
            logger.error("阿里云盘创建分享失败: %s", err_msg)
            return None, None, None

        return json.dumps(cleaned_file_ids, ensure_ascii=False), title, share_url_new

    def _clean_ad_files_and_folders(self, file_ids: List[str]) -> List[str]:
        """扫描阿里云盘转存后的顶层项与文件夹内部子文件，智能清理广告/引流文件。"""
        from src.services.ad_filter_service import is_ad_filename
        from src.services.system_config_service import get_ad_filter_config

        ad_cfg = get_ad_filter_config()
        if not ad_cfg.get("enabled", False):
            return list(file_ids)

        valid_ids: List[str] = []
        ad_ids: List[str] = []

        for fid in file_ids:
            try:
                info = self._request(
                    "POST",
                    "https://api.aliyundrive.com/v2/file/get",
                    {"drive_id": self.drive_id, "file_id": fid},
                )
                name = (info or {}).get("name") or ""
                item_type = (info or {}).get("type") or ""
                if name and is_ad_filename(name, config=ad_cfg):
                    logger.info("阿里云盘转存项命中广告关键词，标记清理: %s (fid=%s)", name, fid)
                    ad_ids.append(fid)
                    continue

                if item_type == "folder":
                    list_res = self._request(
                        "POST",
                        "https://api.aliyundrive.com/adrive/v3/file/list",
                        {"drive_id": self.drive_id, "parent_file_id": fid, "limit": 100},
                    )
                    children = (list_res or {}).get("items") or []
                    child_ad_ids = [
                        str(ch.get("file_id"))
                        for ch in children
                        if ch.get("file_id") and is_ad_filename(ch.get("name", ""), config=ad_cfg)
                    ]
                    if child_ad_ids:
                        if self.del_file(child_ad_ids):
                            logger.info("阿里云盘已在目录 %s 内清理 %d 项广告文件", fid, len(child_ad_ids))
                        else:
                            logger.warning("阿里云盘清理目录 %s 内广告文件失败: %s", fid, self.last_error)
                        if len(child_ad_ids) >= len(children):
                            logger.warning("阿里云盘目录 %s 内容全为广告，准备删除空目录", fid)
                            ad_ids.append(fid)
                            continue

                valid_ids.append(fid)
            except Exception as exc:
                logger.warning("阿里云盘检测文件信息异常 (fid=%s): %s", fid, exc)
                valid_ids.append(fid)

        if ad_ids:
            try:
                if self.del_file(ad_ids):
                    logger.info("阿里云盘已清理顶层广告/空目录 %d 项: %s", len(ad_ids), ad_ids)
                else:
                    logger.warning("阿里云盘清理广告文件失败: %s", self.last_error)
            except Exception as exc:
                logger.error("阿里云盘清理广告文件失败: %s", exc)

        return valid_ids

    def add_ad(self, parent_file_id: str, ad_share_url: Optional[str] = None) -> bool:
        """向阿里云盘指定的目录植入个人自定义引流/宣传文件"""
        target_url = (ad_share_url or "").strip()
        if not target_url:
            from src.services.system_config_service import get_ad_share_url_for_disk
            target_url = get_ad_share_url_for_disk("aliyun")

        if not target_url:
            return False

        share_id, pwd, _ = self._parse_share_url(target_url)
        if not share_id:
            logger.warning("阿里云盘广告植入链接无效: %s", target_url)
            return False

        try:
            anon_payload: Dict[str, Any] = {"share_id": share_id}
            if pwd:
                anon_payload["share_pwd"] = pwd
            share_info = self._post_anonymous(
                "https://api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous",
                anon_payload,
            )
            file_infos = (share_info or {}).get("file_infos") or []
            if not file_infos:
                return False

            token_payload: Dict[str, Any] = {"share_id": share_id}
            if pwd:
                token_payload["share_pwd"] = pwd
            token_data = self._request(
                "POST",
                "https://api.aliyundrive.com/v2/share_link/get_share_token",
                token_payload,
            )
            share_token = (token_data or {}).get("share_token")
            if not share_token:
                return False

            first_file = file_infos[0]
            copy_res = self._request(
                "POST",
                "https://api.aliyundrive.com/adrive/v4/batch",
                {
                    "requests": [
                        {
                            "body": {
                                "auto_rename": True,
                                "file_id": first_file["file_id"],
                                "share_id": share_id,
                                "to_drive_id": self.drive_id,
                                "to_parent_file_id": parent_file_id or "root",
                            },
                            "headers": {"Content-Type": "application/json"},
                            "id": "ad-copy-0",
                            "method": "POST",
                            "url": "/file/copy",
                        }
                    ],
                    "resource": "file",
                },
                extra_headers={"X-Share-Token": share_token},
            )
            if copy_res and (copy_res.get("responses") or []):
                logger.info("阿里云盘已向目录 %s 成功植入自定义引流文件 (share_id=%s)", parent_file_id, share_id)
                return True
        except Exception as exc:
            logger.error("阿里云盘植入自定义广告异常: %s", exc)
        return False


    def get_or_create_dir(self, dir_name: str, parent_file_id: str = "root") -> str:
        """获取指定名称的文件夹 file_id，若不存在则自动新建"""
        if not dir_name or dir_name.strip() in ("", "/"):
            return parent_file_id
        clean_name = dir_name.strip().strip("/")
        try:
            res = self._request(
                "POST",
                "https://api.aliyundrive.com/adrive/v2/file/create",
                {
                    "drive_id": self.drive_id,
                    "parent_file_id": parent_file_id,
                    "name": clean_name,
                    "type": "folder",
                    "check_name_mode": "refuse",
                },
            )
            file_id = (res or {}).get("file_id")
            if file_id:
                logger.info("阿里云盘新建/确认目录 [%s]: file_id=%s", clean_name, file_id)
                return str(file_id)

            # 查询目录列表兜底
            list_res = self._request(
                "POST",
                "https://api.aliyundrive.com/adrive/v3/file/list",
                {
                    "drive_id": self.drive_id,
                    "parent_file_id": parent_file_id,
                    "limit": 100,
                    "type": "folder",
                },
            )
            for item in (list_res or {}).get("items", []):
                if item.get("name") == clean_name:
                    found_id = str(item.get("file_id") or "")
                    if found_id:
                        logger.info("阿里云盘找到现有目录 [%s]: file_id=%s", clean_name, found_id)
                        return found_id
        except Exception as exc:
            logger.error("阿里云盘获取或创建目录异常: %s", exc)
        return parent_file_id

    def del_file(self, file_ids: List[str]) -> bool:
        self.last_error = ""
        if not file_ids:
            self.last_error = "阿里云盘删除操作未提供 file_ids"
            return False

        requests_payload = []
        for idx, file_id in enumerate(file_ids):
            requests_payload.append(
                {
                    "body": {"drive_id": self.drive_id, "file_id": file_id},
                    "headers": {"Content-Type": "application/json"},
                    "id": f"trash-{idx}",
                    "method": "POST",
                    "url": "/recyclebin/trash",
                }
            )

        result = self._request(
            "POST",
            "https://api.aliyundrive.com/adrive/v4/batch",
            {"requests": requests_payload, "resource": "file"},
        )
        responses = (result or {}).get("responses") or []
        if not responses:
            err_msg = (result or {}).get("message") or "无响应"
            self.last_error = f"阿里云盘删除文件请求失败: {err_msg}"
            logger.error("阿里云盘删除文件请求失败: %s", err_msg)
            return False

        errors: List[str] = []
        for item in responses:
            status = int(item.get("status") or 200)
            body = item.get("body") or {}
            code = str(body.get("code") or "")
            if status >= 400 or code:
                if status == 404 or code in ("NotFound.File", "NotFound.FileId"):
                    logger.warning("阿里云盘目标文件不存在，按已删除处理: %s", body)
                    continue
                msg = body.get("message") or code or f"HTTP {status}"
                errors.append(str(msg))

        if errors:
            self.last_error = f"阿里云盘删除失败: {'; '.join(errors)}"
            logger.error("%s", self.last_error)
            return False
        return True

    def _sync_refresh_token_from_rotation_cache(self) -> None:
        """仅当当前持有并发轮换前的旧令牌时才快进至最新令牌；新凭证自动淘汰旧缓存。"""
        if self.account_id is None or not self.refresh_token:
            return
        with _ALIYUN_LOCK_GUARD:
            latest = _ALIYUN_ACCOUNT_LATEST_RT.get(self.account_id)
            if not latest or self.refresh_token == latest:
                return
            superseded = _ALIYUN_SUPERSEDED_RT.get(self.account_id, set())
            if self.refresh_token in superseded:
                self.refresh_token = latest
            else:
                _ALIYUN_ACCOUNT_LATEST_RT.pop(self.account_id, None)
                _ALIYUN_SUPERSEDED_RT.pop(self.account_id, None)
                _ALIYUN_ACCESS_TOKEN_CACHE.pop(latest, None)

    def _refresh_access_token(self, force: bool = False) -> None:
        global _ALIYUN_ACCESS_TOKEN_CACHE

        self._sync_refresh_token_from_rotation_cache()

        now = time.time()
        cached = _ALIYUN_ACCESS_TOKEN_CACHE.get(self.refresh_token)
        if not force and cached and cached.get("access_token") and now < cached.get("expires_at", 0) - 60:
            self.access_token = cached["access_token"]
            self.drive_id = cached.get("drive_id", "")
            self.session.headers["Authorization"] = f"Bearer {self.access_token}"
            return

        lock_key = f"acc:{self.account_id}" if self.account_id is not None else f"rt:{self.refresh_token}"
        with _get_aliyun_token_lock(lock_key):
            self._sync_refresh_token_from_rotation_cache()
            now = time.time()
            cached = _ALIYUN_ACCESS_TOKEN_CACHE.get(self.refresh_token)
            if not force and cached and cached.get("access_token") and now < cached.get("expires_at", 0) - 60:
                self.access_token = cached["access_token"]
                self.drive_id = cached.get("drive_id", "")
                self.session.headers["Authorization"] = f"Bearer {self.access_token}"
                return

            try:
                data = self._post_anonymous(
                    "https://api.aliyundrive.com/token/refresh",
                    {"refresh_token": self.refresh_token},
                )
            except Exception as exc:
                logger.error("阿里云盘请求 refresh_token 异常: %s", exc)
                raise ValueError(f"阿里云盘刷新 Token 请求失败: {exc}")

            if not data or not data.get("access_token"):
                err_code = (data or {}).get("code") or "未知原因"
                err_msg = (data or {}).get("message") or "refresh_token 无效或已过期"
                logger.error("阿里云盘认证失败: %s (%s)", err_msg, err_code)
                _ALIYUN_ACCESS_TOKEN_CACHE.pop(self.refresh_token, None)
                if self.account_id is not None:
                    with _ALIYUN_LOCK_GUARD:
                        if _ALIYUN_ACCOUNT_LATEST_RT.get(self.account_id) == self.refresh_token:
                            _ALIYUN_ACCOUNT_LATEST_RT.pop(self.account_id, None)
                raise ValueError(f"阿里云盘 refresh_token 无效或已过期: {err_msg}")

            old_rt = self.refresh_token
            new_rt = str(data.get("refresh_token") or "").strip()
            if new_rt and new_rt != old_rt:
                self.refresh_token = new_rt
                if self.account_id is not None:
                    with _ALIYUN_LOCK_GUARD:
                        superseded = _ALIYUN_SUPERSEDED_RT.setdefault(self.account_id, set())
                        if len(superseded) >= 32:
                            superseded.clear()
                        superseded.add(old_rt)
                        superseded.discard(new_rt)
                        _ALIYUN_ACCOUNT_LATEST_RT[self.account_id] = new_rt
                    try:
                        from src.db.accounts import update_account_credential
                        update_account_credential(self.account_id, new_rt)
                        logger.info("阿里云盘已持久化轮换后的 refresh_token (account_id=%s)", self.account_id)
                    except Exception as db_exc:
                        logger.warning("阿里云盘持久化 refresh_token 失败 (account_id=%s): %s", self.account_id, db_exc)

            self.access_token = data["access_token"]
            self.session.headers["Authorization"] = f"Bearer {self.access_token}"
            # 登录令牌通常只有默认盘，资源库 ID 需要从用户信息接口获取。
            # 不回退到默认盘，避免将文件存入不能创建分享的备份盘。
            self.drive_id = data.get("resource_drive_id") or ""
            if not self.drive_id:
                try:
                    user_info = self._request("POST", "https://user.aliyundrive.com/v2/user/get", {})
                except Exception as exc:
                    raise ValueError(f"阿里云盘获取资源库信息失败: {exc}") from exc
                self.drive_id = (user_info or {}).get("resource_drive_id") or ""
            if not self.drive_id:
                raise ValueError("阿里云盘未返回可用资源库，请先启用资源库；不会转存到备份盘")
            logger.info("阿里云盘已选择资源库: drive_id=%s", self.drive_id)

            expires_in = int(data.get("expires_in", 7200))
            _ALIYUN_ACCESS_TOKEN_CACHE.pop(old_rt, None)
            _ALIYUN_ACCESS_TOKEN_CACHE[self.refresh_token] = {
                "access_token": self.access_token,
                "drive_id": self.drive_id,
                "expires_at": now + expires_in,
            }

            self.session.headers["Authorization"] = f"Bearer {self.access_token}"

    def _request(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Optional[Dict[str, Any]]:
        headers = dict(self.session.headers)
        if extra_headers:
            headers.update(extra_headers)

        response = self.session.request(method, url, json=payload or {}, headers=headers, timeout=20)
        response.raise_for_status()
        return response.json()

    def _post_anonymous(self, url: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        response = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=20,
        )
        response.raise_for_status()
        return response.json()

    def get_user_and_space_info(self) -> Dict[str, Any]:
        """
        获取阿里云盘用户信息与空间容量配额。
        """
        info = {
            "username": "",
            "total_space_bytes": 0,
            "used_space_bytes": 0,
            "vip_status": 0,
        }
        try:
            cap_resp = self._request("POST", "https://api.aliyundrive.com/adrive/v1/user/driveCapacityDetails", {})
            if cap_resp:
                info["total_space_bytes"] = int(cap_resp.get("drive_total_size") or 0)
                info["used_space_bytes"] = int(cap_resp.get("drive_used_size") or 0)
        except Exception as e:
            logger.warning(f"阿里云盘获取空间容量异常: {e}")

        try:
            u_resp = self._request("POST", "https://user.aliyundrive.com/v2/user/get", {})
            if u_resp:
                name = u_resp.get("display_name") or u_resp.get("nick_name") or u_resp.get("user_name") or ""
                if name:
                    info["username"] = name
                vip_identity = str(u_resp.get("vip_identity") or "").lower()
                if "svip" in vip_identity:
                    info["vip_status"] = 2
                elif "vip" in vip_identity or "member" in vip_identity:
                    info["vip_status"] = 1
        except Exception as e:
            logger.warning(f"阿里云盘获取用户信息异常: {e}")

        return info

    @staticmethod
    def _extract_share_id(url: str) -> str:
        share_id, _, _ = AliyunPanClient._parse_share_url(url)
        return share_id

    @staticmethod
    def _parse_share_url(url: str, password: Optional[str] = None) -> Tuple[str, str, str]:
        """
        从阿里云盘链接中提取 share_id、提取码 pwd 以及子目录 folder_id。
        支持格式：
        - https://www.alipan.com/s/abcdef123
        - https://www.alipan.com/s/abcdef123/folder/60d...
        - https://www.alipan.com/s/abcdef123?pwd=1234
        - https://www.alipan.com/s/abcdef123 提取码: 1234
        """
        if not url:
            return "", "", ""

        share_match = re.search(r"/s/([a-zA-Z0-9]+)", url)
        share_id = share_match.group(1) if share_match else ""

        folder_match = re.search(r"/folder/([a-zA-Z0-9]+)", url)
        folder_id = folder_match.group(1) if folder_match else ""

        pwd = (password or "").strip()
        if not pwd:
            pwd_match = re.search(r"(?:[?&]pwd=|提取码[:：=\s]*|密码[:：=\s]*)([a-zA-Z0-9]{4,6})", url, re.IGNORECASE)
            pwd = pwd_match.group(1) if pwd_match else ""

        return share_id, pwd, folder_id

