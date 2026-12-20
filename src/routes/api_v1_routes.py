# src/routes/api_v1_routes.py

from flask import Blueprint, jsonify, request, Response, render_template, stream_with_context
import json
import logging
import time

from src.services.log_service import record_log
from src.services.search_service import (
    generate_search_stream_events,
    search_public_resources,
    search_in_database,
)
from src.services.link_checker import (
    check_link,
    check_links_batch,
    STATE_BAD,
    STATE_LOCKED,
)
from src.services.temp_share_service import resolve_view_url
from src.services.resource_service import delete_resource_with_report, list_resources
from src.services.system_config_service import (
    get_api_mode_config,
    get_search_api_scope,
    get_search_api_limit,
    get_search_api_scope_lock,
    get_search_api_limit_lock,
    get_transfer_api_key,
    is_public_search_api_enabled,
    get_security_config,
)
from src.services.security_service import (
    check_request_security,
    check_link_check_security,
    check_view_link_security,
    resolve_request_auth,
    verify_api_key_if_configured,
    IPConcurrencyGuard,
    LinkCheckConcurrencyGuard,
)
from src.services.log_service import get_current_client_ip
from src.utils.netdisk_utils import FRONTEND_DISPLAY_NETDISK_OPTIONS, parse_netdisk_names


logger = logging.getLogger(__name__)

api_v1_bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")


@api_v1_bp.route("/status", methods=["GET"])
def api_status():
    """
    获取服务运行状态、API 模式配置及所有可用 API 节点列表（脱敏，不暴露密钥）。
    """
    mode_config = dict(get_api_mode_config())
    raw_key = mode_config.pop("transfer_api_key", "")
    mode_config["transfer_api_key_configured"] = bool(raw_key)
    mode_config["public_api_enabled"] = is_public_search_api_enabled()
    return jsonify({
        "success": True,
        "service": "pan-relay",
        "version": "1.0.0",
        "status": "healthy",
        "api_mode": mode_config,
        "endpoints": {
            "status": "/api/v1/status",
            "auth_me": "/api/v1/auth/me",
            "search": "/api/v1/search",
            "search_stream": "/api/v1/search/stream",
            "transfer": "/api/v1/transfer",
            "save": "/api/v1/save",
            "link_check": "/api/v1/link/check",
            "resources": "/api/v1/resources",
            "resource_delete": "/api/v1/resources/<id>",
            "netdisk_delete": "/api/v1/netdisk/delete",
            "metrics": "/api/v1/metrics",
            "metrics_sync": "/api/v1/metrics/sync",
            "accounts": "/api/v1/accounts",
            "docs": "/api/v1/docs",
        },
    })


def _resolve_search_api_options(req):
    keyword = req.args.get("keyword", "", type=str).strip()

    # 结果上限与防护锁
    default_limit = get_search_api_limit()
    limit_lock = get_search_api_limit_lock()
    req_limit = req.args.get("limit", None, type=int)
    if limit_lock:
        limit = min(req_limit, default_limit) if (req_limit is not None and req_limit > 0) else default_limit
    else:
        limit = req_limit if (req_limit is not None and req_limit > 0) else default_limit

    raw_clouds = req.args.getlist("cloud_name") + req.args.getlist("cloud_names")
    target_clouds = parse_netdisk_names(raw_clouds)

    # 作用域与防护锁
    scope_lock = get_search_api_scope_lock()
    req_scope = req.args.get("scope", "", type=str).strip().lower()
    if scope_lock:
        scope = get_search_api_scope()
    else:
        scope = req_scope if req_scope in ("own", "all", "local") else get_search_api_scope()
    if scope == "local":
        scope = "own"

    return {
        "keyword": keyword,
        "limit": limit,
        "target_clouds": target_clouds,
        "scope": scope,
    }


