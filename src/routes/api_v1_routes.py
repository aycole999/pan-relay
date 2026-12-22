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
    DEFAULT_AD_SHARE_URLS,
    get_ad_filter_config,
    get_api_mode_config,
    get_custom_ad_injection_config,
    get_search_api_scope,
    get_search_api_limit,
    get_search_api_scope_lock,
    get_search_api_limit_lock,
    get_transfer_api_key,
    is_public_search_api_enabled,
    get_security_config,
    save_ad_filter_config,
    save_custom_ad_injection_config,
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


def _parse_bool_flag(val, default: bool = False) -> bool:
    """严格解析 JSON/表单布尔标志，避免字符串 'false'/'0' 被 Python bool() 误判为 True。"""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    text = str(val).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n", ""):
        return False
    return default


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
            "netdisk_inspect_share": "/api/v1/netdisk/inspect-share",
            "netdisk_files": "/api/v1/netdisk/files",
            "netdisk_transfer_items": "/api/v1/netdisk/transfer-items",
            "netdisk_file_op": "/api/v1/netdisk/file-op",
            "netdisk_share": "/api/v1/netdisk/share",
            "netdisk_download_link": "/api/v1/netdisk/download-link",
            "netdisk_repack": "/api/v1/netdisk/repack",
            "metrics": "/api/v1/metrics",
            "metrics_sync": "/api/v1/metrics/sync",
            "accounts": "/api/v1/accounts",
            "account_detail": "/api/v1/accounts/<id>",
            "account_test": "/api/v1/accounts/<id>/test",
            "accounts_keepalive": "/api/v1/accounts/keepalive",
            "ad_filter_config": "/api/v1/ad-filter-config",
            "custom_ad_injection_config": "/api/v1/custom-ad-injection-config",
            "ad_packages": "/api/v1/ad-packages",
            "ad_packages_manage": "/api/v1/ad-packages/manage",
            "community_qr_config": "/api/v1/community-qr-config",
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


def _serialize_safe_account(acc: dict) -> dict:
    """将账号记录序列化为脱敏结构（绝不暴露明文 credential / extra_data）。"""
    return {
        "id": acc.get("id"),
        "cloud_name": acc.get("cloud_name") or "",
        "account_name": acc.get("account_name") or "",
        "account_role": acc.get("account_role") or "transfer",
        "username": acc.get("username") or "",
        "is_active": bool(acc.get("is_active")),
        "is_valid": bool(acc.get("is_valid")),
        "invalid_reason": acc.get("invalid_reason") or "",
        "priority": int(acc.get("priority") or 0),
        "weight": int(acc.get("weight") or 10),
        "vip_status": int(acc.get("vip_status") or 0),
        "transferred_count": int(acc.get("transferred_count") or 0),
        "has_credential": bool(str(acc.get("credential") or "").strip()),
        "total_space_bytes": int(acc.get("total_space_bytes") or 0),
        "used_space_bytes": int(acc.get("used_space_bytes") or 0),
        "left_space_bytes": int(acc.get("left_space_bytes") or 0),
        "last_checked_at": str(acc["last_checked_at"]) if acc.get("last_checked_at") else None,
        "last_used_at": str(acc["last_used_at"]) if acc.get("last_used_at") else None,
    }


def _normalize_credential_input(raw_cred) -> str:
    """将字符串或字典形式的网盘凭证统一规范化为字符串（不记录明文日志）。"""
    if raw_cred is None:
        return ""
    if isinstance(raw_cred, dict):
        if not raw_cred:
            return ""
        return json.dumps(raw_cred, ensure_ascii=False)
    return str(raw_cred).strip()


def _invalidate_account_runtime_caches(account_id: int) -> None:
    """凭证变更或账号删除后立即清理进程内令牌轮换缓存，避免旧失效令牌反写覆盖。"""
    from src.clients.aliyun_client import invalidate_aliyun_account_cache
    from src.clients.xunlei_client import invalidate_xunlei_account_cache

    invalidate_xunlei_account_cache(account_id)
    invalidate_aliyun_account_cache(account_id)


@api_v1_bp.route("/accounts", methods=["GET"])
def api_list_accounts():
    """查看网盘账号池脱敏状态与剩余空间（仅限 admin 权限，绝不返回 Cookie/Token）。"""
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(required_scope="admin", require_auth=True)
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.db.accounts import VALID_ACCOUNT_ROLES, get_all_accounts
    from src.utils.netdisk_utils import normalize_cloud_name

    raw_cloud = request.args.get("cloud_name", "", type=str).strip()
    cloud_name = (normalize_cloud_name(raw_cloud) or raw_cloud) if raw_cloud else None
    raw_role = request.args.get("account_role", "", type=str).strip().lower()
    if raw_role and raw_role not in VALID_ACCOUNT_ROLES:
        return jsonify({
            "success": False,
            "message": f"无效的 account_role='{raw_role}'，仅支持 {', '.join(VALID_ACCOUNT_ROLES)}",
        }), 400
    account_role = raw_role or None

    raw_accounts = get_all_accounts(cloud_name=cloud_name, account_role=account_role)
    safe_accounts = [_serialize_safe_account(acc) for acc in raw_accounts]
    return jsonify({"success": True, "data": {"accounts": safe_accounts, "total": len(safe_accounts)}})


