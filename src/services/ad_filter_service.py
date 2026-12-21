import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from src.services.system_config_service import get_ad_filter_config

logger = logging.getLogger(__name__)

_BAD_FOLDER_CHARS_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')


def normalize_extra_keywords(extra_keywords: Optional[List[str]]) -> List[str]:
    """规整临时排除关键词列表（去空、去重、保留原顺序）。"""
    if not extra_keywords:
        return []
    result: List[str] = []
    seen = set()
    for raw in extra_keywords:
        item = str(raw or "").strip()
        if not item:
            continue
        lowered = item.lower()
        if lowered not in seen:
            seen.add(lowered)
            result.append(item)
    return result


def match_ad_keywords(
    filename: str,
    extra_keywords: Optional[List[str]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """
    返回文件名命中的广告/排除关键词列表。
    - 当系统广告净化开启时，检查系统词库；
    - 当调用方显式传入 extra_keywords 时（例如 Muse 在转存前识别出的谐音同行广告名），
      即使系统全局开关未开启也会严格执行排除匹配。
    """
    if not filename:
        return []
    clean_name = str(filename).strip().lower()
    if not clean_name:
        return []

    if config is None:
        config = get_ad_filter_config()

    keywords: List[str] = []
    seen = set()
    if config.get("enabled", False):
        for kw in config.get("keywords", []) or []:
            text = str(kw or "").strip().lower()
            if text and text not in seen:
                seen.add(text)
                keywords.append(text)

    for kw in normalize_extra_keywords(extra_keywords):
        text = kw.lower()
        if text not in seen:
            seen.add(text)
            keywords.append(text)

    matched = [kw for kw in keywords if kw in clean_name]
    if matched:
        logger.debug("文件名 '%s' 命中广告/排除关键词: %s", filename, matched)
    return matched


def is_ad_filename(
    filename: str,
    extra_keywords: Optional[List[str]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    判断文件名是否命中广告/引流关键词。
    若系统配置启用了广告过滤，则使用配置中的词库进行比对；
    也可传入 extra_keywords 进行额外追加匹配（显式传入时始终生效），或传入已加载的 config 避免批量场景重复查库。
    """
    return bool(match_ad_keywords(filename, extra_keywords=extra_keywords, config=config))


def sanitize_resource_folder_name(raw_name: str, fallback: str = "精选资源") -> str:
    """将资源标题或文件名清洗为百度/迅雷通用的合法外层文件夹名称。"""
    text = _BAD_FOLDER_CHARS_RE.sub(" ", str(raw_name or "")).strip()
    text = re.sub(r"\s+", " ", text).strip(" .")
    if len(text) > 80:
        text = text[:80].rstrip(" .")
    return text or fallback


def derive_wrapper_folder_name(
    preferred_name: str = "",
    fallback_name: str = "",
    *,
    strip_ext: bool = False,
) -> str:
    """推导单文件或多散文件自动套壳建目录时使用的干净外层文件夹名称。"""
    candidate = str(preferred_name or "").strip()
    if not candidate:
        raw_fb = str(fallback_name or "").strip()
        if strip_ext and raw_fb:
            stem, _ = os.path.splitext(raw_fb)
            candidate = stem.strip() or raw_fb
        else:
            candidate = raw_fb
    return sanitize_resource_folder_name(candidate, fallback="精选资源")

