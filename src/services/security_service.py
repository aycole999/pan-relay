# src/services/security_service.py

import hashlib
import hmac
import logging
import time
from collections import defaultdict, deque
from threading import Lock
from typing import Any, Dict, Optional, Set, Tuple
from urllib.parse import urlparse

from flask import current_app, g, has_app_context, request

from src.services.log_service import get_current_client_ip
from src.services.system_config_service import get_security_config, get_transfer_api_key
from src.configs.app_config import SECRET_KEY


logger = logging.getLogger(__name__)

# 单 IP 滑动窗口请求历史: ip -> deque([timestamp, ...])
_request_records: Dict[str, deque] = defaultdict(deque)

# 单 IP 正在进行的并发搜索计数: ip -> int
_active_searches: Dict[str, int] = defaultdict(int)
_lock = Lock()

# 验链接口专用防护状态（与搜索限流桶隔离，避免影响正常前台搜索后的批量测活）
MAX_LINK_CHECK_BATCH_SIZE = 20
LINK_CHECK_MAX_CONCURRENT_PER_IP = 2
LINK_CHECK_RATE_LIMIT_REQS_PER_MIN = 20
LINK_CHECK_RATE_LIMIT_ITEMS_PER_MIN = 80

_link_check_req_records: Dict[str, deque] = defaultdict(deque)
_link_check_item_records: Dict[str, deque] = defaultdict(deque)
_active_link_checks: Dict[str, int] = defaultdict(int)
_link_check_lock = Lock()
_token_rate_records: Dict[int, deque] = defaultdict(deque)
_token_rate_lock = Lock()

# 前台短期签名令牌与动态转存限流配置
FRONTEND_TOKEN_TTL_SECONDS = 1800
VIEW_LINK_RATE_LIMIT_PER_MIN = 20
_view_link_records: Dict[str, deque] = defaultdict(deque)
_view_link_lock = Lock()


class IPConcurrencyGuard:
    """
    单 IP 并发搜索上下文管理器，自动增加和释放 active 计数。
    """
    def __init__(self, ip: str):
        self.ip = ip

    def __enter__(self):
        with _lock:
            _active_searches[self.ip] += 1

    def __exit__(self, exc_type, exc_val, exc_tb):
        with _lock:
            _active_searches[self.ip] = max(0, _active_searches[self.ip] - 1)


def check_request_security() -> Tuple[bool, str, int]:
    """
    针对客户端 IP 进行多层安全校验：
    1. IP 黑名单拦截
    2. 单 IP 最大并发数限制 (防止并发挂死服务器)
    3. 单 IP 滑动窗口频率限制

    :return: (is_allowed, error_message, http_status_code)
    """
    client_ip = get_current_client_ip()
    config = get_security_config()

    # 1. IP 黑名单校验 (单元测试模式下也必须保持校验)
    ip_blacklist: Set[str] = set(config.get("ip_blacklist", []))
    if client_ip in ip_blacklist:
        logger.warning(f"[安全拦截] 黑名单 IP 访问拒绝: {client_ip}")
        return False, "您的 IP 地址已被系统封禁，无法使用搜索服务", 403

    # 在单元测试模式下，避免频繁的 API 测试触发 429 导致不相干单元测试失败
    if has_app_context() and current_app.config.get("TESTING") and not current_app.config.get("ENABLE_SECURITY_RATE_LIMIT_IN_TESTS"):
        return True, "", 200

    # 已通过管理员登录态或分级应用令牌认证的请求，遵循各自令牌独立的每分钟限流策略，不受匿名公开搜索 5 次/分限制误伤
    if has_app_context():
        cached_auth = getattr(g, "_pan_relay_auth", None)
        if cached_auth and cached_auth.get("authenticated") and cached_auth.get("auth_type") in ("admin_cookie", "api_token"):
            return True, "", 200

    # 2. 单 IP 并发数限制
    max_concurrent = config.get("max_concurrent_searches", 1)
    with _lock:
        current_active = _active_searches.get(client_ip, 0)
        if current_active >= max_concurrent:
            logger.warning(f"[并发拦截] IP {client_ip} 已存在 {current_active} 个并发搜索任务")
            return False, "您上一次搜索尚未完成，请勿并发提交！", 429

    # 3. 滑动窗口频率限制
    rate_limit_per_min = config.get("rate_limit_per_minute", 5)
    now = time.time()
    records = _request_records[client_ip]

    with _lock:
        # 清理 60 秒窗口之外的历史记录
        while records and records[0] <= now - 60:
            records.popleft()

        if len(records) >= rate_limit_per_min:
            logger.warning(f"[频控拦截] IP {client_ip} 触发频率限制 ({len(records)}/min >= {rate_limit_per_min})")
            return False, f"请求过于频繁，单 IP 每分钟限 {rate_limit_per_min} 次搜索", 429

        records.append(now)

    return True, "", 200