@api_v1_bp.route("/accounts", methods=["POST"])
def api_create_account():
    """新增网盘账号并可选立即同步测活（仅限 admin 权限；响应与审计日志绝不回显明文凭据）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.db.accounts import VALID_ACCOUNT_ROLES, create_account, get_account_by_id
    from src.services.account_pool_manager import CLOUD_CLIENT_MAP, AccountPoolManager
    from src.utils.netdisk_utils import normalize_cloud_name

    raw_cloud = str(data.get("cloud_name") or "").strip()
    cloud_name = normalize_cloud_name(raw_cloud) or raw_cloud
    if cloud_name not in CLOUD_CLIENT_MAP:
        return jsonify({
            "success": False,
            "message": f"不支持的网盘平台: {raw_cloud or '(空)'}，支持列表: {', '.join(CLOUD_CLIENT_MAP.keys())}",
        }), 400

    credential = _normalize_credential_input(data.get("credential"))
    if not credential:
        return jsonify({"success": False, "message": "缺少必填参数: credential（账号凭证不能为空）"}), 400

    raw_role = str(data.get("account_role") or "transfer").strip().lower()
    if raw_role not in VALID_ACCOUNT_ROLES:
        return jsonify({
            "success": False,
            "message": f"无效的 account_role='{raw_role}'，仅支持 {', '.join(VALID_ACCOUNT_ROLES)}",
        }), 400

    try:
        priority = int(data.get("priority", 0))
        weight = max(1, int(data.get("weight", 10)))
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "priority 或 weight 必须为整数"}), 400

    account_name = str(data.get("account_name") or "").strip() or f"{cloud_name}-账号"
    extra_data = data.get("extra_data")
    if isinstance(extra_data, dict):
        extra_data = json.dumps(extra_data, ensure_ascii=False)
    elif extra_data is not None:
        extra_data = str(extra_data).strip()

    is_active = bool(data.get("is_active", True))
    account_id = create_account({
        "cloud_name": cloud_name,
        "account_name": account_name,
        "credential": credential,
        "extra_data": extra_data,
        "account_role": raw_role,
        "is_active": is_active,
        "priority": priority,
        "weight": weight,
    })
    if not account_id:
        return jsonify({"success": False, "message": "创建网盘账号失败"}), 500

    test_now = bool(data.get("test_now", True))
    test_result = {"tested": False}
    if test_now:
        ok, test_msg, info = AccountPoolManager.get_instance().inspect_and_refresh_account(account_id)
        test_result = {"tested": True, "ok": bool(ok), "message": test_msg, "info": info}

    created = get_account_by_id(account_id) or {}
    record_log(
        log_type="api",
        action="api.v1.accounts.create",
        query_text=f"#{account_id} [{cloud_name}] {account_name} role={raw_role} test_now={test_now}",
        status_code=200,
        result_count=1,
    )
    msg = "账号创建成功"
    if test_now:
        msg += f"；即时测活{'通过' if test_result.get('ok') else '未通过'}：{test_result.get('message', '')}"
    return jsonify({
        "success": True,
        "message": msg,
        "data": {
            "account": _serialize_safe_account(created),
            "test_result": test_result,
        },
    })


@api_v1_bp.route("/accounts/<int:account_id>", methods=["PUT", "PATCH"])
def api_update_account(account_id: int):
    """局部更新网盘账号凭证或属性（仅限 admin 权限；换凭证自动清缓存并默认立即测活，绝不回显明文凭据）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.db.accounts import VALID_ACCOUNT_ROLES, get_account_by_id, update_account
    from src.services.account_pool_manager import AccountPoolManager
    from src.utils.netdisk_utils import normalize_cloud_name

    existing = get_account_by_id(account_id)
    if not existing:
        return jsonify({"success": False, "message": f"账号 #{account_id} 不存在"}), 404

    if "cloud_name" in data and str(data.get("cloud_name") or "").strip():
        req_cloud = normalize_cloud_name(str(data["cloud_name"]).strip()) or str(data["cloud_name"]).strip()
        if req_cloud != existing.get("cloud_name"):
            return jsonify({
                "success": False,
                "message": f"不支持直接变更账号所属网盘平台（当前为 {existing.get('cloud_name')}），请新建对应平台账号",
            }), 400

    update_fields = {}
    credential_changed = False

    if "account_name" in data and data["account_name"] is not None:
        clean_name = str(data["account_name"]).strip()
        if not clean_name:
            return jsonify({"success": False, "message": "account_name 不能为空"}), 400
        update_fields["account_name"] = clean_name

    if "credential" in data and data["credential"] is not None:
        new_cred = _normalize_credential_input(data["credential"])
        if not new_cred:
            return jsonify({
                "success": False,
                "message": "credential 不能为空；如需保留现有凭据请勿传入 credential 字段",
            }), 400
        update_fields["credential"] = new_cred
        update_fields["is_valid"] = 1
        update_fields["invalid_reason"] = ""
        credential_changed = True

    if "extra_data" in data and data["extra_data"] is not None:
        extra_val = data["extra_data"]
        if isinstance(extra_val, dict):
            extra_val = json.dumps(extra_val, ensure_ascii=False)
        else:
            extra_val = str(extra_val).strip()
        update_fields["extra_data"] = extra_val
        credential_changed = True

    if "account_role" in data and data["account_role"] is not None:
        raw_role = str(data["account_role"]).strip().lower()
        if raw_role not in VALID_ACCOUNT_ROLES:
            return jsonify({
                "success": False,
                "message": f"无效的 account_role='{raw_role}'，仅支持 {', '.join(VALID_ACCOUNT_ROLES)}",
            }), 400
        update_fields["account_role"] = raw_role

    if "is_active" in data and data["is_active"] is not None:
        update_fields["is_active"] = bool(data["is_active"])

    if "priority" in data and data["priority"] is not None:
        try:
            update_fields["priority"] = int(data["priority"])
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "priority 必须为整数"}), 400

    if "weight" in data and data["weight"] is not None:
        try:
            update_fields["weight"] = max(1, int(data["weight"]))
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "weight 必须为正整数"}), 400

    if not update_fields:
        return jsonify({"success": False, "message": "未提供任何可更新的账号字段"}), 400

    if not update_account(account_id, update_fields):
        return jsonify({"success": False, "message": "更新账号失败"}), 500

    if credential_changed:
        _invalidate_account_runtime_caches(account_id)

    raw_test_now = data.get("test_now")
    test_now = credential_changed if raw_test_now is None else bool(raw_test_now)
    test_result = {"tested": False}
    if test_now:
        ok, test_msg, info = AccountPoolManager.get_instance().inspect_and_refresh_account(account_id)
        test_result = {"tested": True, "ok": bool(ok), "message": test_msg, "info": info}

    updated = get_account_by_id(account_id) or {}
    updated_field_names = [k for k in update_fields.keys() if k not in ("is_valid", "invalid_reason")]
    record_log(
        log_type="api",
        action="api.v1.accounts.update",
        query_text=f"#{account_id} [{existing.get('cloud_name')}] fields={updated_field_names} test_now={test_now}",
        status_code=200,
        result_count=1,
    )
    msg = "账号更新成功"
    if test_now:
        msg += f"；即时测活{'通过' if test_result.get('ok') else '未通过'}：{test_result.get('message', '')}"
    return jsonify({
        "success": True,
        "message": msg,
        "data": {
            "account": _serialize_safe_account(updated),
            "updated_fields": updated_field_names,
            "test_result": test_result,
        },
    })


