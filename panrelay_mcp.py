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
from typing import Any, Dict, List, Optional, Union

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
        title="AY云盘搜 (Pan-Relay) Netdisk Relay & Analytics",
        description="通用网盘资源搜索、链接验活、转存换链、广告净化与引流配置及分享转化数据分析服务",
        instructions=(
            "通过 AY云盘搜（Pan-Relay）REST API 提供完整网盘能力：搜索资源、测活、常规转存与转化统计，"
            "以及在具备 admin 权限时提供纯底层网盘原子操作（透视外部源分享 pan_inspect_share、浏览自有目录 pan_list_netdisk_dir、"
            "按指定子项精准转存 pan_transfer_share_items、建目录/重命名/移动/复制 pan_netdisk_file_op、"
            "获取单文件下载直链 pan_get_download_link、服务端原地加密改包回传 pan_repack_netdisk_file、"
            "创建永久分享 pan_create_netdisk_share、物理删除 pan_delete_netdisk_file / pan_delete_resource）、"
            "账号池维护（pan_list_accounts / pan_manage_account）、"
            "广告过滤与引流配置及本地引流素材包管理，供上层 Agent/Skill 自由编排任意整理与分发流程。"
            "调用删除类工具前请核对目标；在百度网盘如需避免删除风控(errno=132)，推荐优先使用"
            "pan_inspect_share + pan_netdisk_file_op(mkdir) + pan_transfer_share_items 精准转存纯净文件再 pan_create_netdisk_share。"
            "若接口返回 HTTP 401/403，请提示用户在后台检查应用令牌是否有效及是否勾选了对应权限范围"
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
        account_role: str = "",
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """查看已配置网盘账号的启用状态、健康状态、失效原因与剩余空间配额（脱敏，绝不返回凭据；需要 admin 权限）。

        Args:
            cloud_name: 可选，按网盘名称或简称过滤（如 百度网盘、baidu、迅雷网盘、xunlei）。
            account_role: 可选，按账号用途过滤："transfer"（常规转存主号）或 "ad_source"（引流专用小号）。
        """
        return _run_tool(
            lambda: _client_for(ctx).list_accounts(
                cloud_name=cloud_name.strip(),
                account_role=account_role.strip(),
            )
        )

    @mcp.tool(
        name="pan_manage_account",
        title="管理网盘账号池（新增/更新凭证与属性/测活/全量保活/删除）",
        annotations=WRITE_SAFE_ANNOTATIONS,
    )
    def pan_manage_account(
        action: str,
        account_id: Optional[int] = None,
        cloud_name: str = "",
        account_name: Optional[str] = None,
        credential: Optional[Union[str, Dict[str, Any]]] = None,
        extra_data: Optional[Union[str, Dict[str, Any]]] = None,
        account_role: Optional[str] = None,
        is_active: Optional[bool] = None,
        priority: Optional[int] = None,
        weight: Optional[int] = None,
        test_now: Optional[bool] = None,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """管理网盘多账号池（需要 admin 权限；凭证只写不回显、不进日志，更换凭证自动清缓存）。

        Args:
            action: 操作类型：
                    - "create": 新增账号（必填 cloud_name、credential；可选 account_name、account_role、priority、weight、is_active、test_now）
                    - "update": 局部更新账号（必填 account_id；仅传需要修改的字段，换凭证默认同步测活）
                    - "test": 立即测活单个账号并刷新 token/剩余空间（必填 account_id）
                    - "keepalive": 对所有启用中的账号执行全量保活续期与空间刷新
                    - "delete": 删除指定账号（必填 account_id）
            account_id: 目标账号 ID（update / test / delete 时必填，可先通过 pan_list_accounts 获取）。
            cloud_name: 网盘名或简称（create 时必填，如 百度网盘 / 迅雷网盘 / 夸克网盘 / 阿里云盘）。
            account_name: 账号备注名称。
            credential: 账号凭证（Cookie 字符串、refresh_token 或迅雷 JSON 字典；不修改时勿传）。
            extra_data: 可选扩展配置（JSON 字符串或字典）。
            account_role: 账号用途："transfer"（常规转存主号）或 "ad_source"（引流专用小号）。
            is_active: 是否启用该账号。
            priority: 调度优先级（整数，越小越优先）。
            weight: 加权轮询权重（正整数，默认 10）。
            test_now: 是否在写入后立即同步测活（create 默认 True；update 换凭证时默认 True、仅改属性时默认 False）。
        """
        act = str(action or "").strip().lower()

        def _call() -> Dict[str, Any]:
            client = _client_for(ctx)
            if act == "create":
                if not cloud_name.strip() or credential is None:
                    raise PanRelayAPIError(400, "create 操作需要提供 cloud_name 与 credential")
                return client.create_account(
                    cloud_name=cloud_name.strip(),
                    credential=credential,
                    account_name=(account_name or "").strip(),
                    extra_data=extra_data,
                    account_role=(account_role or "transfer").strip(),
                    is_active=True if is_active is None else bool(is_active),
                    priority=0 if priority is None else int(priority),
                    weight=10 if weight is None else int(weight),
                    test_now=True if test_now is None else bool(test_now),
                )
            if act == "update":
                if account_id is None:
                    raise PanRelayAPIError(400, "update 操作需要提供 account_id")
                return client.update_account(
                    int(account_id),
                    account_name=account_name.strip() if isinstance(account_name, str) else account_name,
                    credential=credential,
                    extra_data=extra_data,
                    account_role=account_role.strip() if isinstance(account_role, str) else account_role,
                    is_active=is_active,
                    priority=int(priority) if priority is not None else None,
                    weight=int(weight) if weight is not None else None,
                    test_now=test_now,
                )
            if act == "test":
                if account_id is None:
                    raise PanRelayAPIError(400, "test 操作需要提供 account_id")
                return client.test_account(int(account_id))
            if act == "keepalive":
                return client.keepalive_accounts()
            if act == "delete":
                if account_id is None:
                    raise PanRelayAPIError(400, "delete 操作需要提供 account_id")
                return client.delete_account(int(account_id))
            raise PanRelayAPIError(400, f"不支持的 action='{act}'，仅支持 create / update / test / keepalive / delete")

        return _run_tool(_call)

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

    @mcp.tool(
        name="pan_get_ad_filter_config",
        title="查看转存广告文件净化配置",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_get_ad_filter_config(ctx: Context = None) -> Dict[str, Any]:  # type: ignore[assignment]
        """查看当前转存广告文件净化的开关状态、过滤关键词列表与标题匹配模式（需要 admin 权限）。"""
        return _run_tool(lambda: _client_for(ctx).get_ad_filter_config())

    @mcp.tool(
        name="pan_update_ad_filter_config",
        title="修改转存广告文件净化配置",
        annotations=SYNC_ANNOTATIONS,
    )
    def pan_update_ad_filter_config(
        enabled: Optional[bool] = None,
        keywords: Optional[List[str]] = None,
        add_keywords: Optional[List[str]] = None,
        remove_keywords: Optional[List[str]] = None,
        title_filter_mode: Optional[str] = None,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """更新转存广告文件净化配置，未传入的字段保持原值（需要 admin 权限）。

        Args:
            enabled: 可选，开启(True)或关闭(False)转存广告文件净化。
            keywords: 可选，全量替换广告关键词列表（建议仅需整体重置时传入）。
            add_keywords: 可选，增量新增的广告关键词列表（不会覆盖已有关键词）。
            remove_keywords: 可选，增量移除的广告关键词列表。
            title_filter_mode: 可选，标题过滤模式（strict / loose / off）。
        """
        return _run_tool(
            lambda: _client_for(ctx).update_ad_filter_config(
                enabled=enabled,
                keywords=keywords,
                add_keywords=add_keywords,
                remove_keywords=remove_keywords,
                title_filter_mode=title_filter_mode,
            )
        )

    @mcp.tool(
        name="pan_get_custom_ad_config",
        title="查看自定义引流广告植入配置",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_get_custom_ad_config(ctx: Context = None) -> Dict[str, Any]:  # type: ignore[assignment]
        """查看自定义引流广告植入总开关及各网盘（百度/迅雷/夸克/阿里/UC/移动/光鸭/悟空）的引流分享链接（需要 admin 权限）。"""
        return _run_tool(lambda: _client_for(ctx).get_custom_ad_config())

    @mcp.tool(
        name="pan_update_custom_ad_config",
        title="修改自定义引流广告植入配置",
        annotations=SYNC_ANNOTATIONS,
    )
    def pan_update_custom_ad_config(
        enabled: Optional[bool] = None,
        cloud_name: str = "",
        ad_share_url: Optional[str] = None,
        ad_share_urls: Optional[Dict[str, str]] = None,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """更新自定义引流广告植入开关或各网盘的引流素材永久分享链接，支持按单网盘局部更新（需要 admin 权限）。

        Args:
            enabled: 可选，开启(True)或关闭(False)自定义引流广告植入总开关。
            cloud_name: 可选，快捷更新单个网盘的标识或中文名（如 baidu / 百度网盘 / xunlei / 迅雷网盘 / quark / aliyun）。
            ad_share_url: 搭配 cloud_name 使用的引流文件永久分享链接（传空字符串 "" 表示清空该网盘配置；百度/迅雷建议使用小号永久分享链接）。
            ad_share_urls: 可选，按网盘字典局部更新多个网盘的引流链接，如 {"baidu": "https://...", "xunlei": "https://..."}；未包含的网盘保持不变。
        """
        return _run_tool(
            lambda: _client_for(ctx).update_custom_ad_config(
                enabled=enabled,
                ad_share_urls=ad_share_urls,
                cloud_name=cloud_name.strip(),
                ad_share_url=ad_share_url,
            )
        )

    @mcp.tool(
        name="pan_list_ad_packages",
        title="查看本地引流素材包与引流小号状态",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_list_ad_packages(ctx: Context = None) -> Dict[str, Any]:  # type: ignore[assignment]
        """查看所有本地引流素材包、包内文件清单、风控/关键词自检结果、引流专用小号就绪情况及发布历史（需要 admin 权限）。"""
        return _run_tool(lambda: _client_for(ctx).list_ad_packages())

    @mcp.tool(
        name="pan_save_ad_package_text",
        title="编辑或新建引流素材包内的说明文本",
        annotations=SYNC_ANNOTATIONS,
    )
    def pan_save_ad_package_text(
        package_id: int,
        filename: str,
        content: str,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """在指定引流素材包中新建或覆盖 .txt/.md 说明文件，支持 {site_name} 与 {site_url} 占位符（需要 admin 权限）。"""
        return _run_tool(
            lambda: _client_for(ctx).save_ad_package_text(
                int(package_id), filename.strip(), content
            )
        )

    @mcp.tool(
        name="pan_publish_ad_package",
        title="用引流小号一键上传发布引流包并生成永久链接",
        annotations=WRITE_SAFE_ANNOTATIONS,
    )
    def pan_publish_ad_package(
        package_id: int,
        clouds: Optional[List[str]] = None,
        account_id: Optional[int] = None,
        auto_apply: bool = True,
        enable_injection: bool = False,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """使用对应网盘的引流专用小号，自动新建版本目录上传素材包内全部文件、生成永久分享链接并自动回填配置（需要 admin 权限）。

        Args:
            package_id: 引流包 ID（可先通过 pan_list_ad_packages 获取）。
            clouds: 发布目标网盘列表，如 ["baidu"]、["xunlei"] 或 ["baidu", "xunlei"]（默认全部支持网盘）。
            account_id: 可选，仅发布单个网盘时指定具体引流小号 ID。
            auto_apply: 发布成功后是否自动回填到 custom_ad_injection_config（默认 True）。
            enable_injection: 发布成功后是否顺带开启自定义引流植入总开关（默认 False）。
        """
        return _run_tool(
            lambda: _client_for(ctx).publish_ad_package(
                int(package_id),
                clouds=clouds,
                account_id=int(account_id) if account_id is not None else None,
                auto_apply=bool(auto_apply),
                enable_injection=bool(enable_injection),
            )
        )

    @mcp.tool(
        name="pan_manage_ad_package",
        title="完整管理本地引流素材包（建包/读文本/建子目录/重命名/删除）",
        annotations=WRITE_SAFE_ANNOTATIONS,
    )
    def pan_manage_ad_package(
        action: str,
        package_id: Optional[int] = None,
        name: str = "",
        description: str = "",
        is_default: bool = False,
        rel_dir: str = "",
        folder_name: str = "",
        rel_path: str = "",
        new_name: str = "",
        rel_paths: Optional[List[str]] = None,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """管理本地引流素材包结构与文件（需要 admin 权限）。

        Args:
            action: 操作类型：
                    - "create_package": 新建素材包（传 name、description、is_default）
                    - "read_text": 读取包内 .txt/.md 文件内容（传 package_id、rel_path）
                    - "mkdir": 在包内新建子目录（传 package_id、rel_dir、folder_name）
                    - "rename": 重命名包内文件或子目录（传 package_id、rel_path、new_name）
                    - "delete_entries": 删除包内文件或子目录（传 package_id、rel_paths 或 rel_path）
        """
        return _run_tool(
            lambda: _client_for(ctx).manage_ad_package(
                action=action.strip(),
                package_id=int(package_id) if package_id is not None else None,
                name=name.strip(),
                description=description.strip(),
                is_default=bool(is_default),
                rel_dir=rel_dir.strip(),
                folder_name=folder_name.strip(),
                rel_path=rel_path.strip(),
                new_name=new_name.strip(),
                rel_paths=rel_paths,
            )
        )

    @mcp.tool(
        name="pan_inspect_share",
        title="透视外部网盘分享链接的文件与子目录树",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_inspect_share(
        url: str,
        password: str = "",
        cloud_name: str = "",
        account_id: Optional[int] = None,
        max_depth: int = 2,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """在不转存的前提下透视外部百度/迅雷分享链接的完整文件与子目录树，返回各文件 ID/路径、大小与静态广告词命中标记（需要 admin 权限）。

        Args:
            url: 外部网盘分享链接（可含提取码）。
            password: 可选提取码。
            cloud_name: 可选指定网盘名（留空自动按链接识别）。
            account_id: 可选指定查询所用账号 ID。
            max_depth: 子目录展开深度（1-3，默认 2）。
        """
        return _run_tool(
            lambda: _client_for(ctx).inspect_share(
                url.strip(),
                password=password.strip(),
                cloud_name=cloud_name.strip(),
                account_id=int(account_id) if account_id is not None else None,
                max_depth=max(1, min(int(max_depth or 2), 3)),
            )
        )

    @mcp.tool(
        name="pan_list_netdisk_dir",
        title="浏览自有网盘（主号或小号）指定目录的文件列表",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_list_netdisk_dir(
        cloud_name: str = "",
        account_id: Optional[int] = None,
        dir_path: str = "",
        resource_id: Optional[int] = None,
        limit: int = 100,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """实时列出自有网盘账号（主转存号或引流小号）指定目录下的文件与子目录（迅雷含 with_audit 审核标记，百度含 black_tag 标记，支持传 resource_id 快捷定位；需要 admin 权限）。

        Args:
            cloud_name: 网盘名或简称（如 百度网盘、迅雷网盘）。
            account_id: 可选账号 ID（可指定主号或引流专用小号）。
            dir_path: 目标目录路径（百度如 /Pan-Relay分享）或目录 ID（迅雷，留空表示根目录）。
            resource_id: 可选，直接按库内资源 ID 自动定位其账号与转存目录。
            limit: 返回条数上限（1-200，默认 100）。
        """
        return _run_tool(
            lambda: _client_for(ctx).list_netdisk_dir(
                cloud_name=cloud_name.strip(),
                account_id=int(account_id) if account_id is not None else None,
                dir_path=dir_path.strip(),
                resource_id=int(resource_id) if resource_id is not None else None,
                limit=max(1, min(int(limit or 100), 200)),
            )
        )

    @mcp.tool(
        name="pan_transfer_share_items",
        title="将外部分享中的指定文件或子目录精准转存到目标目录",
        annotations=WRITE_SAFE_ANNOTATIONS,
    )
    def pan_transfer_share_items(
        url: str,
        to_dir: str = "",
        cloud_name: str = "",
        account_id: Optional[int] = None,
        password: str = "",
        file_ids: Optional[List[str]] = None,
        source_dir: str = "",
        exclude_keywords: Optional[List[str]] = None,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """纯原子精准转存：将外部百度/迅雷分享中的全部或指定 file_ids（可跳过 exclude_keywords）转存到自有网盘目标目录 to_dir，不自动生成分享或改写结构（需要 admin 权限）。

        Args:
            url: 外部网盘分享链接（资源源链接或引流小号永久链接均可）。
            to_dir: 自有网盘目标目录路径（百度如 /Pan-Relay分享/资源目录）或目标目录 ID（迅雷）。
            cloud_name: 可选网盘名（留空自动识别）。
            account_id: 可选指定接收转存的账号 ID。
            password: 可选提取码。
            file_ids: 可选，精准指定只转存哪些源文件 ID（配合 pan_inspect_share 获取）。
            source_dir: 可选，当未传 file_ids 时指定要列出并转存的源分享子目录路径（百度）或子目录 ID（迅雷）。
            exclude_keywords: 可选，本次转存临时排除的文件名关键词列表（如 AI 识别出的同行谐音广告名）。
        """
        return _run_tool(
            lambda: _client_for(ctx).transfer_share_items(
                url.strip(),
                to_dir=to_dir.strip(),
                cloud_name=cloud_name.strip(),
                account_id=int(account_id) if account_id is not None else None,
                password=password.strip(),
                file_ids=file_ids,
                source_dir=source_dir.strip(),
                exclude_keywords=exclude_keywords,
            )
        )

    @mcp.tool(
        name="pan_netdisk_file_op",
        title="对自有网盘执行文件与目录操作（新建/重命名/移动/复制）",
        annotations=WRITE_SAFE_ANNOTATIONS,
    )
    def pan_netdisk_file_op(
        action: str,
        cloud_name: str = "",
        account_id: Optional[int] = None,
        target: Optional[Any] = None,
        dest_dir: str = "",
        new_name: str = "",
        dir_name: str = "",
        parent_dir: str = "",
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """对自有网盘（百度/迅雷，主号或小号）执行纯原子文件与目录管理操作（需要 admin 权限）。

        Args:
            action: 操作类型："mkdir"（新建文件夹）、"rename"（重命名）、"move"（移动）、"copy"（同盘复制）。
            cloud_name: 网盘名或简称（如 百度网盘、迅雷网盘）。
            account_id: 可选指定账号 ID。
            target: rename/move/copy 的源文件或目录（百度传路径或路径列表，迅雷传文件 ID 或 ID 列表）。
            dest_dir: move/copy 的目标目录路径（百度）或目录 ID（迅雷）。
            new_name: rename（或单文件 copy）的目标新名称。
            dir_name: mkdir 要新建的文件夹名称。
            parent_dir: mkdir 的父目录路径（百度，默认 /）或父目录 ID（迅雷，默认根目录）。
        """
        return _run_tool(
            lambda: _client_for(ctx).netdisk_file_op(
                action=action.strip(),
                cloud_name=cloud_name.strip(),
                account_id=int(account_id) if account_id is not None else None,
                target=target,
                dest_dir=dest_dir.strip(),
                new_name=new_name.strip(),
                dir_name=dir_name.strip(),
                parent_dir=parent_dir.strip(),
            )
        )

    @mcp.tool(
        name="pan_create_netdisk_share",
        title="对自有网盘指定文件或目录生成永久分享链接",
        annotations=WRITE_SAFE_ANNOTATIONS,
    )
    def pan_create_netdisk_share(
        file_ids: List[str],
        cloud_name: str = "",
        account_id: Optional[int] = None,
        title: str = "",
        update_resource_id: Optional[int] = None,
        save_as_resource: bool = False,
        remark: str = "",
        apply_as_ad_source: bool = False,
        enable_injection: bool = False,
        abort_if_flagged: bool = False,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """对自有网盘中指定的一个或多个文件/文件夹生成永久有效分享链接（需要 admin 权限）。

        失败时会在 data 中透传上游原始 upstream_code / upstream_message / upstream_details、标准化拦截类型
        block_type（title_keyword / file_flagged / file_incomplete / title_keyword_or_flagged / rate_limited 等）
        以及递归扫描出的 flagged_files（含 file_id / name / path / status / reason）；建链成功时若目录内存在
        被静默隐藏或标记不可分享的文件也会通过盘内-分享页双向比对检出并返回 flagged_files 与 warning 预警。
        注意：百度与迅雷的目录分享均支持实时动态同步——默认 abort_if_flagged=False 保留链接后，可直接对
        flagged_files 原地调用 pan_repack_netdisk_file 加密打包替换原文件，原分享链接将自动同步更新；
        若希望检出违规文件时立即撤销残缺链接不写入数据库，可传 abort_if_flagged=True。

        Args:
            file_ids: 百度传 fs_id 或完整网盘路径（如 ["/Pan-Relay分享/某目录"]）；迅雷传文件/目录 ID 列表。
            cloud_name: 网盘名或简称（如 百度网盘、迅雷网盘）。
            account_id: 可选账号 ID（主号或引流小号均可）。
            title: 分享标题（可选；若 save_as_resource=True 也将作为入库资源名）。
            update_resource_id: 可选，生成分享后同步更新库内该资源的 share_link 与 file_id。
            save_as_resource: 是否将新生成的分享链接持久化写入「我的资源管理」库（默认 False）。
            remark: 配合 save_as_resource 使用的备注。
            apply_as_ad_source: 是否顺带将新分享链接回填为该网盘的自定义引流源链接（适合引流小号，默认 False）。
            enable_injection: 配合 apply_as_ad_source 是否顺带开启引流总开关（默认 False）。
            abort_if_flagged: 当目录分享检出 flagged_files 时是否自动撤回残缺分享链接（默认 False）。
        """
        return _run_tool(
            lambda: _client_for(ctx).create_netdisk_share(
                file_ids=list(file_ids),
                cloud_name=cloud_name.strip(),
                account_id=int(account_id) if account_id is not None else None,
                title=title.strip(),
                update_resource_id=int(update_resource_id) if update_resource_id is not None else None,
                save_as_resource=bool(save_as_resource),
                remark=remark.strip(),
                apply_as_ad_source=bool(apply_as_ad_source),
                enable_injection=bool(enable_injection),
                abort_if_flagged=bool(abort_if_flagged),
            )
        )

    @mcp.tool(
        name="pan_get_download_link",
        title="获取自有网盘单文件下载直链与推荐请求头",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def pan_get_download_link(
        target: str,
        cloud_name: str = "",
        account_id: Optional[int] = None,
        prefer_http: bool = True,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """复用自有百度/迅雷账号凭证获取单个文件的下载直链与配套请求头（绝不回显账号 Cookie/Token；需要 admin 权限）。

        Args:
            target: 百度传完整网盘路径（如 /01-BL漫剧主库/.../368.mov）或数字 fs_id；迅雷传文件 file_id。
            cloud_name: 网盘名或简称（如 百度网盘、迅雷网盘）。
            account_id: 可选指定账号 ID（主号或小号均可）。
            prefer_http: 迅雷直链默认返回 http 协议（避免边缘节点 TLS 断连），需要 https 时传 False。
        """
        return _run_tool(
            lambda: _client_for(ctx).get_netdisk_download_link(
                target=target.strip(),
                cloud_name=cloud_name.strip(),
                account_id=int(account_id) if account_id is not None else None,
                prefer_http=bool(prefer_http),
            )
        )

    @mcp.tool(
        name="pan_repack_netdisk_file",
        title="服务端原地加密打包云盘单文件并回传（规避分享屏蔽）",
        annotations=WRITE_SAFE_ANNOTATIONS,
    )
    def pan_repack_netdisk_file(
        target: str,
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
        ctx: Context = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """服务端一站式规避改包工具（需要 admin 权限）：当 pan_create_netdisk_share 检出 flagged_files（如 368.mov 被网盘内容屏蔽）时，
        由 pan-relay 服务器直接复用现有账号凭证拉回该文件 -> 使用仅存储不压缩(Store/-mx=0)+AES256(含加密文件名头)秒级打包成
        统一 .dzip（默认，亦支持 .7z / .zip）-> 流式传回原云盘目录 -> 上传确认后再删除原违规文件（百度删除若遇 errno=132 风控会自动通过 move
        移入隔离目录，原目录分享链接实时同步移除原文件并显示新加密包）-> 立即清理服务器临时文件。

        Args:
            target: 源文件完整路径或 fs_id（百度）或 file_id（迅雷），可直接取自 flagged_files。
            cloud_name: 网盘名或简称（如 百度网盘、迅雷网盘）。
            account_id: 可选指定账号 ID。
            archive_format: 输出打包格式："dzip"（默认推荐，底层 AES256+文件名头加密的 7z 容器并统一命名 .dzip）、"7z"、"zip"。
            password: 解压密码（默认 "888"；传空字符串 "" 表示不加密仅打包）。
            output_name: 可选自定义输出文件名（如 "368.dzip"、"368（密码888）.dzip"；留空自动按原文件名+.dzip 生成）。
            inner_name: 可选归档内部文件名（留空保留原文件名）。
            dest_dir: 可选回传目标目录（留空默认传回源文件所在原目录，已分享目录会自动同步生效）。
            delete_source: 新包上传确认成功后是否清理原云盘文件（默认 True）。
            quarantine_on_delete_risk: 百度删除原文件若触发 errno=132 安全风控，是否自动改用 move 移入隔离目录（默认 True）。
            quarantine_dir: 软删隔离目录根路径（默认 "/__AY_待清理隔离区"，内部按 YYYY-MM 分目录）。
            dzip_container: 当 archive_format="dzip" 时底层使用的归档格式，"7z"（默认）或 "zip"。
            max_size_mb: 可选单文件体积上限（MB，默认 500，最大 1024）。
        """
        return _run_tool(
            lambda: _client_for(ctx).repack_netdisk_file(
                target=target.strip(),
                cloud_name=cloud_name.strip(),
                account_id=int(account_id) if account_id is not None else None,
                archive_format=archive_format.strip(),
                password=password if password is not None else "",
                output_name=output_name.strip(),
                inner_name=inner_name.strip(),
                dest_dir=dest_dir.strip(),
                delete_source=bool(delete_source),
                quarantine_on_delete_risk=bool(quarantine_on_delete_risk),
                quarantine_dir=quarantine_dir.strip() or "/__AY_待清理隔离区",
                dzip_container=dzip_container.strip() or "7z",
                max_size_mb=int(max_size_mb) if max_size_mb is not None else None,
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
