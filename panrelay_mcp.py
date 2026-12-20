#!/usr/bin/env python3
"""Pan-Relay 官方 MCP Server（基于 mcp 2.x MCPServer，复用 PanRelayClient）。

支持双传输模式与安全多用户授权：
1. 本地 stdio 模式（默认）：使用 PAN_RELAY_URL + PAN_RELAY_TOKEN（或 ~/.config/panrelay/config.json）
   与 Pan-Relay 后端通信，适合本机 Antigravity / Claude Code / Cursor / Codex 零端口直连。
2. 远程 Streamable HTTP 模式（--transport streamable-http --host ... --port 5005）：
   每次工具调用从 HTTP 请求头提取调用方自己的 Authorization: Bearer <token> 或 X-API-Key
   并透传给 Pan-Relay 后端，实现单端点多用户分级授权、独立限流与随时吊销；
   HTTP 模式下默认禁止回退到本机默认令牌，防止未认证访问借用站长权限。
"""

from __future__ import annotations

import argparse
import os
from typing import Any, Dict, Optional

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from panrelay_client import DEFAULT_BASE_URL, PanRelayAPIError, PanRelayClient, resolve_connection

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
WRITE_SAFE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
SYNC_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
DESTRUCTIVE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)


def extract_bearer_from_headers(headers: Optional[Any]) -> str:
    """从 HTTP 请求头提取调用方传入的 Bearer Token 或 X-API-Key（大小写不敏感）。"""
    if not headers:
        return ""
    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    api_key = lowered.get("x-api-key", "")
    if api_key:
        return api_key
    auth = lowered.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return auth.strip()