@api_v1_bp.route("/accounts/<int:account_id>/test", methods=["POST"])
def api_test_account(account_id: int):
    """立即对单个网盘账号执行测活、token 续期与剩余空间探测（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.db.accounts import get_account_by_id
    from src.services.account_pool_manager import AccountPoolManager

    existing = get_account_by_id(account_id)
    if not existing:
        return jsonify({"success": False, "message": f"账号 #{account_id} 不存在"}), 404

    ok, msg, info = AccountPoolManager.get_instance().inspect_and_refresh_account(account_id)
    updated = get_account_by_id(account_id) or {}
    record_log(
        log_type="api",
        action="api.v1.accounts.test",
        query_text=f"#{account_id} [{existing.get('cloud_name')}] ok={bool(ok)}",
        status_code=200,
        error_message=None if ok else msg,
        result_count=1 if ok else 0,
    )
    return jsonify({
        "success": True,
        "message": msg,
        "data": {
            "ok": bool(ok),
            "account": _serialize_safe_account(updated),
            "info": info,
        },
    })


@api_v1_bp.route("/accounts/keepalive", methods=["POST"])
def api_keepalive_accounts():
    """对所有启用中的网盘账号执行全量保活续期与空间刷新（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.account_pool_manager import AccountPoolManager

    res = AccountPoolManager.get_instance().keepalive_all_accounts()
    record_log(
        log_type="api",
        action="api.v1.accounts.keepalive",
        query_text=f"checked={res.get('total_checked', 0)} refreshed={res.get('refreshed', 0)} failed={res.get('failed', 0)}",
        status_code=200,
        result_count=int(res.get("refreshed") or 0),
    )
    return jsonify({
        "success": True,
        "message": f"账号保活完成：共检查 {res.get('total_checked', 0)} 个，正常 {res.get('refreshed', 0)} 个，异常 {res.get('failed', 0)} 个",
        "data": res,
    })


@api_v1_bp.route("/accounts/<int:account_id>", methods=["DELETE"])
def api_delete_account(account_id: int):
    """删除指定网盘账号并清理进程内令牌缓存（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.db.accounts import delete_account, get_account_by_id

    existing = get_account_by_id(account_id)
    if not existing:
        return jsonify({"success": False, "message": f"账号 #{account_id} 不存在"}), 404

    if not delete_account(account_id):
        return jsonify({"success": False, "message": "删除账号失败"}), 500

    _invalidate_account_runtime_caches(account_id)
    record_log(
        log_type="api",
        action="api.v1.accounts.delete",
        query_text=f"#{account_id} [{existing.get('cloud_name')}] {existing.get('account_name')}",
        status_code=200,
        result_count=1,
    )
    return jsonify({
        "success": True,
        "message": f"已删除账号 #{account_id} ({existing.get('cloud_name')} / {existing.get('account_name')})",
        "data": {
            "deleted_id": account_id,
            "cloud_name": existing.get("cloud_name") or "",
            "account_name": existing.get("account_name") or "",
            "account_role": existing.get("account_role") or "transfer",
        },
    })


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


_AD_DISK_KEY_MAP = {
    "quark": "quark", "夸克网盘": "quark", "夸克": "quark",
    "uc": "uc", "uc网盘": "uc", "uc云盘": "uc",
    "baidu": "baidu", "百度网盘": "baidu", "百度": "baidu",
    "aliyun": "aliyun", "阿里云盘": "aliyun", "阿里": "aliyun", "alipan": "aliyun",
    "xunlei": "xunlei", "迅雷网盘": "xunlei", "迅雷": "xunlei",
    "caiyun": "caiyun", "移动云盘": "caiyun", "和彩云": "caiyun", "mobile": "caiyun",
    "guangya": "guangya", "光鸭云盘": "guangya", "光雅网盘": "guangya", "光雅": "guangya",
    "wukong": "wukong", "悟空网盘": "wukong", "悟空": "wukong",
}


def _parse_keyword_list(raw):
    """兼容数组或换行/逗号分隔字符串，解析并标准化关键词列表。"""
    if isinstance(raw, str):
        normalized = raw.replace("\r\n", "\n").replace("，", ",").replace(",", "\n")
        return [w.strip().lower() for w in normalized.split("\n") if w.strip()]
    if isinstance(raw, list):
        return [str(w).strip().lower() for w in raw if str(w).strip()]
    return None


@api_v1_bp.route("/ad-filter-config", methods=["GET"])
def api_get_ad_filter_config():
    """获取转存广告文件净化配置（仅限 admin 权限）。"""
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    return jsonify({"success": True, "data": get_ad_filter_config()})


@api_v1_bp.route("/ad-filter-config", methods=["PUT", "POST"])
def api_update_ad_filter_config():
    """更新转存广告文件净化配置（仅限 admin 权限；支持全量替换或增量增删关键词）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    current = get_ad_filter_config()
    enabled = current["enabled"]
    if "enabled" in data and data["enabled"] is not None:
        if not isinstance(data["enabled"], bool):
            return jsonify({"success": False, "message": "enabled 必须为布尔值"}), 400
        enabled = data["enabled"]

    title_filter_mode = current.get("title_filter_mode", "loose")
    if "title_filter_mode" in data and data["title_filter_mode"] is not None:
        raw_mode = str(data["title_filter_mode"]).strip().lower()
        if raw_mode not in ("strict", "loose", "off"):
            return jsonify({"success": False, "message": "title_filter_mode 仅支持 strict / loose / off"}), 400
        title_filter_mode = raw_mode

    if "keywords" in data and data["keywords"] is not None:
        parsed_kw = _parse_keyword_list(data["keywords"])
        if parsed_kw is None:
            return jsonify({"success": False, "message": "keywords 必须为字符串列表或文本"}), 400
        keywords = parsed_kw
    else:
        keywords = list(current.get("keywords") or [])

    if "add_keywords" in data and data["add_keywords"] is not None:
        add_list = _parse_keyword_list(data["add_keywords"])
        if add_list is None:
            return jsonify({"success": False, "message": "add_keywords 必须为字符串列表或文本"}), 400
        keywords.extend(add_list)

    if "remove_keywords" in data and data["remove_keywords"] is not None:
        remove_list = _parse_keyword_list(data["remove_keywords"])
        if remove_list is None:
            return jsonify({"success": False, "message": "remove_keywords 必须为字符串列表或文本"}), 400
        remove_set = set(remove_list)
        keywords = [kw for kw in keywords if kw not in remove_set]

    ok = save_ad_filter_config({
        "enabled": enabled,
        "keywords": keywords,
        "title_filter_mode": title_filter_mode,
    })
    if not ok:
        return jsonify({"success": False, "message": "广告文件净化配置保存失败"}), 500

    updated = get_ad_filter_config()
    record_log(
        log_type="config",
        action="api.v1.ad_filter.update",
        query_text=f"enabled={updated['enabled']} keywords={len(updated['keywords'])} mode={updated['title_filter_mode']}",
        status_code=200,
        result_count=len(updated["keywords"]),
    )
    return jsonify({
        "success": True,
        "message": "转存广告文件净化配置已更新",
        "data": updated,
    })


