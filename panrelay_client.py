"""Pan-Relay 统一 HTTP 客户端底座（供 CLI、MCP Server 与外部脚本共用）。

设计原则：
- 全部通过 Pan-Relay REST API v1 通信，不直接读写 SQLite，零并发锁风险；
- 凭据解析优先级：显式参数 > 环境变量 > ~/.config/panrelay/config.json；
- 明确区分 401/403/429/404/5xx 异常，便于 CLI 提示与 MCP 结构化报错。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import requests

DEFAULT_BASE_URL = "http://127.0.0.1:5004"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "panrelay" / "config.json"


class PanRelayAPIError(RuntimeError):
    """Pan-Relay HTTP API 调用异常。"""

    def __init__(self, status_code: int, message: str, payload: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = str(message)
        self.payload = payload or {}


def get_config_path() -> Path:
    custom = os.environ.get("PAN_RELAY_CONFIG", "").strip()
    return Path(custom).expanduser() if custom else DEFAULT_CONFIG_PATH


def load_local_config() -> Dict[str, str]:
    path = get_config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "url": str(data.get("url") or "").strip(),
                "token": str(data.get("token") or "").strip(),
            }
    except Exception:
        pass
    return {}


def save_local_config(url: str, token: str) -> Path:
    """将服务端地址与应用令牌保存至本地 0600 权限配置文件。"""
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    clean_url = str(url or DEFAULT_BASE_URL).strip().rstrip("/")
    clean_token = str(token or "").strip()
    payload = {"url": clean_url, "token": clean_token}
    tmp_path = path.with_suffix(".tmp")
    # 以 0600 原子创建，避免明文令牌暴露给同机其他用户
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    os.replace(str(tmp_path), str(path))
    os.chmod(str(path), 0o600)
    return path


def clear_local_config() -> bool:
    path = get_config_path()
    if path.exists():
        path.unlink()
        return True
    return False


def resolve_connection(
    base_url: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, str]:
    """按优先级解析实际生效的 Pan-Relay 服务地址与授权令牌。"""
    saved = load_local_config()

    env_url = os.environ.get("PAN_RELAY_URL", "").strip()
    env_token = (
        os.environ.get("PAN_RELAY_TOKEN", "").strip()
        or os.environ.get("PAN_RELAY_API_KEY", "").strip()
    )

    effective_url = (base_url or env_url or saved.get("url") or DEFAULT_BASE_URL).strip().rstrip("/")
    if token is not None and str(token).strip() != "":
        effective_token = str(token).strip()
        token_source = "arg"
    elif env_token:
        effective_token = env_token
        token_source = "env"
    elif saved.get("token"):
        effective_token = saved["token"]
        token_source = "config"
    else:
        effective_token = ""
        token_source = "none"

    return {
        "url": effective_url,
        "token": effective_token,
        "token_source": token_source,
    }


class PanRelayClient:
    """Pan-Relay REST v1 客户端。"""

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: int = 60,
        session: Optional[requests.Session] = None,
    ) -> None:
        conn = resolve_connection(base_url=base_url, token=token)
        self.base_url = conn["url"]
        self.token = conn["token"]
        self.token_source = conn["token_source"]
        self.timeout = int(timeout)
        self.session = session or requests.Session()

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.request(
                method=method,
                url=url,
                params=params,
                json=json_body,
                headers=self._headers(),
                timeout=timeout or self.timeout,
            )
        except requests.RequestException as exc:
            raise PanRelayAPIError(0, f"无法连接 Pan-Relay 服务 ({self.base_url}): {exc}") from exc

        try:
            payload = resp.json()
        except ValueError:
            payload = {"success": False, "message": resp.text[:300]}

        if resp.status_code >= 400 or (isinstance(payload, dict) and payload.get("success") is False):
            msg = ""
            if isinstance(payload, dict):
                msg = str(payload.get("message") or payload.get("error") or "")
            if not msg:
                msg = f"HTTP {resp.status_code}"
            raise PanRelayAPIError(resp.status_code, msg, payload if isinstance(payload, dict) else {})

        return payload if isinstance(payload, dict) else {"success": True, "data": payload}

    # ==================== 公开与鉴权接口 ====================

    def status(self) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/status")

    def auth_me(self) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/auth/me")

    # ==================== 搜索与验链（search） ====================

    def search(
        self,
        keyword: str,
        *,
        scope: Optional[str] = None,
        cloud_name: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"keyword": keyword, "limit": int(limit)}
        if scope:
            params["scope"] = scope
        if cloud_name:
            params["cloud_name"] = cloud_name
        return self._request("GET", "/api/v1/search", params=params, timeout=120)

    def check_link(
        self,
        url: str,
        *,
        password: Optional[str] = None,
        disk_type: Optional[str] = None,
        refresh: bool = False,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"url": url, "refresh": bool(refresh)}
        if password:
            body["password"] = password
        if disk_type:
            body["disk_type"] = disk_type
        return self._request("POST", "/api/v1/link/check", json_body=body)

    def check_links(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        return self._request("POST", "/api/v1/link/check", json_body={"items": items})

    # ==================== 动态换链（transfer）与持久化入库（admin） ====================

    def transfer(
        self,
        url: str,
        *,
        title: str = "未命名资源",
        netdisk_name: str = "",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"url": url, "title": title}
        if netdisk_name:
            body["netdisk_name"] = netdisk_name
        return self._request("POST", "/api/v1/transfer", json_body=body, timeout=120)

    def save(
        self,
        url: str,
        *,
        title: str,
        cloud_name: str = "",
        password: Optional[str] = None,
        size_bytes: int = 0,
        remark: str = "",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "url": url,
            "title": title,
            "size_bytes": int(size_bytes or 0),
        }
        if cloud_name:
            body["cloud_name"] = cloud_name
        if password:
            body["password"] = password
        if remark:
            body["remark"] = remark
        return self._request("POST", "/api/v1/save", json_body=body, timeout=180)

    # ==================== 资源与转化统计（metrics / admin） ====================

    def list_resources(
        self,
        *,
        search: str = "",
        cloud_name: str = "",
        sort_by: str = "",
        order: str = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"page": int(page), "page_size": int(page_size)}
        if search:
            params["search"] = search
        if cloud_name:
            params["cloud_name"] = cloud_name
        if sort_by:
            params["sort_by"] = sort_by
            params["order"] = order
        return self._request("GET", "/api/v1/resources", params=params)

    def metrics_summary(self, *, days: int = 7, limit: int = 10) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/metrics", params={"days": int(days), "limit": int(limit)})

    def metrics_history(self, resource_id: int, *, limit: int = 60) -> Dict[str, Any]:
        return self._request(
            "GET", f"/api/v1/resources/{int(resource_id)}/metrics", params={"limit": int(limit)}
        )

    def metrics_sync(
        self,
        *,
        account_id: Optional[int] = None,
        force: bool = False,
        limit: int = 200,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"force": bool(force), "limit": int(limit)}
        if account_id is not None:
            body["account_id"] = int(account_id)
        return self._request("POST", "/api/v1/metrics/sync", json_body=body, timeout=120)

    def list_accounts(self, *, cloud_name: str = "", account_role: str = "") -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        if cloud_name:
            params["cloud_name"] = cloud_name
        if account_role:
            params["account_role"] = account_role
        return self._request("GET", "/api/v1/accounts", params=params or None)

    def create_account(
        self,
        cloud_name: str,
        credential: Union[str, Dict[str, Any]],
        *,
        account_name: str = "",
        extra_data: Optional[Union[str, Dict[str, Any]]] = None,
        account_role: str = "transfer",
        is_active: bool = True,
        priority: int = 0,
        weight: int = 10,
        test_now: bool = True,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "cloud_name": cloud_name,
            "credential": credential,
            "account_role": account_role,
            "is_active": bool(is_active),
            "priority": int(priority),
            "weight": max(1, int(weight)),
            "test_now": bool(test_now),
        }
        if account_name:
            body["account_name"] = account_name
        if extra_data is not None:
            body["extra_data"] = extra_data
        return self._request("POST", "/api/v1/accounts", json_body=body, timeout=90)

    def update_account(
        self,
        account_id: int,
        *,
        account_name: Optional[str] = None,
        credential: Optional[Union[str, Dict[str, Any]]] = None,
        extra_data: Optional[Union[str, Dict[str, Any]]] = None,
        account_role: Optional[str] = None,
        is_active: Optional[bool] = None,
        priority: Optional[int] = None,
        weight: Optional[int] = None,
        test_now: Optional[bool] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if account_name is not None:
            body["account_name"] = account_name
        if credential is not None:
            body["credential"] = credential
        if extra_data is not None:
            body["extra_data"] = extra_data
        if account_role is not None:
            body["account_role"] = account_role
        if is_active is not None:
            body["is_active"] = bool(is_active)
        if priority is not None:
            body["priority"] = int(priority)
        if weight is not None:
            body["weight"] = max(1, int(weight))
        if test_now is not None:
            body["test_now"] = bool(test_now)
        return self._request("PUT", f"/api/v1/accounts/{int(account_id)}", json_body=body, timeout=90)

    def test_account(self, account_id: int) -> Dict[str, Any]:
        return self._request("POST", f"/api/v1/accounts/{int(account_id)}/test", timeout=90)

    def keepalive_accounts(self) -> Dict[str, Any]:
        return self._request("POST", "/api/v1/accounts/keepalive", timeout=180)

    def delete_account(self, account_id: int) -> Dict[str, Any]:
        return self._request("DELETE", f"/api/v1/accounts/{int(account_id)}", timeout=60)

    # ==================== 删除资源与物理网盘文件（admin） ====================

    def delete_resource(
        self,
        resource_id: int,
        *,
        delete_netdisk_file: bool = False,
        force_delete_record: bool = False,
    ) -> Dict[str, Any]:
        params = {
            "delete_netdisk_file": "true" if delete_netdisk_file else "false",
            "force_delete_record": "true" if force_delete_record else "false",
        }
        return self._request(
            "DELETE",
            f"/api/v1/resources/{int(resource_id)}",
            params=params,
            timeout=120,
        )

    def delete_netdisk_file(
        self,
        cloud_name: str,
        file_id: Union[str, List[str]],
        *,
        account_id: Optional[int] = None,
        share_url: str = "",
        clean_db_record: bool = True,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "cloud_name": cloud_name,
            "file_id": file_id,
            "clean_db_record": bool(clean_db_record),
        }
        if account_id is not None:
            body["account_id"] = int(account_id)
        if share_url:
            body["share_url"] = share_url
        return self._request("POST", "/api/v1/netdisk/delete", json_body=body, timeout=120)

    # ==================== 广告文件净化与自定义引流配置（admin） ====================

    def get_ad_filter_config(self) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/ad-filter-config")

    def update_ad_filter_config(
        self,
        *,
        enabled: Optional[bool] = None,
        keywords: Optional[Union[List[str], str]] = None,
        add_keywords: Optional[Union[List[str], str]] = None,
        remove_keywords: Optional[Union[List[str], str]] = None,
        title_filter_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if enabled is not None:
            body["enabled"] = bool(enabled)
        if keywords is not None:
            body["keywords"] = keywords
        if add_keywords is not None:
            body["add_keywords"] = add_keywords
        if remove_keywords is not None:
            body["remove_keywords"] = remove_keywords
        if title_filter_mode is not None:
            body["title_filter_mode"] = str(title_filter_mode).strip()
        return self._request("PUT", "/api/v1/ad-filter-config", json_body=body)

    def get_custom_ad_config(self) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/custom-ad-injection-config")

    def update_custom_ad_config(
        self,
        *,
        enabled: Optional[bool] = None,
        ad_share_urls: Optional[Dict[str, str]] = None,
        cloud_name: str = "",
        ad_share_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if enabled is not None:
            body["enabled"] = bool(enabled)
        if ad_share_urls is not None:
            body["ad_share_urls"] = dict(ad_share_urls)
        if cloud_name:
            body["cloud_name"] = cloud_name.strip()
            body["ad_share_url"] = "" if ad_share_url is None else str(ad_share_url).strip()
        return self._request("PUT", "/api/v1/custom-ad-injection-config", json_body=body)

    # ==================== 引流素材包与小号一键发布（admin） ====================

    def list_ad_packages(self) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/ad-packages")

    def save_ad_package_text(self, package_id: int, filename: str, content: str) -> Dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/ad-packages/{int(package_id)}/files/text",
            json_body={"filename": filename, "content": content},
        )

    def publish_ad_package(
        self,
        package_id: int,
        *,
        clouds: Optional[Union[List[str], str]] = None,
        account_id: Optional[int] = None,
        auto_apply: bool = True,
        enable_injection: bool = False,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "auto_apply": bool(auto_apply),
            "enable_injection": bool(enable_injection),
        }
        if clouds is not None:
            body["clouds"] = clouds
        if account_id is not None:
            body["account_id"] = int(account_id)
        return self._request(
            "POST",
            f"/api/v1/ad-packages/{int(package_id)}/publish",
            json_body=body,
            timeout=180,
        )

    def manage_ad_package(
        self,
        action: str,
        *,
        package_id: Optional[int] = None,
        name: str = "",
        description: str = "",
        is_default: bool = False,
        rel_dir: str = "",
        folder_name: str = "",
        rel_path: str = "",
        new_name: str = "",
        rel_paths: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"action": str(action).strip()}
        if package_id is not None:
            body["package_id"] = int(package_id)
        if name:
            body["name"] = name
        if description:
            body["description"] = description
        if is_default:
            body["is_default"] = True
        if rel_dir:
            body["rel_dir"] = rel_dir
        if folder_name:
            body["folder_name"] = folder_name
        if rel_path:
            body["rel_path"] = rel_path
        if new_name:
            body["new_name"] = new_name
        if rel_paths is not None:
            body["rel_paths"] = list(rel_paths)
        return self._request("POST", "/api/v1/ad-packages/manage", json_body=body)

    # ==================== 纯网盘底层原子操作（admin） ====================

    def inspect_share(
        self,
        url: str,
        *,
        password: str = "",
        cloud_name: str = "",
        account_id: Optional[int] = None,
        max_depth: int = 2,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"url": url, "max_depth": int(max_depth or 2)}
        if password:
            body["password"] = password
        if cloud_name:
            body["cloud_name"] = cloud_name
        if account_id is not None:
            body["account_id"] = int(account_id)
        return self._request("POST", "/api/v1/netdisk/inspect-share", json_body=body, timeout=60)

    def list_netdisk_dir(
        self,
        *,
        cloud_name: str = "",
        account_id: Optional[int] = None,
        dir_path: str = "",
        resource_id: Optional[int] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"limit": int(limit or 100)}
        if cloud_name:
            params["cloud_name"] = cloud_name
        if account_id is not None:
            params["account_id"] = int(account_id)
        if dir_path:
            params["dir"] = dir_path
        if resource_id is not None:
            params["resource_id"] = int(resource_id)
        return self._request("GET", "/api/v1/netdisk/files", params=params, timeout=60)

    def transfer_share_items(
        self,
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
        body: Dict[str, Any] = {"url": url, "to_dir": to_dir}
        if cloud_name:
            body["cloud_name"] = cloud_name
        if account_id is not None:
            body["account_id"] = int(account_id)
        if password:
            body["password"] = password
        if file_ids is not None:
            body["file_ids"] = list(file_ids)
        if source_dir:
            body["source_dir"] = source_dir
        if exclude_keywords is not None:
            body["exclude_keywords"] = list(exclude_keywords)
        return self._request("POST", "/api/v1/netdisk/transfer-items", json_body=body, timeout=180)

    def netdisk_file_op(
        self,
        action: str,
        *,
        cloud_name: str = "",
        account_id: Optional[int] = None,
        target: Optional[Union[str, List[str]]] = None,
        dest_dir: str = "",
        new_name: str = "",
        dir_name: str = "",
        parent_dir: str = "",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"action": str(action).strip()}
        if cloud_name:
            body["cloud_name"] = cloud_name
        if account_id is not None:
            body["account_id"] = int(account_id)
        if target is not None:
            body["target"] = target
        if dest_dir:
            body["dest_dir"] = dest_dir
        if new_name:
            body["new_name"] = new_name
        if dir_name:
            body["dir_name"] = dir_name
        if parent_dir:
            body["parent_dir"] = parent_dir
        return self._request("POST", "/api/v1/netdisk/file-op", json_body=body, timeout=120)

    def create_netdisk_share(
        self,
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
        body: Dict[str, Any] = {
            "file_ids": list(file_ids),
            "save_as_resource": bool(save_as_resource),
            "apply_as_ad_source": bool(apply_as_ad_source),
            "enable_injection": bool(enable_injection),
            "abort_if_flagged": bool(abort_if_flagged),
        }
        if cloud_name:
            body["cloud_name"] = cloud_name
        if account_id is not None:
            body["account_id"] = int(account_id)
        if title:
            body["title"] = title
        if update_resource_id is not None:
            body["update_resource_id"] = int(update_resource_id)
        if remark:
            body["remark"] = remark
        return self._request("POST", "/api/v1/netdisk/share", json_body=body, timeout=120)

    def get_netdisk_download_link(
        self,
        target: str,
        *,
        cloud_name: str = "",
        account_id: Optional[int] = None,
        prefer_http: bool = True,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "target": str(target).strip(),
            "prefer_http": bool(prefer_http),
        }
        if cloud_name:
            body["cloud_name"] = cloud_name
        if account_id is not None:
            body["account_id"] = int(account_id)
        return self._request("POST", "/api/v1/netdisk/download-link", json_body=body, timeout=60)

    def repack_netdisk_file(
        self,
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
        quarantine_dir: str = "/__AY_待清理隔离区",
        dzip_container: str = "7z",
        max_size_mb: Optional[int] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "target": str(target).strip(),
            "archive_format": str(archive_format or "dzip").strip(),
            "password": str(password) if password is not None else "",
            "delete_source": bool(delete_source),
            "quarantine_on_delete_risk": bool(quarantine_on_delete_risk),
            "dzip_container": str(dzip_container or "7z").strip(),
        }
        if cloud_name:
            body["cloud_name"] = cloud_name
        if account_id is not None:
            body["account_id"] = int(account_id)
        if output_name:
            body["output_name"] = output_name
        if inner_name:
            body["inner_name"] = inner_name
        if dest_dir:
            body["dest_dir"] = dest_dir
        if quarantine_dir:
            body["quarantine_dir"] = quarantine_dir
        if max_size_mb is not None:
            body["max_size_mb"] = int(max_size_mb)
        return self._request("POST", "/api/v1/netdisk/repack", json_body=body, timeout=300)
