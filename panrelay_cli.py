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
        role_tag = "引流小号" if acc.get("account_role") == "ad_source" else "主转存"
        total = _fmt_bytes(acc.get("total_space_bytes"))
        left = _fmt_bytes(acc.get("left_space_bytes"))
        reason = f" | 原因: {acc['invalid_reason']}" if (not acc.get("is_valid") and acc.get("invalid_reason")) else ""
        print(
            f"#{acc['id']} [{acc['cloud_name']}/{role_tag}] {acc['account_name'] or acc['username'] or '-'} "
            f"| {state} | 优先级 {acc.get('priority', 0)} | 剩余 {left} / 总计 {total}{reason}"
        )


def _render_account_mutation(payload: Dict[str, Any]) -> None:
    print(payload.get("message") or "操作完成")
    data = payload.get("data") or {}
    acc = data.get("account")
    if isinstance(acc, dict) and acc.get("id"):
        _render_accounts({"data": {"accounts": [acc]}})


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


def _render_ad_filter_config(payload: Dict[str, Any]) -> None:
    cfg = payload.get("data") or {}
    kws = cfg.get("keywords") or []
    print(
        f"广告文件净化: {'开启' if cfg.get('enabled') else '关闭'} | "
        f"标题匹配模式: {cfg.get('title_filter_mode', 'loose')} | 关键词数: {len(kws)}"
    )
    if kws:
        print("  关键词: " + ", ".join(kws))


def _render_custom_ad_config(payload: Dict[str, Any]) -> None:
    cfg = payload.get("data") or {}
    urls = cfg.get("ad_share_urls") or {}
    print(f"自定义引流广告植入: {'开启' if cfg.get('enabled') else '关闭'}")
    for disk, link in urls.items():
        print(f"  - {disk}: {link or '(未配置)'}")


def _render_ad_packages(payload: Dict[str, Any]) -> None:
    data = payload.get("data") or {}
    pkgs = data.get("packages") or []
    print(f"本地引流素材包（共 {len(pkgs)} 个）：")
    for p in pkgs:
        mark = " [默认]" if p.get("is_default") else ""
        files = [f["name"] for f in (p.get("files") or [])]
        print(f"  #{p['id']} {p['name']}{mark} | 文件({len(files)}): {', '.join(files) or '(空)'}")
    accs = data.get("ad_source_accounts") or []
    if accs:
        print("引流专用小号状态:")
        for a in accs:
            print(f"  - {a['cloud_name']}: {'就绪' if a['ready'] else '未就绪'} ({a['ready_count']} 个可用小号) | 当前链接: {a.get('current_ad_share_url') or '(未配置)'}")