@api_v1_bp.route("/custom-ad-injection-config", methods=["GET"])
def api_get_custom_ad_injection_config():
    """获取自定义引流广告植入配置（仅限 admin 权限）。"""
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    return jsonify({
        "success": True,
        "data": get_custom_ad_injection_config(),
        "supported_disks": list(DEFAULT_AD_SHARE_URLS.keys()),
    })


@api_v1_bp.route("/custom-ad-injection-config", methods=["PUT", "POST"])
def api_update_custom_ad_injection_config():
    """更新自定义引流广告植入配置（仅限 admin 权限；支持单网盘局部更新与跨盘防呆校验）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    current = get_custom_ad_injection_config()
    enabled = current["enabled"]
    if "enabled" in data and data["enabled"] is not None:
        if not isinstance(data["enabled"], bool):
            return jsonify({"success": False, "message": "enabled 必须为布尔值"}), 400
        enabled = data["enabled"]

    updates: dict = {}
    if "ad_share_urls" in data and data["ad_share_urls"] is not None:
        if not isinstance(data["ad_share_urls"], dict):
            return jsonify({"success": False, "message": "ad_share_urls 必须为字典对象"}), 400
        for raw_key, raw_val in data["ad_share_urls"].items():
            norm_key = _AD_DISK_KEY_MAP.get(str(raw_key).strip().lower(), "")
            if not norm_key:
                return jsonify({
                    "success": False,
                    "message": f"不支持的网盘标识: {raw_key}",
                    "supported_disks": list(DEFAULT_AD_SHARE_URLS.keys()),
                }), 400
            updates[norm_key] = str(raw_val or "").strip()

    single_cloud = str(data.get("cloud_name") or data.get("disk") or "").strip()
    if single_cloud:
        norm_key = _AD_DISK_KEY_MAP.get(single_cloud.lower(), "")
        if not norm_key:
            return jsonify({
                "success": False,
                "message": f"不支持的网盘标识: {single_cloud}",
                "supported_disks": list(DEFAULT_AD_SHARE_URLS.keys()),
            }), 400
        if "ad_share_url" in data:
            updates[norm_key] = str(data.get("ad_share_url") or "").strip()
        elif "url" in data:
            updates[norm_key] = str(data.get("url") or "").strip()
        else:
            return jsonify({"success": False, "message": "指定 cloud_name 时必须提供 ad_share_url（传空字符串表示清空）"}), 400

    # 校验非空链接格式与跨盘归属防呆（允许附带提取码文本，只要包含 http(s):// 链接）
    from src.utils.netdisk_utils import match_netdisk_link

    for disk_key, url_val in updates.items():
        if not url_val:
            continue
        if "http://" not in url_val and "https://" not in url_val:
            return jsonify({
                "success": False,
                "message": f"{disk_key} 的引流广告链接格式无效，必须包含 http:// 或 https:// 分享链接",
            }), 400
        matched_cloud = match_netdisk_link(url_val)
        matched_key = _AD_DISK_KEY_MAP.get(str(matched_cloud).strip().lower(), "")
        if matched_key and matched_key != disk_key:
            return jsonify({
                "success": False,
                "message": f"链接归属不匹配：传入 {disk_key} 槽位的链接识别为 {matched_cloud}({matched_key})，已拒绝写入以防跨盘串台",
            }), 400

    merged_urls = dict(current.get("ad_share_urls") or DEFAULT_AD_SHARE_URLS)
    merged_urls.update(updates)

    ok = save_custom_ad_injection_config({
        "enabled": enabled,
        "ad_share_url": "",
        "ad_share_urls": merged_urls,
    })
    if not ok:
        return jsonify({"success": False, "message": "自定义引流广告配置保存失败"}), 500

    updated = get_custom_ad_injection_config()
    configured_disks = [k for k, v in (updated.get("ad_share_urls") or {}).items() if v]
    record_log(
        log_type="config",
        action="api.v1.custom_ad.update",
        query_text=f"enabled={updated['enabled']} disks={','.join(configured_disks) or 'none'}",
        status_code=200,
        result_count=len(configured_disks),
    )
    return jsonify({
        "success": True,
        "message": "自定义引流广告植入配置已更新",
        "data": updated,
        "supported_disks": list(DEFAULT_AD_SHARE_URLS.keys()),
    })


@api_v1_bp.route("/ad-packages", methods=["GET"])
def api_list_ad_packages():
    """查看本地引流素材包、风控自检、引流专用小号状态及近期发布记录（仅限 admin 权限）。"""
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.ad_package_service import (
        get_ad_source_account_summary,
        list_ad_packages,
        list_publications,
    )

    return jsonify({
        "success": True,
        "data": {
            "packages": list_ad_packages(auto_seed=True),
            "ad_source_accounts": get_ad_source_account_summary(),
            "publications": list_publications(limit=20),
        },
    })


@api_v1_bp.route("/ad-packages/<int:pkg_id>/files/text", methods=["POST", "PUT"])
def api_save_ad_package_text(pkg_id: int):
    """在指定引流包内新建或更新文本文件（.txt / .md，仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.ad_package_service import save_package_text_file

    try:
        pkg = save_package_text_file(
            pkg_id,
            filename=data.get("filename", ""),
            content=data.get("content", ""),
        )
    except LookupError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    record_log(
        log_type="config",
        action="api.v1.ad_package.save_text",
        query_text=f"pkg={pkg_id} file={data.get('filename', '')}",
        status_code=200,
        result_count=1,
    )
    return jsonify({"success": True, "message": "引流包文本素材已保存", "data": pkg})


