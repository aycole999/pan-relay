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

    def list_accounts(self, *, cloud_name: str = "") -> Dict[str, Any]:
        params = {"cloud_name": cloud_name} if cloud_name else None
        return self._request("GET", "/api/v1/accounts", params=params)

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