def build_mcp_server(
    *,
    base_url: Optional[str] = None,
    default_token: Optional[str] = None,
    require_request_token: bool = False,
) -> MCPServer:
    """构建配置完成的 Pan-Relay MCPServer 实例（便于单测与 CLI 启动复用）。"""
    resolved = resolve_connection(base_url=base_url, token=default_token)
    effective_base_url = resolved["url"] or DEFAULT_BASE_URL
    fallback_token = "" if require_request_token else resolved["token"]

    mcp = MCPServer(
        name="pan-relay",
        title="Pan-Relay Netdisk Relay & Analytics",
        description="通用网盘资源搜索、链接验活、转存换链与分享转化数据分析服务",
        instructions=(
            "通过 Pan-Relay REST API 搜索网盘资源、校验链接有效性、转存生成专属分享链接、查询分享转化数据，"
            "以及在具备 admin 权限时管理/删除资源库记录和网盘物理文件。"
            "调用删除类工具（pan_delete_resource / pan_delete_netdisk_file）前请先向用户确认目标与是否同步删除网盘物理文件。"
            "若接口返回 HTTP 401/403，请提示用户在 Pan-Relay 后台检查应用令牌是否有效及是否勾选了对应权限范围"
            "（search / transfer / metrics / admin）。"
        ),
        version="1.0.0",
    )

    def _client_for(ctx: Optional[Context], allow_anonymous: bool = False) -> PanRelayClient:
        header_token = extract_bearer_from_headers(ctx.headers if ctx is not None else None)
        if require_request_token:
            token = header_token
            if not token and not allow_anonymous:
                raise PanRelayAPIError(
                    401,
                    "远程 MCP 请求缺少授权头（请在请求头传入 Authorization: Bearer pr_xxx 或 X-API-Key）",
                )
        else:
            token = header_token or fallback_token
        return PanRelayClient(base_url=effective_base_url, token=token)

    def _run_tool(fn) -> Dict[str, Any]:
        try:
            return fn()
        except PanRelayAPIError as exc:
            err_body: Dict[str, Any] = {
                "success": False,
                "status_code": exc.status_code,
                "message": exc.message,
            }
            if isinstance(exc.payload, dict) and exc.payload.get("data") is not None:
                err_body["data"] = exc.payload.get("data")
            return err_body

    @mcp.tool(
        name="pan_status",
        title="查看 Pan-Relay 服务状态与当前授权权限",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_status(ctx: Context) -> Dict[str, Any]:
        """检查 Pan-Relay 服务健康状态、API 配置以及当前令牌所具备的权限范围（scopes）。"""
        def _call():
            client = _client_for(ctx, allow_anonymous=True)
            status_data = client.status()
            auth_info: Dict[str, Any] = {"authenticated": False, "scopes": []}
            if client.token:
                try:
                    me = client.auth_me().get("data") or {}
                    auth_info = {"authenticated": True, **me}
                except PanRelayAPIError as exc:
                    auth_info = {"authenticated": False, "error": exc.message, "status_code": exc.status_code}
            return {"success": True, "service_status": status_data, "auth": auth_info}

        return _run_tool(_call)

    @mcp.tool(
        name="pan_search_resources",
        title="搜索网盘资源",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_search_resources(
        keyword: str,
        scope: str = "all",
        cloud_name: str = "",
        limit: int = 20,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """搜索全网聚合或自有资源库中的网盘资源。

        Args:
            keyword: 搜索关键词（至少 2 个字符）。
            scope: 搜索范围，"all" 为全网聚合，"own" 仅搜自有资源库。
            cloud_name: 可选限定网盘（如 百度网盘、迅雷网盘、夸克网盘、阿里云盘）。
            limit: 返回条数上限（1-100）。
        """
        safe_limit = max(1, min(int(limit or 20), 100))
        safe_scope = scope if scope in ("all", "own") else "all"
        return _run_tool(
            lambda: _client_for(ctx, allow_anonymous=not require_request_token).search(
                keyword,
                scope=safe_scope,
                cloud_name=cloud_name.strip() or None,
                limit=safe_limit,
            )
        )

    @mcp.tool(
        name="pan_check_link",
        title="检测网盘分享链接有效性",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_check_link(
        url: str,
        password: str = "",
        refresh: bool = False,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """检测指定网盘分享链接是否仍可访问（需要 search 权限）。

        Args:
            url: 网盘分享链接。
            password: 可选提取码。
            refresh: 是否强制绕过缓存重新检测。
        """
        return _run_tool(
            lambda: _client_for(ctx).check_link(
                url, password=password.strip() or None, refresh=bool(refresh)
            )
        )

    @mcp.tool(
        name="pan_transfer_and_save",
        title="转存并生成站长专属网盘分享链接",
        annotations=WRITE_SAFE_ANNOTATIONS,
    )
    def pan_transfer_and_save(
        url: str,
        title: str,
        cloud_name: str = "",
        password: str = "",
        permanent: bool = False,
        size_bytes: int = 0,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """将外部网盘分享链接转存到自有网盘并生成专属分享链接。

        Args:
            url: 外部网盘分享链接。
            title: 资源名称/入库标题。
            cloud_name: 可选网盘名称（留空则自动按链接识别）。
            password: 可选提取码（仅 permanent=True 时透传）。
            permanent: False 为动态换链（需要 transfer 权限，受过期清理策略管理）；
                       True 为持久化入库（需要 admin 权限，不进短期清理队列）。
            size_bytes: 可选已知资源字节数（用于容量校验）。
        """
        if permanent:
            return _run_tool(
                lambda: _client_for(ctx).save(
                    url,
                    title=title,
                    cloud_name=cloud_name.strip(),
                    password=password.strip() or None,
                    size_bytes=int(size_bytes or 0),
                )
            )
        return _run_tool(
            lambda: _client_for(ctx).transfer(
                url, title=title, netdisk_name=cloud_name.strip()
            )
        )

    @mcp.tool(
        name="pan_list_resources",
        title="查询自有资源库列表与转化数据",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_list_resources(
        search: str = "",
        cloud_name: str = "",
        sort_by: str = "view_count",
        order: str = "desc",
        page: int = 1,
        page_size: int = 20,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """检索已入库的自有网盘资源及最新浏览/转存/下载统计（需要 metrics 权限）。"""
        return _run_tool(
            lambda: _client_for(ctx).list_resources(
                search=search.strip(),
                cloud_name=cloud_name.strip(),
                sort_by=sort_by.strip(),
                order=order if order in ("asc", "desc") else "desc",
                page=max(1, int(page or 1)),
                page_size=max(1, min(int(page_size or 20), 100)),
            )
        )

    @mcp.tool(
        name="pan_get_metrics_summary",
        title="获取分享转化总览与热门排行",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_get_metrics_summary(
        days: int = 7,
        limit: int = 10,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """获取全库分享链接的浏览/转存/下载总览、今日与周期增量、分网盘汇总和 Top 排行（需要 metrics 权限）。"""
        valid_days = days if days in (0, 1, 7, 30, 90, 180) else 7
        return _run_tool(
            lambda: _client_for(ctx).metrics_summary(
                days=valid_days, limit=max(1, min(int(limit or 10), 50))
            )
        )

    @mcp.tool(
        name="pan_get_resource_metrics",
        title="获取单条资源的历史转化趋势",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_get_resource_metrics(
        resource_id: int,
        limit: int = 30,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """查看指定 resource_id 的实时转化指标与历史快照序列（需要 metrics 权限）。"""
        return _run_tool(
            lambda: _client_for(ctx).metrics_history(
                int(resource_id), limit=max(1, min(int(limit or 30), 200))
            )
        )

    @mcp.tool(
        name="pan_sync_share_metrics",
        title="同步各网盘最新分享转化数据",
        annotations=SYNC_ANNOTATIONS,
    )
    def pan_sync_share_metrics(
        account_id: Optional[int] = None,
        force: bool = False,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """立即触发从百度/迅雷/夸克网盘批量拉取最新分享浏览/转存/下载数据并记录快照（需要 admin 权限）。"""
        return _run_tool(
            lambda: _client_for(ctx).metrics_sync(account_id=account_id, force=bool(force))
        )

    @mcp.tool(
        name="pan_list_accounts",
        title="查看网盘账号池状态与剩余容量",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_list_accounts(
        cloud_name: str = "",
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """查看已配置网盘账号的启用状态、健康状态与剩余空间配额（脱敏，绝不返回凭据；需要 admin 权限）。"""
        return _run_tool(
            lambda: _client_for(ctx).list_accounts(cloud_name=cloud_name.strip())
        )

    @mcp.tool(
        name="pan_delete_resource",
        title="删除自有资源库记录（可选同步删物理网盘）",
        annotations=DESTRUCTIVE_ANNOTATIONS,
    )
    def pan_delete_resource(
        resource_id: int,
        delete_netdisk_file: bool = False,
        force_delete_record: bool = False,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """删除自有资源库中的指定资源记录，并可选同步物理删除网盘中的对应文件/文件夹（需要 admin 权限）。

        Args:
            resource_id: 资源 ID（可先通过 pan_list_resources 查询）。
            delete_netdisk_file: 是否同步调用网盘 API 物理删除文件/文件夹（默认 False 仅删库；
                                 为 True 时会先删网盘再删库，若网盘返回风控/失败默认保留本地记录并返回真实原因）。
            force_delete_record: 当 delete_netdisk_file=True 且网盘物理删除失败时，是否仍强制删除本地记录（默认 False）。
        """
        return _run_tool(
            lambda: _client_for(ctx).delete_resource(
                int(resource_id),
                delete_netdisk_file=bool(delete_netdisk_file),
                force_delete_record=bool(force_delete_record),
            )
        )

    @mcp.tool(
        name="pan_delete_netdisk_file",
        title="直接删除指定网盘中的物理文件或文件夹",
        annotations=DESTRUCTIVE_ANNOTATIONS,
    )
    def pan_delete_netdisk_file(
        cloud_name: str,
        file_id: str,
        account_id: Optional[int] = None,
        share_url: str = "",
        clean_db_record: bool = True,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """直接调用网盘 API 物理删除指定文件或文件夹（需要 admin 权限，适合清理库外或孤儿网盘文件）。

        Args:
            cloud_name: 网盘名称或简称（如 百度网盘、迅雷网盘、夸克网盘、阿里云盘、UC网盘、光鸭云盘、悟空网盘、移动云盘）。
            file_id: 网盘文件/文件夹 ID（百度网盘为完整路径如 /Pan-Relay分享/文件名；多文件可传 JSON 数组字符串）。
            account_id: 可选指定账号池 ID（留空则自动使用该平台首选可用账号）。
            share_url: 可选关联分享链接（若提供会同步清理对应缓存与临时分享）。
            clean_db_record: 删除成功后是否同步清理匹配的本地数据库记录与临时分享（默认 True）。
        """
        return _run_tool(
            lambda: _client_for(ctx).delete_netdisk_file(
                cloud_name=cloud_name.strip(),
                file_id=file_id.strip(),
                account_id=int(account_id) if account_id is not None else None,
                share_url=share_url.strip(),
                clean_db_record=bool(clean_db_record),
            )
        )

    return mcp


def build_transport_security(
    *,
    host: str,
    allowed_hosts_raw: str = "",
    allowed_origins_raw: str = "",
) -> Optional[TransportSecuritySettings]:
    """为反向代理或公网域名场景构建 MCP DNS Rebinding 白名单配置。"""
    extra_hosts = [h.strip() for h in str(allowed_hosts_raw or "").split(",") if h.strip()]
    extra_origins = [o.strip() for o in str(allowed_origins_raw or "").split(",") if o.strip()]
    if not extra_hosts and not extra_origins:
        return None
    base_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    if host and host not in ("0.0.0.0", "127.0.0.1", "localhost", "::"):
        base_hosts.append(f"{host}:*")
        base_hosts.append(host)
    merged_hosts: list[str] = []
    for item in base_hosts + extra_hosts:
        if item not in merged_hosts:
            merged_hosts.append(item)
    base_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    merged_origins: list[str] = []
    for item in base_origins + extra_origins:
        if item not in merged_origins:
            merged_origins.append(item)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=merged_hosts,
        allowed_origins=merged_origins,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Pan-Relay MCP Server (stdio / streamable-http)")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=os.environ.get("PAN_RELAY_MCP_TRANSPORT", "stdio"),
        help="传输模式：本地 Agent 用 stdio，对外远程多用户服务用 streamable-http",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("PAN_RELAY_URL") or None,
        help=f"后端 Pan-Relay 地址（默认 {DEFAULT_BASE_URL}）",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("PAN_RELAY_TOKEN") or None,
        help="默认应用令牌（仅 stdio 模式或显式开启 --allow-default-token 时生效）",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("PAN_RELAY_MCP_HOST", "127.0.0.1"),
        help="streamable-http 监听地址（默认 127.0.0.1）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PAN_RELAY_MCP_PORT", "5005")),
        help="streamable-http 监听端口（默认 5005）",
    )
    parser.add_argument(
        "--path",
        default=os.environ.get("PAN_RELAY_MCP_PATH", "/mcp"),
        help="streamable-http 挂载路径（默认 /mcp）",
    )
    parser.add_argument(
        "--allowed-hosts",
        default=os.environ.get("PAN_RELAY_MCP_ALLOWED_HOSTS", ""),
        help="反向代理/公网域名 Host 白名单，逗号分隔（如 pan.example.com,pan.example.com:*）",
    )
    parser.add_argument(
        "--allowed-origins",
        default=os.environ.get("PAN_RELAY_MCP_ALLOWED_ORIGINS", ""),
        help="允许的 Origin 白名单，逗号分隔（如 https://pan.example.com）",
    )
    parser.add_argument(
        "--allow-default-token",
        action="store_true",
        help="仅调试用：允许 streamable-http 模式在未传请求头时回退使用本机默认令牌",
    )
    args = parser.parse_args()

    is_http = args.transport == "streamable-http"
    server = build_mcp_server(
        base_url=args.url,
        default_token=args.token,
        require_request_token=is_http and not args.allow_default_token,
    )

    if is_http:
        transport_security = build_transport_security(
            host=args.host,
            allowed_hosts_raw=args.allowed_hosts,
            allowed_origins_raw=args.allowed_origins,
        )
        server.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            streamable_http_path=args.path,
            stateless_http=True,
            json_response=True,
            transport_security=transport_security,
        )
    else:
        server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