@api_v1_bp.route("/ad-packages/<int:pkg_id>/publish", methods=["POST"])
def api_publish_ad_package(pkg_id: int):
    """使用引流专用小号将引流素材包发布到百度/迅雷网盘并生成永久分享链接（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.ad_package_service import SUPPORTED_PUBLISH_CLOUDS, publish_package_to_disk

    raw_clouds = data.get("clouds")
    if isinstance(raw_clouds, str):
        clouds = (
            [c["disk_key"] for c in SUPPORTED_PUBLISH_CLOUDS]
            if raw_clouds.strip().lower() == "all"
            else [raw_clouds.strip()]
        )
    elif isinstance(raw_clouds, list) and raw_clouds:
        clouds = [str(c).strip() for c in raw_clouds if str(c).strip()]
    elif data.get("cloud_name"):
        clouds = [str(data["cloud_name"]).strip()]
    else:
        clouds = [c["disk_key"] for c in SUPPORTED_PUBLISH_CLOUDS]

    account_id = data.get("account_id")
    if account_id is not None:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id"}), 400
    auto_apply = bool(data.get("auto_apply", True))
    enable_injection = bool(data.get("enable_injection", False))

    results = []
    for target_cloud in clouds:
        results.append(
            publish_package_to_disk(
                pkg_id,
                target_cloud,
                account_id=account_id if (account_id is not None and len(clouds) == 1) else None,
                auto_apply=auto_apply,
                enable_injection=enable_injection,
            )
        )

    ok_count = sum(1 for r in results if r.get("success"))
    msg = (
        f"发布完成：成功 {ok_count}/{len(results)} 个网盘"
        if len(results) > 1
        else (results[0].get("message") if results else "未指定发布目标网盘")
    )
    record_log(
        log_type="config",
        action="api.v1.ad_package.publish",
        query_text=f"pkg={pkg_id} clouds={','.join(clouds)} ok={ok_count}/{len(results)}",
        status_code=200 if ok_count > 0 else 400,
        result_count=ok_count,
    )
    return jsonify({
        "success": ok_count > 0,
        "message": msg,
        "data": {
            "results": results,
            "custom_ad_config": get_custom_ad_injection_config(),
        },
    }), (200 if ok_count > 0 else 400)


# ==================== 纯网盘底层原子操作 API v1（供 CLI / Muse MCP Skills 编排） ====================

@api_v1_bp.route("/netdisk/inspect-share", methods=["POST"])
def api_netdisk_inspect_share():
    """透视外部百度/迅雷分享链接的完整文件与子目录树（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.netdisk_primitive_service import inspect_external_share

    url = str(data.get("url") or data.get("share_url") or "").strip()
    if not url:
        return jsonify({"success": False, "message": "缺少必填参数: url"}), 400

    account_id = data.get("account_id")
    if account_id is not None:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id"}), 400

    raw_depth = data.get("max_depth", 2)
    try:
        max_depth = int(raw_depth if raw_depth is not None else 2)
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "无效的 max_depth，应为 1-3 整数"}), 400

    res = inspect_external_share(
        url,
        password=str(data.get("password") or ""),
        cloud_name=str(data.get("cloud_name") or ""),
        account_id=account_id,
        max_depth=max_depth,
    )
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", ""), "data": res}), (
        200 if res.get("success") else 400
    )


@api_v1_bp.route("/netdisk/files", methods=["GET"])
def api_netdisk_list_files():
    """浏览自有网盘（主号或小号、或按 resource_id 定位）指定目录的真实文件与子目录（仅限 admin 权限）。"""
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(required_scope="admin", require_auth=True)
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.netdisk_primitive_service import list_account_directory

    account_id = request.args.get("account_id", default=None, type=int)
    resource_id = request.args.get("resource_id", default=None, type=int)
    cloud_name = request.args.get("cloud_name", default="", type=str)
    dir_path = request.args.get("dir", default="", type=str) or request.args.get("path", default="", type=str)
    limit = request.args.get("limit", default=100, type=int)

    res = list_account_directory(
        cloud_name=cloud_name,
        account_id=account_id,
        dir_path=dir_path,
        resource_id=resource_id,
        limit=limit,
    )
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", ""), "data": res}), (
        200 if res.get("success") else 400
    )


