"""引流素材包文件管理器与云端小号浏览/一键发布服务。

核心设计：
- 本地素材包支持多级子文件夹、拖拽上传、在线文本编辑（含变量实时预览）、原地重命名、
  批量删除与发前风控/关键词递归自检。
- 发布时严格选用 ``account_role='ad_source'`` 的引流专用小号，按版本目录递归上传，
  并将顶层文件与子目录 ID 直接打包生成永久有效分享链接，完全镜像本地文件管理器结构。
- 同时提供「云端小号浏览」能力：实时查看百度/迅雷小号真实云盘目录、新建云端目录、
  直接上传、勾选云端已有文件一键生成永久引流分享并回填配置，以及清理旧目录。
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Tuple

import src.db.connection as conn_mod
from src.db.accounts import get_account_by_id, get_accounts_by_cloud, get_all_accounts
from src.db.connection import Error, get_db_connection
from src.services.account_pool_manager import AccountPoolManager
from src.services.system_config_service import (
    get_ad_filter_config,
    get_custom_ad_injection_config,
    get_site_base_url,
    get_site_name,
    save_custom_ad_injection_config,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PRESET_ASSETS_DIR = os.path.join(PROJECT_ROOT, "static", "ad_presets")

ALLOWED_FILE_EXTS = {
    ".txt", ".md",
    ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".mp4", ".mov",
    ".dzip", ".zip", ".7z", ".rar",
    ".pdf", ".doc", ".docx", ".html",
}
TEXT_FILE_EXTS = {".txt", ".md"}
IMAGE_FILE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VIDEO_FILE_EXTS = {".mp4", ".mov"}
ARCHIVE_FILE_EXTS = {".dzip", ".zip", ".7z", ".rar"}
MAX_FILE_SIZE_MB = 200
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024  # 200 MB
MAX_FILES_PER_PACKAGE = 30
MAX_DIR_DEPTH = 4

# 一期优先支持一键上传发布与云端浏览的网盘平台映射
PUBLISH_CLOUD_ALIASES: Dict[str, Tuple[str, str]] = {
    "baidu": ("百度网盘", "baidu"),
    "百度": ("百度网盘", "baidu"),
    "百度网盘": ("百度网盘", "baidu"),
    "xunlei": ("迅雷网盘", "xunlei"),
    "迅雷": ("迅雷网盘", "xunlei"),
    "迅雷网盘": ("迅雷网盘", "xunlei"),
}

SUPPORTED_PUBLISH_CLOUDS = [
    {"cloud_name": "百度网盘", "disk_key": "baidu"},
    {"cloud_name": "迅雷网盘", "disk_key": "xunlei"},
]

PLATFORM_RISK_KEYWORDS = [
    "微信", "微信号", "加v", "vx", "v信", "二维码", "扫码进群",
    "加群", "qq群", "q群", "电报", "telegram", "免费领", "刷单", "兼职",
]

_SAFE_SEGMENT_BAD_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


def _get_packages_root_dir() -> str:
    """获取引流素材包持久化根目录（跟随 SQLITE_DB_PATH 所在目录，天然支持 Docker 卷与测试隔离）。"""
    db_dir = os.path.dirname(os.path.abspath(conn_mod.SQLITE_DB_PATH))
    root = os.path.join(db_dir, "ad_packages")
    os.makedirs(root, exist_ok=True)
    return root


def _get_package_dir(pkg_id: int) -> str:
    path = os.path.join(_get_packages_root_dir(), str(int(pkg_id)))
    os.makedirs(path, exist_ok=True)
    return path


def _sanitize_segment(name: str, *, is_file: bool = False) -> str:
    raw = str(name or "").strip()
    if not raw or raw in (".", "..") or "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError("名称无效，不能包含路径分隔符或相对路径")
    cleaned = _SAFE_SEGMENT_BAD_RE.sub("", raw).strip().lstrip(".")
    if not cleaned:
        raise ValueError("名称不能为空")
    if len(cleaned) > 120:
        raise ValueError("名称不能超过 120 个字符")
    if is_file:
        ext = os.path.splitext(cleaned)[1].lower()
        if ext not in ALLOWED_FILE_EXTS:
            raise ValueError(
                f"不支持的文件类型: {ext or '无后缀'}，仅支持 {', '.join(sorted(ALLOWED_FILE_EXTS))}"
            )
    return cleaned


def sanitize_package_filename(filename: str) -> str:
    """严格清洗并校验单级文件名，阻止路径穿越与不支持的扩展名。"""
    return _sanitize_segment(filename, is_file=True)


def sanitize_package_relpath(
    rel_path: str,
    *,
    allow_empty: bool = False,
    expect_file: bool = False,
) -> str:
    """清洗并校验包内相对路径（支持多级子目录，统一使用 '/' 分隔，杜绝路径穿越）。"""
    raw = str(rel_path or "").strip().replace("\\", "/")
    if raw.startswith("/") or ".." in raw.split("/"):
        raise ValueError("路径无效，不允许绝对路径或上级目录跳转")
    parts = [p for p in raw.split("/") if p]
    if not parts:
        if allow_empty:
            return ""
        raise ValueError("路径不能为空")
    if len(parts) > MAX_DIR_DEPTH + (1 if expect_file else 0):
        raise ValueError(f"目录层级过深，最多支持 {MAX_DIR_DEPTH} 级子目录")

    clean_parts: List[str] = []
    for idx, seg in enumerate(parts):
        is_last_file = expect_file and (idx == len(parts) - 1)
        clean_parts.append(_sanitize_segment(seg, is_file=is_last_file))
    return "/".join(clean_parts)


def _resolve_safe_abs_path(pkg_id: int, rel_path: str) -> str:
    pkg_root = os.path.abspath(_get_package_dir(pkg_id))
    full = os.path.abspath(os.path.join(pkg_root, *rel_path.split("/"))) if rel_path else pkg_root
    if full != pkg_root and not full.startswith(pkg_root + os.sep):
        raise ValueError("非法路径访问")
    return full


def _list_package_files_recursive(pkg_id: int) -> List[Dict[str, Any]]:
    """递归列出引流包内所有文件（含子目录路径）。"""
    pkg_root = _get_package_dir(pkg_id)
    items: List[Dict[str, Any]] = []
    if not os.path.isdir(pkg_root):
        return items

    for dirpath, dirnames, filenames in os.walk(pkg_root):
        dirnames.sort()
        for entry in sorted(filenames):
            full = os.path.join(dirpath, entry)
            ext = os.path.splitext(entry)[1].lower()
            if ext not in ALLOWED_FILE_EXTS:
                continue
            rel = os.path.relpath(full, pkg_root).replace("\\", "/")
            stat_res = os.stat(full)
            mime, _ = mimetypes.guess_type(entry)
            items.append({
                "name": entry,
                "rel_path": rel,
                "dir": os.path.dirname(rel).replace("\\", "/"),
                "ext": ext,
                "size_bytes": stat_res.st_size,
                "is_text": ext in TEXT_FILE_EXTS,
                "is_image": ext in IMAGE_FILE_EXTS,
                "is_video": ext in VIDEO_FILE_EXTS,
                "is_archive": ext in ARCHIVE_FILE_EXTS,
                "mime_type": mime or "application/octet-stream",
                "updated_at": datetime.fromtimestamp(stat_res.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            })
    items.sort(key=lambda x: x["rel_path"].lower())
    return items


def get_package_folder_tree(pkg_id: int) -> List[Dict[str, Any]]:
    """返回引流包内所有子目录的树状/平铺导航列表，供左侧文件树渲染。"""
    pkg_root = _get_package_dir(pkg_id)
    folders: List[Dict[str, Any]] = []
    if not os.path.isdir(pkg_root):
        return folders

    for dirpath, dirnames, filenames in os.walk(pkg_root):
        dirnames.sort()
        if os.path.abspath(dirpath) == os.path.abspath(pkg_root):
            continue
        rel = os.path.relpath(dirpath, pkg_root).replace("\\", "/")
        depth = rel.count("/") + 1
        valid_files = [f for f in filenames if os.path.splitext(f)[1].lower() in ALLOWED_FILE_EXTS]
        folders.append({
            "name": os.path.basename(dirpath),
            "rel_path": rel,
            "depth": depth,
            "file_count": len(valid_files),
            "subdir_count": len(dirnames),
        })
    folders.sort(key=lambda x: x["rel_path"].lower())
    return folders


def list_package_entries(pkg_id: int, rel_dir: str = "") -> Dict[str, Any]:
    """列出指定引流包某个子目录（默认根目录）的直接子文件夹与文件，含面包屑导航。"""
    pkg = get_ad_package(pkg_id)
    if not pkg:
        raise LookupError("引流包不存在")

    clean_dir = sanitize_package_relpath(rel_dir, allow_empty=True, expect_file=False)
    target_dir = _resolve_safe_abs_path(pkg_id, clean_dir)
    if not os.path.isdir(target_dir):
        raise FileNotFoundError(f"目录不存在: {clean_dir}")

    entries: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(target_dir)):
        full = os.path.join(target_dir, name)
        rel = f"{clean_dir}/{name}" if clean_dir else name
        stat_res = os.stat(full)
        updated = datetime.fromtimestamp(stat_res.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        if os.path.isdir(full):
            child_count = sum(
                1 for child in os.listdir(full)
                if os.path.isdir(os.path.join(full, child))
                or os.path.splitext(child)[1].lower() in ALLOWED_FILE_EXTS
            )
            entries.append({
                "name": name,
                "rel_path": rel,
                "is_dir": True,
                "is_text": False,
                "is_image": False,
                "is_video": False,
                "is_archive": False,
                "ext": "",
                "size_bytes": 0,
                "child_count": child_count,
                "updated_at": updated,
            })
        elif os.path.isfile(full):
            ext = os.path.splitext(name)[1].lower()
            if ext not in ALLOWED_FILE_EXTS:
                continue
            mime, _ = mimetypes.guess_type(name)
            entries.append({
                "name": name,
                "rel_path": rel,
                "is_dir": False,
                "is_text": ext in TEXT_FILE_EXTS,
                "is_image": ext in IMAGE_FILE_EXTS,
                "is_video": ext in VIDEO_FILE_EXTS,
                "is_archive": ext in ARCHIVE_FILE_EXTS,
                "ext": ext,
                "mime_type": mime or "application/octet-stream",
                "size_bytes": stat_res.st_size,
                "child_count": 0,
                "updated_at": updated,
            })

    entries.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))

    breadcrumbs = [{"name": pkg["name"], "rel_path": ""}]
    if clean_dir:
        acc = ""
        for seg in clean_dir.split("/"):
            acc = f"{acc}/{seg}" if acc else seg
            breadcrumbs.append({"name": seg, "rel_path": acc})

    return {
        "package": pkg,
        "current_dir": clean_dir,
        "breadcrumbs": breadcrumbs,
        "folders_tree": get_package_folder_tree(pkg_id),
        "entries": entries,
    }


def audit_package_files(pkg_id: int) -> Dict[str, Any]:
    """对引流包执行递归发前自检：校验非空、自有广告过滤词冲突及网盘平台风控词。"""
    files = _list_package_files_recursive(pkg_id)
    folders = get_package_folder_tree(pkg_id)
    warnings: List[Dict[str, str]] = []
    errors: List[str] = []

    if not files:
        errors.append("引流包内暂无文件，请先新建说明文本或上传导航图片。")
        return {
            "ok": False,
            "errors": errors,
            "warnings": warnings,
            "file_count": 0,
            "folder_count": len(folders),
            "total_size_bytes": 0,
        }

    ad_filter_cfg = get_ad_filter_config()
    filter_keywords = [k for k in (ad_filter_cfg.get("keywords") or []) if k]
    pkg_dir = _get_package_dir(pkg_id)

    for folder in folders:
        hit_filter = [kw for kw in filter_keywords if kw in folder["name"].lower()]
        if hit_filter:
            warnings.append({
                "level": "warning",
                "file": f"{folder['rel_path']}/",
                "message": f"目录名命中自有广告过滤词 {hit_filter}，建议改名避免被其他净化逻辑误删。",
            })

    for item in files:
        rel_path = item["rel_path"]
        fname_lower = item["name"].lower()
        hit_filter = [kw for kw in filter_keywords if kw in fname_lower]
        if hit_filter:
            warnings.append({
                "level": "warning",
                "file": rel_path,
                "message": f"文件名命中自有广告过滤词 {hit_filter}，建议改名避免被其他净化逻辑误删。",
            })

        if item["is_text"]:
            full = _resolve_safe_abs_path(pkg_id, rel_path)
            try:
                with open(full, "r", encoding="utf-8", errors="ignore") as fh:
                    text = fh.read().lower()
                hit_risk = [kw for kw in PLATFORM_RISK_KEYWORDS if kw in text]
                if hit_risk:
                    warnings.append({
                        "level": "warning",
                        "file": rel_path,
                        "message": f"文本包含网盘高风控词 {hit_risk}，可能导致引流链接被和谐，建议引导回站点再承接。",
                    })
            except OSError:
                pass

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "file_count": len(files),
        "folder_count": len(folders),
        "total_size_bytes": sum(f["size_bytes"] for f in files),
    }


def ensure_default_ad_package() -> Optional[int]:
    """若尚无任何引流素材包，自动创建预置的默认「AY云盘搜 · 默认通用引流包」并拷贝预置素材。"""
    conn = get_db_connection()
    if not conn:
        return None
    try:
        cursor = conn.cursor(as_dict=True)
        cursor.execute("SELECT id FROM ad_packages ORDER BY is_default DESC, id ASC LIMIT 1")
        row = cursor.fetchone()
        if row:
            return int(row["id"])

        site_name = get_site_name() or "AY云盘搜"
        cursor.execute(
            """
            INSERT INTO ad_packages (name, description, is_default)
            VALUES (?, ?, 1)
            """,
            (
                f"{site_name} · 默认通用引流包",
                "低风控品牌引导包：含使用与补链说明文本 + 品牌导航卡片图，适合百度/迅雷小号一键发布。",
            ),
        )
        pkg_id = int(cursor.lastrowid)
        conn.commit()
    except Error as err:
        logger.error("初始化默认引流包失败: %s", err)
        return None
    finally:
        cursor.close()
        conn.close()

    pkg_dir = _get_package_dir(pkg_id)
    if os.path.isdir(PRESET_ASSETS_DIR):
        for fname in sorted(os.listdir(PRESET_ASSETS_DIR)):
            src = os.path.join(PRESET_ASSETS_DIR, fname)
            ext = os.path.splitext(fname)[1].lower()
            if os.path.isfile(src) and ext in ALLOWED_FILE_EXTS:
                dst = os.path.join(pkg_dir, fname)
                if not os.path.exists(dst):
                    shutil.copy2(src, dst)
    return pkg_id


def _enrich_package_row(row: Dict[str, Any]) -> Dict[str, Any]:
    pkg_id = int(row["id"])
    files = _list_package_files_recursive(pkg_id)
    folders_tree = get_package_folder_tree(pkg_id)
    audit = audit_package_files(pkg_id)
    return {
        "id": pkg_id,
        "name": row.get("name") or "",
        "description": row.get("description") or "",
        "is_default": bool(row.get("is_default")),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "files": files,
        "folders_tree": folders_tree,
        "file_count": len(files),
        "folder_count": len(folders_tree),
        "total_size_bytes": sum(f["size_bytes"] for f in files),
        "audit": audit,
    }


def list_ad_packages(auto_seed: bool = True) -> List[Dict[str, Any]]:
    if auto_seed:
        ensure_default_ad_package()
    conn = get_db_connection()
    if not conn:
        return []
    try:
        cursor = conn.cursor(as_dict=True)
        cursor.execute("SELECT * FROM ad_packages ORDER BY is_default DESC, id ASC")
        rows = cursor.fetchall()
        return [_enrich_package_row(r) for r in rows]
    except Error as err:
        logger.error("查询引流包列表失败: %s", err)
        return []
    finally:
        cursor.close()
        conn.close()


def get_ad_package(pkg_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    if not conn:
        return None
    try:
        cursor = conn.cursor(as_dict=True)
        cursor.execute("SELECT * FROM ad_packages WHERE id = ?", (int(pkg_id),))
        row = cursor.fetchone()
        return _enrich_package_row(row) if row else None
    except Error as err:
        logger.error("查询引流包(id=%s)失败: %s", pkg_id, err)
        return None
    finally:
        cursor.close()
        conn.close()


def create_ad_package(name: str, description: str = "", is_default: bool = False) -> Dict[str, Any]:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("引流包名称不能为空")
    if len(clean_name) > 80:
        raise ValueError("引流包名称不能超过 80 个字符")
    clean_desc = str(description or "").strip()[:300]

    conn = get_db_connection()
    if not conn:
        raise RuntimeError("数据库连接失败")
    try:
        cursor = conn.cursor()
        if is_default:
            cursor.execute("UPDATE ad_packages SET is_default = 0")
        cursor.execute(
            "INSERT INTO ad_packages (name, description, is_default) VALUES (?, ?, ?)",
            (clean_name, clean_desc, 1 if is_default else 0),
        )
        pkg_id = int(cursor.lastrowid)
        conn.commit()
    finally:
        cursor.close()
        conn.close()

    _get_package_dir(pkg_id)
    return get_ad_package(pkg_id)  # type: ignore[return-value]


def update_ad_package(
    pkg_id: int,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    is_default: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    existing = get_ad_package(pkg_id)
    if not existing:
        return None

    updates: List[str] = []
    params: List[Any] = []
    if name is not None:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("引流包名称不能为空")
        updates.append("name = ?")
        params.append(clean_name[:80])
    if description is not None:
        updates.append("description = ?")
        params.append(str(description).strip()[:300])
    if is_default is not None:
        updates.append("is_default = ?")
        params.append(1 if is_default else 0)

    if updates:
        conn = get_db_connection()
        if not conn:
            return None
        try:
            cursor = conn.cursor()
            if is_default:
                cursor.execute("UPDATE ad_packages SET is_default = 0")
            updates.append("updated_at = CURRENT_TIMESTAMP")
            params.append(int(pkg_id))
            cursor.execute(
                f"UPDATE ad_packages SET {', '.join(updates)} WHERE id = ?",
                tuple(params),
            )
            conn.commit()
        finally:
            cursor.close()
            conn.close()

    return get_ad_package(pkg_id)


def delete_ad_package(pkg_id: int) -> bool:
    existing = get_ad_package(pkg_id)
    if not existing:
        return False

    conn = get_db_connection()
    if not conn:
        return False
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ad_packages WHERE id = ?", (int(pkg_id),))
        conn.commit()
        deleted = cursor.rowcount > 0
    finally:
        cursor.close()
        conn.close()

    if deleted:
        pkg_dir = os.path.join(_get_packages_root_dir(), str(int(pkg_id)))
        shutil.rmtree(pkg_dir, ignore_errors=True)
    return deleted


def _touch_package(pkg_id: int) -> None:
    conn = get_db_connection()
    if not conn:
        return
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE ad_packages SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (int(pkg_id),),
        )
        conn.commit()
    except Error:
        pass
    finally:
        cursor.close()
        conn.close()


def create_package_folder(pkg_id: int, rel_dir: str, folder_name: str) -> Dict[str, Any]:
    """在指定引流包目录下新建子文件夹。"""
    if not get_ad_package(pkg_id):
        raise LookupError("引流包不存在")
    clean_parent = sanitize_package_relpath(rel_dir, allow_empty=True, expect_file=False)
    clean_folder = _sanitize_segment(folder_name, is_file=False)
    new_rel = f"{clean_parent}/{clean_folder}" if clean_parent else clean_folder
    new_rel = sanitize_package_relpath(new_rel, allow_empty=False, expect_file=False)

    target = _resolve_safe_abs_path(pkg_id, new_rel)
    if os.path.exists(target):
        raise ValueError(f"同名文件或文件夹已存在: {clean_folder}")
    os.makedirs(target, exist_ok=True)
    _touch_package(pkg_id)
    return list_package_entries(pkg_id, clean_parent)


def rename_package_entry(pkg_id: int, rel_path: str, new_name: str) -> Dict[str, Any]:
    """原地重命名包内文件或子文件夹。"""
    if not get_ad_package(pkg_id):
        raise LookupError("引流包不存在")
    clean_old = sanitize_package_relpath(rel_path, allow_empty=False, expect_file=False)
    old_abs = _resolve_safe_abs_path(pkg_id, clean_old)
    if not os.path.exists(old_abs):
        raise FileNotFoundError(f"目标不存在: {clean_old}")

    is_file = os.path.isfile(old_abs)
    clean_new_seg = _sanitize_segment(new_name, is_file=is_file)
    parent_rel = os.path.dirname(clean_old).replace("\\", "/")
    new_rel = f"{parent_rel}/{clean_new_seg}" if parent_rel else clean_new_seg
    new_abs = _resolve_safe_abs_path(pkg_id, new_rel)

    if old_abs == new_abs:
        return list_package_entries(pkg_id, parent_rel)
    if os.path.exists(new_abs):
        raise ValueError(f"目标名称已存在: {clean_new_seg}")

    os.rename(old_abs, new_abs)
    _touch_package(pkg_id)
    return list_package_entries(pkg_id, parent_rel)


def save_package_text_file(
    pkg_id: int,
    filename: str,
    content: str,
    *,
    rel_dir: str = "",
) -> Dict[str, Any]:
    """在指定引流包（或子目录）内新建或更新文本文件（.txt / .md）。"""
    if not get_ad_package(pkg_id):
        raise LookupError("引流包不存在")

    raw_target = f"{rel_dir.strip('/')}/{filename.strip('/')}" if rel_dir and "/" not in filename else filename
    safe_rel = sanitize_package_relpath(raw_target, allow_empty=False, expect_file=True)
    ext = os.path.splitext(safe_rel)[1].lower()
    if ext not in TEXT_FILE_EXTS:
        raise ValueError("在线编辑仅支持 .txt 或 .md 文本文件")

    raw_bytes = str(content or "").encode("utf-8")
    if not raw_bytes.strip():
        raise ValueError("文本文件内容不能为空")
    if len(raw_bytes) > MAX_FILE_SIZE_BYTES:
        raise ValueError(f"单文件大小不能超过 {MAX_FILE_SIZE_MB} MB")

    target = _resolve_safe_abs_path(pkg_id, safe_rel)
    if not os.path.exists(target) and len(_list_package_files_recursive(pkg_id)) >= MAX_FILES_PER_PACKAGE:
        raise ValueError(f"单个引流包最多包含 {MAX_FILES_PER_PACKAGE} 个文件")

    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as fh:
        fh.write(raw_bytes)
    _touch_package(pkg_id)
    return get_ad_package(pkg_id)  # type: ignore[return-value]


def _write_bytes_or_stream_with_limit(target_path: str, data_or_stream: Any) -> int:
    """以 1MB 分块流式落盘并强制校验单文件大小上限，兼容 bytes 与文件流对象。"""
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    if isinstance(data_or_stream, (bytes, bytearray, memoryview)):
        size = len(data_or_stream)
        if size <= 0:
            raise ValueError("上传文件内容为空")
        if size > MAX_FILE_SIZE_BYTES:
            raise ValueError(f"单文件大小不能超过 {MAX_FILE_SIZE_MB} MB")
        with open(target_path, "wb") as fh:
            fh.write(data_or_stream)
        return size

    tmp_path = f"{target_path}.uploading.{os.getpid()}"
    total = 0
    chunk_size = 1024 * 1024
    try:
        with open(tmp_path, "wb") as fh:
            while True:
                buf = data_or_stream.read(chunk_size)
                if not buf:
                    break
                total += len(buf)
                if total > MAX_FILE_SIZE_BYTES:
                    raise ValueError(f"单文件大小不能超过 {MAX_FILE_SIZE_MB} MB")
                fh.write(buf)
        if total <= 0:
            raise ValueError("上传文件内容为空")
        os.replace(tmp_path, target_path)
        return total
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def save_package_uploaded_file(
    pkg_id: int,
    filename: str,
    data_bytes: Any,
    *,
    rel_dir: str = "",
) -> Dict[str, Any]:
    """将上传的素材文件（支持 bytes 或流对象，<=200MB）写入指定引流包（支持子目录）。"""
    if not get_ad_package(pkg_id):
        raise LookupError("引流包不存在")

    clean_name = sanitize_package_filename(os.path.basename(str(filename or "")))
    clean_dir = sanitize_package_relpath(rel_dir, allow_empty=True, expect_file=False)
    safe_rel = f"{clean_dir}/{clean_name}" if clean_dir else clean_name
    safe_rel = sanitize_package_relpath(safe_rel, allow_empty=False, expect_file=True)

    target = _resolve_safe_abs_path(pkg_id, safe_rel)
    if not os.path.exists(target) and len(_list_package_files_recursive(pkg_id)) >= MAX_FILES_PER_PACKAGE:
        raise ValueError(f"单个引流包最多包含 {MAX_FILES_PER_PACKAGE} 个文件")

    _write_bytes_or_stream_with_limit(target, data_bytes)
    _touch_package(pkg_id)
    return get_ad_package(pkg_id)  # type: ignore[return-value]


def resolve_package_file_path(pkg_id: int, rel_path: str) -> Tuple[str, str, str]:
    """返回 (safe_rel_path, abs_path, mime_type)，供 send_file 流式/Range 返回大视频预览。"""
    if not get_ad_package(pkg_id):
        raise LookupError("引流包不存在")
    safe_rel = sanitize_package_relpath(rel_path, allow_empty=False, expect_file=True)
    target = _resolve_safe_abs_path(pkg_id, safe_rel)
    if not os.path.isfile(target):
        raise FileNotFoundError(f"文件不存在: {safe_rel}")
    mime, _ = mimetypes.guess_type(safe_rel)
    return safe_rel, target, mime or "application/octet-stream"


def read_package_file(pkg_id: int, rel_path: str) -> Tuple[str, bytes, str]:
    """返回 (safe_rel_path, raw_bytes, mime_type)。"""
    safe_rel, target, mime = resolve_package_file_path(pkg_id, rel_path)
    with open(target, "rb") as fh:
        data = fh.read()
    return safe_rel, data, mime


def delete_package_file(pkg_id: int, rel_path: str) -> Dict[str, Any]:
    """删除包内单个文件或整个子文件夹。"""
    if not get_ad_package(pkg_id):
        raise LookupError("引流包不存在")
    safe_rel = sanitize_package_relpath(rel_path, allow_empty=False, expect_file=False)
    target = _resolve_safe_abs_path(pkg_id, safe_rel)
    if not os.path.exists(target):
        raise FileNotFoundError(f"目标不存在: {safe_rel}")
    if os.path.isdir(target):
        shutil.rmtree(target)
    else:
        os.remove(target)
    _touch_package(pkg_id)
    return get_ad_package(pkg_id)  # type: ignore[return-value]


def delete_package_entries(pkg_id: int, rel_paths: List[str]) -> Dict[str, Any]:
    """批量删除包内选中的文件与子文件夹。"""
    if not get_ad_package(pkg_id):
        raise LookupError("引流包不存在")
    deleted = 0
    for rp in (rel_paths or []):
        safe_rel = sanitize_package_relpath(rp, allow_empty=False, expect_file=False)
        target = _resolve_safe_abs_path(pkg_id, safe_rel)
        if not os.path.exists(target):
            continue
        if os.path.isdir(target):
            shutil.rmtree(target)
        else:
            os.remove(target)
        deleted += 1
    if deleted:
        _touch_package(pkg_id)
    return {"deleted_count": deleted, "package": get_ad_package(pkg_id)}


def get_ad_source_account_summary() -> List[Dict[str, Any]]:
    """返回各支持一键发布网盘的引流专用小号就绪情况（脱敏，不含凭据）。"""
    result = []
    ad_cfg = get_custom_ad_injection_config()
    active_urls = ad_cfg.get("ad_share_urls") or {}
    for item in SUPPORTED_PUBLISH_CLOUDS:
        cloud_name = item["cloud_name"]
        disk_key = item["disk_key"]
        accounts = get_accounts_by_cloud(
            cloud_name, only_active=False, only_valid=False, account_role="ad_source"
        )
        safe_accs = [
            {
                "id": acc["id"],
                "account_name": acc.get("account_name") or "",
                "username": acc.get("username") or "",
                "is_active": bool(acc.get("is_active")),
                "is_valid": bool(acc.get("is_valid")),
            }
            for acc in accounts
        ]
        ready_accs = [a for a in safe_accs if a["is_active"] and a["is_valid"]]
        result.append({
            "cloud_name": cloud_name,
            "disk_key": disk_key,
            "ready": len(ready_accs) > 0,
            "active_count": sum(1 for a in safe_accs if a["is_active"]),
            "ready_count": len(ready_accs),
            "accounts": safe_accs,
            "current_ad_share_url": active_urls.get(disk_key, ""),
        })
    return result


def list_cloud_browser_accounts() -> List[Dict[str, Any]]:
    """列出可用于「云端浏览」的百度/迅雷账号（优先展示引流专用小号，脱敏无凭据）。"""
    supported_clouds = {item["cloud_name"] for item in SUPPORTED_PUBLISH_CLOUDS}
    all_accs = get_all_accounts()
    rows = []
    for acc in all_accs:
        if acc.get("cloud_name") not in supported_clouds:
            continue
        rows.append({
            "id": acc["id"],
            "cloud_name": acc["cloud_name"],
            "disk_key": PUBLISH_CLOUD_ALIASES[acc["cloud_name"]][1],
            "account_name": acc.get("account_name") or "",
            "username": acc.get("username") or "",
            "account_role": acc.get("account_role") or "transfer",
            "is_active": bool(acc.get("is_active")),
            "is_valid": bool(acc.get("is_valid")),
        })
    rows.sort(key=lambda r: (0 if r["account_role"] == "ad_source" else 1, r["cloud_name"], r["id"]))
    return rows


def _record_publication(
    *,
    package_id: int,
    cloud_name: str,
    account_id: Optional[int],
    account_name: str,
    remote_dir: str,
    share_url: str,
    file_names: List[str],
    status: str,
    error_message: Optional[str] = None,
) -> Optional[int]:
    conn = get_db_connection()
    if not conn:
        return None
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO ad_package_publications (
                package_id, cloud_name, account_id, account_name,
                remote_dir, share_url, file_names, status, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(package_id),
                cloud_name,
                account_id,
                account_name,
                remote_dir,
                share_url,
                json.dumps(file_names, ensure_ascii=False),
                status,
                error_message,
            ),
        )
        pub_id = int(cursor.lastrowid)
        conn.commit()
        return pub_id
    except Error as err:
        logger.error("记录引流包发布历史失败: %s", err)
        return None
    finally:
        cursor.close()
        conn.close()


def list_publications(package_id: Optional[int] = None, limit: int = 20) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    if not conn:
        return []
    try:
        cursor = conn.cursor(as_dict=True)
        if package_id is not None:
            cursor.execute(
                """
                SELECT p.*, pkg.name AS package_name
                FROM ad_package_publications p
                LEFT JOIN ad_packages pkg ON pkg.id = p.package_id
                WHERE p.package_id = ?
                ORDER BY p.id DESC
                LIMIT ?
                """,
                (int(package_id), max(1, min(int(limit), 100))),
            )
            rows = cursor.fetchall()
        else:
            cursor.execute(
                """
                SELECT p.*, pkg.name AS package_name
                FROM ad_package_publications p
                LEFT JOIN ad_packages pkg ON pkg.id = p.package_id
                ORDER BY p.id DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            )
            rows = cursor.fetchall()
        items = []
        for r in rows:
            try:
                fnames = json.loads(r.get("file_names") or "[]")
            except Exception:
                fnames = []
            pkg_label = r.get("package_name") or ("云端直选分享" if int(r["package_id"] or 0) == 0 else f"引流包 #{r['package_id']}")
            items.append({
                "id": r["id"],
                "package_id": r["package_id"],
                "package_name": pkg_label,
                "cloud_name": r["cloud_name"],
                "account_id": r.get("account_id"),
                "account_name": r.get("account_name") or "",
                "remote_dir": r.get("remote_dir") or "",
                "share_url": r.get("share_url") or "",
                "file_names": fnames if isinstance(fnames, list) else [],
                "status": r.get("status") or "unknown",
                "error_message": r.get("error_message") or "",
                "created_at": str(r.get("created_at") or ""),
            })
        return items
    except Error as err:
        logger.error("查询引流包发布历史失败: %s", err)
        return []
    finally:
        cursor.close()
        conn.close()


