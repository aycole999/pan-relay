import json
import logging
import os
import threading
from typing import Any, Dict, Optional, Tuple

import src.db.connection as conn_mod
from src.db.connection import Error, get_db_connection

logger = logging.getLogger(__name__)

# 进程内按 (db_path, config_key) 隔离的读缓存，避免单次页面渲染反复新建 SQLite 连接
_CACHE_LOCK = threading.RLock()
_CONFIG_CACHE: Dict[Tuple[str, str], Optional[str]] = {}


def _cache_key(config_key: str) -> Tuple[str, str]:
    db_path = os.path.abspath(str(conn_mod.SQLITE_DB_PATH or ""))
    return (db_path, str(config_key))


def clear_config_cache(config_key: Optional[str] = None) -> None:
    """清空全部或指定键的系统配置缓存（便于测试或外部直接变更数据库后刷新）。"""
    with _CACHE_LOCK:
        if config_key is None:
            _CONFIG_CACHE.clear()
        else:
            _CONFIG_CACHE.pop(_cache_key(config_key), None)


def get_config_value(config_key: str) -> Optional[str]:
    ck = _cache_key(config_key)
    with _CACHE_LOCK:
        if ck in _CONFIG_CACHE:
            return _CONFIG_CACHE[ck]

    conn = get_db_connection()
    if not conn:
        return None

    cursor = None
    try:
        cursor = conn.cursor(as_dict=True)
        cursor.execute(
            "SELECT config_value FROM system_config WHERE config_key = ?",
            (config_key,),
        )
        row = cursor.fetchone()
        val = row["config_value"] if row else None
        with _CACHE_LOCK:
            _CONFIG_CACHE[ck] = val
        return val
    except Error as err:
        logger.error(f"读取系统配置 {config_key} 失败: {err}")
        return None
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()


def set_config_value(config_key: str, config_value: Dict[str, Any]) -> bool:
    conn = get_db_connection()
    if not conn:
        return False

    serialized = json.dumps(config_value, ensure_ascii=True)
    cursor = None
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO system_config (config_key, config_value)
            VALUES (?, ?)
            ON CONFLICT(config_key) DO UPDATE SET config_value = excluded.config_value, updated_at = datetime('now')
            """,
            (config_key, serialized),
        )
        conn.commit()
        with _CACHE_LOCK:
            _CONFIG_CACHE[_cache_key(config_key)] = serialized
        return True
    except Error as err:
        logger.error(f"保存系统配置 {config_key} 失败: {err}")
        conn.rollback()
        return False
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()


def delete_config_value(config_key: str) -> bool:
    conn = get_db_connection()
    if not conn:
        return False

    cursor = None
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM system_config WHERE config_key = ?", (config_key,))
        conn.commit()
        with _CACHE_LOCK:
            _CONFIG_CACHE.pop(_cache_key(config_key), None)
        return True
    except Error as err:
        logger.error(f"删除系统配置 {config_key} 失败: {err}")
        conn.rollback()
        return False
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()