@api_v1_bp.route("/netdisk/transfer-items", methods=["POST"])
def api_netdisk_transfer_items():
    """纯原子精准转存：将外部分享中的全部或指定文件/子目录转存到自有网盘目标目录（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.netdisk_primitive_service import transfer_external_share_items

    url = str(data.get("url") or data.get("share_url") or "").strip()
    if not url:
        return jsonify({"success": False, "message": "缺少必填参数: url"}), 400

    account_id = data.get("account_id")
    if account_id is not None:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id"}), 400

    raw_fids = data.get("file_ids")
    file_ids = [str(x).strip() for x in raw_fids if str(x).strip()] if isinstance(raw_fids, list) else None
    raw_excl = data.get("exclude_keywords")
    exclude_keywords = [str(x).strip() for x in raw_excl if str(x).strip()] if isinstance(raw_excl, list) else None

    res = transfer_external_share_items(
        url,
        to_dir=str(data.get("to_dir") or ""),
        cloud_name=str(data.get("cloud_name") or ""),
        account_id=account_id,
        password=str(data.get("password") or ""),
        file_ids=file_ids,
        source_dir=str(data.get("source_dir") or ""),
        exclude_keywords=exclude_keywords,
    )
    record_log(
        log_type="transfer",
        action="api.v1.netdisk.transfer_items",
        query_text=f"{url} -> {res.get('to_dir', '')}",
        status_code=200 if res.get("success") else 400,
        error_message=None if res.get("success") else res.get("message"),
        result_count=len(res.get("transferred_ids") or []),
    )
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", ""), "data": res}), (
        200 if res.get("success") else 400
    )


@api_v1_bp.route("/netdisk/file-op", methods=["POST"])
def api_netdisk_file_op():
    """纯原子网盘文件操作：mkdir / rename / move / copy（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.netdisk_primitive_service import operate_account_file

    account_id = data.get("account_id")
    if account_id is not None:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id"}), 400

    res = operate_account_file(
        action=str(data.get("action") or ""),
        cloud_name=str(data.get("cloud_name") or ""),
        account_id=account_id,
        target=data.get("target") if "target" in data else data.get("targets"),
        dest_dir=str(data.get("dest_dir") or ""),
        new_name=str(data.get("new_name") or ""),
        dir_name=str(data.get("dir_name") or ""),
        parent_dir=str(data.get("parent_dir") or ""),
    )
    record_log(
        log_type="cleanup",
        action=f"api.v1.netdisk.file_op.{res.get('action', 'unknown')}",
        query_text=f"{res.get('cloud_name', '')} acc={res.get('account_id', '')}",
        status_code=200 if res.get("success") else 400,
        error_message=None if res.get("success") else res.get("message"),
        result_count=1 if res.get("success") else 0,
    )
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", ""), "data": res}), (
        200 if res.get("success") else 400
    )


@api_v1_bp.route("/netdisk/share", methods=["POST"])
def api_netdisk_create_share():
    """对自有网盘指定文件或目录生成永久分享链接（可选入库、更新资源链接或设为引流源；仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.netdisk_primitive_service import create_account_share

    account_id = data.get("account_id")
    if account_id is not None:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id"}), 400

    update_resource_id = data.get("update_resource_id")
    if update_resource_id is not None:
        try:
            update_resource_id = int(update_resource_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 update_resource_id"}), 400

    raw_fids = data.get("file_ids")
    if isinstance(raw_fids, str):
        file_ids = [raw_fids]
    elif isinstance(raw_fids, list):
        file_ids = [str(x) for x in raw_fids]
    else:
        file_ids = []

    res = create_account_share(
        file_ids=file_ids,
        cloud_name=str(data.get("cloud_name") or ""),
        account_id=account_id,
        title=str(data.get("title") or ""),
        update_resource_id=update_resource_id,
        save_as_resource=_parse_bool_flag(data.get("save_as_resource"), False),
        remark=str(data.get("remark") or ""),
        apply_as_ad_source=_parse_bool_flag(data.get("apply_as_ad_source"), False),
        enable_injection=_parse_bool_flag(data.get("enable_injection"), False),
        abort_if_flagged=_parse_bool_flag(data.get("abort_if_flagged"), False),
    )
    err_detail = None
    if not res.get("success"):
        btype = res.get("block_type") or ""
        ucode = res.get("upstream_code")
        err_detail = f"[{btype} code={ucode}] {res.get('message', '')}" if btype else res.get("message")
    record_log(
        log_type="transfer",
        action="api.v1.netdisk.share",
        query_text=f"{res.get('cloud_name', '')} {res.get('share_url', '') or res.get('title', '')}",
        status_code=200 if res.get("success") else 400,
        error_message=err_detail,
        result_count=1 if res.get("success") else 0,
    )
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", ""), "data": res}), (
        200 if res.get("success") else 400
    )


@api_v1_bp.route("/netdisk/download-link", methods=["POST"])
def api_netdisk_download_link():
    """复用自有网盘账号凭证签发单个文件的可下载直链与推荐请求头（绝不回显账号 Cookie/Token；仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.netdisk_primitive_service import get_account_download_link

    account_id = data.get("account_id")
    if account_id is not None:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id"}), 400

    target = str(data.get("target") or data.get("file_id") or data.get("path") or "").strip()
    res = get_account_download_link(
        target=target,
        cloud_name=str(data.get("cloud_name") or ""),
        account_id=account_id,
        prefer_http=_parse_bool_flag(data.get("prefer_http"), True),
    )
    record_log(
        log_type="api",
        action="api.v1.netdisk.download_link",
        query_text=f"{res.get('cloud_name', '')} {res.get('name') or target}",
        status_code=200 if res.get("success") else 400,
        error_message=None if res.get("success") else res.get("message"),
        result_count=1 if res.get("success") else 0,
    )
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", ""), "data": res}), (
        200 if res.get("success") else 400
    )