@api_v1_bp.route("/search", methods=["GET"])
def api_search():
    """
    步骤 1: 聚合资源查询接口
    - scope=own: 仅查询站长私有收益库资源 (响应极快、0开销、专属收益)
    - scope=all: 全网并发聚合查询 (私有库 + 爬虫 + TG)
    """
    start_time = time.time()
    if not is_public_search_api_enabled():
        record_log(
            log_type="search",
            action="search.api.v1",
            query_text=request.args.get("keyword", ""),
            status_code=403,
            error_message="公开聚合查询接口已被关闭",
        )
        return jsonify({"success": False, "message": "公开聚合查询接口已被关闭"}), 403

    # 若调用方携带了应用令牌/API Key，必须校验其有效性并确认具备 search 权限
    search_auth = resolve_request_auth(record_usage=True)
    if search_auth["provided"]:
        if not search_auth["authenticated"]:
            return jsonify({"success": False, "message": search_auth["error"]}), search_auth["status"]
        if "search" not in search_auth["scopes"]:
            return jsonify({"success": False, "message": "当前授权令牌缺少 'search' 权限"}), 403

    opts = _resolve_search_api_options(request)
    keyword = (opts["keyword"] or "").strip()
    limit = opts["limit"]
    target_clouds = opts["target_clouds"]
    scope = opts["scope"]

    if not keyword:
        record_log(
            log_type="search",
            action="search.api.v1",
            query_text="",
            status_code=400,
            error_message="缺少必填参数: keyword",
        )
        return jsonify({"success": False, "message": "缺少必填参数: keyword"}), 400

    sec_cfg = get_security_config()
    min_len = sec_cfg.get("min_keyword_length", 2)
    if len(keyword) < min_len:
        return jsonify({"success": False, "message": f"搜索关键词过短，请至少输入 {min_len} 个字符"}), 400

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"success": False, "message": err_msg}), status_code

    client_ip = get_current_client_ip()

    invalid_clouds = [c for c in target_clouds if c not in FRONTEND_DISPLAY_NETDISK_OPTIONS]
    if invalid_clouds:
        invalid_str = ", ".join(invalid_clouds)
        record_log(
            log_type="search",
            action="search.api.v1",
            query_text=f"{keyword} [cloud={invalid_str}]",
            status_code=400,
            error_message=f"不支持的网盘类型: {invalid_str}",
        )
        return jsonify({
            "success": False,
            "message": f"不支持的网盘类型: {invalid_str}",
            "supported_cloud_names": list(FRONTEND_DISPLAY_NETDISK_OPTIONS),
        }), 400

    cloud_display = ",".join(sorted(target_clouds)) if target_clouds else "all"

    if scope == "own":
        raw_items = search_in_database(keyword)
        filtered_items = raw_items
        if target_clouds:
            filtered_items = [
                item for item in filtered_items
                if (getattr(item, "cloud_name", "") or item.get("cloud_name", "")) in target_clouds
            ]
        results = [
            item.to_dict() if hasattr(item, "to_dict") else item
            for item in filtered_items[:limit]
        ]
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="search",
            action="search.api.v1.own",
            query_text=f"{keyword} [cloud={cloud_display}]",
            status_code=200,
            duration_ms=duration_ms,
            result_count=len(results),
        )
        return jsonify({
            "success": True,
            "scope": "own",
            "total": len(results),
            "results": results,
        })

    passed_cloud = (
        next(iter(target_clouds))
        if len(target_clouds) == 1
        else (target_clouds if target_clouds else "")
    )

    with IPConcurrencyGuard(client_ip):
        success, message, results = search_public_resources(
            keyword=keyword,
            limit=limit,
            cloud_name=passed_cloud,
        )

    if not success:
        return jsonify({"success": False, "message": message}), 500

    return jsonify({
        "success": True,
        "scope": "all",
        "total": len(results),
        "results": results,
    })


@api_v1_bp.route("/search/stream", methods=["GET"])
def api_search_stream():
    """
    步骤 1 (流式): SSE 实时流式返回搜索结果 (遵循后台默认控制与防护锁)
    """
    if not is_public_search_api_enabled():
        return jsonify({"success": False, "message": "公开聚合查询接口已被关闭"}), 403

    stream_auth = resolve_request_auth(record_usage=True)
    if stream_auth["provided"]:
        if not stream_auth["authenticated"]:
            return jsonify({"success": False, "message": stream_auth["error"]}), stream_auth["status"]
        if "search" not in stream_auth["scopes"]:
            return jsonify({"success": False, "message": "当前授权令牌缺少 'search' 权限"}), 403

    opts = _resolve_search_api_options(request)
    keyword = (opts["keyword"] or "").strip()
    limit = opts["limit"]
    target_clouds = opts["target_clouds"]
    scope = opts["scope"]

    if not keyword:
        return jsonify({"success": False, "message": "缺少必填参数: keyword"}), 400

    sec_cfg = get_security_config()
    min_len = sec_cfg.get("min_keyword_length", 2)
    if len(keyword) < min_len:
        return jsonify({"success": False, "message": f"搜索关键词过短，请至少输入 {min_len} 个字符"}), 400

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"success": False, "message": err_msg}), status_code

    client_ip = get_current_client_ip()

    def generate_events():
        with IPConcurrencyGuard(client_ip):
            for payload in generate_search_stream_events(
                keyword,
                action="search.api.v1",
                limit=limit,
                target_clouds=target_clouds,
                scope=scope,
            ):
                yield f"data: {payload}\n\n"

    return Response(stream_with_context(generate_events()), mimetype="text/event-stream")