def _render_publish_result(payload: Dict[str, Any]) -> None:
    print(payload.get("message") or "发布完成")
    for r in (payload.get("data") or {}).get("results") or []:
        state = "成功" if r.get("success") else "失败"
        extra = r.get("share_url") or r.get("message") or ""
        print(f"  - [{r.get('cloud_name', '')}] {state}: {extra}")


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
    acc_p.add_argument("--role", choices=["", "transfer", "ad_source"], default="", help="按账号用途过滤（transfer / ad_source）")

    # account (新增/更新/测活/保活/删除账号)
    accm_p = subs.add_parser("account", help="管理网盘账号池：新增/更新/测活/全量保活/删除（需 admin 权限）", parents=[common])
    accm_sub = accm_p.add_subparsers(dest="account_cmd", required=True)

    accm_create = accm_sub.add_parser("create", help="新增网盘账号并可选立即测活", parents=[common])
    accm_create.add_argument("--cloud", required=True, help="网盘名称或简称（如 百度网盘、迅雷网盘、夸克网盘）")
    accm_create.add_argument("--credential", required=True, help="账号凭证（Cookie / refresh_token / 迅雷 JSON）")
    accm_create.add_argument("--name", default="", help="账号备注名称")
    accm_create.add_argument("--extra-data", default=None, help="可选扩展配置 JSON 字符串")
    accm_create.add_argument("--role", choices=["transfer", "ad_source"], default="transfer", help="账号用途（transfer 主转存 / ad_source 引流小号）")
    accm_create.add_argument("--priority", type=int, default=0, help="调度优先级（越小越优先）")
    accm_create.add_argument("--weight", type=int, default=10, help="加权轮询权重（>=1）")
    accm_create.add_argument("--inactive", action="store_true", help="创建时默认停用")
    accm_create.add_argument("--no-test", action="store_true", help="创建后跳过立即测活")

    accm_upd = accm_sub.add_parser("update", help="局部更新网盘账号凭证或属性", parents=[common])
    accm_upd.add_argument("account_id", type=int, help="账号 ID")
    accm_upd.add_argument("--name", default=None, help="新账号备注名称")
    accm_upd.add_argument("--credential", default=None, help="新账号凭证（不传则保留原凭证）")
    accm_upd.add_argument("--extra-data", default=None, help="新扩展配置 JSON 字符串")
    accm_upd.add_argument("--role", choices=["transfer", "ad_source"], default=None, help="修改账号用途")
    accm_upd_active = accm_upd.add_mutually_exclusive_group()
    accm_upd_active.add_argument("--enable", action="store_true", help="启用该账号")
    accm_upd_active.add_argument("--disable", action="store_true", help="停用该账号")
    accm_upd.add_argument("--priority", type=int, default=None, help="新调度优先级")
    accm_upd.add_argument("--weight", type=int, default=None, help="新加权权重")
    accm_upd_test = accm_upd.add_mutually_exclusive_group()
    accm_upd_test.add_argument("--test", action="store_true", help="更新后强制立即测活")
    accm_upd_test.add_argument("--no-test", action="store_true", help="更新后跳过测活")

    accm_test = accm_sub.add_parser("test", help="单账号立即测活并刷新剩余空间", parents=[common])
    accm_test.add_argument("account_id", type=int, help="账号 ID")

    accm_sub.add_parser("keepalive", help="全量启用账号保活续期与空间刷新", parents=[common])

    accm_del = accm_sub.add_parser("delete", help="删除指定网盘账号", parents=[common])
    accm_del.add_argument("account_id", type=int, help="账号 ID")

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

    # ad-filter
    af_p = subs.add_parser("ad-filter", help="查看或修改转存广告文件净化配置（需 admin 权限）", parents=[common])
    af_sub = af_p.add_subparsers(dest="ad_filter_cmd", required=True)
    af_sub.add_parser("get", help="查看当前广告文件净化开关与关键词", parents=[common])
    af_set = af_sub.add_parser("set", help="更新广告文件净化配置", parents=[common])
    af_toggle = af_set.add_mutually_exclusive_group()
    af_toggle.add_argument("--enable", action="store_true", help="开启广告文件净化")
    af_toggle.add_argument("--disable", action="store_true", help="关闭广告文件净化")
    af_set.add_argument("--keywords", nargs="+", default=None, help="全量替换关键词列表")
    af_set.add_argument("--add", dest="add_keywords", nargs="+", default=None, help="增量添加广告关键词")
    af_set.add_argument("--remove", dest="remove_keywords", nargs="+", default=None, help="增量移除广告关键词")
    af_set.add_argument("--title-mode", choices=["strict", "loose", "off"], default=None, help="标题匹配过滤模式")

    # custom-ad
    ca_p = subs.add_parser("custom-ad", help="查看或修改自定义引流广告植入配置（需 admin 权限）", parents=[common])
    ca_sub = ca_p.add_subparsers(dest="custom_ad_cmd", required=True)
    ca_sub.add_parser("get", help="查看当前引流植入总开关与各网盘链接", parents=[common])
    ca_set = ca_sub.add_parser("set", help="更新自定义引流广告植入配置", parents=[common])
    ca_toggle = ca_set.add_mutually_exclusive_group()
    ca_toggle.add_argument("--enable", action="store_true", help="开启自定义引流植入总开关")
    ca_toggle.add_argument("--disable", action="store_true", help="关闭自定义引流植入总开关")
    ca_set.add_argument("--cloud", default="", help="单个网盘标识或中文名（如 baidu / 百度网盘 / xunlei / 迅雷网盘）")
    ca_set.add_argument("--share-url", "--ad-url", dest="ad_url", default=None, help="该网盘的永久引流分享链接（传空字符串表示清空）")
    ca_set.add_argument("--clear-cloud", default="", help="快捷清空指定网盘的引流链接")

    # ad-package
    ap_p = subs.add_parser("ad-package", help="管理本地引流素材包并通过小号一键发布（需 admin 权限）", parents=[common])
    ap_sub = ap_p.add_subparsers(dest="ad_package_cmd", required=True)
    ap_sub.add_parser("list", help="查看引流素材包、风控自检及引流小号状态", parents=[common])
    ap_txt = ap_sub.add_parser("save-text", help="新建或更新包内 .txt/.md 说明文件", parents=[common])
    ap_txt.add_argument("package_id", type=int, help="引流包 ID")
    ap_txt.add_argument("--filename", required=True, help="文件名（如 00-资源说明与补链指南.txt）")
    ap_txt.add_argument("--content", required=True, help="文本内容（支持 {site_name} / {site_url} 占位符）")
    ap_pub = ap_sub.add_parser("publish", help="用引流小号一键上传发布到网盘并生成永久链接", parents=[common])
    ap_pub.add_argument("package_id", type=int, help="引流包 ID")
    ap_pub.add_argument("--clouds", nargs="+", default=["baidu", "xunlei"], help="目标网盘（baidu / xunlei / all）")
    ap_pub.add_argument("--account-id", type=int, default=None, help="指定引流小号 ID（仅单网盘生效）")
    ap_pub.add_argument("--no-apply", action="store_true", help="仅生成分享链接，不自动回填引流配置")
    ap_pub.add_argument("--enable", action="store_true", help="发布成功后自动开启引流广告植入总开关")

    # netdisk (纯底层网盘原子原语)
    nd_p = subs.add_parser("netdisk", help="纯网盘底层原子操作：透视分享/列目录/精准转存/文件操作/创建分享（需 admin 权限）", parents=[common])
    nd_sub = nd_p.add_subparsers(dest="netdisk_cmd", required=True)

    nd_ins = nd_sub.add_parser("inspect", help="透视外部百度/迅雷分享链接内的文件与子目录树", parents=[common])
    nd_ins.add_argument("share_url", help="外部网盘分享链接")
    nd_ins.add_argument("--password", default="", help="提取码（可选）")
    nd_ins.add_argument("--cloud", default="", help="指定网盘（可选）")
    nd_ins.add_argument("--account-id", type=int, default=None, help="指定账号 ID（可选）")
    nd_ins.add_argument("--depth", type=int, default=2, help="子目录展开深度 1-3（默认 2）")

    nd_ls = nd_sub.add_parser("ls", help="浏览自有网盘指定目录的真实文件列表", parents=[common])
    nd_ls.add_argument("--cloud", default="", help="网盘名（如 百度网盘 / 迅雷网盘）")
    nd_ls.add_argument("--account-id", type=int, default=None, help="指定账号 ID（主号或小号）")
    nd_ls.add_argument("--dir", dest="dir_path", default="", help="目录路径或 ID")
    nd_ls.add_argument("--resource-id", type=int, default=None, help="按资源库 ID 快捷定位目录")
    nd_ls.add_argument("--limit", type=int, default=100, help="返回条数上限")

    nd_tr = nd_sub.add_parser("transfer-items", help="精准转存外部链接中全部或指定子项到目标目录", parents=[common])
    nd_tr.add_argument("share_url", help="外部网盘分享链接")
    nd_tr.add_argument("--to-dir", required=True, help="目标目录路径（百度）或目录 ID（迅雷）")
    nd_tr.add_argument("--cloud", default="", help="网盘名（可选）")
    nd_tr.add_argument("--account-id", type=int, default=None, help="指定账号 ID（可选）")
    nd_tr.add_argument("--password", default="", help="提取码（可选）")
    nd_tr.add_argument("--file-ids", nargs="+", default=None, help="指定要转存的源 file_id / fs_id 列表")
    nd_tr.add_argument("--source-dir", default="", help="源分享内子目录路径或 ID（可选）")
    nd_tr.add_argument("--exclude", dest="exclude_keywords", nargs="+", default=None, help="本次临时排除关键词列表")

    nd_op = nd_sub.add_parser("file-op", help="云盘文件/目录原子操作：mkdir / rename / move / copy", parents=[common])
    nd_op.add_argument("action", choices=["mkdir", "rename", "move", "copy"], help="操作类型")
    nd_op.add_argument("--cloud", default="", help="网盘名")
    nd_op.add_argument("--account-id", type=int, default=None, help="指定账号 ID")
    nd_op.add_argument("--target", nargs="+", default=None, help="源文件/目录路径或 ID")
    nd_op.add_argument("--dest-dir", default="", help="移动/复制的目标目录")
    nd_op.add_argument("--new-name", default="", help="重命名或复制后的新名称")
    nd_op.add_argument("--parent-dir", default="", help="mkdir 父目录")
    nd_op.add_argument("--dir-name", default="", help="mkdir 新目录名称")

    nd_sh = nd_sub.add_parser("share", help="对自有网盘指定文件或目录生成永久分享链接", parents=[common])
    nd_sh.add_argument("file_ids", nargs="+", help="网盘文件/目录 ID 或百度完整路径")
    nd_sh.add_argument("--cloud", default="", help="网盘名")
    nd_sh.add_argument("--account-id", type=int, default=None, help="指定账号 ID")
    nd_sh.add_argument("--title", default="", help="分享标题")
    nd_sh.add_argument("--update-resource-id", type=int, default=None, help="同步更新指定资源库记录")
    nd_sh.add_argument("--save-as-resource", action="store_true", help="将新分享持久化写入资源库")
    nd_sh.add_argument("--apply-ad-source", action="store_true", help="同步设为该网盘自定义引流源链接")
    nd_sh.add_argument("--enable-injection", action="store_true", help="配合 --apply-ad-source 开启引流总开关")
    nd_sh.add_argument("--abort-if-flagged", action="store_true", help="若检测到目录内有被屏蔽文件则自动撤回残缺分享链接")

    nd_dl = nd_sub.add_parser("download-link", help="获取自有网盘单文件下载直链与配套请求头", parents=[common])
    nd_dl.add_argument("target", help="百度完整路径/fs_id 或迅雷 file_id")
    nd_dl.add_argument("--cloud", default="", help="网盘名")
    nd_dl.add_argument("--account-id", type=int, default=None, help="指定账号 ID")
    nd_dl.add_argument("--https", dest="prefer_https", action="store_true", help="迅雷直链优先返回 https 而非 http")

    nd_rp = nd_sub.add_parser("repack", help="服务端原地加密打包单个云盘文件并回传（规避违规屏蔽）", parents=[common])
    nd_rp.add_argument("target", help="百度完整路径/fs_id 或迅雷 file_id")
    nd_rp.add_argument("--cloud", default="", help="网盘名")
    nd_rp.add_argument("--account-id", type=int, default=None, help="指定账号 ID")
    nd_rp.add_argument("--format", dest="archive_format", choices=["dzip", "7z", "zip"], default="dzip", help="输出格式（默认 dzip）")
    nd_rp.add_argument("--password", default="888", help="加密密码（默认 888，传空串则不加密）")
    nd_rp.add_argument("--output-name", default="", help="自定义输出文件名（可选）")
    nd_rp.add_argument("--inner-name", default="", help="归档内部文件名（可选）")
    nd_rp.add_argument("--dest-dir", default="", help="回传目标目录（默认与源文件同目录）")
    nd_rp.add_argument("--keep-source", action="store_true", help="上传成功后保留原云盘文件（默认删除/隔离原文件）")
    nd_rp.add_argument("--no-quarantine", action="store_true", help="百度遇 132 删除风控时不自动移入隔离目录")
    nd_rp.add_argument("--quarantine-dir", default="/__AY_待清理隔离区", help="软删隔离目录（默认 /__AY_待清理隔离区）")
    nd_rp.add_argument("--dzip-container", choices=["7z", "zip"], default="7z", help="dzip 底层容器（默认 7z）")
    nd_rp.add_argument("--max-size-mb", type=int, default=None, help="单文件大小上限 MB（默认 500）")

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
            return _emit(client.list_accounts(cloud_name=args.cloud, account_role=args.role), as_json, _render_accounts)
        if args.command == "account":
            if args.account_cmd == "create":
                return _emit(
                    client.create_account(
                        args.cloud,
                        args.credential,
                        account_name=args.name,
                        extra_data=args.extra_data,
                        account_role=args.role,
                        is_active=not args.inactive,
                        priority=args.priority,
                        weight=args.weight,
                        test_now=not args.no_test,
                    ),
                    as_json,
                    _render_account_mutation,
                )
            if args.account_cmd == "update":
                is_active = True if args.enable else (False if args.disable else None)
                test_now = True if args.test else (False if args.no_test else None)
                return _emit(
                    client.update_account(
                        args.account_id,
                        account_name=args.name,
                        credential=args.credential,
                        extra_data=args.extra_data,
                        account_role=args.role,
                        is_active=is_active,
                        priority=args.priority,
                        weight=args.weight,
                        test_now=test_now,
                    ),
                    as_json,
                    _render_account_mutation,
                )
            if args.account_cmd == "test":
                return _emit(client.test_account(args.account_id), as_json, _render_account_mutation)
            if args.account_cmd == "keepalive":
                return _emit(client.keepalive_accounts(), as_json, lambda p: print(p.get("message") or "保活完成"))
            if args.account_cmd == "delete":
                return _emit(client.delete_account(args.account_id), as_json, lambda p: print(p.get("message") or "删除完成"))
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
        if args.command == "ad-filter":
            if args.ad_filter_cmd == "get":
                return _emit(client.get_ad_filter_config(), as_json, _render_ad_filter_config)
            enabled = True if args.enable else (False if args.disable else None)
            return _emit(
                client.update_ad_filter_config(
                    enabled=enabled,
                    keywords=args.keywords,
                    add_keywords=args.add_keywords,
                    remove_keywords=args.remove_keywords,
                    title_filter_mode=args.title_mode,
                ),
                as_json,
                _render_ad_filter_config,
            )
        if args.command == "custom-ad":
            if args.custom_ad_cmd == "get":
                return _emit(client.get_custom_ad_config(), as_json, _render_custom_ad_config)
            enabled = True if args.enable else (False if args.disable else None)
            target_cloud = args.clear_cloud or args.cloud
            target_url = "" if args.clear_cloud else args.ad_url
            return _emit(
                client.update_custom_ad_config(
                    enabled=enabled,
                    cloud_name=target_cloud,
                    ad_share_url=target_url,
                ),
                as_json,
                _render_custom_ad_config,
            )
        if args.command == "ad-package":
            if args.ad_package_cmd == "list":
                return _emit(client.list_ad_packages(), as_json, _render_ad_packages)
            if args.ad_package_cmd == "save-text":
                return _emit(
                    client.save_ad_package_text(args.package_id, args.filename, args.content),
                    as_json,
                    lambda p: print(p.get("message") or "文本素材已保存"),
                )
            if args.ad_package_cmd == "publish":
                clouds_arg = "all" if (len(args.clouds) == 1 and args.clouds[0].lower() == "all") else args.clouds
                return _emit(
                    client.publish_ad_package(
                        args.package_id,
                        clouds=clouds_arg,
                        account_id=args.account_id,
                        auto_apply=not args.no_apply,
                        enable_injection=args.enable,
                    ),
                    as_json,
                    _render_publish_result,
                )
        if args.command == "netdisk":
            if args.netdisk_cmd == "inspect":
                return _emit(
                    client.inspect_share(
                        args.share_url,
                        password=args.password,
                        cloud_name=args.cloud,
                        account_id=args.account_id,
                        max_depth=args.depth,
                    ),
                    as_json,
                    lambda p: print(json.dumps(p.get("data") or p, ensure_ascii=False, indent=2)),
                )
            if args.netdisk_cmd == "ls":
                return _emit(
                    client.list_netdisk_dir(
                        cloud_name=args.cloud,
                        account_id=args.account_id,
                        dir_path=args.dir_path,
                        resource_id=args.resource_id,
                        limit=args.limit,
                    ),
                    as_json,
                    lambda p: print(json.dumps(p.get("data") or p, ensure_ascii=False, indent=2)),
                )
            if args.netdisk_cmd == "transfer-items":
                return _emit(
                    client.transfer_share_items(
                        args.share_url,
                        to_dir=args.to_dir,
                        cloud_name=args.cloud,
                        account_id=args.account_id,
                        password=args.password,
                        file_ids=args.file_ids,
                        source_dir=args.source_dir,
                        exclude_keywords=args.exclude_keywords,
                    ),
                    as_json,
                    lambda p: print(p.get("message") or json.dumps(p, ensure_ascii=False)),
                )
            if args.netdisk_cmd == "file-op":
                target_arg = args.target[0] if (args.target and len(args.target) == 1) else args.target
                return _emit(
                    client.netdisk_file_op(
                        args.action,
                        cloud_name=args.cloud,
                        account_id=args.account_id,
                        target=target_arg,
                        dest_dir=args.dest_dir,
                        new_name=args.new_name,
                        dir_name=args.dir_name,
                        parent_dir=args.parent_dir,
                    ),
                    as_json,
                    lambda p: print(p.get("message") or json.dumps(p, ensure_ascii=False)),
                )
            if args.netdisk_cmd == "share":
                return _emit(
                    client.create_netdisk_share(
                        args.file_ids,
                        cloud_name=args.cloud,
                        account_id=args.account_id,
                        title=args.title,
                        update_resource_id=args.update_resource_id,
                        save_as_resource=args.save_as_resource,
                        apply_as_ad_source=args.apply_ad_source,
                        enable_injection=args.enable_injection,
                        abort_if_flagged=args.abort_if_flagged,
                    ),
                    as_json,
                    lambda p: print(f"分享链接: {(p.get('data') or {}).get('share_url') or ''}"),
                )
            if args.netdisk_cmd == "download-link":
                return _emit(
                    client.get_netdisk_download_link(
                        args.target,
                        cloud_name=args.cloud,
                        account_id=args.account_id,
                        prefer_http=not args.prefer_https,
                    ),
                    as_json,
                    lambda p: print(json.dumps(p.get("data") or p, ensure_ascii=False, indent=2)),
                )
            if args.netdisk_cmd == "repack":
                return _emit(
                    client.repack_netdisk_file(
                        args.target,
                        cloud_name=args.cloud,
                        account_id=args.account_id,
                        archive_format=args.archive_format,
                        password=args.password,
                        output_name=args.output_name,
                        inner_name=args.inner_name,
                        dest_dir=args.dest_dir,
                        delete_source=not args.keep_source,
                        quarantine_on_delete_risk=not args.no_quarantine,
                        quarantine_dir=args.quarantine_dir,
                        dzip_container=args.dzip_container,
                        max_size_mb=args.max_size_mb,
                    ),
                    as_json,
                    lambda p: print(json.dumps(p.get("data") or p, ensure_ascii=False, indent=2)),
                )
    except PanRelayAPIError as exc:
        err_payload: Dict[str, Any] = {"success": False, "status_code": exc.status_code, "message": exc.message}
        if isinstance(exc.payload, dict) and exc.payload.get("data") is not None:
            err_payload["data"] = exc.payload.get("data")
        if as_json:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
        else:
            code_tag = f"[HTTP {exc.status_code}] " if exc.status_code else ""
            print(f"错误: {code_tag}{exc.message}", file=sys.stderr)
            err_data = err_payload.get("data") if isinstance(err_payload.get("data"), dict) else {}
            if err_data.get("block_type"):
                print(f"  拦截类型: {err_data['block_type']} ({err_data.get('block_type_label', '')})", file=sys.stderr)
            for ff in (err_data.get("flagged_files") or [])[:10]:
                print(f"  标记文件: {ff.get('path') or ff.get('name')} (id={ff.get('file_id')}, {ff.get('reason') or ff.get('status')})", file=sys.stderr)
            if isinstance(err_data.get("risk_control"), dict):
                rc = err_data["risk_control"]
                print(f"  风控提示: [{rc.get('code')}] {rc.get('hint') or rc.get('message')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