@api_v1_bp.route("/netdisk/repack", methods=["POST"])
def api_netdisk_repack():
    """服务端一站式加密改包原语：拉回云盘单文件 -> 秒级 Store+AES256 打包(.7z/.zip/.dzip) -> 回传原目录 -> 可选删除/软删隔离原文件（仅限 admin 权限）。"""
    start_time = time.time()
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.netdisk_primitive_service import DEFAULT_QUARANTINE_DIR, repack_account_file

    account_id = data.get("account_id")
    if account_id is not None:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 account_id"}), 400

    max_size_mb = data.get("max_size_mb")
    if max_size_mb is not None:
        try:
            max_size_mb = int(max_size_mb)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "无效的 max_size_mb"}), 400
        if max_size_mb <= 0 or max_size_mb > 1024:
            return jsonify({"success": False, "message": "max_size_mb 必须为 1 ~ 1024 之间的整数"}), 400

    target = str(data.get("target") or data.get("file_id") or data.get("path") or "").strip()
    archive_format = str(data.get("archive_format") or data.get("format") or "dzip").strip()
    password = data.get("password")
    if password is None:
        password = "888"

    res = repack_account_file(
        target=target,
        cloud_name=str(data.get("cloud_name") or ""),
        account_id=account_id,
        archive_format=archive_format,
        password=str(password),
        output_name=str(data.get("output_name") or ""),
        inner_name=str(data.get("inner_name") or ""),
        dest_dir=str(data.get("dest_dir") or ""),
        delete_source=_parse_bool_flag(data.get("delete_source"), True),
        quarantine_on_delete_risk=_parse_bool_flag(data.get("quarantine_on_delete_risk"), True),
        quarantine_dir=str(data.get("quarantine_dir") or DEFAULT_QUARANTINE_DIR),
        dzip_container=str(data.get("dzip_container") or "7z"),
        max_size_mb=max_size_mb,
    )
    duration_ms = int((time.time() - start_time) * 1000)
    out_name = ((res.get("output") or {}) if isinstance(res.get("output"), dict) else {}).get("name") or ""
    src_name = ((res.get("source") or {}) if isinstance(res.get("source"), dict) else {}).get("name") or target
    http_status = 200 if res.get("success") else (429 if res.get("busy") else 400)
    record_log(
        log_type="transfer",
        action="api.v1.netdisk.repack",
        query_text=f"{res.get('cloud_name', '')} {src_name} -> {out_name or archive_format}",
        status_code=http_status,
        error_message=None if res.get("success") else res.get("message"),
        duration_ms=duration_ms,
        result_count=1 if res.get("success") else 0,
    )
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", ""), "data": res}), http_status