@api_v1_bp.route("/transfer", methods=["POST"])
def api_transfer():
    """
    步骤 2: 替换/转存为系统专属资源接口。
    受后台公开 API 开关控制，支持通过 Header 'X-API-Key' 或 'Authorization: Bearer <key>' 校验转存权限。
    """
    start_time = time.time()
    if not is_public_search_api_enabled():
        record_log(
            log_type="api",
            action="api.v1.transfer",
            query_text="",
            status_code=403,
            error_message="公开 API 接口当前已关闭",
        )
        return jsonify({"success": False, "message": "公开 API 接口当前已关闭"}), 403

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    title = data.get("title", "未命名资源")
    netdisk_name = (data.get("netdisk_name") or "").strip()

    # IP 黑名单与频率限流校验
    sec_ok, sec_msg, sec_status = check_view_link_security()
    if not sec_ok:
        record_log(
            log_type="api",
            action="api.v1.transfer",
            query_text=url,
            status_code=sec_status,
            error_message=sec_msg,
        )
        return jsonify({"success": False, "message": sec_msg}), sec_status

    # API Key / 分级令牌权限校验
    auth_ok, auth_msg, auth_status = verify_api_key_if_configured(data, required_scope="transfer")
    if not auth_ok:
        record_log(
            log_type="api",
            action="api.v1.transfer",
            query_text=url,
            status_code=auth_status,
            error_message=auth_msg,
        )
        return jsonify({
            "success": False,
            "message": "API Key 校验失败，缺乏转存调用的有效授权",
        }), auth_status

    if not url:
        record_log(
            log_type="api",
            action="api.v1.transfer",
            query_text="",
            status_code=400,
            error_message="缺少必填参数: url",
        )
        return jsonify({"success": False, "message": "缺少必填参数: url"}), 400

    # 前置免登录测活检查 (提前阻断失效、下架、空文件或密码缺失的链接)
    skip_check = bool(data.get("skip_check", False))
    password = data.get("password")
    if not skip_check:
        chk = check_link(url, password=password, disk_type=netdisk_name)
        if chk.get("state") == STATE_BAD:
            duration_ms = int((time.time() - start_time) * 1000)
            record_log(
                log_type="api",
                action=f"api.v1.transfer.{netdisk_name or 'auto'}.invalid",
                query_text=f"{url} [reason={chk.get('summary')}]",
                status_code=422,
                error_message=f"源链接已失效或为空: {chk.get('summary')}",
                duration_ms=duration_ms,
            )
            return jsonify({
                "success": False,
                "code": "LINK_INVALID",
                "message": f"源链接已失效、被下架或内容为空: {chk.get('summary')}",
                "data": chk,
            }), 422

        if chk.get("state") == STATE_LOCKED and not password:
            duration_ms = int((time.time() - start_time) * 1000)
            record_log(
                log_type="api",
                action=f"api.v1.transfer.{netdisk_name or 'auto'}.locked",
                query_text=url,
                status_code=422,
                error_message="源链接需要提取码",
                duration_ms=duration_ms,
            )
            return jsonify({
                "success": False,
                "code": "LINK_LOCKED",
                "message": "源链接需要提取码，请在请求体中提供 password 参数",
                "data": chk,
            }), 422

    try:
        resolved = resolve_view_url(title=title, original_url=url, netdisk_name=netdisk_name)
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="api",
            action=f"api.v1.transfer.{netdisk_name or 'auto'}",
            query_text=f"{url} [title={title}]",
            status_code=200 if resolved.get("mode") != "error" else 500,
            error_message=resolved.get("message") if resolved.get("mode") == "error" else None,
            duration_ms=duration_ms,
            result_count=1,
        )
        return jsonify({
            "success": True,
            "message": "资源转换与链接生成成功",
            "data": resolved,
        })
    except Exception as exc:
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="api",
            action=f"api.v1.transfer.{netdisk_name or 'auto'}",
            query_text=url,
            status_code=500,
            error_message=str(exc),
            duration_ms=duration_ms,
        )
        logger.error(f"API v1 转存异常: {exc}", exc_info=True)
        return jsonify({"success": False, "message": f"转存处理失败: {str(exc)}"}), 500


