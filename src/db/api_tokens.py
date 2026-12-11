"""分级应用令牌（API / CLI / MCP Token）持久化层。

安全约定：
- 数据库仅存储 SHA-256 哈希与脱敏前缀，绝不明文持久化完整令牌；
- 明文令牌仅在创建时返回一次，后续列表与校验均基于哈希匹配。
"""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.db.connection import Error, db_cursor, get_db_connection

logger = logging.getLogger(__name__)

# 规范权限范围及展示说明
VALID_SCOPES: Tuple[str, ...] = ("search", "transfer", "metrics", "admin")
SCOPE_DESCRIPTIONS: Dict[str, str] = {
    "search": "搜索资源与链接有效性检测",
    "transfer": "动态转存换链（生成站长分享链接）",
    "metrics": "查看资源库列表与分享转化统计",
    "admin": "站长全权（永久入库、触发转化同步、查看脱敏账号容量）",
}
TOKEN_PREFIX_TAG = "pr_"


def normalize_scopes(raw_scopes: Any) -> List[str]:
    """将字符串或列表形式的权限范围归一化为有序合法列表。"""
    if isinstance(raw_scopes, str):
        items: Iterable[str] = [part.strip().lower() for part in raw_scopes.split(",")]
    elif isinstance(raw_scopes, (list, tuple, set)):
        items = [str(part).strip().lower() for part in raw_scopes]
    else:
        items = []

    picked = {item for item in items if item in VALID_SCOPES}
    # 保持固定声明顺序，便于存储与对比
    return [scope for scope in VALID_SCOPES if scope in picked]


def hash_token(raw_token: str) -> str:
    """计算令牌 SHA-256 十六进制摘要。"""
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


def _is_expired(expires_at: Optional[str]) -> bool:
    if not expires_at:
        return False
    try:
        dt = datetime.strptime(str(expires_at)[:19], "%Y-%m-%d %H:%M:%S")
        return datetime.now() >= dt
    except ValueError:
        return False


def _serialize_token_row(row: Dict[str, Any]) -> Dict[str, Any]:
    scopes = normalize_scopes(row.get("scopes") or "")
    expires_at = str(row["expires_at"]) if row.get("expires_at") else None
    return {
        "id": int(row["id"]),
        "name": str(row.get("name") or ""),
        "token_prefix": str(row.get("token_prefix") or ""),
        "scopes": scopes,
        "is_active": bool(row.get("is_active", 1)),
        "is_expired": _is_expired(expires_at),
        "rate_limit_per_min": int(row.get("rate_limit_per_min") or 0),
        "expires_at": expires_at,
        "last_used_at": str(row["last_used_at"]) if row.get("last_used_at") else None,
        "usage_count": int(row.get("usage_count") or 0),
        "created_at": str(row["created_at"]) if row.get("created_at") else None,
    }


def create_api_token(
    name: str,
    scopes: Any,
    rate_limit_per_min: int = 60,
    expires_in_days: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """创建分级应用令牌，返回包含一次性明文 token 的完整记录。"""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("令牌名称不能为空")
    if len(clean_name) > 100:
        raise ValueError("令牌名称不能超过 100 个字符")

    clean_scopes = normalize_scopes(scopes)
    if not clean_scopes:
        raise ValueError(f"至少需要选择一个有效权限范围: {', '.join(VALID_SCOPES)}")

    limit_val = max(0, min(int(rate_limit_per_min or 0), 10000))
    expires_at: Optional[str] = None
    if expires_in_days is not None and str(expires_in_days).strip() != "":
        days_int = int(expires_in_days)
        if days_int > 0:
            expires_at = (datetime.now() + timedelta(days=days_int)).strftime("%Y-%m-%d %H:%M:%S")

    raw_token = f"{TOKEN_PREFIX_TAG}{secrets.token_urlsafe(32)}"
    token_prefix = raw_token[:12] + "..."
    token_hash = hash_token(raw_token)
    scopes_str = ",".join(clean_scopes)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_db_connection()
    if not conn:
        return None
    cursor = conn.cursor(as_dict=True)
    try:
        cursor.execute(
            """
            INSERT INTO api_tokens
            (name, token_prefix, token_hash, scopes, is_active, rate_limit_per_min, expires_at, created_at)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (clean_name, token_prefix, token_hash, scopes_str, limit_val, expires_at, now_str),
        )
        token_id = cursor.lastrowid
        conn.commit()
        cursor.execute("SELECT * FROM api_tokens WHERE id = ?", (token_id,))
        row = cursor.fetchone()
        if not row:
            return None
        result = _serialize_token_row(row)
        result["token"] = raw_token
        return result
    except Error as exc:
        logger.error("创建应用令牌失败: %s", exc)
        conn.rollback()
        return None
    finally:
        cursor.close()
        conn.close()


def list_api_tokens() -> List[Dict[str, Any]]:
    """列出所有已签发令牌（脱敏，绝不返回哈希或明文）。"""
    with db_cursor(as_dict=True) as cursor:
        if cursor is None:
            return []
        cursor.execute("SELECT * FROM api_tokens ORDER BY id DESC")
        return [_serialize_token_row(row) for row in (cursor.fetchall() or [])]


def get_token_by_raw(raw_token: str) -> Optional[Dict[str, Any]]:
    """根据明文令牌哈希查询记录。"""
    candidate = str(raw_token or "").strip()
    if not candidate:
        return None
    digest = hash_token(candidate)
    with db_cursor(as_dict=True) as cursor:
        if cursor is None:
            return None
        cursor.execute("SELECT * FROM api_tokens WHERE token_hash = ? LIMIT 1", (digest,))
        row = cursor.fetchone()
        return _serialize_token_row(row) if row else None


def record_token_usage(token_id: int) -> None:
    """累加令牌调用次数并刷新最后活跃时间。"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db_connection()
    if not conn:
        return
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            UPDATE api_tokens
            SET usage_count = COALESCE(usage_count, 0) + 1,
                last_used_at = ?
            WHERE id = ?
            """,
            (now_str, int(token_id)),
        )
        conn.commit()
    except Error as exc:
        logger.warning("更新令牌使用记录失败 (id=%s): %s", token_id, exc)
        conn.rollback()
    finally:
        cursor.close()
        conn.close()


def update_api_token_status(token_id: int, is_active: bool) -> bool:
    """启用或停用指定令牌。"""
    conn = get_db_connection()
    if not conn:
        return False
    cursor = conn.cursor()
    try:
        cursor.execute(
            "UPDATE api_tokens SET is_active = ? WHERE id = ?",
            (1 if is_active else 0, int(token_id)),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Error as exc:
        logger.error("更新令牌状态失败 (id=%s): %s", token_id, exc)
        conn.rollback()
        return False
    finally:
        cursor.close()
        conn.close()


def delete_api_token(token_id: int) -> bool:
    """永久吊销并删除指定令牌。"""
    conn = get_db_connection()
    if not conn:
        return False
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM api_tokens WHERE id = ?", (int(token_id),))
        conn.commit()
        return cursor.rowcount > 0
    except Error as exc:
        logger.error("删除令牌失败 (id=%s): %s", token_id, exc)
        conn.rollback()
        return False
    finally:
        cursor.close()
        conn.close()