class LinkCheckConcurrencyGuard:
    """单 IP 验链并发计数上下文管理器。"""

    def __init__(self, ip: str):
        self.ip = ip

    def __enter__(self):
        with _link_check_lock:
            _active_link_checks[self.ip] += 1

    def __exit__(self, exc_type, exc_val, exc_tb):
        with _link_check_lock:
            _active_link_checks[self.ip] = max(0, _active_link_checks[self.ip] - 1)


def has_valid_admin_token() -> bool:
    """判断当前请求是否携带有效的管理员登录态 JWT Cookie。"""
    token = request.cookies.get("token")
    if not token:
        return False
    try:
        import jwt
        jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
        return True
    except Exception:
        return False


def extract_request_api_key(data: Optional[dict] = None) -> str:
    """从 Header / Query / JSON Body 中提取调用方传入的 API Key。"""
    payload = data if isinstance(data, dict) else {}
    req_key = (
        request.headers.get("X-API-Key")
        or request.headers.get("X-Api-Key")
        or request.args.get("api_key")
        or payload.get("api_key")
    )
    if not req_key and request.headers.get("Authorization"):
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            req_key = auth[7:].strip()
        else:
            req_key = auth.strip()
    return str(req_key or "").strip()


def _check_token_rate_limit(token_id: int, limit_per_min: int) -> Tuple[bool, str, int]:
    """按单个应用令牌的每分钟上限执行滑动窗口频控。"""
    if not limit_per_min or limit_per_min <= 0:
        return True, "", 200
    now = time.time()
    with _token_rate_lock:
        records = _token_rate_records[int(token_id)]
        while records and records[0] <= now - 60:
            records.popleft()
        if len(records) >= limit_per_min:
            return False, f"当前令牌触发频率限制（每分钟上限 {limit_per_min} 次）", 429
        records.append(now)
    return True, "", 200


