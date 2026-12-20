#!/usr/bin/env python3
"""Pan-Relay 官方命令行工具（panrelay CLI）。

人机通用设计：
- 默认输出紧凑易读的中文文本摘要；
- 传入 --json（可置于任意位置）输出严格 JSON，方便 Agent 与 Shell 管道消费；
- 鉴权复用 ~/.config/panrelay/config.json 或 PAN_RELAY_URL / PAN_RELAY_TOKEN 环境变量。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional

from panrelay_client import (
    DEFAULT_BASE_URL,
    PanRelayAPIError,
    PanRelayClient,
    clear_local_config,
    get_config_path,
    resolve_connection,
    save_local_config,
)


def _fmt_bytes(num: Optional[int]) -> str:
    val = float(num or 0)
    if val <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def _fmt_num(val: Optional[int]) -> str:
    return "—" if val is None else str(val)


def _fmt_rate(val: Optional[float]) -> str:
    return "—" if val is None else f"{val}%"


def _emit(payload: Dict[str, Any], as_json: bool, render_fn=None) -> int:
    if as_json or render_fn is None:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        render_fn(payload)
    return 0


def _render_status(payload: Dict[str, Any]) -> None:
    mode = payload.get("api_mode") or {}
    print(f"服务状态: {payload.get('service')} v{payload.get('version')} ({payload.get('status')})")
    print(
        f"公开 API: {'开启' if mode.get('public_api_enabled') else '关闭'} | "
        f"前台界面: {'开启' if mode.get('enable_frontend') else '关闭'} | "
        f"默认作用域: {mode.get('search_scope')} (上限 {mode.get('search_limit')})"
    )


def _render_accounts(payload: Dict[str, Any]) -> None:
    accounts = (payload.get("data") or {}).get("accounts") or []
    if not accounts:
        print("暂无已配置的网盘账号。")
        return
    for acc in accounts:
        state = "正常" if (acc.get("is_active") and acc.get("is_valid")) else ("已停用" if not acc.get("is_active") else "凭证异常")
        total = _fmt_bytes(acc.get("total_space_bytes"))
        left = _fmt_bytes(acc.get("left_space_bytes"))
        print(
            f"#{acc['id']} [{acc['cloud_name']}] {acc['account_name'] or acc['username'] or '-'} "
            f"| {state} | 剩余 {left} / 总计 {total}"
        )


def _render_search(payload: Dict[str, Any]) -> None:
    results = payload.get("results") or []
    print(f"共找到 {len(results)} 条结果（scope={payload.get('scope', '-')}）：")
    for idx, item in enumerate(results, 1):
        title = item.get("title") or item.get("name") or "未命名"
        cloud = item.get("cloud_name") or item.get("netdisk_name") or ""
        link = item.get("share_link") or item.get("url") or ""
        print(f"{idx:>2}. [{cloud}] {title}\n    {link}")


def _render_check(payload: Dict[str, Any]) -> None:
    data = payload.get("data") or payload
    state = data.get("state") or data.get("status") or "unknown"
    msg = data.get("message") or data.get("reason") or ""
    print(f"检测结果: {state}" + (f" ({msg})" if msg else ""))


def _render_transfer(payload: Dict[str, Any]) -> None:
    data = payload.get("data") or payload
    url = data.get("share_link") or data.get("url") or ""
    mode = data.get("mode") or "saved"
    rid = data.get("id")
    extra = f" | resource_id={rid}" if rid else ""
    print(f"完成 ({mode}{extra}): {url}")


def _render_resources(payload: Dict[str, Any]) -> None:
    data = payload.get("data") or {}
    items = data.get("items") or []
    total = data.get("total_count", data.get("total", len(items)))
    print(f"自有资源库（共 {total} 条，当前展示 {len(items)} 条）：")
    for it in items:
        print(
            f"#{it['id']} [{it.get('cloud_name', '')}] {it.get('name', '')}\n"
            f"   浏览 {_fmt_num(it.get('view_count'))} | 转存 {_fmt_num(it.get('save_count'))} "
            f"| 下载 {_fmt_num(it.get('download_count'))} | {it.get('share_link', '')}"
        )


def _render_metrics_summary(payload: Dict[str, Any]) -> None:
    d = payload.get("data") or {}
    print(
        f"分享转化总览（近 {d.get('days')} 天 | 已追踪 {d.get('tracked_count', 0)} 条 | "
        f"最近同步 {d.get('last_synced_at') or '未同步'}）"
    )
    print(
        f"  总浏览: {d.get('total_views', 0)} (今日 +{d.get('today_views_delta', 0)}) | "
        f"总转存: {d.get('total_saves', 0)} (今日 +{d.get('today_saves_delta', 0)}) | "
        f"转存率: {_fmt_rate(d.get('save_rate'))} (有效浏览基数 {d.get('save_rate_views_base', 0)})"
    )
    clouds = d.get("cloud_breakdown") or []
    if clouds:
        print("分网盘统计:")
        for c in clouds:
            print(
                f"  - {c['cloud_name']}: 资源 {c['total_resources']} | 浏览 {c['total_views']} "
                f"| 转存 {_fmt_num(c.get('total_saves'))} | 转存率 {_fmt_rate(c.get('save_rate'))}"
            )
    tops = d.get("top_resources") or []
    if tops:
        print("热门转化排行:")
        for idx, r in enumerate(tops, 1):
            print(
                f"  {idx}. #{r['id']} [{r['cloud_name']}] {r['name']} — "
                f"浏览 {_fmt_num(r.get('view_count'))} / 转存 {_fmt_num(r.get('save_count'))} "
                f"({_fmt_rate(r.get('save_rate'))})"
            )


def _render_metrics_history(payload: Dict[str, Any]) -> None:
    d = payload.get("data") or {}
    res = d.get("resource") or {}
    snaps = d.get("snapshots") or []
    print(
        f"#{res.get('id')} [{res.get('cloud_name')}] {res.get('name')} — "
        f"当前浏览 {_fmt_num(res.get('view_count'))} / 转存 {_fmt_num(res.get('save_count'))} "
        f"/ 下载 {_fmt_num(res.get('download_count'))} ({_fmt_rate(res.get('save_rate'))})"
    )
    for s in snaps:
        print(
            f"  {s.get('captured_at')}: 浏览 {_fmt_num(s.get('view_count'))} "
            f"| 转存 {_fmt_num(s.get('save_count'))} | 下载 {_fmt_num(s.get('download_count'))}"
        )


def _render_metrics_sync(payload: Dict[str, Any]) -> None:
    print(payload.get("message") or "同步完成")
    errors = (payload.get("data") or {}).get("errors") or []
    for err in errors:
        print(f"  [警告] {err}", file=sys.stderr)


def _render_delete_result(payload: Dict[str, Any]) -> None:
    print(payload.get("message") or "删除完成")
    data = payload.get("data") or {}
    if data:
        status = data.get("netdisk_status") or data.get("status") or ""
        cloud = data.get("cloud_name") or ""
        fid = data.get("file_id")
        parts = [p for p in [f"网盘={cloud}" if cloud else "", f"物理状态={status}" if status else "", f"file_id={fid}" if fid else ""] if p]
        if parts:
            print("  " + " | ".join(parts))


def _build_parser() -> argparse.ArgumentParser:
    # 共用选项父解析器，支持放在主命令前或子命令后
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=None, help=f"Pan-Relay 服务地址（默认 {DEFAULT_BASE_URL}）")
    common.add_argument("--token", default=None, help="应用令牌（pr_xxx）或 API Key")
    common.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 格式输出")

    parser = argparse.ArgumentParser(
        prog="panrelay",
        description="Pan-Relay 通用网盘搜索、验链、转存与分享转化统计命令行工具",
        parents=[common],
    )
    subs = parser.add_subparsers(dest="command", required=True)

    # auth
    auth_p = subs.add_parser("auth", help="管理本地连接地址与应用令牌", parents=[common])
    auth_sub = auth_p.add_subparsers(dest="auth_cmd", required=True)
    login_p = auth_sub.add_parser("login", help="保存服务地址与令牌并校验权限", parents=[common])
    login_p.add_argument("--no-verify", action="store_true", help="跳过在线校验直接保存")
    auth_sub.add_parser("status", help="查看当前生效连接与授权范围", parents=[common])
    auth_sub.add_parser("logout", help="删除本地保存的令牌配置", parents=[common])

    # status / accounts
    subs.add_parser("status", help="检查 Pan-Relay 服务健康与配置", parents=[common])
    acc_p = subs.add_parser("accounts", help="查看网盘账号池状态与剩余容量（需 admin 权限）", parents=[common])
    acc_p.add_argument("--cloud", default="", help="按网盘名称过滤（如 百度网盘、迅雷网盘）")

    # search / check
    search_p = subs.add_parser("search", help="搜索全网或自有库网盘资源", parents=[common])
    search_p.add_argument("keyword", help="搜索关键词")
    search_p.add_argument("--scope", choices=["all", "own"], default=None, help="搜索范围")
    search_p.add_argument("--cloud", default=None, help="限定网盘名称")
    search_p.add_argument("--limit", type=int, default=20, help="返回条数上限")

    check_p = subs.add_parser("check", help="检测单个网盘分享链接是否有效", parents=[common])
    check_p.add_argument("share_url", help="待检测分享链接")
    check_p.add_argument("--password", default=None, help="提取码")
    check_p.add_argument("--refresh", action="store_true", help="强制绕过缓存重新检测")

    # transfer (临时动态换链) & save (永久入库)
    tr_p = subs.add_parser("transfer", help="动态转存换链（生成临时分享链接，需 transfer 权限）", parents=[common])
    tr_p.add_argument("share_url", help="外部网盘分享链接")
    tr_p.add_argument("--title", default="未命名资源", help="资源标题")
    tr_p.add_argument("--cloud", default="", help="网盘名称（留空自动识别）")

    save_p = subs.add_parser("save", help="持久化转存并入库到自有资源库（需 admin 权限）", parents=[common])
    save_p.add_argument("share_url", help="外部网盘分享链接")
    save_p.add_argument("--title", required=True, help="入库标题")
    save_p.add_argument("--cloud", default="", help="网盘名称（留空自动识别）")
    save_p.add_argument("--password", default=None, help="提取码")
    save_p.add_argument("--size-bytes", type=int, default=0, help="资源大小（字节）")
    save_p.add_argument("--remark", default="", help="备注说明")

    # resources
    res_p = subs.add_parser("resources", help="查看自有资源库及转化数据（需 metrics 权限）", parents=[common])
    res_p.add_argument("--search", default="", help="按名称搜索")
    res_p.add_argument("--cloud", default="", help="按网盘名称过滤")
    res_p.add_argument(
        "--sort",
        default="",
        choices=["", "view_count", "save_count", "download_count", "metrics_updated_at", "created_at", "name"],
        help="排序字段",
    )
    res_p.add_argument("--order", default="desc", choices=["asc", "desc"], help="排序方向")
    res_p.add_argument("--page", type=int, default=1, help="页码")
    res_p.add_argument("--page-size", type=int, default=20, help="每页条数")

    # metrics
    m_p = subs.add_parser("metrics", help="分享链接转化统计（summary / sync / history）", parents=[common])
    m_sub = m_p.add_subparsers(dest="metrics_cmd", required=True)
    ms_p = m_sub.add_parser("summary", help="查看转化总览与排行（需 metrics 权限）", parents=[common])
    ms_p.add_argument("--days", type=int, default=7, choices=[0, 1, 7, 30, 90, 180], help="统计周期天数（0 为全部）")
    ms_p.add_argument("--limit", type=int, default=10, help="Top 排行条数")

    msy_p = m_sub.add_parser("sync", help="从各网盘同步最新转化指标（需 admin 权限）", parents=[common])
    msy_p.add_argument("--account-id", type=int, default=None, help="仅同步指定账号 ID")
    msy_p.add_argument("--force", action="store_true", help="忽略防抖间隔强制同步")
    msy_p.add_argument("--limit", type=int, default=200, help="单账号拉取上限")

    mh_p = m_sub.add_parser("history", help="查看单条资源的转化历史趋势（需 metrics 权限）", parents=[common])
    mh_p.add_argument("resource_id", type=int, help="资源 ID")
    mh_p.add_argument("--limit", type=int, default=30, help="返回快照条数")

    # delete-resource / delete-file
    dr_p = subs.add_parser("delete-resource", help="删除自有资源库记录，可选同步删除物理网盘文件（需 admin 权限）", parents=[common])
    dr_p.add_argument("resource_id", type=int, help="资源 ID")
    dr_p.add_argument("--delete-netdisk", action="store_true", help="同步删除物理网盘中的文件/文件夹")
    dr_p.add_argument("--force-record", action="store_true", help="即使物理网盘删除失败也强制删除本地记录")

    df_p = subs.add_parser("delete-file", help="直接按网盘与 file_id/路径 删除网盘物理文件（需 admin 权限）", parents=[common])
    df_p.add_argument("--cloud", required=True, help="网盘名称或简称（如 百度网盘、迅雷网盘、夸克网盘）")
    df_p.add_argument("--file-id", required=True, help="网盘文件 ID 或百度网盘完整路径（如 /Pan-Relay分享/xxx）")
    df_p.add_argument("--account-id", type=int, default=None, help="指定账号池 ID（可选）")
    df_p.add_argument("--share-url", default="", help="关联分享链接（可选）")
    df_p.add_argument("--keep-db", action="store_true", help="仅删物理网盘文件，不清理匹配的本地记录")

    return parser


def _handle_auth(args: argparse.Namespace, as_json: bool) -> int:
    if args.auth_cmd == "logout":
        removed = clear_local_config()
        payload = {"success": True, "removed": removed, "config_path": str(get_config_path())}
        return _emit(payload, as_json, lambda p: print("已清除本地令牌配置。" if p["removed"] else "本地未找到已保存的令牌配置。"))

    if args.auth_cmd == "login":
        conn = resolve_connection(base_url=args.url, token=args.token)
        if not conn["token"]:
            raise PanRelayAPIError(400, "请通过 --token 或环境变量 PAN_RELAY_TOKEN 提供应用令牌")
        auth_info: Dict[str, Any] = {}
        if not args.no_verify:
            client = PanRelayClient(base_url=conn["url"], token=conn["token"])
            auth_info = client.auth_me().get("data") or {}
        path = save_local_config(conn["url"], conn["token"])
        payload = {
            "success": True,
            "url": conn["url"],
            "config_path": str(path),
            "auth": auth_info,
        }
        return _emit(
            payload,
            as_json,
            lambda p: print(
                f"登录配置已保存至 {p['config_path']} (0600)\n"
                f"服务地址: {p['url']} | 令牌: {(p['auth'] or {}).get('name') or '已保存'} "
                f"| 权限: {', '.join((p['auth'] or {}).get('scopes') or []) or '未校验'}"
            ),
        )

    # auth status
    conn = resolve_connection(base_url=args.url, token=args.token)
    client = PanRelayClient(base_url=conn["url"], token=conn["token"])
    auth_data: Dict[str, Any] = {}
    verified = False
    error_msg = ""
    if conn["token"]:
        try:
            auth_data = client.auth_me().get("data") or {}
            verified = True
        except PanRelayAPIError as exc:
            error_msg = exc.message
    payload = {
        "success": True,
        "url": conn["url"],
        "token_source": conn["token_source"],
        "token_configured": bool(conn["token"]),
        "verified": verified,
        "auth": auth_data,
        "error": error_msg or None,
    }
    return _emit(
        payload,
        as_json,
        lambda p: print(
            f"服务地址: {p['url']} | 令牌来源: {p['token_source']}\n"
            + (
                f"授权有效: {p['auth'].get('name')} ({p['auth'].get('token_prefix') or p['auth'].get('auth_type')}) "
                f"| 权限: {', '.join(p['auth'].get('scopes') or [])}"
                if p["verified"]
                else f"授权状态: {'未配置令牌' if not p['token_configured'] else '校验失败 - ' + str(p['error'])}"
            )
        ),
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "as_json", False))

    try:
        if args.command == "auth":
            return _handle_auth(args, as_json)

        client = PanRelayClient(base_url=args.url, token=args.token)
        if args.command == "status":
            return _emit(client.status(), as_json, _render_status)
        if args.command == "accounts":
            return _emit(client.list_accounts(cloud_name=args.cloud), as_json, _render_accounts)
        if args.command == "search":
            return _emit(
                client.search(args.keyword, scope=args.scope, cloud_name=args.cloud, limit=args.limit),
                as_json,
                _render_search,
            )
        if args.command == "check":
            return _emit(
                client.check_link(args.share_url, password=args.password, refresh=args.refresh),
                as_json,
                _render_check,
            )
        if args.command == "transfer":
            return _emit(
                client.transfer(args.share_url, title=args.title, netdisk_name=args.cloud),
                as_json,
                _render_transfer,
            )
        if args.command == "save":
            return _emit(
                client.save(
                    args.share_url,
                    title=args.title,
                    cloud_name=args.cloud,
                    password=args.password,
                    size_bytes=args.size_bytes,
                    remark=args.remark,
                ),
                as_json,
                _render_transfer,
            )
        if args.command == "resources":
            return _emit(
                client.list_resources(
                    search=args.search,
                    cloud_name=args.cloud,
                    sort_by=args.sort,
                    order=args.order,
                    page=args.page,
                    page_size=args.page_size,
                ),
                as_json,
                _render_resources,
            )
        if args.command == "metrics":
            if args.metrics_cmd == "summary":
                return _emit(
                    client.metrics_summary(days=args.days, limit=args.limit),
                    as_json,
                    _render_metrics_summary,
                )
            if args.metrics_cmd == "sync":
                return _emit(
                    client.metrics_sync(account_id=args.account_id, force=args.force, limit=args.limit),
                    as_json,
                    _render_metrics_sync,
                )
            if args.metrics_cmd == "history":
                return _emit(
                    client.metrics_history(args.resource_id, limit=args.limit),
                    as_json,
                    _render_metrics_history,
                )
        if args.command == "delete-resource":
            return _emit(
                client.delete_resource(
                    args.resource_id,
                    delete_netdisk_file=args.delete_netdisk,
                    force_delete_record=args.force_record,
                ),
                as_json,
                _render_delete_result,
            )
        if args.command == "delete-file":
            return _emit(
                client.delete_netdisk_file(
                    args.cloud,
                    args.file_id,
                    account_id=args.account_id,
                    share_url=args.share_url,
                    clean_db_record=not args.keep_db,
                ),
                as_json,
                _render_delete_result,
            )
    except PanRelayAPIError as exc:
        err_payload = {"success": False, "status_code": exc.status_code, "message": exc.message}
        if as_json:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
        else:
            code_tag = f"[HTTP {exc.status_code}] " if exc.status_code else ""
            print(f"错误: {code_tag}{exc.message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