@api_v1_bp.route("/link/check", methods=["POST"])
def api_link_check():
    """
    网盘链接有效性检测接口 (支持单条及批量检测，受开放 API 开关、API Key、限流与批量上限保护)
    """
    start_time = time.time()
    if not is_public_search_api_enabled():
        record_log(
            log_type="api",
            action="api.v1.link_check",
            query_text="",
            status_code=403,
            error_message="公开 API 接口当前已关闭",
        )
        return jsonify({"success": False, "message": "公开 API 接口当前已关闭"}), 403

    data = request.get_json(silent=True) or {}

    auth_ok, auth_err, auth_status = verify_api_key_if_configured(data, required_scope="search")
    if not auth_ok:
        record_log(
            log_type="api",
            action="api.v1.link_check",
            query_text="",
            status_code=auth_status,
            error_message=auth_err,
        )
        return jsonify({"success": False, "message": auth_err}), auth_status

    # 1. 批量检测模式
    items = data.get("items")
    if items and isinstance(items, list):
        allowed, err_msg, status_code = check_link_check_security(batch_size=len(items))
        if not allowed:
            record_log(
                log_type="api",
                action="api.v1.link_check.batch",
                query_text=f"批量检测 {len(items)} 条链接",
                status_code=status_code,
                error_message=err_msg,
            )
            return jsonify({"success": False, "message": err_msg}), status_code

        client_ip = get_current_client_ip()
        with LinkCheckConcurrencyGuard(client_ip):
            results = check_links_batch(items)
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="api",
            action="api.v1.link_check.batch",
            query_text=f"批量检测 {len(items)} 条链接",
            status_code=200,
            duration_ms=duration_ms,
            result_count=len(results),
        )
        return jsonify({"success": True, "mode": "batch", "total": len(results), "results": results})

    # 2. 单条检测模式
    url = data.get("url") or request.args.get("url", "").strip()
    if not url:
        record_log(
            log_type="api",
            action="api.v1.link_check.single",
            query_text="",
            status_code=400,
            error_message="缺少待检测链接",
        )
        return jsonify({"success": False, "message": "请提供待检测的网盘链接 (url 或 items 列表)"}), 400

    allowed, err_msg, status_code = check_link_check_security(batch_size=1)
    if not allowed:
        record_log(
            log_type="api",
            action="api.v1.link_check.single",
            query_text=url,
            status_code=status_code,
            error_message=err_msg,
        )
        return jsonify({"success": False, "message": err_msg}), status_code

    password = data.get("password")
    disk_type = data.get("disk_type")
    force_refresh = bool(data.get("refresh", False))

    client_ip = get_current_client_ip()
    with LinkCheckConcurrencyGuard(client_ip):
        res = check_link(url, password=password, disk_type=disk_type, force_refresh=force_refresh)
    duration_ms = int((time.time() - start_time) * 1000)
    record_log(
        log_type="api",
        action="api.v1.link_check.single",
        query_text=url,
        status_code=200,
        duration_ms=duration_ms,
        result_count=1,
    )
    return jsonify({"success": True, "mode": "single", "data": res})


@api_v1_bp.route("/resources", methods=["GET"])
def api_list_resources():
    """
    查看库内已保存的转存资源列表接口
    """
    if not is_public_search_api_enabled():
        return jsonify({"success": False, "message": "公开 API 接口当前已关闭"}), 403

    auth_ok, auth_err, auth_status = verify_api_key_if_configured(required_scope="metrics")
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"success": False, "message": err_msg}), status_code

    page = request.args.get("page", 1, type=int)
    page_size = request.args.get("page_size", 10, type=int)
    search = request.args.get("search", "", type=str)
    cloud_name = request.args.get("cloud_name", "", type=str)
    sort_by = request.args.get("sort_by", "id", type=str) or "id"
    order = request.args.get("order", "desc", type=str) or "desc"

    success, message, data = list_resources(
        page=page,
        page_size=page_size,
        search=search,
        cloud_name=cloud_name,
        sort_by=sort_by,
        order=order,
    )
    if not success:
        return jsonify({"success": False, "message": message}), 500
    return jsonify({"success": True, "data": data})


@api_v1_bp.route("/metrics", methods=["GET"])
def api_share_metrics():
    """
    查看已同步的分享链接转化数据总览与排行（受公开 API 开关、分级令牌与频控保护）
    """
    if not is_public_search_api_enabled():
        return jsonify({"success": False, "message": "公开 API 接口当前已关闭"}), 403

    auth_ok, auth_err, auth_status = verify_api_key_if_configured(required_scope="metrics")
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"success": False, "message": err_msg}), status_code

    from src.services.share_metrics_service import get_metrics_summary

    raw_days = request.args.get("days", default=7, type=int)
    days = raw_days if raw_days in (1, 7, 30, 90, 180, 0) else 7
    top_limit = max(1, min(request.args.get("limit", default=10, type=int), 50))
    return jsonify({"success": True, "data": get_metrics_summary(days=days, top_limit=top_limit)})