def resolve_request_auth(data: Optional[dict] = None, record_usage: bool = False) -> Dict[str, Any]:
    """
    统一解析当前请求的身份与权限范围：
    1. 有效管理员 Cookie JWT -> 拥有全部 scope
    2. 分级应用令牌（api_tokens 表）-> 校验激活、有效期与单令牌频控
    3. 兼容旧版单一 transfer_api_key -> 授予 search/transfer/metrics（不含 admin）
    """
    if has_app_context():
        cached = getattr(g, "_pan_relay_auth", None)
        if cached is not None:
            return cached

    def _cache(result: Dict[str, Any]) -> Dict[str, Any]:
        if has_app_context():
            g._pan_relay_auth = result
        return result

    if has_valid_admin_token():
        return _cache({
            "authenticated": True,
            "provided": True,
            "auth_type": "admin_cookie",
            "name": "admin",
            "token_id": None,
            "token_prefix": None,
            "scopes": ["search", "transfer", "metrics", "admin"],
            "status": 200,
            "error": "",
        })

    req_key = extract_request_api_key(data)
    if not req_key:
        return _cache({
            "authenticated": False,
            "provided": False,
            "auth_type": None,
            "name": None,
            "token_id": None,
            "token_prefix": None,
            "scopes": [],
            "status": 401,
            "error": "缺少访问授权令牌（请通过 Authorization: Bearer <token> 或 X-API-Key 传入）",
        })

    from src.db.api_tokens import get_token_by_raw, record_token_usage

    token_row = get_token_by_raw(req_key)
    if token_row is not None:
        if not token_row.get("is_active"):
            return _cache({
                "authenticated": False,
                "provided": True,
                "auth_type": "api_token",
                "name": token_row.get("name"),
                "token_id": token_row.get("id"),
                "token_prefix": token_row.get("token_prefix"),
                "scopes": [],
                "status": 401,
                "error": "该应用令牌已被停用",
            })
        if token_row.get("is_expired"):
            return _cache({
                "authenticated": False,
                "provided": True,
                "auth_type": "api_token",
                "name": token_row.get("name"),
                "token_id": token_row.get("id"),
                "token_prefix": token_row.get("token_prefix"),
                "scopes": [],
                "status": 401,
                "error": "该应用令牌已过期",
            })
        rate_ok, rate_msg, rate_status = _check_token_rate_limit(
            int(token_row["id"]), int(token_row.get("rate_limit_per_min") or 0)
        )
        if not rate_ok:
            return _cache({
                "authenticated": False,
                "provided": True,
                "auth_type": "api_token",
                "name": token_row.get("name"),
                "token_id": token_row.get("id"),
                "token_prefix": token_row.get("token_prefix"),
                "scopes": [],
                "status": rate_status,
                "error": rate_msg,
            })
        if record_usage:
            record_token_usage(int(token_row["id"]))
        scopes = list(token_row.get("scopes") or [])
        if "admin" in scopes:
            scopes = ["search", "transfer", "metrics", "admin"]
        return _cache({
            "authenticated": True,
            "provided": True,
            "auth_type": "api_token",
            "name": token_row.get("name"),
            "token_id": token_row.get("id"),
            "token_prefix": token_row.get("token_prefix"),
            "scopes": scopes,
            "status": 200,
            "error": "",
        })

    expected_api_key = get_transfer_api_key()
    if expected_api_key and hmac.compare_digest(req_key, expected_api_key):
        return _cache({
            "authenticated": True,
            "provided": True,
            "auth_type": "legacy_api_key",
            "name": "transfer_api_key",
            "token_id": None,
            "token_prefix": None,
            "scopes": ["search", "transfer", "metrics"],
            "status": 200,
            "error": "",
        })

    return _cache({
        "authenticated": False,
        "provided": True,
        "auth_type": None,
        "name": None,
        "token_id": None,
        "token_prefix": None,
        "scopes": [],
        "status": 401,
        "error": "API Key 或应用令牌无效，缺乏有效授权",
    })


def verify_api_key_if_configured(
    data: Optional[dict] = None,
    required_scope: Optional[str] = None,
    require_auth: bool = False,
) -> Tuple[bool, str, int]:
    """
    校验 API 访问授权（向后兼容旧版 transfer_api_key，并支持分级 api_tokens 与 Scope 检查）：
    - require_auth=True 时必须携带有效管理员登录态或分级令牌；
    - 一旦请求携带了令牌/API Key，必校验其有效性及 required_scope；
    - 当后台配置了全局 transfer_api_key 且未传令牌时，按原策略拦截返回 401。
    """
    auth = resolve_request_auth(data=data, record_usage=True)
    if auth["authenticated"]:
        if required_scope and required_scope not in auth["scopes"]:
            return False, f"当前授权令牌缺少 '{required_scope}' 权限", 403
        return True, "", 200

    # 调用方显式携带了凭证但校验失败/被停用/过期/限流，直接返回对应错误
    if auth["provided"]:
        return False, auth["error"], auth["status"]

    # 强制认证端点（如 admin 接口、auth/me）绝不允许匿名访问
    if require_auth:
        return False, auth["error"], 401

    # 兼容既有行为：若后台设置了全局 transfer_api_key，未提供凭证时拒绝
    if get_transfer_api_key():
        return False, "API Key 校验失败，缺乏调用的有效授权", 401

    return True, "", 200


def _normalize_host(raw_host: str) -> str:
    host = (raw_host or "").split(",")[0].strip().lower()
    if not host:
        return ""
    if "://" in host:
        parsed = urlparse(host)
        return (parsed.netloc or "").lower()
    return host