def render_text_placeholders(raw_text: str, site_url_override: str = "") -> str:
    site_name = get_site_name() or "AY云盘搜"
    site_url = (site_url_override or get_site_base_url() or "https://pan.aykeji.work").strip().rstrip("/")
    return raw_text.replace("{site_name}", site_name).replace("{site_url}", site_url)


# 兼容旧函数名
_render_text_placeholders = render_text_placeholders


def publish_package_to_disk(
    pkg_id: int,
    cloud_name_or_key: str,
    *,
    account_id: Optional[int] = None,
    auto_apply: bool = True,
    enable_injection: bool = False,
    site_url_override: str = "",
) -> Dict[str, Any]:
    """
    使用对应网盘的「引流专用小号」将指定引流包（含子目录结构）递归上传至新版本目录，
    将顶层文件/子目录 ID 直接打包生成永久有效分享链接，并自动回填到 custom_ad_injection_config。
    """
    pkg = get_ad_package(pkg_id)
    if not pkg:
        return {"success": False, "message": f"引流包 #{pkg_id} 不存在"}

    files = pkg.get("files") or []
    if not files:
        return {"success": False, "message": "引流包内暂无文件，请先添加说明文本或图片后再发布"}

    mapped = PUBLISH_CLOUD_ALIASES.get(str(cloud_name_or_key or "").strip().lower())
    if not mapped:
        return {
            "success": False,
            "message": f"暂不支持自动发布到网盘: {cloud_name_or_key}（一期优先支持百度网盘与迅雷网盘）",
        }
    cloud_name, disk_key = mapped

    # 1. 解析引流专用小号
    mgr = AccountPoolManager.get_instance()
    target_account: Optional[Dict[str, Any]] = None
    if account_id is not None:
        acc = get_account_by_id(int(account_id))
        if not acc:
            return {"success": False, "message": f"指定账号 #{account_id} 不存在"}
        if acc.get("cloud_name") != cloud_name:
            return {"success": False, "message": f"指定账号属于 {acc.get('cloud_name')}，与目标网盘 {cloud_name} 不匹配"}
        target_account = acc
    else:
        candidates = mgr.get_ad_source_accounts(cloud_name, only_active=True, only_valid=True)
        if not candidates:
            candidates = mgr.get_ad_source_accounts(cloud_name, only_active=True, only_valid=False)
        if candidates:
            target_account = candidates[0]

    if not target_account:
        err = (
            f"尚未配置「{cloud_name}」的引流专用小号。"
            f"请先前往「网盘账号」添加小号，并将账号用途设为「引流素材专用小号」。"
        )
        _record_publication(
            package_id=pkg_id,
            cloud_name=cloud_name,
            account_id=None,
            account_name="",
            remote_dir="",
            share_url="",
            file_names=[f["rel_path"] for f in files],
            status="failed",
            error_message=err,
        )
        return {"success": False, "message": err, "cloud_name": cloud_name, "disk_key": disk_key}

    acc_id = int(target_account["id"])
    acc_name = str(target_account.get("account_name") or f"{cloud_name}小号#{acc_id}")
    client = mgr.create_client_for_account(target_account)
    if not client:
        err = f"初始化 {cloud_name} 引流小号({acc_name})客户端失败，请检查账号凭证"
        _record_publication(
            package_id=pkg_id,
            cloud_name=cloud_name,
            account_id=acc_id,
            account_name=acc_name,
            remote_dir="",
            share_url="",
            file_names=[f["rel_path"] for f in files],
            status="failed",
            error_message=err,
        )
        return {"success": False, "message": err, "cloud_name": cloud_name, "disk_key": disk_key}

    version_tag = f"v{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    pkg_dir = _get_package_dir(pkg_id)
    tmp_dir = tempfile.mkdtemp(prefix="ad_pkg_pub_")
    uploaded_rel_names: List[str] = []
    top_level_share_ids: List[Any] = []
    remote_dir_display = f"/AY引流素材/{version_tag}"

    try:
        # 2. 在小号内创建独立版本目录并维护子目录 ID 映射
        if disk_key == "baidu":
            base_remote_dir = remote_dir_display
            if not client.ensure_dir(base_remote_dir):
                raise RuntimeError(getattr(client, "last_error", "") or f"百度小号创建目录失败: {base_remote_dir}")
            dir_cache: Dict[str, str] = {"": base_remote_dir}
            top_dirs_created: List[str] = []

            def _ensure_remote_subdir(rel_sub: str) -> str:
                if rel_sub in dir_cache:
                    return dir_cache[rel_sub]
                parent_rel = os.path.dirname(rel_sub).replace("\\", "/")
                if parent_rel:
                    _ensure_remote_subdir(parent_rel)
                full_remote = f"{base_remote_dir}/{rel_sub}"
                if not client.ensure_dir(full_remote):
                    raise RuntimeError(getattr(client, "last_error", "") or f"百度小号创建子目录失败: {full_remote}")
                dir_cache[rel_sub] = full_remote
                top_seg = rel_sub.split("/")[0]
                if top_seg not in top_dirs_created:
                    top_dirs_created.append(top_seg)
                return full_remote
        else:
            root_id = client.get_or_create_dir("AY引流素材", "")
            ver_id = client.get_or_create_dir(version_tag, root_id)
            if not ver_id:
                raise RuntimeError(getattr(client, "last_error", "") or "迅雷小号创建版本目录失败")
            dir_cache = {"": ver_id}
            top_dir_ids: Dict[str, str] = {}

            def _ensure_remote_subdir(rel_sub: str) -> str:
                if rel_sub in dir_cache:
                    return dir_cache[rel_sub]
                parent_rel = os.path.dirname(rel_sub).replace("\\", "/")
                parent_id = _ensure_remote_subdir(parent_rel)
                seg_name = os.path.basename(rel_sub)
                new_id = client.get_or_create_dir(seg_name, parent_id)
                if not new_id:
                    raise RuntimeError(getattr(client, "last_error", "") or f"迅雷小号创建子目录失败: {rel_sub}")
                dir_cache[rel_sub] = new_id
                if "/" not in rel_sub:
                    top_dir_ids[rel_sub] = new_id
                return new_id

        # 3. 递归上传全部文件（文本动态渲染占位符）
        for idx, item in enumerate(files):
            rel_path = item["rel_path"]
            rel_sub = item["dir"]
            fname = item["name"]
            src_path = _resolve_safe_abs_path(pkg_id, rel_path)
            upload_src = src_path

            if item["is_text"]:
                with open(src_path, "r", encoding="utf-8", errors="ignore") as fh:
                    rendered = render_text_placeholders(fh.read(), site_url_override=site_url_override)
                upload_src = os.path.join(tmp_dir, f"{idx}_{fname}")
                with open(upload_src, "w", encoding="utf-8") as out_fh:
                    out_fh.write(rendered)

            target_remote_dir = _ensure_remote_subdir(rel_sub) if rel_sub else dir_cache[""]
            up_res = client.upload_file(upload_src, target_remote_dir, remote_name=fname)
            if not up_res or not up_res.get("file_id"):
                detail = getattr(client, "last_error", "") or "上传接口未返回文件 ID"
                raise RuntimeError(f"上传文件 {rel_path} 失败: {detail}")

            uploaded_rel_names.append(rel_path)
            if not rel_sub:
                top_level_share_ids.append(up_res["file_id"])

        # 若包含子目录，将顶层子目录的远程 ID 也加入分享列表
        if disk_key == "baidu":
            for top_seg in top_dirs_created:
                top_dir_path = f"{base_remote_dir}/{top_seg}"
                dir_fs_id = client._get_file_id_by_path(top_dir_path)
                if not dir_fs_id:
                    raise RuntimeError(f"未能查询到百度子目录 fs_id: {top_dir_path}")
                top_level_share_ids.append(dir_fs_id)
        else:
            for top_seg in sorted(top_dir_ids.keys()):
                top_level_share_ids.append(top_dir_ids[top_seg])

        # 4. 打包顶层文件与子目录生成永久分享链接
        share_url = client.create_share_for_files(top_level_share_ids, title=pkg["name"])
        if not share_url:
            detail = getattr(client, "last_error", "") or "创建永久分享链接失败"
            raise RuntimeError(detail)

        # 5. 记录发布历史并按需自动回填 custom_ad_injection_config
        pub_id = _record_publication(
            package_id=pkg_id,
            cloud_name=cloud_name,
            account_id=acc_id,
            account_name=acc_name,
            remote_dir=remote_dir_display,
            share_url=share_url,
            file_names=uploaded_rel_names,
            status="success",
        )

        applied = False
        if auto_apply:
            cur_cfg = get_custom_ad_injection_config()
            merged_urls = dict(cur_cfg.get("ad_share_urls") or {})
            merged_urls[disk_key] = share_url
            save_custom_ad_injection_config({
                "enabled": True if enable_injection else bool(cur_cfg.get("enabled", False)),
                "ad_share_url": "",
                "ad_share_urls": merged_urls,
            })
            applied = True

        return {
            "success": True,
            "message": f"已通过小号 [{acc_name}] 发布到 {cloud_name}，并生成永久引流链接" + ("（已自动回填配置）" if applied else ""),
            "publication_id": pub_id,
            "cloud_name": cloud_name,
            "disk_key": disk_key,
            "account_id": acc_id,
            "account_name": acc_name,
            "remote_dir": remote_dir_display,
            "share_url": share_url,
            "file_names": uploaded_rel_names,
            "applied": applied,
        }
    except Exception as exc:
        err_msg = str(exc)
        logger.error("发布引流包 #%s 到 %s 失败: %s", pkg_id, cloud_name, err_msg)
        _record_publication(
            package_id=pkg_id,
            cloud_name=cloud_name,
            account_id=acc_id,
            account_name=acc_name,
            remote_dir=remote_dir_display,
            share_url="",
            file_names=uploaded_rel_names or [f["rel_path"] for f in files],
            status="failed",
            error_message=err_msg,
        )
        return {
            "success": False,
            "message": f"发布到 {cloud_name} 失败: {err_msg}",
            "cloud_name": cloud_name,
            "disk_key": disk_key,
            "account_id": acc_id,
            "account_name": acc_name,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ==================== 云端引流小号实时文件浏览与操作 ====================

def _resolve_cloud_browser_client(account_id: int) -> Tuple[Optional[Dict[str, Any]], Optional[Any], Optional[str], Optional[str]]:
    acc = get_account_by_id(int(account_id))
    if not acc:
        return None, None, None, f"账号 #{account_id} 不存在"
    cloud_name = str(acc.get("cloud_name") or "")
    mapped = PUBLISH_CLOUD_ALIASES.get(cloud_name.lower())
    if not mapped:
        return None, None, None, f"{cloud_name} 暂不支持云端文件浏览（当前支持百度网盘与迅雷网盘）"
    client = AccountPoolManager.get_instance().create_client_for_account(acc)
    if not client:
        return None, None, None, f"初始化 {cloud_name} 账号客户端失败，请检查凭据是否有效"
    return acc, client, mapped[1], None


def browse_ad_account_dir(account_id: int, target_dir: str = "") -> Dict[str, Any]:
    """实时浏览指定百度/迅雷账号的云端目录。"""
    acc, client, disk_key, err = _resolve_cloud_browser_client(account_id)
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败", "items": []}

    listing = client.list_dir(target_dir or ("/" if disk_key == "baidu" else ""))
    if not listing.get("success"):
        return {
            "success": False,
            "message": listing.get("message") or "获取云端目录失败",
            "items": [],
            "cloud_name": acc["cloud_name"],
            "disk_key": disk_key,
        }

    return {
        "success": True,
        "account": {
            "id": acc["id"],
            "cloud_name": acc["cloud_name"],
            "disk_key": disk_key,
            "account_name": acc.get("account_name") or "",
            "account_role": acc.get("account_role") or "transfer",
        },
        "dir": listing.get("dir", ""),
        "items": listing.get("items") or [],
    }


def create_ad_account_folder(account_id: int, parent_dir: str, folder_name: str) -> Dict[str, Any]:
    """在指定百度/迅雷账号云端目录下新建文件夹。"""
    acc, client, disk_key, err = _resolve_cloud_browser_client(account_id)
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    clean_name = _sanitize_segment(folder_name, is_file=False)
    if disk_key == "baidu":
        base = "/" + str(parent_dir or "").strip().strip("/")
        target = f"{base.rstrip('/')}/{clean_name}" if base != "/" else f"/{clean_name}"
        ok = client.ensure_dir(target)
        if not ok:
            return {"success": False, "message": getattr(client, "last_error", "") or "百度网盘创建文件夹失败"}
        return {"success": True, "message": f"已在百度云端创建文件夹: {clean_name}", "dir": target}

    new_id = client.get_or_create_dir(clean_name, parent_dir or "")
    if not new_id:
        return {"success": False, "message": getattr(client, "last_error", "") or "迅雷网盘创建文件夹失败"}
    return {"success": True, "message": f"已在迅雷云端创建文件夹: {clean_name}", "dir": new_id}


def upload_file_to_ad_account(
    account_id: int,
    target_dir: str,
    filename: str,
    data_bytes: Any,
) -> Dict[str, Any]:
    """直接将文件流式上传到指定百度/迅雷账号的云端目录（支持 <=200MB）。"""
    acc, client, disk_key, err = _resolve_cloud_browser_client(account_id)
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    clean_name = sanitize_package_filename(os.path.basename(str(filename or "")))

    tmp_dir = tempfile.mkdtemp(prefix="ad_cloud_up_")
    try:
        tmp_path = os.path.join(tmp_dir, clean_name)
        try:
            _write_bytes_or_stream_with_limit(tmp_path, data_bytes)
        except ValueError as val_err:
            return {"success": False, "message": str(val_err)}
        remote_target = target_dir or ("/" if disk_key == "baidu" else "")
        up_res = client.upload_file(tmp_path, remote_target, remote_name=clean_name)
        if not up_res or not up_res.get("file_id"):
            return {"success": False, "message": getattr(client, "last_error", "") or "云端上传失败"}
        return {
            "success": True,
            "message": f"已上传 {clean_name} 到 {acc['cloud_name']}",
            "file": up_res,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def share_ad_account_items(
    account_id: int,
    file_ids: List[str],
    *,
    file_names: Optional[List[str]] = None,
    remote_dir: str = "",
    title: str = "",
    auto_apply: bool = True,
    enable_injection: bool = False,
) -> Dict[str, Any]:
    """勾选云端小号已有文件/文件夹，一键生成永久分享链接并可选自动设为当前引流链接。"""
    acc, client, disk_key, err = _resolve_cloud_browser_client(account_id)
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    clean_ids = [str(fid).strip() for fid in (file_ids or []) if str(fid).strip()]
    if not clean_ids:
        return {"success": False, "message": "请至少勾选一个云端文件或文件夹"}

    share_url = client.create_share_for_files(clean_ids, title=title or f"{get_site_name()}引流素材")
    if not share_url:
        return {"success": False, "message": getattr(client, "last_error", "") or "创建永久分享链接失败"}

    pub_id = _record_publication(
        package_id=0,
        cloud_name=acc["cloud_name"],
        account_id=int(acc["id"]),
        account_name=str(acc.get("account_name") or ""),
        remote_dir=remote_dir or "/",
        share_url=share_url,
        file_names=list(file_names or clean_ids),
        status="success",
    )

    applied = False
    if auto_apply:
        cur_cfg = get_custom_ad_injection_config()
        merged_urls = dict(cur_cfg.get("ad_share_urls") or {})
        merged_urls[disk_key] = share_url
        save_custom_ad_injection_config({
            "enabled": True if enable_injection else bool(cur_cfg.get("enabled", False)),
            "ad_share_url": "",
            "ad_share_urls": merged_urls,
        })
        applied = True

    return {
        "success": True,
        "message": f"已为选中的 {len(clean_ids)} 项生成永久分享链接" + ("并设为当前引流链接" if applied else ""),
        "publication_id": pub_id,
        "cloud_name": acc["cloud_name"],
        "disk_key": disk_key,
        "share_url": share_url,
        "applied": applied,
    }


def delete_ad_account_items(account_id: int, targets: List[str]) -> Dict[str, Any]:
    """删除云端小号中的选中文件/目录（百度传 path 列表，迅雷传 id 列表）。"""
    acc, client, disk_key, err = _resolve_cloud_browser_client(account_id)
    if err or not acc or not client:
        return {"success": False, "message": err or "账号初始化失败"}

    clean_targets = [str(t).strip() for t in (targets or []) if str(t).strip()]
    if not clean_targets:
        return {"success": False, "message": "请至少选择一项要删除的文件或文件夹"}

    ok = client.del_file(clean_targets)
    if not ok:
        reason = getattr(client, "last_error", "") or "云端删除失败"
        return {"success": False, "message": reason}
    return {"success": True, "message": f"已从 {acc['cloud_name']} 删除 {len(clean_targets)} 项"}


def apply_publication_link(pub_id: int) -> Dict[str, Any]:
    """一键回滚/应用历史某次成功发布的引流分享链接到当前引流配置。"""
    conn = get_db_connection()
    if not conn:
        return {"success": False, "message": "数据库连接失败"}
    try:
        cursor = conn.cursor(as_dict=True)
        cursor.execute(
            "SELECT * FROM ad_package_publications WHERE id = ?", (int(pub_id),)
        )
        row = cursor.fetchone()
    finally:
        cursor.close()
        conn.close()

    if not row:
        return {"success": False, "message": "发布记录不存在"}
    if row.get("status") != "success" or not row.get("share_url"):
        return {"success": False, "message": "该发布记录无有效分享链接，无法应用"}

    mapped = PUBLISH_CLOUD_ALIASES.get(str(row.get("cloud_name") or "").strip().lower())
    if not mapped:
        return {"success": False, "message": f"无法识别网盘: {row.get('cloud_name')}"}
    cloud_name, disk_key = mapped

    cur_cfg = get_custom_ad_injection_config()
    merged_urls = dict(cur_cfg.get("ad_share_urls") or {})
    merged_urls[disk_key] = str(row["share_url"]).strip()
    save_custom_ad_injection_config({
        "enabled": bool(cur_cfg.get("enabled", False)),
        "ad_share_url": "",
        "ad_share_urls": merged_urls,
    })
    return {
        "success": True,
        "message": f"已将 {cloud_name} 引流链接回滚至发布记录 #{pub_id}",
        "cloud_name": cloud_name,
        "disk_key": disk_key,
        "share_url": merged_urls[disk_key],
    }


def check_active_ad_links_health() -> Dict[str, Any]:
    """对当前已配置的所有网盘引流源分享链接执行实时免登录测活。"""
    from src.services.link_checker import check_link

    cfg = get_custom_ad_injection_config()
    urls = cfg.get("ad_share_urls") or {}
    disk_labels = {
        "baidu": "百度网盘",
        "xunlei": "迅雷网盘",
        "quark": "夸克网盘",
        "aliyun": "阿里云盘",
        "uc": "UC网盘",
        "caiyun": "移动云盘",
        "guangya": "光鸭云盘",
        "wukong": "悟空网盘",
    }
    results = []
    for disk_key, link in urls.items():
        clean_link = str(link or "").strip()
        if not clean_link:
            continue
        cloud_name = disk_labels.get(disk_key, disk_key)
        try:
            chk = check_link(clean_link, disk_type=cloud_name, force_refresh=True)
            results.append({
                "disk_key": disk_key,
                "cloud_name": cloud_name,
                "share_url": clean_link,
                "state": chk.get("state") or "uncertain",
                "summary": chk.get("summary") or chk.get("message") or "",
                "file_count": chk.get("file_count"),
            })
        except Exception as exc:
            results.append({
                "disk_key": disk_key,
                "cloud_name": cloud_name,
                "share_url": clean_link,
                "state": "uncertain",
                "summary": f"测活异常: {exc}",
                "file_count": None,
            })

    healthy_count = sum(1 for r in results if r["state"] == "ok")
    bad_count = sum(1 for r in results if r["state"] == "bad")
    return {
        "success": True,
        "enabled": bool(cfg.get("enabled")),
        "checked_count": len(results),
        "healthy_count": healthy_count,
        "bad_count": bad_count,
        "results": results,
    }