@api_v1_bp.route("/resources/<int:resource_id>/metrics", methods=["GET"])
def api_resource_metrics_detail(resource_id: int):
    """查看单条资源的转化数据与历史趋势快照（需 metrics 权限）。"""
    if not is_public_search_api_enabled():
        return jsonify({"success": False, "message": "公开 API 接口当前已关闭"}), 403

    auth_ok, auth_err, auth_status = verify_api_key_if_configured(required_scope="metrics")
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.share_metrics_service import get_resource_metrics_detail

    limit = max(1, min(request.args.get("limit", default=60, type=int), 200))
    detail = get_resource_metrics_detail(resource_id, limit=limit)
    if not detail:
        return jsonify({"success": False, "message": "资源不存在"}), 404
    return jsonify({"success": True, "data": detail})


@api_v1_bp.route("/auth/me", methods=["GET"])
def api_auth_me():
    """校验当前应用令牌或管理员登录态，返回授权范围（不含任何敏感凭证）。"""
    auth = resolve_request_auth(record_usage=False)
    if not auth["authenticated"]:
        return jsonify({"success": False, "message": auth["error"]}), auth["status"]
    return jsonify({
        "success": True,
        "data": {
            "auth_type": auth["auth_type"],
            "name": auth["name"],
            "token_id": auth["token_id"],
            "token_prefix": auth["token_prefix"],
            "scopes": auth["scopes"],
        },
    })


@api_v1_bp.route("/accounts", methods=["GET"])
def api_list_accounts():
    """查看网盘账号池脱敏状态与剩余空间（仅限 admin 权限，绝不返回 Cookie/Token）。"""
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(required_scope="admin", require_auth=True)
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.db.accounts import get_all_accounts

    cloud_name = request.args.get("cloud_name", "", type=str).strip() or None
    raw_accounts = get_all_accounts(cloud_name=cloud_name)
    safe_accounts = []
    for acc in raw_accounts:
        safe_accounts.append({
            "id": acc.get("id"),
            "cloud_name": acc.get("cloud_name") or "",
            "account_name": acc.get("account_name") or "",
            "username": acc.get("username") or "",
            "is_active": bool(acc.get("is_active")),
            "is_valid": bool(acc.get("is_valid")),
            "priority": int(acc.get("priority") or 0),
            "vip_status": int(acc.get("vip_status") or 0),
            "total_space_bytes": int(acc.get("total_space_bytes") or 0),
            "used_space_bytes": int(acc.get("used_space_bytes") or 0),
            "left_space_bytes": int(acc.get("left_space_bytes") or 0),
            "last_checked_at": str(acc["last_checked_at"]) if acc.get("last_checked_at") else None,
        })
    return jsonify({"success": True, "data": {"accounts": safe_accounts, "total": len(safe_accounts)}})