def verify_same_origin_request() -> Tuple[bool, str, int]:
    """
    校验前台专用接口的同源来源，拦截无 Origin/Referer 或跨站脚本直接白嫖调用。
    管理员已登录态或携带有效 API Key 的请求直接放行。
    """
    if has_valid_admin_token():
        return True, "", 200

    auth = resolve_request_auth(data=request.get_json(silent=True), record_usage=False)
    if auth["authenticated"]:
        return True, "", 200

    sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "same-site"):
        logger.warning(f"[来源拦截] 跨站 Sec-Fetch-Site={sec_fetch_site} 访问 {request.path}")
        return False, "禁止跨站调用本站验链接口", 403

    from src.services.log_service import is_trusted_proxy_request

    allowed_hosts = set()
    host_candidates = [request.host or ""]
    if is_trusted_proxy_request():
        host_candidates.insert(0, request.headers.get("X-Forwarded-Host", ""))
    for candidate in host_candidates:
        normalized = _normalize_host(candidate)
        if normalized:
            allowed_hosts.add(normalized)
            allowed_hosts.add(normalized.split(":")[0])

    origin = (request.headers.get("Origin") or "").strip()
    referer = (request.headers.get("Referer") or "").strip()

    if not origin and not referer:
        logger.warning(f"[来源拦截] 缺少 Origin/Referer 访问 {request.path} (IP: {get_current_client_ip()})")
        return False, "禁止非本站来源直接调用验链接口", 403

    for header_val in (origin, referer):
        if not header_val:
            continue
        parsed = urlparse(header_val)
        netloc = (parsed.netloc or "").lower()
        hostname = (parsed.hostname or "").lower()
        if netloc in allowed_hosts or (hostname and hostname in allowed_hosts):
            return True, "", 200

    logger.warning(
        f"[来源拦截] 非法来源访问 {request.path} (Origin={origin}, Referer={referer}, Host={request.host}, IP={get_current_client_ip()})"
    )
    return False, "禁止跨站或非本站来源调用验链接口", 403


def check_link_check_security(batch_size: int = 1) -> Tuple[bool, str, int]:
    """
    验链接口多层安全校验：
    1. IP 黑名单拦截
    2. 单次批量检测条数上限
    3. 单 IP 并发验链数限制
    4. 单 IP 滑动窗口请求次数与链接条数频率限制
    """
    client_ip = get_current_client_ip()
    config = get_security_config()

    ip_blacklist: Set[str] = set(config.get("ip_blacklist", []))
    if client_ip in ip_blacklist:
        logger.warning(f"[安全拦截] 黑名单 IP 访问验链接口被拒绝: {client_ip}")
        return False, "您的 IP 地址已被系统封禁，无法使用验链服务", 403

    if batch_size > MAX_LINK_CHECK_BATCH_SIZE:
        logger.warning(f"[验链拦截] IP {client_ip} 单次批量检测条数超限: {batch_size} > {MAX_LINK_CHECK_BATCH_SIZE}")
        return False, f"单次批量检测最多支持 {MAX_LINK_CHECK_BATCH_SIZE} 条链接", 400

    if has_app_context() and current_app.config.get("TESTING") and not current_app.config.get("ENABLE_SECURITY_RATE_LIMIT_IN_TESTS"):
        return True, "", 200

    now = time.time()
    with _link_check_lock:
        current_active = _active_link_checks.get(client_ip, 0)
        if current_active >= LINK_CHECK_MAX_CONCURRENT_PER_IP:
            logger.warning(f"[验链并发拦截] IP {client_ip} 并发验链数已达上限 ({current_active})")
            return False, "验链请求并发过高，请稍后再试", 429

        req_records = _link_check_req_records[client_ip]
        while req_records and req_records[0] <= now - 60:
            req_records.popleft()
        if len(req_records) >= LINK_CHECK_RATE_LIMIT_REQS_PER_MIN:
            logger.warning(f"[验链频控拦截] IP {client_ip} 触发请求频率限制 ({len(req_records)}/min)")
            return False, f"验链请求过于频繁，单 IP 每分钟限 {LINK_CHECK_RATE_LIMIT_REQS_PER_MIN} 次", 429

        item_records = _link_check_item_records[client_ip]
        while item_records and item_records[0][0] <= now - 60:
            item_records.popleft()
        recent_items = sum(cnt for _, cnt in item_records)
        effective_batch = max(1, int(batch_size or 1))
        if recent_items + effective_batch > LINK_CHECK_RATE_LIMIT_ITEMS_PER_MIN:
            logger.warning(
                f"[验链频控拦截] IP {client_ip} 触发链接条数限制 ({recent_items}+{effective_batch} > {LINK_CHECK_RATE_LIMIT_ITEMS_PER_MIN}/min)"
            )
            return False, f"验链配额已达上限，单 IP 每分钟最多检测 {LINK_CHECK_RATE_LIMIT_ITEMS_PER_MIN} 条链接", 429

        req_records.append(now)
        item_records.append((now, effective_batch))

    return True, "", 200