@api_v1_bp.route("/ad-packages/manage", methods=["POST"])
def api_manage_ad_package():
    """本地引流素材包完整管理原语：create_package / read_text / mkdir / rename / delete_entries（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {}
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.ad_package_service import (
        TEXT_FILE_EXTS,
        create_ad_package,
        create_package_folder,
        delete_package_entries,
        read_package_file,
        rename_package_entry,
    )
    import os

    action = str(data.get("action") or "").strip().lower()
    try:
        if action == "create_package":
            pkg = create_ad_package(
                name=str(data.get("name") or ""),
                description=str(data.get("description") or ""),
                is_default=bool(data.get("is_default", False)),
            )
            return jsonify({"success": True, "message": "引流素材包已创建", "data": {"package": pkg}})

        pkg_id = data.get("package_id")
        if pkg_id is None:
            return jsonify({"success": False, "message": "缺少必填参数: package_id"}), 400
        pkg_id = int(pkg_id)

        if action == "read_text":
            rel_path = str(data.get("rel_path") or data.get("filename") or "").strip()
            safe_rel, raw_bytes, _ = read_package_file(pkg_id, rel_path)
            if os.path.splitext(safe_rel)[1].lower() not in TEXT_FILE_EXTS:
                return jsonify({"success": False, "message": "仅支持读取 .txt / .md 文本文件内容"}), 400
            return jsonify({
                "success": True,
                "message": "ok",
                "data": {"package_id": pkg_id, "rel_path": safe_rel, "content": raw_bytes.decode("utf-8", errors="replace")},
            })

        if action == "mkdir":
            listing = create_package_folder(
                pkg_id,
                rel_dir=str(data.get("rel_dir") or data.get("dir") or ""),
                folder_name=str(data.get("folder_name") or data.get("name") or ""),
            )
            return jsonify({"success": True, "message": "子文件夹已创建", "data": listing})

        if action == "rename":
            listing = rename_package_entry(
                pkg_id,
                rel_path=str(data.get("rel_path") or ""),
                new_name=str(data.get("new_name") or ""),
            )
            return jsonify({"success": True, "message": "重命名成功", "data": listing})

        if action == "delete_entries":
            raw_paths = data.get("rel_paths")
            if isinstance(raw_paths, str):
                paths = [raw_paths]
            elif isinstance(raw_paths, list):
                paths = [str(p) for p in raw_paths]
            elif data.get("rel_path"):
                paths = [str(data["rel_path"])]
            else:
                paths = []
            if not paths:
                return jsonify({"success": False, "message": "请提供要删除的 rel_paths"}), 400
            res = delete_package_entries(pkg_id, paths)
            return jsonify({"success": True, "message": f"已删除 {res['deleted_count']} 项", "data": res})

        return jsonify({
            "success": False,
            "message": f"不支持的 action='{action}'，仅支持 create_package / read_text / mkdir / rename / delete_entries",
        }), 400
    except (LookupError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400


@api_v1_bp.route("/community-qr-config", methods=["GET", "PUT"])
def api_community_qr_config():
    """查看或更新前台 Web 社群引流二维码展示配置（仅限 admin 权限）。"""
    data = request.get_json(silent=True) or {} if request.method == "PUT" else None
    auth_ok, auth_err, auth_status = verify_api_key_if_configured(
        data=data, required_scope="admin", require_auth=True
    )
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    from src.services.system_config_service import get_community_qr_config, save_community_qr_config

    if request.method == "GET":
        return jsonify({"success": True, "data": get_community_qr_config()})

    try:
        updated = save_community_qr_config(data or {})
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:
        logger.error("API v1 更新前台社群引流二维码配置失败: %s", exc, exc_info=True)
        return jsonify({"success": False, "message": "更新社群引流二维码配置失败"}), 500

    record_log(
        log_type="api",
        action="api.v1.community_qr.update",
        query_text=f"enabled={updated.get('enabled')} primary={bool(updated.get('primary_qr_url'))} secondary={bool(updated.get('secondary_qr_url'))}",
        status_code=200,
        result_count=1,
    )
    return jsonify({"success": True, "message": "前台社群引流二维码配置已更新", "data": updated})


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
                "method": "GET / POST",
                "summary": "查看脱敏后的网盘账号池状态与剩余容量配额，或新增网盘账号（需 admin 权限，绝不返回明文凭据）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
            },
            {
                "path": "/api/v1/accounts/<account_id>",
                "method": "PUT / PATCH / DELETE",
                "summary": "局部更新网盘账号凭证/启停/优先级/角色（换凭证自动清缓存并默认同步测活），或删除账号（需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
            },
            {
                "path": "/api/v1/accounts/<account_id>/test",
                "method": "POST",
                "summary": "立即对单个网盘账号执行测活、token 续期与空间配额探测（需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
            },
            {
                "path": "/api/v1/accounts/keepalive",
                "method": "POST",
                "summary": "对所有启用中的网盘账号执行全量保活续期与空间刷新（需 admin 权限）",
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
            {
                "path": "/api/v1/ad-filter-config",
                "method": "GET / PUT",
                "summary": "查看或更新转存广告文件净化配置（开关、全量/增量增删关键词、标题匹配模式；需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {
                    "enabled": "是否开启转存广告文件净化 (true/false，可选)",
                    "keywords": "全量替换广告过滤关键词列表 (数组或换行文本，可选)",
                    "add_keywords": "增量新增广告关键词 (数组或换行/逗号分隔文本，可选)",
                    "remove_keywords": "增量移除广告关键词 (数组或换行/逗号分隔文本，可选)",
                    "title_filter_mode": "标题匹配过滤模式 (strict / loose / off，可选)",
                },
            },
            {
                "path": "/api/v1/custom-ad-injection-config",
                "method": "GET / PUT",
                "summary": "查看或更新自定义引流广告植入配置（总开关及各网盘独立引流分享链接；需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {
                    "enabled": "是否开启引流广告植入总开关 (true/false，可选)",
                    "cloud_name": "快捷局部更新单个网盘标识或中文名 (如 baidu / 百度网盘 / xunlei / 迅雷网盘，可选)",
                    "ad_share_url": "搭配 cloud_name 使用的永久分享链接，传空字符串表示清空 (可选)",
                    "ad_share_urls": "按网盘字典局部更新，如 {'baidu': 'https://...', 'xunlei': 'https://...'} (可选)",
                },
            },
            {
                "path": "/api/v1/netdisk/inspect-share",
                "method": "POST",
                "summary": "透视外部百度/迅雷分享链接的完整文件与子目录树（不转存、含静态广告词命中标注；需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {"url": "外部网盘分享链接 (必填)", "password": "提取码 (可选)", "max_depth": "展开深度 1-3 (默认 2)"},
            },
            {
                "path": "/api/v1/netdisk/files",
                "method": "GET",
                "summary": "浏览自有网盘（主号/小号或按 resource_id 定位）指定目录的真实文件列表（需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "parameters": {"cloud_name": "网盘名", "account_id": "可选账号 ID", "dir": "目录路径或 ID", "resource_id": "可选资源 ID"},
            },
            {
                "path": "/api/v1/netdisk/transfer-items",
                "method": "POST",
                "summary": "纯原子精准转存：将外部链接中全部或指定 file_ids 转存到自有网盘目标目录（需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {"url": "外部分享链接", "to_dir": "目标目录路径/ID", "file_ids": "可选指定子项 ID 列表", "source_dir": "可选源子目录", "exclude_keywords": "可选排除关键词列表"},
            },
            {
                "path": "/api/v1/netdisk/file-op",
                "method": "POST",
                "summary": "纯原子网盘文件操作：mkdir / rename / move / copy（需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {"action": "mkdir/rename/move/copy", "cloud_name": "网盘名", "account_id": "可选账号 ID", "target": "源路径/ID", "dest_dir": "目标目录", "new_name": "新名称", "parent_dir": "父目录", "dir_name": "新目录名"},
            },
            {
                "path": "/api/v1/netdisk/share",
                "method": "POST",
                "summary": "对自有网盘指定文件或目录生成永久分享链接（失败时透传 upstream_code/upstream_message、block_type 拦截分类与递归扫出的 flagged_files；成功时双向比对预警隐性屏蔽文件，支持 abort_if_flagged=true 自动撤回残缺分享；需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {"file_ids": "文件 ID 或路径列表", "cloud_name": "网盘名", "account_id": "可选账号 ID", "title": "分享标题", "update_resource_id": "可选更新资源 ID", "save_as_resource": "是否入库", "apply_as_ad_source": "是否设为引流源", "abort_if_flagged": "检出被屏蔽文件时是否自动撤回残缺分享 (默认 false)"},
            },
            {
                "path": "/api/v1/netdisk/download-link",
                "method": "POST",
                "summary": "复用自有百度/迅雷账号凭证获取单个文件的下载直链与配套请求头（绝不回显账号 Cookie/Token；需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {"target": "百度传完整路径或 fs_id，迅雷传 file_id", "cloud_name": "网盘名", "account_id": "可选账号 ID", "prefer_http": "迅雷直链优先返回 http 避免节点 TLS 断连 (默认 true)"},
            },
            {
                "path": "/api/v1/netdisk/repack",
                "method": "POST",
                "summary": "服务端一站式规避改包：复用账号凭证拉回单文件 -> 秒级 Store(-mx=0)+AES256 加密打包为 .dzip（默认）/.7z/.zip -> 流式回传原目录 -> 可选删除原文件（百度删除遇 132 风控自动 move 移入隔离目录；需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
                "body": {"target": "源文件完整路径(百度)或 file_id(迅雷)", "cloud_name": "网盘名", "archive_format": "dzip / 7z / zip (默认 dzip)", "password": "加密密码 (默认 888，传空串则不加密)", "output_name": "可选自定义输出文件名", "delete_source": "上传成功后是否删除原违规文件 (默认 true)", "quarantine_on_delete_risk": "百度遇 132 删除风控时自动 move 移入隔离目录 (默认 true)"},
            },
            {
                "path": "/api/v1/ad-packages/manage",
                "method": "POST",
                "summary": "本地引流素材包完整管理原语：create_package / read_text / mkdir / rename / delete_entries（需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
            },
            {
                "path": "/api/v1/community-qr-config",
                "method": "GET / PUT",
                "summary": "查看或更新前台 Web 社群引流二维码展示配置（开关、主/副二维码链接、文案、微信号与露出位置；需 admin 权限）",
                "headers": {"Authorization": "Bearer <pr_admin_token>"},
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