@api_v1_bp.route("/metrics/sync", methods=["POST"])
def api_sync_metrics():
    """触发从网盘拉取最新分享转化指标（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.share_metrics_service import sync_share_metrics

    account_id = data.get("account_id")
    if account_id is not None:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id 参数"}), 400

    limit_per_account = max(1, min(int(data.get("limit") or 200), 500))
    force = bool(data.get("force", False))
    result = sync_share_metrics(account_id=account_id, limit_per_account=limit_per_account, force=force)
    if result.get("skipped"):
        return jsonify({"success": True, "message": result.get("message", "同步跳过"), "data": result})
    msg = (
        f"同步完成：检查 {result['accounts_checked']} 个账号，"
        f"抓取 {result['fetched_records']} 条分享，更新 {result['updated_resources']} 条库内资源"
    )
    return jsonify({"success": True, "message": msg, "data": result})


@api_v1_bp.route("/save", methods=["POST"])
def api_permanent_save():
    """持久化转存外部链接并写入站长资源库（仅限 admin 权限，不写入短期临时清理队列）。"""
    start_time = time.time()
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    url = str(data.get("url") or data.get("share_url") or "").strip()
    title = str(data.get("title") or data.get("name") or "未命名资源").strip()
    if not url:
        return jsonify({"success": False, "message": "缺少必填参数: url"}), 400

    from src.pan_operator import create_share
    from src.services.temp_share_service import SUPPORTED_DYNAMIC_NETDISKS
    from src.utils.netdisk_utils import match_netdisk_link

    cloud_name = str(data.get("cloud_name") or data.get("netdisk_name") or "").strip()
    if not cloud_name:
        cloud_name = match_netdisk_link(url) or ""

    drive_key = SUPPORTED_DYNAMIC_NETDISKS.get(cloud_name)
    if not drive_key:
        return jsonify({"success": False, "message": f"无法识别或暂不支持持久化转存该网盘: {cloud_name or url}"}), 400

    save_payload = {
        "share_url": url,
        "title": title,
        "name": title,
        "cloud_name": cloud_name,
        "save_to_netdisk": {drive_key: True},
        "password": data.get("password"),
        "size_bytes": int(data.get("size_bytes") or 0),
        "remark": str(data.get("remark") or f"API 持久化转存自: {url}"),
    }

    try:
        result = create_share(save_payload)
    except Exception as exc:
        logger.error("API /save 持久化转存异常: %s", exc, exc_info=True)
        return jsonify({"success": False, "message": f"持久化转存异常: {exc}"}), 500

    duration_ms = int((time.time() - start_time) * 1000)
    if not result:
        record_log(
            log_type="transfer",
            action="api.v1.save",
            query_text=url,
            status_code=500,
            error_message="持久化转存或创建分享失败",
            duration_ms=duration_ms,
        )
        return jsonify({"success": False, "message": "持久化转存或创建分享失败"}), 500

    record_log(
        log_type="transfer",
        action="api.v1.save",
        query_text=url,
        status_code=200,
        duration_ms=duration_ms,
        result_count=1,
    )
    return jsonify({"success": True, "message": "持久化转存并入库成功", "data": result})


@api_v1_bp.route("/resources/<int:resource_id>", methods=["DELETE"])
def api_delete_resource(resource_id: int):
    """删除资源库记录，可选同步物理删除对应网盘文件（仅限 admin 权限）。"""
    start_time = time.time()
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    raw_netdisk = request.args.get("delete_netdisk_file", None)
    if raw_netdisk is None:
        delete_netdisk_file = bool(data.get("delete_netdisk_file", False))
    else:
        delete_netdisk_file = str(raw_netdisk).lower() in ("true", "1", "yes")

    raw_force = request.args.get("force_delete_record", None)
    if raw_force is None:
        force_delete_record = bool(data.get("force_delete_record", False))
    else:
        force_delete_record = str(raw_force).lower() in ("true", "1", "yes")

    success, message, report = delete_resource_with_report(
        resource_id,
        delete_netdisk_file=delete_netdisk_file,
        force_delete_record=force_delete_record,
    )
    duration_ms = int((time.time() - start_time) * 1000)

    if not success:
        if message == "资源不存在":
            status_code = 404
        elif report.get("netdisk_status") == "failed":
            status_code = 502
        else:
            status_code = 500
        record_log(
            log_type="cleanup",
            action="api.v1.resource.delete",
            query_text=f"ID={resource_id} [delete_netdisk={delete_netdisk_file}]",
            status_code=status_code,
            error_message=message,
            duration_ms=duration_ms,
            result_count=0,
        )
        return jsonify({"success": False, "message": message, "data": report}), status_code

    record_log(
        log_type="cleanup",
        action="api.v1.resource.delete",
        query_text=f"ID={resource_id} [netdisk={report.get('netdisk_status')}]",
        status_code=200,
        duration_ms=duration_ms,
        result_count=1,
    )
    return jsonify({"success": True, "message": message, "data": report})


@api_v1_bp.route("/netdisk/delete", methods=["POST"])
def api_delete_netdisk_file():
    """直接按网盘与 file_id/路径 物理删除网盘文件（仅限 admin 权限，适用于清理库外/孤儿网盘文件）。"""
    start_time = time.time()
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.pan_operator import clear_last_del_share_detail, del_share, get_last_del_share_detail
    from src.services.temp_share_service import SUPPORTED_DYNAMIC_NETDISKS
    from src.utils.netdisk_utils import match_netdisk_link, normalize_cloud_name

    raw_cloud = str(data.get("cloud_name") or data.get("netdisk_name") or "").strip()
    share_url = str(data.get("share_url") or data.get("url") or "").strip()
    file_id = data.get("file_id")
    if isinstance(file_id, str):
        file_id = file_id.strip()
    elif isinstance(file_id, list):
        file_id = [str(item).strip() for item in file_id if str(item).strip()]

    if not file_id:
        return jsonify({"success": False, "message": "缺少必填参数: file_id（网盘文件 ID 或百度网盘路径）"}), 400

    cloud_name = normalize_cloud_name(raw_cloud) or raw_cloud
    if not cloud_name and share_url:
        detected = match_netdisk_link(share_url)
        cloud_name = "" if detected == "其他" else detected

    if cloud_name not in SUPPORTED_DYNAMIC_NETDISKS:
        return jsonify({
            "success": False,
            "message": f"无法识别或暂不支持物理删除该网盘: {raw_cloud or cloud_name or '未指定'}",
            "supported_cloud_names": list(SUPPORTED_DYNAMIC_NETDISKS.keys()),
        }), 400

    account_id = data.get("account_id")
    if account_id not in (None, ""):
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id 参数"}), 400
    else:
        account_id = None

    clean_db_record = bool(data.get("clean_db_record", True))

    clear_last_del_share_detail()
    del_ok = bool(
        del_share(
            {
                "cloud_name": cloud_name,
                "file_id": file_id,
                "account_id": account_id,
                "share_url": share_url,
                "skip_db_delete": not clean_db_record,
            }
        )
    )
    detail = get_last_del_share_detail() or {
        "status": "deleted" if del_ok else "failed",
        "deleted": del_ok,
        "skipped": False,
        "cloud_name": cloud_name,
        "account_id": account_id,
        "file_id": file_id,
        "error": "" if del_ok else "物理网盘删除失败",
    }
    duration_ms = int((time.time() - start_time) * 1000)

    if not del_ok:
        err_msg = detail.get("error") or f"{cloud_name} 物理删除失败"
        record_log(
            log_type="cleanup",
            action="api.v1.netdisk.delete",
            query_text=f"{cloud_name} | {file_id}",
            status_code=502,
            error_message=err_msg,
            duration_ms=duration_ms,
            result_count=0,
        )
        return jsonify({"success": False, "message": err_msg, "data": detail}), 502

    if clean_db_record:
        try:
            from src.db.temp_shares import mark_temp_share_deleted_by_url_or_file
            mark_temp_share_deleted_by_url_or_file(
                url=share_url or None,
                file_id=file_id if isinstance(file_id, str) else json.dumps(file_id, ensure_ascii=False),
            )
        except Exception as temp_err:
            logger.warning("api_delete_netdisk_file 同步标记 temp_share 异常: %s", temp_err)

    record_log(
        log_type="cleanup",
        action="api.v1.netdisk.delete",
        query_text=f"{cloud_name} | {file_id}",
        status_code=200,
        duration_ms=duration_ms,
        result_count=1,
    )
    return jsonify({
        "success": True,
        "message": f"已成功从 {cloud_name} 删除目标文件/文件夹",
        "data": detail,
    })


@api_v1_bp.route("/docs", methods=["GET"])
def api_docs():
    """
    开发者 API 接入指南说明接口 (支持网页 HTML 渲染与 JSON 规范返回)
    """
    docs_payload = {
        "title": "pan-relay 开发者 REST API 指南",
        "description": "提供两步走 (1. 查询资源 -> 2. 转存替换) 及网盘连接检测服务",
        "workflow": [
            "步骤 1 (强烈推荐): 调用 GET /api/v1/search/stream?keyword=... 实时流式打字机推送搜索资源 (0等待避免卡顿)。传统同步可调用 GET /api/v1/search。",
            "步骤 2: 当用户选中资源时，调用 POST /api/v1/transfer 将链接转换为本系统转存链接 (支持 Header X-API-Key)。",
            "步骤 3: 前端/小程序直接向用户展示步骤 2 生成的转存链接。",
        ],
        "endpoints": [
            {
                "path": "/api/v1/status",
                "method": "GET",
                "summary": "获取服务运行状态与 API 模式配置",
            },
            {
                "path": "/api/v1/search",
                "method": "GET",
                "summary": "步骤 1 (同步): 搜索资源 (全网聚合时可能卡顿等待全量完成，推荐改用 /search/stream)",
                "parameters": {
                    "keyword": "关键词 (必填)",
                    "scope": "搜索范围 (own: 仅站长收益库; all: 全网聚合，默认按后台配置)",
                    "cloud_name": "指定网盘筛选，支持全称或常见简称/别名（如 百度、阿里、夸克、quark、115、123、uc 等），支持单个或逗号分隔多个 (可选)",
                    "cloud_names": "多网盘筛选别名 (可选)",
                    "limit": "条数限制 (默认 100)",
                },
            },
            {
                "path": "/api/v1/search/stream",
                "method": "GET",
                "summary": "步骤 1 (SSE / 强烈推荐⭐): 实时流式打字机搜索 (前端 UI 交互首选)",
                "parameters": {"keyword": "关键词 (必填)"},
            },
            {
                "path": "/api/v1/transfer",
                "method": "POST",
                "summary": "步骤 2: 将资源转存并替换为专属网盘链接 (内置前置免登录测活防护)",
                "headers": {"X-API-Key": "后台配置的转存 Key (推荐)", "Authorization": "Bearer <API_KEY>"},
                "body": {
                    "url": "待中转的原始分享链接 (必填)",
                    "title": "资源标题 (默认：未命名资源)",
                    "netdisk_name": "指定网盘类型 (可选，留空智能推断)",
                    "password": "原始分享链接提取码 (可选)",
                    "skip_check": "是否跳过前置免登录测活检查 (默认 false，异常时返回 HTTP 422 拦截)",
                    "api_key": "鉴权密钥 (可选 fallback)",
                },
            },
            {
                "path": "/api/v1/link/check",
                "method": "POST",
                "summary": "网盘分享链接免登录测活检测 (支持12大网盘，单条或批量；受公开 API 开关、API Key、限流与单次 20 条上限保护)",
                "headers": {"X-API-Key": "若后台配置了 API Key 则必填", "Authorization": "Bearer <API_KEY>"},
                "body": {
                    "url": "单条检测链接 (单条必填)",
                    "password": "提取码 (可选)",
                    "disk_type": "网盘类型 (可选，留空智能推断)",
                    "refresh": "是否强制刷新跳过缓存 (默认 false)",
                    "items": "批量检测对象列表 (批量必填，单次最多 20 条，如 [{'url':'...', 'password':''}])",
                },
            },
            {
                "path": "/api/v1/resources",
                "method": "GET",
                "summary": "获取已保存转存资源库列表 (受公开 API 开关、API Key 与频控保护)",
                "headers": {"X-API-Key": "若后台配置了 API Key 则必填", "Authorization": "Bearer <API_KEY>"},
                "parameters": {"page": "页码 (默认 1)", "page_size": "每页条数 (默认 10)", "search": "标题或链接关键字筛选 (可选)"},
            },
            {
                "path": "/api/v1/metrics",
                "method": "GET",
                "summary": "获取分享链接转化统计汇总与热门排行 (浏览/转存/转化率；需 metrics 权限)",
                "headers": {"Authorization": "Bearer <pr_token>", "X-API-Key": "可选兼容头"},
                "parameters": {"days": "增量窗口天数 (1/7/30/90/180/0，默认 7)", "limit": "热门资源条数 (默认 10)"},
            },
            {
                "path": "/api/v1/resources/<resource_id>/metrics",
                "method": "GET",
                "summary": "获取单条资源的实时转化指标与历史趋势快照 (需 metrics 权限)",
                "headers": {"Authorization": "Bearer <pr_token>"},
            },
            {
                "path": "/api/v1/auth/me",
                "method": "GET",
                "summary": "校验当前应用令牌有效性并返回权限范围 scopes",
                "headers": {"Authorization": "Bearer <pr_token>"},
            },
            {
                "path": "/api/v1/save",
                "method": "POST",
                "summary": "持久化转存外部链接并写入站长资源库 (需 admin 权限)",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
            },
            {
                "path": "/api/v1/metrics/sync",
                "method": "POST",
                "summary": "手动触发从各网盘批量拉取最新分享转化指标 (需 admin 权限)",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
            },
            {
                "path": "/api/v1/accounts",
                "method": "GET",
                "summary": "查看脱敏后的网盘账号池状态与剩余容量配额 (需 admin 权限，不返回凭据)",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
            },
            {
                "path": "/api/v1/resources/<resource_id>",
                "method": "DELETE",
                "summary": "删除自有资源库记录，可选同步物理删除网盘文件 (需 admin 权限；默认仅删库，网盘删除失败默认保留库记录)",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "parameters": {
                    "delete_netdisk_file": "是否同步物理删除网盘文件 (true/false，默认 false)",
                    "force_delete_record": "物理删除失败时是否仍强制删库 (true/false，默认 false)",
                },
            },
            {
                "path": "/api/v1/netdisk/delete",
                "method": "POST",
                "summary": "直接按网盘与 file_id/路径 物理删除网盘文件 (需 admin 权限，适用于清理库外/孤儿网盘文件)",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {
                    "cloud_name": "网盘名称或简称 (如 百度网盘/迅雷网盘/夸克网盘，必填)",
                    "file_id": "网盘文件 ID、路径或列表 (百度网盘为完整路径如 /Pan-Relay分享/xxx，必填)",
                    "account_id": "可选指定账号池 ID",
                    "share_url": "可选关联分享链接",
                    "clean_db_record": "是否同步清理匹配的本地记录与临时分享 (默认 true)",
                },
            },
        ],
        "cli_and_mcp": {
            "scopes": ["search", "transfer", "metrics", "admin"],
            "cli_login": "panrelay auth login --url <base_url> --token <pr_token>",
            "mcp_stdio": "panrelay-mcp",
            "mcp_streamable_http": "panrelay-mcp --transport streamable-http --host 127.0.0.1 --port 5005 --path /mcp",
            "guide_page": "/admin/api-config?tab=agent",
        },
    }

    accept = request.headers.get("Accept", "")
    wants_json = (
        request.args.get("format") == "json"
        or "application/json" in accept
        or request.is_json
    )

    if wants_json and "text/html" not in accept:
        return jsonify(docs_payload)

    return render_template("api_docs.html")