def generate_frontend_token(now_ts: Optional[int] = None) -> str:
    """生成绑定服务端密钥的短期前台接口签名令牌（ts.sig），防止脚本直接脱离页面调用。"""
    ts = int(now_ts if now_ts is not None else time.time())
    msg = f"pan-relay-fe:{ts}".encode("utf-8")
    key = str(SECRET_KEY or "pan-relay-default-secret").encode("utf-8")
    sig = hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]
    return f"{ts}.{sig}"


def verify_frontend_token() -> Tuple[bool, str, int]:
    """
    校验前台接口请求携带的短期签名令牌（Header X-Frontend-Token 或 Query ft）。
    管理员已登录态或携带有效 API Key 的请求直接放行。
    """
    if has_valid_admin_token():
        return True, "", 200

    auth = resolve_request_auth(data=request.get_json(silent=True), record_usage=False)
    if auth["authenticated"]:
        return True, "", 200

    raw_token = (
        request.headers.get("X-Frontend-Token")
        or request.args.get("ft")
        or ""
    ).strip()
    if not raw_token or "." not in raw_token:
        logger.warning(f"[签名拦截] 缺少前台签名令牌访问 {request.path} (IP: {get_current_client_ip()})")
        return False, "缺少有效的前台访问令牌，请刷新页面后重试", 403

    parts = raw_token.split(".", 1)
    try:
        ts = int(parts[0])
    except ValueError:
        return False, "前台访问令牌格式无效，请刷新页面后重试", 403

    now = int(time.time())
    if abs(now - ts) > FRONTEND_TOKEN_TTL_SECONDS:
        logger.warning(f"[签名拦截] 前台签名令牌已过期访问 {request.path} (IP: {get_current_client_ip()})")
        return False, "前台访问令牌已过期，请刷新页面后重试", 403

    expected = generate_frontend_token(now_ts=ts)
    if not hmac.compare_digest(raw_token, expected):
        logger.warning(f"[签名拦截] 前台签名令牌校验失败访问 {request.path} (IP: {get_current_client_ip()})")
        return False, "前台访问令牌校验失败", 403

    return True, "", 200


def check_view_link_security() -> Tuple[bool, str, int]:
    """前台动态转存/查看链接接口（/api/view-link）安全校验：黑名单 + 单 IP 频率限制。"""
    client_ip = get_current_client_ip()
    config = get_security_config()

    ip_blacklist: Set[str] = set(config.get("ip_blacklist", []))
    if client_ip in ip_blacklist:
        logger.warning(f"[安全拦截] 黑名单 IP 访问查看链接接口被拒绝: {client_ip}")
        return False, "您的 IP 地址已被系统封禁", 403

    if has_app_context() and current_app.config.get("TESTING") and not current_app.config.get("ENABLE_SECURITY_RATE_LIMIT_IN_TESTS"):
        return True, "", 200

    now = time.time()
    with _view_link_lock:
        records = _view_link_records[client_ip]
        while records and records[0] <= now - 60:
            records.popleft()
        if len(records) >= VIEW_LINK_RATE_LIMIT_PER_MIN:
            logger.warning(f"[频控拦截] IP {client_ip} 触发查看链接频率限制 ({len(records)}/min)")
            return False, f"操作过于频繁，单 IP 每分钟最多请求 {VIEW_LINK_RATE_LIMIT_PER_MIN} 次", 429
        records.append(now)

    return True, "", 200



