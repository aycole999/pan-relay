import hashlib
import json
import logging
import os
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.clients.base_client import BasePanClient
from src.services.ad_filter_service import (
    derive_wrapper_folder_name,
    is_ad_filename,
    match_ad_keywords,
    normalize_extra_keywords,
    sanitize_resource_folder_name,
)
from src.utils.netdisk_utils import extract_password_from_url

logger = logging.getLogger(__name__)

BAIDU_ERRNO_MAP: Dict[int, str] = {
    -1: "链接失效、缺少提取码或账号触发安全/违规风控",
    -4: "无效登录，请重新登录账号",
    -6: "Cookie已失效，请使用浏览器无痕模式重新获取",
    -7: "转存目录名包含非法字符（不能包含 < > | * ? \\ :）",
    -8: "转存失败，目录中已有同名文件或文件夹存在",
    -9: "链接不存在或提取码错误",
    -10: "网盘总存储空间容量不足",
    -12: "提取码错误",
    -16: "对不起，该文件已限制分享（违规或版权保护）",
    -62: "链接访问次数过多，请稍后再试",
    0: "操作成功",
    2: "目标目录不存在或文件不存在",
    4: "目录中存在同名文件",
    12: "转存文件数超过网盘单次限制",
    20: "目标目录配额不足",
    105: "所访问的分享页面不存在",
    108: "文件名或文件夹名包含敏感词，请重命名后重试",
    110: "分享操作过于频繁，请稍后再试",
    115: "该文件涉及敏感违规，禁止分享",
    116: "分享链接不存在或已被取消",
    117: "分享已过期",
    118: "没有分享权限或账号分享功能受限",
    132: "账号触发百度安全风控，请浏览器登录网盘完成人机验证后重试",
    2126: "文件名或目录名中含有敏感词，请修改名称后重试",
    2161: "文件中含有违规内容，禁止分享",
    200025: "提取码已过期或验证失败",
}


def get_baidu_errno_message(errno: Any) -> str:
    """获取百度网盘 errno 对应的中文诊断信息"""
    try:
        code = int(errno)
        return BAIDU_ERRNO_MAP.get(code, f"百度网盘未知错误 (errno={errno})")
    except (ValueError, TypeError):
        return f"百度网盘未知异常 (errno={errno})"


class BaiduPanClient(BasePanClient):
    def __init__(self, credential: str) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Connection": "keep-alive",
                "Accept-Encoding": "identity",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/114.0.0.0 Safari/537.36"
                ),
                "Referer": "https://pan.baidu.com/disk/home",
            }
        )
        self._set_cookie(credential)
        self.randsk = ""
        self.last_error = ""
        self.last_errno: Optional[int] = None
        self.last_risk_control: Optional[Dict[str, Any]] = None
        self.last_share_detail: Dict[str, Any] = {}
        self._last_share_list: List[Dict[str, Any]] = []
        self.bdstoken = self._get_bdstoken()

    def _set_cookie(self, credential: str) -> None:
        for item in credential.split(";"):
            item = item.strip()
            if not item or "=" not in item:
                continue
            k, v = item.split("=", 1)
            self.session.cookies.set(k.strip(), v.strip(), domain=".baidu.com")

    def store(
        self, share_url: str, to_dir: str = "/"
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        try:
            from src.services.system_config_service import get_ad_filter_config

            surl, pwd = self._parse_share_url(share_url)
            if not surl:
                logger.error("百度网盘链接解析失败: %s", share_url)
                return None, None, None

            if pwd and not self._verify_pwd(surl, pwd):
                logger.error("百度网盘提取码验证失败: surl=%s", surl)
                return None, None, None

            self._last_share_list = []
            share_info = self._get_share_page_info(surl)
            if not share_info:
                logger.error("百度网盘无法获取分享页面详情: surl=%s", surl)
                return None, None, None

            share_id, from_uk, fs_id_list, file_names = share_info
            ad_cfg = get_ad_filter_config()
            ad_enabled = bool(ad_cfg.get("enabled", False))

            # 1. 转存前先过滤顶层广告项，避免第 0 项刚好是广告图/txt
            paired_items = list(zip(fs_id_list, file_names))
            if ad_enabled:
                clean_pairs = [
                    (fid, fname)
                    for fid, fname in paired_items
                    if not is_ad_filename(fname, config=ad_cfg)
                ]
                skipped_top = len(paired_items) - len(clean_pairs)
                if skipped_top > 0:
                    logger.info("百度网盘转存前过滤 %d 个顶层广告项", skipped_top)
                if not clean_pairs:
                    logger.warning("百度网盘分享顶层内容全为广告，已终止转存: surl=%s", surl)
                    return None, None, None
                paired_items = clean_pairs

            target_fs_id, file_name = paired_items[0]

            # 定位顶层项的元数据（isdir / path），用于决定是否走“转存前筛选子文件”
            target_meta: Optional[Dict[str, Any]] = None
            for item in self._last_share_list or []:
                if str(item.get("fs_id")) == str(target_fs_id):
                    target_meta = item
                    break
            target_is_dir: Optional[bool] = (
                bool(int(target_meta.get("isdir", 0))) if isinstance(target_meta, dict) and "isdir" in target_meta else None
            )
            share_item_path = (target_meta or {}).get("path") or ""

            if to_dir and to_dir != "/":
                self.ensure_dir(to_dir)

            pre_cleaned = False
            new_fs_id = None
            full_path = ""

            # 2. 若开启广告过滤且顶层为文件夹，优先在转存前用 share/list 筛掉文件夹内广告，
            #    再创建干净目录仅转存有效子文件，彻底避免落盘后调用 filemanager?opera=delete 触发 errno=132 风控
            if ad_enabled and len(paired_items) == 1 and target_is_dir and share_item_path:
                sub_items = self._list_share_subdir(surl, share_id, from_uk, share_item_path)
                if sub_items:
                    clean_sub_fs_ids = []
                    ad_sub_names = []
                    for sub in sub_items:
                        s_name = str(sub.get("server_filename") or "")
                        s_fid = sub.get("fs_id")
                        if not s_fid:
                            continue
                        if is_ad_filename(s_name, config=ad_cfg):
                            ad_sub_names.append(s_name)
                        else:
                            clean_sub_fs_ids.append(str(s_fid))

                    if ad_sub_names and not clean_sub_fs_ids:
                        logger.warning("百度网盘源文件夹 %s 内全部 %d 项均命中广告词，终止转存", file_name, len(ad_sub_names))
                        return None, None, None

                    if ad_sub_names and clean_sub_fs_ids:
                        created_path, created_fs_id = self._create_unique_dir(to_dir, file_name)
                        if created_path:
                            all_chunks_ok = True
                            for i in range(0, len(clean_sub_fs_ids), 100):
                                chunk = clean_sub_fs_ids[i : i + 100]
                                c_res, _ = self._transfer_file(share_id, from_uk, chunk, created_path, surl=surl)
                                if not c_res:
                                    all_chunks_ok = False
                                    break
                            if all_chunks_ok:
                                full_path = created_path
                                new_fs_id = created_fs_id
                                pre_cleaned = True
                                logger.info(
                                    "百度网盘转存前广告净化生效: 已跳过 %d 个广告文件 %s，仅转存 %d 个有效文件至 %s",
                                    len(ad_sub_names),
                                    ad_sub_names[:5],
                                    len(clean_sub_fs_ids),
                                    full_path,
                                )
                            else:
                                logger.warning("百度网盘选择性转存子文件失败，回退整目录转存: %s", file_name)

            if not pre_cleaned:
                fs_to_transfer = [str(fid) for fid, _ in paired_items]
                trans_res, actual_to_path = self._transfer_file(share_id, from_uk, fs_to_transfer, to_dir, surl=surl)
                if not trans_res:
                    logger.error("百度网盘转存失败: %s", file_name)
                    return None, None, None

                new_fs_id = trans_res if isinstance(trans_res, int) and trans_res > 1 else None
                # 优先使用百度网盘实际转存路径（兼容 ondup=newcopy 自动重命名场景）
                full_path = actual_to_path or (f"{to_dir.rstrip('/')}/{file_name}" if to_dir != "/" else f"/{file_name}")

                # 兜底：若未走转存前筛选（如 HTML 正则兜底未拿到 isdir/path），仍执行落盘后广告清理
                if ad_enabled and not self._clean_ad_files(full_path):
                    logger.warning("百度网盘转存内容全为广告，已删除并终止分享: %s", full_path)
                    return None, None, None

            # 3. 尝试植入个人自定义引流广告 (若已配置并启用，且目标非单文件)
            if target_is_dir is not False:
                try:
                    self.add_ad(full_path)
                except Exception as ad_exc:
                    logger.warning("百度网盘植入自定义广告异常 (%s): %s", full_path, ad_exc)

            if not new_fs_id:
                new_fs_id = self._get_file_id_by_path(full_path)
            if not new_fs_id:
                logger.error("百度网盘未找到转存后的文件 ID: %s", full_path)
                return full_path, file_name, ""

            new_share_link = self._create_share(new_fs_id)
            if not new_share_link:
                logger.error("百度网盘创建新分享失败: %s", full_path)
                return full_path, file_name, ""

            return full_path, file_name, new_share_link
        except Exception as exc:
            logger.exception("百度网盘 store 异常: %s", exc)
            return None, None, None

    def get_or_create_dir(self, dir_name: str, parent_id: str = "/") -> str:
        """获取或创建百度网盘目标目录"""
        if not dir_name or dir_name.strip() in ("", "/"):
            return parent_id if parent_id else "/"
        clean_dir = dir_name.strip().strip("/")
        parent_clean = "/" + parent_id.strip("/") if parent_id and parent_id != "/" else ""
        target_path = f"{parent_clean}/{clean_dir}"
        self.ensure_dir(target_path)
        return target_path

    def copy_file(self, src_path: str, dest_dir: str, new_name: Optional[str] = None) -> bool:
        """在百度网盘内部快速复制文件或文件夹到指定目录"""
        clean_src = "/" + src_path.strip("/")
        clean_dest = "/" + dest_dir.strip("/")
        filename = new_name or clean_src.rsplit("/", 1)[-1]
        logger.info("百度网盘内部复制文件: %s -> %s (%s)", clean_src, clean_dest, filename)
        payload = {
            "filelist": self._to_json([{"path": clean_src, "dest": clean_dest, "newname": filename, "ondup": "newcopy"}])
        }
        params = {
            "async": 0,
            "onnest": "fail",
            "opera": "copy",
            "bdstoken": self.bdstoken,
            "newVerify": 1,
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        try:
            data = self._request("POST", "https://pan.baidu.com/api/filemanager", params=params, data=payload)
            if data and data.get("errno") == 0:
                return True
            logger.warning("百度网盘内部复制返回非零 errno: %s", data)
            return False
        except Exception as exc:
            logger.error("百度网盘内部复制请求异常: %s", exc)
            return False

    def _search_file_path(self, keyword: str) -> Optional[str]:
        """按关键字搜索网盘内的文件，返回匹配项的完整路径"""
        try:
            res = self._request("GET", "https://pan.baidu.com/api/search", params={
                "key": keyword,
                "bdstoken": self.bdstoken,
                "clienttype": 0,
                "web": 1,
                "page": 1,
                "num": 20,
            })
            for item in (res or {}).get("list", []):
                if item.get("server_filename") == keyword and item.get("path"):
                    return item["path"]
        except Exception as exc:
            logger.warning("百度网盘搜索文件异常: %s", exc)
        return None

    def add_ad(self, target_path: str, ad_share_url: Optional[str] = None) -> bool:
        """
        向百度网盘指定的转存目录完整植入个人自定义引流文件/目录（支持分享内全部顶层项）。
        支持转存他人/小号永久分享链接，或通过同盘内部快速拷贝支持本账号分享链接。
        """
        self._last_ad_injected_names = []
        target_url = (ad_share_url or "").strip()
        if not target_url:
            from src.services.system_config_service import get_ad_share_url_for_disk
            target_url = get_ad_share_url_for_disk("baidu")
        if not target_url:
            return False

        surl, pwd = self._parse_share_url(target_url)
        if not surl:
            logger.warning("百度网盘广告植入链接无效: %s", target_url)
            return False

        try:
            if pwd:
                self._verify_pwd(surl, pwd)
            share_info = self._get_share_page_info(surl)
            if not share_info:
                return False
            share_id, from_uk, fs_id_list, file_names = share_info
            if not fs_id_list:
                return False
            clean_target = "/" + target_path.strip("/")
            target_fids = [str(fid) for fid in fs_id_list[:20] if fid]
            target_names = [str(n) for n in (file_names or [])[:20] if n]

            # 1. 尝试常规外部分享转存方式（推荐使用百度小号分享链接，一次转存全部顶层项）
            res = self._transfer_file(share_id, from_uk, target_fids, clean_target, surl=surl)
            trans_ok = res[0] if isinstance(res, tuple) else res
            if trans_ok:
                self._last_ad_injected_names = target_names
                logger.info(
                    "百度网盘已向目录 %s 成功转存 %d 项引流内容 %s (surl=%s)",
                    clean_target,
                    len(target_fids),
                    target_names[:5],
                    surl,
                )
                return True

            # 2. 若转存失败（如属于本账号分享触发 errno: 2 '文件已存在'），降级尝试本账号同盘内部拷贝全部顶层项
            if target_names:
                logger.info("百度网盘外部分享转存未成功，尝试通过同盘内部快速拷贝: %s -> %s", target_names, clean_target)
                copied_names: List[str] = []
                for target_filename in target_names:
                    src_path = f"/{target_filename}"
                    copy_res = self.copy_file(src_path, clean_target, target_filename)
                    if not copy_res:
                        found_path = self._search_file_path(target_filename)
                        if found_path and found_path != f"{clean_target}/{target_filename}":
                            copy_res = self.copy_file(found_path, clean_target, target_filename)
                    if copy_res:
                        copied_names.append(target_filename)
                if copied_names:
                    self._last_ad_injected_names = copied_names
                    logger.info("百度网盘已通过内部拷贝成功植入 %d 项引流内容至目录 %s", len(copied_names), clean_target)
                    return True
                logger.warning(
                    "百度网盘引流植入失败（若使用了主号链接导致 filemanager 拷贝触发风控，请改用百度小号永久分享链接）: %s",
                    target_url,
                )
        except Exception as exc:
            logger.error("百度网盘植入自定义广告异常: %s", exc)
        return False


    def _clean_ad_files(self, target_path: str, extra_keywords: Optional[List[str]] = None) -> bool:
        """
        扫描百度网盘转存目标目录/文件，清理广告引流文件。
        若转存内容全为广告，则删除并返回 False；否则返回 True。
        """
        clean_path = "/" + target_path.strip("/")
        normalized_path = clean_path[:-1] if clean_path.endswith("/") else clean_path
        filename = normalized_path.rsplit("/", 1)[-1]

        # 1. 检查根文件/文件夹本身是否为广告
        if is_ad_filename(filename, extra_keywords=extra_keywords):
            logger.info("百度网盘转存项本身命中广告关键词，正在清理: %s", clean_path)
            self.del_file([clean_path])
            return False

        # 2. 尝试作为目录列取子文件
        try:
            params = {
                "dir": clean_path,
                "bdstoken": self.bdstoken,
                "clienttype": 0,
                "web": 1,
                "page": 1,
                "num": 1000,
                "order": "time",
                "desc": 1,
            }
            data = self._request("GET", "https://pan.baidu.com/api/list", params=params)
            if data.get("errno") == 0:
                sub_list = data.get("list") or []
                if sub_list:
                    total_count = len(sub_list)
                    ad_paths_to_del = []
                    for item in sub_list:
                        s_name = item.get("server_filename", "")
                        s_path = item.get("path", "")
                        if s_path and is_ad_filename(s_name, extra_keywords=extra_keywords):
                            logger.info("百度网盘检测到广告文件并准备清理: %s", s_path)
                            ad_paths_to_del.append(s_path)

                    if ad_paths_to_del:
                        if self.del_file(ad_paths_to_del):
                            logger.info("百度网盘已清理 %d 个广告文件", len(ad_paths_to_del))
                        else:
                            logger.warning(
                                "百度网盘清理 %d 个广告文件失败 (%s): %s",
                                len(ad_paths_to_del),
                                self.last_error or "未知错误",
                                ad_paths_to_del,
                            )

                    if len(ad_paths_to_del) >= total_count:
                        logger.warning("百度网盘目录 %s 内容全为广告，正在删除空目录...", clean_path)
                        self.del_file([clean_path])
                        return False
        except Exception as exc:
            logger.debug("百度网盘非目录或列目录异常 (跳过子目录广告清理): %s", exc)

        return True

    def del_file(self, file_path_list: List[str]) -> bool:
        self.last_error = ""
        self.last_errno = None
        self.last_risk_control = None
        if not file_path_list:
            return True

        # 规范化清理文件路径列表，确保每个路径非空且以 / 开头
        clean_paths = []
        for p in file_path_list:
            if not p:
                continue
            p_str = str(p).strip()
            if not p_str.startswith("/"):
                p_str = "/" + p_str
            clean_paths.append(p_str)

        if not clean_paths:
            return True

        logger.info("正在删除百度网盘文件: %s", clean_paths)
        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()

        params = {
            "async": 2,
            "onnest": "fail",
            "opera": "delete",
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        payload = {"filelist": self._to_json(clean_paths)}

        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/api/filemanager",
                params=params,
                data=payload,
            )
            errno = data.get("errno")
            self.last_errno = errno
            if errno == 0:
                logger.info("百度网盘删除请求已提交: task=%s", data.get("taskid"))
                return True
            if errno == 2:
                logger.warning("百度网盘文件不存在，按删除成功处理: %s", clean_paths)
                return True
            err_msg = get_baidu_errno_message(errno)
            self.last_error = f"{err_msg} (errno={errno})"
            if errno == 132:
                authwidget = data.get("authwidget") if isinstance(data.get("authwidget"), dict) else {}
                self.last_risk_control = {
                    "code": "RISK_CONTROL_VERIFY_REQUIRED",
                    "errno": 132,
                    "verify_scene": data.get("verify_scene"),
                    "safetpl": str(authwidget.get("safetpl") or "filemanager"),
                    "message": err_msg,
                    "hint": "请在手机百度网盘 App 或浏览器完成一次人机验证解除删除风控，或改用 move 移入隔离目录替代删除。",
                }
            logger.error("百度网盘删除失败: %s (%s)", err_msg, data)
            return False
        except Exception as exc:
            self.last_error = f"百度网盘删除请求异常: {exc}"
            logger.error("百度网盘删除请求异常: %s", exc)
            return False

    def ensure_dir(self, dir_path: str) -> bool:
        """检查并逐级确保百度网盘目录存在，若不存在则自动创建（自动补齐 bdstoken）。"""
        if not dir_path or dir_path.strip() in ("", "/"):
            return True
        parts = [seg for seg in str(dir_path).strip("/").split("/") if seg]
        if not parts:
            return True
        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()
        acc_path = ""
        try:
            for seg in parts:
                acc_path = f"{acc_path}/{seg}"
                params = {
                    "a": "commit",
                    "channel": "chunlei",
                    "clienttype": 0,
                    "web": 1,
                    "app_id": 250528,
                    "bdstoken": self.bdstoken,
                }
                payload = {
                    "path": acc_path,
                    "isdir": 1,
                    "size": 0,
                    "block_list": "[]",
                    "rtype": 0,
                }
                data = self._request("POST", "https://pan.baidu.com/api/create", params=params, data=payload)
                errno = (data or {}).get("errno")
                # 0: 成功创建; -8: 目录已存在
                if errno not in (0, -8):
                    err_msg = get_baidu_errno_message(errno)
                    self.last_error = f"百度网盘创建目录失败 ({acc_path}): {err_msg} (errno={errno})"
                    logger.warning("百度网盘创建目录响应: %s (%s)", err_msg, data)
                    return False
            logger.info("百度网盘目标目录确认正常: %s", acc_path)
            return True
        except Exception as exc:
            self.last_error = f"百度网盘检查/创建目录异常: {exc}"
            logger.error("百度网盘检查/创建目录异常: %s", exc)
            return False

    def _create_unique_dir(self, parent_dir: str, dir_name: str) -> Tuple[Optional[str], Optional[int]]:
        """在指定父目录下创建全新不重名文件夹，返回 (path, fs_id)。"""
        clean_name = str(dir_name or "").strip().strip("/").replace("/", "_")
        if not clean_name:
            return None, None
        base_parent = "/" + parent_dir.strip("/") if parent_dir and parent_dir.strip() not in ("", "/") else ""
        candidates = [
            f"{base_parent}/{clean_name}",
            f"{base_parent}/{clean_name}({int(time.time()) % 10000})",
        ]
        for target_path in candidates:
            try:
                params = {
                    "a": "commit",
                    "channel": "chunlei",
                    "clienttype": 0,
                    "web": 1,
                    "app_id": 250528,
                    "bdstoken": self.bdstoken,
                }
                payload = {
                    "path": target_path,
                    "isdir": 1,
                    "size": 0,
                    "block_list": "[]",
                    "rtype": 0,
                }
                data = self._request("POST", "https://pan.baidu.com/api/create", params=params, data=payload)
                errno = (data or {}).get("errno")
                if errno == 0:
                    created_path = data.get("path") or target_path
                    raw_fid = data.get("fs_id")
                    created_fid = int(raw_fid) if raw_fid else None
                    logger.info("百度网盘已创建净化目标目录: %s (fs_id=%s)", created_path, created_fid)
                    return created_path, created_fid
                if errno == -8:
                    continue
                logger.warning("百度网盘创建净化目录失败: %s (%s)", get_baidu_errno_message(errno), data)
                return None, None
            except Exception as exc:
                logger.error("百度网盘创建净化目录异常: %s", exc)
                return None, None
        return None, None

    def _list_share_subdir(
        self, surl: str, share_id: str, share_uk: str, dir_path: str
    ) -> Optional[List[Dict[str, Any]]]:
        """在转存前通过 share/list 列出源分享文件夹内部的子文件/子目录。"""
        if not dir_path:
            return None
        params = {
            "web": "1",
            "page": "1",
            "num": "1000",
            "order": "time",
            "desc": "1",
            "showempty": "0",
            "shorturl": surl,
            "shareid": share_id,
            "uk": share_uk,
            "dir": dir_path,
            "root": "0",
            "clienttype": "0",
            "app_id": "250528",
        }
        try:
            headers = {"Referer": f"https://pan.baidu.com/s/1{surl}", "Accept-Encoding": "identity"}
            data = self._request("GET", "https://pan.baidu.com/share/list", params=params, headers=headers)
            if isinstance(data, dict) and data.get("errno") == 0:
                return data.get("list") or []
            logger.debug("百度网盘 share/list 列出子目录未成功 (%s): %s", dir_path, data)
        except Exception as exc:
            logger.debug("百度网盘 share/list 列出子目录异常 (%s): %s", dir_path, exc)
        return None

    def _get_bdstoken(self) -> str:
        try:
            data = self._request(
                "GET",
                "https://pan.baidu.com/api/gettemplatevariable?fields=[%22bdstoken%22]",
            )
            token = (data.get("result") or {}).get("bdstoken", "")
            if token:
                return token
        except Exception as exc:
            logger.warning("获取百度网盘 bdstoken 异常: %s", exc)

        # 备选获取方案：从百度网盘主页 HTML 正则提取 bdstoken
        try:
            resp = self.session.get("https://pan.baidu.com/disk/home", timeout=10)
            if resp.status_code == 200:
                match = re.search(r'["\']bdstoken["\']\s*:\s*["\']([a-zA-Z0-9]+)["\']', resp.text)
                if match:
                    return match.group(1)
        except Exception as exc:
            logger.debug("从百度主页提取 bdstoken 备选方案失败: %s", exc)
        return ""

    def _parse_share_url(self, url: str) -> Tuple[str, str]:
        surl_match = re.search(r"s/1([a-zA-Z0-9-_]+)", url) or re.search(
            r"surl=([a-zA-Z0-9-_]+)", url
        )
        surl = surl_match.group(1) if surl_match else ""
        if not surl and "baidu.com/s/" in url:
            candidate = url.split("baidu.com/s/")[-1].split(" ")[0].split("?")[0]
            surl = candidate[1:] if candidate.startswith("1") else candidate

        pwd = extract_password_from_url(url) or ""
        return surl, pwd

    def _verify_pwd(self, surl: str, pwd: str) -> bool:
        import urllib.parse

        params = {
            "surl": surl,
            "t": int(time.time() * 1000),
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        payload = {"pwd": pwd, "vcode": "", "vcode_str": ""}
        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/share/verify",
                params=params,
                data=payload,
                headers={"Referer": f"https://pan.baidu.com/s/1{surl}"},
            )
            if data.get("errno") == 0:
                raw_randsk = data.get("randsk", "")
                if raw_randsk:
                    self.randsk = raw_randsk
                    self.session.cookies.set("BDCLND", raw_randsk, domain=".baidu.com")
                    self.session.cookies.set("BDCLND", raw_randsk, domain="pan.baidu.com")
                return True
            errno = data.get("errno")
            logger.warning("百度网盘提取码校验失败: %s (%s)", get_baidu_errno_message(errno), data)
            return False
        except Exception as exc:
            logger.error("百度网盘提取码验证异常: %s", exc)
            return False

    def _get_share_page_info(
        self, surl: str
    ) -> Optional[Tuple[str, str, List[str], List[str]]]:
        # 1. 优先调用官方 JSON 接口 share/list 获取结构化分享详情
        list_url = "https://pan.baidu.com/share/list"
        params = {
            "web": "1",
            "page": "1",
            "num": "100",
            "order": "time",
            "desc": "1",
            "showempty": "0",
            "shorturl": surl,
            "root": "1",
            "clienttype": "0",
            "app_id": "250528",
        }

        try:
            headers = {"Referer": f"https://pan.baidu.com/s/1{surl}", "Accept-Encoding": "identity"}
            data = self._request("GET", list_url, params=params, headers=headers)
            if data.get("errno") == 0:
                share_id = str(data.get("share_id") or "")
                share_uk = str(data.get("uk") or data.get("share_uk") or "")
                file_list = data.get("list") or []
                self._last_share_list = file_list
                fs_ids = [str(item["fs_id"]) for item in file_list if "fs_id" in item]
                file_names = [item["server_filename"] for item in file_list if "server_filename" in item]

                if share_id and share_uk and fs_ids and file_names:
                    logger.info("通过 share/list 接口成功获取分享详情: share_id=%s, files=%s", share_id, file_names)
                    return share_id, share_uk, fs_ids, file_names
            else:
                logger.warning("share/list 接口返回非0状态: %s (%s)", get_baidu_errno_message(data.get("errno")), data)
        except Exception as exc:
            logger.warning("通过 share/list 接口获取详情异常，尝试 HTML 页面解析兜底: %s", exc)

        # 2. 兜底方案：请求页面 HTML 正则解析
        try:
            headers = {"Referer": f"https://pan.baidu.com/s/1{surl}", "Accept-Encoding": "identity"}
            response = self.session.get(f"https://pan.baidu.com/s/1{surl}", headers=headers, timeout=20)
            response.raise_for_status()
            html = response.text

            share_id = re.search(r'"shareid":(\d+),', html) or re.search(r'"share_id":(\d+),', html)
            share_uk = re.search(r'"share_uk":"?(\d+)"?,', html) or re.search(r'"uk":"?(\d+)"?,', html)
            fs_ids = list(dict.fromkeys(re.findall(r'"fs_id":(\d+),', html)))
            file_names = list(dict.fromkeys(re.findall(r'"server_filename":"(.+?)",', html)))

            if share_id and share_uk and fs_ids and file_names:
                return share_id.group(1), share_uk.group(1), fs_ids, file_names
            logger.error("百度网盘分享页面 HTML 正则未能匹配到必要参数 (surl=%s)", surl)
            return None
        except Exception as exc:
            logger.error("百度网盘解析分享页面异常: %s", exc)
            return None

    def _transfer_file(
        self, share_id: str, from_uk: str, fs_id_list: List[str], to_path: str, surl: str = ""
    ) -> Tuple[Optional[int], Optional[str]]:
        params = {
            "shareid": share_id,
            "from": from_uk,
            "ondup": "newcopy",
            "async": 1,
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        payload = {
            "fsidlist": f"[{','.join(str(item) for item in fs_id_list)}]",
            "path": to_path,
        }
        headers = {
            "Referer": f"https://pan.baidu.com/s/1{surl}" if surl else "https://pan.baidu.com/disk/home"
        }
        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/share/transfer",
                params=params,
                data=payload,
                headers=headers,
            )
            errno = data.get("errno")
            if errno == 0:
                to_fs_id = None
                actual_path = None
                try:
                    first_item = data.get("extra", {}).get("list", [{}])[0]
                    raw_id = first_item.get("to_fs_id")
                    if raw_id:
                        to_fs_id = int(raw_id)
                    actual_path = first_item.get("to")
                except Exception:
                    pass
                return to_fs_id or 1, actual_path
            err_msg = get_baidu_errno_message(errno)
            self.last_error = f"百度网盘转存失败: {err_msg} (errno={errno})"
            logger.error("百度网盘转存失败: %s (%s)", err_msg, data)
            return None, None
        except Exception as exc:
            self.last_error = f"百度网盘转存请求异常: {exc}"
            logger.error("百度网盘转存请求异常: %s", exc)
            return None, None

    def _get_file_id_by_path(self, path: str) -> Optional[int]:
        if path == "/":
            return None

        normalized_path = path[:-1] if path.endswith("/") else path
        dir_path, filename = normalized_path.rsplit("/", 1)
        dir_path = dir_path or "/"

        params = {
            "dir": dir_path,
            "bdstoken": self.bdstoken,
            "clienttype": 0,
            "web": 1,
            "page": 1,
            "num": 1000,
            "order": "time",
            "desc": 1,
        }
        try:
            data = self._request("GET", "https://pan.baidu.com/api/list", params=params)
            if data.get("errno") != 0:
                logger.warning("百度网盘列目录失败: %s", get_baidu_errno_message(data.get("errno")))
                return None
            for item in data.get("list", []):
                if item.get("server_filename") == filename:
                    return item.get("fs_id")
            return None
        except Exception as exc:
            logger.error("百度网盘按路径查询文件 ID 异常: %s", exc)
            return None

    def _create_share(self, fs_id: int) -> Optional[str]:
        return self.create_share_for_files([fs_id])

    @staticmethod
    def _extract_item_flag(raw: Dict[str, Any]) -> Tuple[bool, str, str]:
        """解析百度 api/list 文件条目上的黑名单/限制展示标记，返回 (is_flagged, status, reason)。"""
        try:
            black_tag = int(raw.get("black_tag") or 0)
        except (TypeError, ValueError):
            black_tag = 0
        try:
            unlist = int(raw.get("unlist") or 0)
        except (TypeError, ValueError):
            unlist = 0
        if black_tag != 0:
            return True, f"black_tag:{black_tag}", f"命中百度黑名单标记 (black_tag={black_tag})"
        if unlist != 0:
            return True, f"unlist:{unlist}", f"文件被标记不可展示或限制分享 (unlist={unlist})"
        return False, "OK", ""

    @staticmethod
    def _classify_share_error(
        *,
        errno: Any,
        show_msg: str,
        flagged_files: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, str]:
        """将百度 /share/set 返回的 errno 与 show_msg 归类为标准化 block_type 与中文标签。"""
        flagged = flagged_files or []
        try:
            code = int(errno)
        except (TypeError, ValueError):
            code = None
        msg_l = str(show_msg or "").lower()

        if code in (108, 2126) or any(k in msg_l for k in ("敏感词", "文件名", "目录名", "名称包含")):
            return "title_keyword", "标题/文件名关键词拦截"
        if code in (-16, 115, 2161) or any(k in msg_l for k in ("禁止分享", "限制分享", "违规", "版权", "侵权")):
            return "file_flagged", "文件被网盘标记不可分享"
        if code in (110, 132, -62) or any(k in msg_l for k in ("频繁", "太多", "风控", "验证")):
            return "rate_limited", "分享频控或账号安全风控"
        if code in (-4, -6):
            return "auth_expired", "账号 Cookie 登录态失效"
        if code in (2, 105, 116):
            return "not_found", "文件或目录不存在"
        if code == 118:
            return "rate_limited", "账号分享功能受限"
        if code == -1:
            if any(k in msg_l for k in ("违反", "禁用", "法规", "违规")):
                return "file_flagged", "文件或账号触发违规禁分享"
            return "rate_limited", "触发安全风控或分享受限"
        if flagged:
            return "file_flagged", "文件被网盘标记不可分享"
        return "unknown", "未知分享失败原因"

    def _resolve_paths_from_fsids(self, fs_ids: List[int]) -> List[Dict[str, Any]]:
        """通过 /api/filemetas 将数字 fs_id 还原为 path / isdir / filename，便于递归扫描被标记文件。"""
        if not fs_ids:
            return []
        try:
            res = self._request(
                "GET",
                "https://pan.baidu.com/api/filemetas",
                params={
                    "target": "[]",
                    "fsids": json.dumps(fs_ids),
                    "dlink": 0,
                    "web": 1,
                    "channel": "chunlei",
                    "clienttype": 0,
                    "app_id": 250528,
                },
            )
            if isinstance(res, dict) and res.get("errno") == 0:
                return list(res.get("info") or res.get("list") or [])
        except Exception as exc:
            logger.debug("百度 filemetas 查询异常: %s", exc)
        return []

    def scan_flagged_files(
        self,
        paths_or_ids: List[Any],
        *,
        max_depth: int = 4,
        max_dirs: int = 30,
    ) -> Dict[str, Any]:
        """递归扫描待分享百度文件/目录，检出命中 black_tag / unlist 标记的不可分享文件。"""
        flagged: List[Dict[str, Any]] = []
        seen_ids: set = set()
        visited_dirs: set = set()
        queue: List[Tuple[str, int]] = []
        scanned_dirs = 0
        truncated = False

        def _record(fid: str, name: str, path: str, is_dir: bool, status: str, reason: str) -> None:
            key = fid or path
            if not key or key in seen_ids:
                return
            seen_ids.add(key)
            flagged.append({
                "file_id": fid,
                "name": name,
                "path": path,
                "is_dir": is_dir,
                "status": status,
                "reason": reason,
            })

        target_paths: List[str] = []
        numeric_ids: List[int] = []
        for raw_t in (paths_or_ids or []):
            s = str(raw_t or "").strip()
            if not s:
                continue
            if s.startswith("/"):
                target_paths.append("/" + s.strip("/"))
            else:
                try:
                    numeric_ids.append(int(s))
                except (TypeError, ValueError):
                    continue

        if numeric_ids:
            for meta in self._resolve_paths_from_fsids(numeric_ids):
                mpath = str(meta.get("path") or "").strip()
                if mpath:
                    target_paths.append(mpath)

        # 1) 查询每个顶层路径所在父目录，获取自身的 black_tag / isdir
        target_items: List[Dict[str, Any]] = []
        parent_cache: Dict[str, List[Dict[str, Any]]] = {}
        for tpath in target_paths:
            if tpath == "/":
                if "/" not in visited_dirs:
                    visited_dirs.add("/")
                    queue.append(("/", 1))
                continue
            parent = os.path.dirname(tpath) or "/"
            fname = os.path.basename(tpath)
            if parent not in parent_cache:
                try:
                    r = self._request(
                        "GET",
                        "https://pan.baidu.com/api/list",
                        params={
                            "dir": parent,
                            "order": "name",
                            "desc": 0,
                            "web": 1,
                            "limit": 1000,
                            "channel": "chunlei",
                            "clienttype": 0,
                            "app_id": 250528,
                        },
                    )
                    parent_cache[parent] = (r.get("list") or []) if isinstance(r, dict) and r.get("errno") == 0 else []
                except Exception:
                    parent_cache[parent] = []
            matched_entry = next((it for it in parent_cache[parent] if it.get("server_filename") == fname), None)
            if matched_entry:
                is_flag, st, reason = self._extract_item_flag(matched_entry)
                is_dir = bool(matched_entry.get("isdir"))
                fid_str = str(matched_entry.get("fs_id") or "")
                real_path = str(matched_entry.get("path") or tpath)
                target_items.append({
                    "file_id": fid_str,
                    "name": fname,
                    "path": real_path,
                    "is_dir": is_dir,
                })
                if is_flag:
                    _record(fid_str, fname, real_path, is_dir, st, reason)
                if is_dir and tpath not in visited_dirs:
                    visited_dirs.add(tpath)
                    queue.append((tpath, 1))

        # 2) BFS 递归扫描子目录
        while queue:
            if scanned_dirs >= max_dirs:
                truncated = True
                break
            cur_dir, depth = queue.pop(0)
            scanned_dirs += 1
            try:
                r = self._request(
                    "GET",
                    "https://pan.baidu.com/api/list",
                    params={
                        "dir": cur_dir,
                        "order": "name",
                        "desc": 0,
                        "web": 1,
                        "limit": 1000,
                        "channel": "chunlei",
                        "clienttype": 0,
                        "app_id": 250528,
                    },
                )
            except Exception:
                continue
            if not isinstance(r, dict) or r.get("errno") != 0:
                continue
            for raw in r.get("list") or []:
                cname = str(raw.get("server_filename") or "")
                cpath = str(raw.get("path") or f"{cur_dir.rstrip('/')}/{cname}")
                cis_dir = bool(raw.get("isdir"))
                is_flag, st, reason = self._extract_item_flag(raw)
                if is_flag:
                    _record(str(raw.get("fs_id") or ""), cname, cpath, cis_dir, st, reason)
                if cis_dir and cpath and depth < max_depth and cpath not in visited_dirs:
                    visited_dirs.add(cpath)
                    queue.append((cpath, depth + 1))

        return {
            "flagged_files": flagged,
            "scanned_dirs": scanned_dirs,
            "scan_truncated": truncated,
            "target_items": target_items,
        }

    def diff_share_hidden_files(
        self,
        paths_or_ids: List[Any],
        share_url: str,
        *,
        max_depth: int = 4,
        max_dirs: int = 25,
    ) -> Dict[str, Any]:
        """
        将盘内待分享目录树与刚生成的百度分享页目录树做同步 BFS 差集比对，
        检出在分享页中被百度隐藏不可展示的子文件/子目录。
        """
        if not paths_or_ids or not share_url:
            return {"hidden_files": [], "compared_dirs": 0, "truncated": False}

        surl, parsed_pwd = self._parse_share_url(share_url)
        if not surl:
            return {"hidden_files": [], "compared_dirs": 0, "truncated": False}
        if parsed_pwd:
            self._verify_pwd(surl, parsed_pwd)

        self._last_share_list = []
        share_info = self._get_share_page_info(surl)
        if not share_info:
            return {"hidden_files": [], "compared_dirs": 0, "truncated": False}

        share_id, from_uk, _, _ = share_info
        share_root_items = list(self._last_share_list or [])
        share_root_by_id = {str(x.get("fs_id") or ""): x for x in share_root_items if x.get("fs_id")}
        share_root_by_path = {str(x.get("path") or ""): x for x in share_root_items if x.get("path")}

        # 还原盘内顶层目标路径
        target_paths: List[str] = []
        numeric_ids: List[int] = []
        for raw_t in paths_or_ids:
            s = str(raw_t or "").strip()
            if not s:
                continue
            if s.startswith("/"):
                target_paths.append("/" + s.strip("/"))
            else:
                try:
                    numeric_ids.append(int(s))
                except (TypeError, ValueError):
                    continue
        if numeric_ids:
            for meta in self._resolve_paths_from_fsids(numeric_ids):
                mpath = str(meta.get("path") or "").strip()
                if mpath:
                    target_paths.append(mpath)

        hidden: List[Dict[str, Any]] = []
        seen_hidden: set = set()
        queue: List[Tuple[str, int]] = []
        visited: set = set()
        compared_dirs = 0
        truncated = False

        def _add_hidden(fid: str, name: str, path: str, is_dir: bool) -> None:
            key = fid or path
            if not key or key in seen_hidden:
                return
            seen_hidden.add(key)
            hidden.append({
                "file_id": fid,
                "name": name,
                "path": path,
                "is_dir": is_dir,
                "status": "hidden_in_share",
                "reason": "文件在网盘目录中存在，但在生成的分享页中被百度隐藏不可展示",
            })

        parent_cache: Dict[str, List[Dict[str, Any]]] = {}
        for tpath in target_paths:
            if tpath == "/":
                continue
            parent = os.path.dirname(tpath) or "/"
            fname = os.path.basename(tpath)
            if parent not in parent_cache:
                try:
                    r = self._request(
                        "GET",
                        "https://pan.baidu.com/api/list",
                        params={"dir": parent, "order": "name", "desc": 0, "web": 1, "limit": 1000, "channel": "chunlei", "clienttype": 0, "app_id": 250528},
                    )
                    parent_cache[parent] = (r.get("list") or []) if isinstance(r, dict) and r.get("errno") == 0 else []
                except Exception:
                    parent_cache[parent] = []
            entry = next((it for it in parent_cache[parent] if it.get("server_filename") == fname), None)
            if not entry:
                continue
            fid_str = str(entry.get("fs_id") or "")
            real_path = str(entry.get("path") or tpath)
            is_dir = bool(entry.get("isdir"))
            if fid_str not in share_root_by_id and real_path not in share_root_by_path:
                _add_hidden(fid_str, fname, real_path, is_dir)
                continue
            if is_dir and real_path not in visited:
                visited.add(real_path)
                queue.append((real_path, 1))

        while queue:
            if compared_dirs >= max_dirs:
                truncated = True
                break
            cur_dir, depth = queue.pop(0)
            compared_dirs += 1
            try:
                d_res = self._request(
                    "GET",
                    "https://pan.baidu.com/api/list",
                    params={"dir": cur_dir, "order": "name", "desc": 0, "web": 1, "limit": 1000, "channel": "chunlei", "clienttype": 0, "app_id": 250528},
                )
            except Exception:
                continue
            if not isinstance(d_res, dict) or d_res.get("errno") != 0:
                continue
            disk_list = d_res.get("list") or []
            if len(disk_list) >= 1000:
                truncated = True
                continue

            share_list = self._list_share_subdir(surl, share_id, from_uk, cur_dir)
            if share_list is None or len(share_list) >= 1000:
                if share_list is not None and len(share_list) >= 1000:
                    truncated = True
                continue

            share_by_id = {str(x.get("fs_id") or ""): x for x in share_list if x.get("fs_id")}
            share_by_name = {str(x.get("server_filename") or ""): x for x in share_list if x.get("server_filename")}
            for raw in disk_list:
                fid_str = str(raw.get("fs_id") or "")
                cname = str(raw.get("server_filename") or "")
                cpath = str(raw.get("path") or f"{cur_dir.rstrip('/')}/{cname}")
                cis_dir = bool(raw.get("isdir"))
                if fid_str not in share_by_id and cname not in share_by_name:
                    _add_hidden(fid_str, cname, cpath, cis_dir)
                elif cis_dir and depth < max_depth and cpath not in visited:
                    visited.add(cpath)
                    queue.append((cpath, depth + 1))

        return {
            "hidden_files": hidden,
            "compared_dirs": compared_dirs,
            "truncated": truncated,
        }

    def create_share_for_files(self, file_ids: List[Any], title: str = "") -> Optional[str]:
        """将一个或多个百度网盘 fs_id 或网盘路径（以 / 开头）直接打包为永久有效分享链接（period=0），并保留上游原始诊断详情。"""
        self.last_error = ""
        self.last_share_detail = {}
        clean_ids: List[int] = []
        unresolved_paths: List[str] = []
        for fid in (file_ids or []):
            raw_s = str(fid or "").strip()
            if not raw_s:
                continue
            if raw_s.startswith("/"):
                resolved_id = self._get_file_id_by_path(raw_s)
                if resolved_id:
                    clean_ids.append(int(resolved_id))
                else:
                    unresolved_paths.append(raw_s)
                    logger.warning("百度网盘路径未找到对应 fs_id: %s", raw_s)
                continue
            try:
                clean_ids.append(int(raw_s))
            except (TypeError, ValueError):
                continue
        if not clean_ids:
            self.last_error = (
                f"未找到对应的百度网盘路径: {', '.join(unresolved_paths)}"
                if unresolved_paths
                else "未提供有效的百度文件 fs_id 或有效网盘路径"
            )
            self.last_share_detail = {
                "success": False,
                "share_url": None,
                "upstream_http_status": None,
                "upstream_code": 2 if unresolved_paths else None,
                "upstream_error": "path_not_found" if unresolved_paths else "invalid_params",
                "upstream_message": self.last_error,
                "upstream_details": {"unresolved_paths": unresolved_paths} if unresolved_paths else None,
                "block_type": "not_found" if unresolved_paths else "invalid_params",
                "block_type_label": "文件或目录不存在" if unresolved_paths else "参数缺失",
                "flagged_files": [],
            }
            return None

        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()

        params = {
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        pwd = "".join(random.sample("0123456789abcdefghijklmnopqrstuvwxyz", 4))
        payload = {
            "fid_list": json.dumps(clean_ids),
            "schannel": 4,
            "channel_list": "[]",
            "period": 0,
            "pwd": pwd,
        }

        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/share/set",
                params=params,
                data=payload,
            )
            res_dict = data if isinstance(data, dict) else {}
            errno = res_dict.get("errno")
            if errno == 0 and (res_dict.get("shorturl") or res_dict.get("link")):
                link = res_dict.get("shorturl") or res_dict.get("link")
                if not link.startswith("http"):
                    link = f"https://pan.baidu.com/s/{link}"
                final_url = f"{link}?pwd={pwd}" if "?pwd=" not in link else link
                self.last_share_detail = {
                    "success": True,
                    "share_url": final_url,
                    "share_id": str(res_dict.get("shareid") or ""),
                    "upstream_http_status": 200,
                    "upstream_code": 0,
                    "upstream_error": "",
                    "upstream_message": "ok",
                    "upstream_details": {"shareid": res_dict.get("shareid")} if res_dict.get("shareid") else None,
                    "block_type": "",
                    "block_type_label": "",
                    "flagged_files": [],
                }
                return final_url

            raw_show_msg = str(
                res_dict.get("show_msg")
                or res_dict.get("err_msg")
                or res_dict.get("errmsg")
                or ""
            ).strip()
            mapped_msg = get_baidu_errno_message(errno)
            display_msg = raw_show_msg or mapped_msg
            block_type, block_label = self._classify_share_error(errno=errno, show_msg=display_msg)
            self.last_error = f"百度网盘创建分享失败: {display_msg} (errno={errno})"
            extra_details = {
                k: v for k, v in res_dict.items()
                if k in ("request_id", "newno", "hitrisk", "err_msg", "show_msg", "errmsg") and v not in (None, "")
            }
            self.last_share_detail = {
                "success": False,
                "share_url": None,
                "upstream_http_status": 200,
                "upstream_code": errno,
                "upstream_error": str(res_dict.get("newno") or ""),
                "upstream_message": display_msg,
                "upstream_details": extra_details or None,
                "block_type": block_type,
                "block_type_label": block_label,
                "flagged_files": [],
            }
            logger.error("百度网盘创建分享失败: %s (errno=%s, raw=%s)", display_msg, errno, res_dict)
            return None
        except Exception as exc:
            self.last_error = f"百度网盘创建分享请求异常: {exc}"
            self.last_share_detail = {
                "success": False,
                "share_url": None,
                "upstream_http_status": None,
                "upstream_code": None,
                "upstream_error": "exception",
                "upstream_message": str(exc),
                "upstream_details": None,
                "block_type": "unknown",
                "block_type_label": "请求异常",
                "flagged_files": [],
            }
            logger.error("百度网盘创建分享请求异常: %s", exc)
            return None

    def cancel_share(self, share_id: Any) -> bool:
        """取消一条百度网盘分享链接（POST /share/cancel）。"""
        self.last_error = ""
        try:
            sid_int = int(str(share_id or "").strip())
        except (TypeError, ValueError):
            self.last_error = f"无效的百度 share_id: {share_id}"
            return False
        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()
        try:
            res = self._request(
                "POST",
                "https://pan.baidu.com/share/cancel",
                params={
                    "bdstoken": self.bdstoken,
                    "channel": "chunlei",
                    "clienttype": 0,
                    "web": 1,
                    "app_id": 250528,
                },
                data={"shareid_list": json.dumps([sid_int])},
            )
            if isinstance(res, dict) and res.get("errno") == 0:
                logger.info("已取消百度网盘分享: share_id=%s", sid_int)
                return True
            errno = (res or {}).get("errno") if isinstance(res, dict) else None
            self.last_error = f"取消百度分享失败: {get_baidu_errno_message(errno)} (errno={errno})"
            logger.warning("%s", self.last_error)
            return False
        except Exception as exc:
            self.last_error = f"取消百度分享请求异常: {exc}"
            logger.warning("%s", self.last_error)
            return False

    def get_download_info(self, target: Any) -> Dict[str, Any]:
        """复用当前百度账号 Cookie 通过 filemetas?dlink=1 获取单个文件的元数据与下载直链（不回显 Cookie）。"""
        self.last_error = ""
        raw_t = str(target or "").strip()
        if not raw_t:
            self.last_error = "请提供百度网盘文件路径或数字 fs_id"
            return {"success": False, "message": self.last_error}

        params: Dict[str, Any] = {
            "dlink": 1,
            "web": 1,
            "channel": "chunlei",
            "clienttype": 0,
            "app_id": 250528,
        }
        if raw_t.startswith("/"):
            norm_path = "/" + raw_t.strip("/")
            params["target"] = json.dumps([norm_path], ensure_ascii=False)
        else:
            try:
                params["fsids"] = json.dumps([int(raw_t)])
                params["target"] = "[]"
            except (TypeError, ValueError):
                norm_path = "/" + raw_t.strip("/")
                params["target"] = json.dumps([norm_path], ensure_ascii=False)

        try:
            res = self._request("GET", "https://pan.baidu.com/api/filemetas", params=params)
        except Exception as exc:
            self.last_error = f"查询百度文件下载信息异常: {exc}"
            return {"success": False, "message": self.last_error}

        if not isinstance(res, dict) or res.get("errno") != 0:
            errno = (res or {}).get("errno") if isinstance(res, dict) else None
            self.last_error = f"获取百度下载直链失败: {get_baidu_errno_message(errno)} (errno={errno})"
            return {"success": False, "message": self.last_error, "upstream_code": errno}

        info_list = list(res.get("info") or res.get("list") or [])
        if not info_list:
            self.last_error = f"百度网盘未找到目标文件: {raw_t}"
            return {"success": False, "message": self.last_error}

        meta = info_list[0]
        if int(meta.get("isdir") or 0) == 1:
            self.last_error = f"目标是目录而非单个文件，无法直接下载: {meta.get('path') or raw_t}"
            return {"success": False, "message": self.last_error}

        dlink = str(meta.get("dlink") or "").strip()
        if not dlink:
            self.last_error = f"百度接口未返回有效 dlink（可能文件异常或无下载权限）: {meta.get('path') or raw_t}"
            return {"success": False, "message": self.last_error}

        raw_meta_path = str(meta.get("path") or "").strip()
        real_path = raw_meta_path if raw_meta_path.startswith("/") else (raw_t if raw_t.startswith("/") else "")
        if not real_path:
            self.last_error = f"百度 filemetas 未返回有效完整路径，无法安全定位文件目录: {raw_t}"
            return {"success": False, "message": self.last_error}
        fname = str(meta.get("filename") or meta.get("server_filename") or os.path.basename(real_path)).strip()
        parent_dir = os.path.dirname(real_path) or "/"
        size_bytes = int(meta.get("size") or 0)
        return {
            "success": True,
            "message": "ok",
            "file_id": str(meta.get("fs_id") or ""),
            "name": fname,
            "path": real_path,
            "parent_dir": parent_dir,
            "size_bytes": size_bytes,
            "download_url": dlink,
            "recommended_headers": {"User-Agent": "pan.baidu.com"},
            "requires_account_cookie": True,
            "note": "百度 dlink 直链下载需携带当前账号 Cookie 且设置 User-Agent: pan.baidu.com（勿附带 Referer）；服务端 repack 接口会自动复用该账号凭证。",
        }

    def download_file(
        self,
        target: Any,
        local_path: str,
        *,
        max_size_bytes: Optional[int] = None,
        timeout: int = 180,
        prefetched_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """复用当前百度账号 Cookie 流式下载单个文件到本地路径（必须使用 User-Agent: pan.baidu.com 且不带 Referer）。"""
        self.last_error = ""
        info = (
            prefetched_info
            if isinstance(prefetched_info, dict) and prefetched_info.get("success") and prefetched_info.get("download_url")
            else self.get_download_info(target)
        )
        if not info.get("success"):
            return info

        def _cleanup_partial() -> None:
            try:
                if local_path and os.path.isfile(local_path):
                    os.remove(local_path)
            except OSError:
                pass

        expected_size = int(info.get("size_bytes") or 0)
        if max_size_bytes and expected_size > int(max_size_bytes):
            limit_mb = int(max_size_bytes) / (1024 * 1024)
            actual_mb = expected_size / (1024 * 1024)
            self.last_error = f"文件体积 {actual_mb:.1f} MB 超过服务端单文件上限 ({limit_mb:.0f} MB)"
            return {"success": False, "message": self.last_error, "size_bytes": expected_size}

        dlink = str(info["download_url"])
        t0 = time.time()
        downloaded = 0
        try:
            parent_local = os.path.dirname(os.path.abspath(local_path))
            if parent_local:
                os.makedirs(parent_local, exist_ok=True)
            with requests.get(
                dlink,
                cookies=self.session.cookies,
                headers={"User-Agent": "pan.baidu.com"},
                stream=True,
                timeout=(10, max(30, int(timeout or 180))),
                allow_redirects=True,
            ) as resp:
                if resp.status_code not in (200, 206):
                    self.last_error = f"百度网盘下载失败: HTTP {resp.status_code}"
                    return {
                        "success": False,
                        "message": self.last_error,
                        "http_status": resp.status_code,
                    }
                with open(local_path, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=256 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if max_size_bytes and downloaded > int(max_size_bytes):
                            self.last_error = f"下载体积超过上限 ({int(max_size_bytes) // (1024 * 1024)} MB)，已中止"
                            fh.close()
                            _cleanup_partial()
                            return {"success": False, "message": self.last_error}
                        fh.write(chunk)
        except Exception as exc:
            _cleanup_partial()
            self.last_error = f"百度网盘流式下载异常: {exc}"
            return {"success": False, "message": self.last_error}

        if downloaded <= 0:
            _cleanup_partial()
            self.last_error = "百度网盘下载返回空内容"
            return {"success": False, "message": self.last_error}
        if expected_size > 0 and downloaded != expected_size:
            _cleanup_partial()
            self.last_error = f"百度网盘下载不完整: 预期 {expected_size} 字节，实际 {downloaded} 字节"
            return {"success": False, "message": self.last_error}

        elapsed = max(time.time() - t0, 0.001)
        speed_mbps = round(downloaded / (1024 * 1024) / elapsed, 2)
        return {
            "success": True,
            "message": "ok",
            "file_id": info["file_id"],
            "name": info["name"],
            "path": info["path"],
            "parent_dir": info["parent_dir"],
            "size_bytes": downloaded,
            "local_path": local_path,
            "duration_sec": round(elapsed, 2),
            "speed_mbps": speed_mbps,
        }

    def soft_delete_or_quarantine(
        self,
        file_path_list: List[str],
        *,
        quarantine_dir: str = "/__AY_待清理隔离区",
        allow_delete: bool = True,
    ) -> Dict[str, Any]:
        """优先尝试删除百度文件；若触发删除风控 (errno=132) 或禁用物理删除，则自动 move 移入隔离目录，令原分享链接实时移除该文件。"""
        clean_paths = ["/" + str(p).strip().strip("/") for p in (file_path_list or []) if str(p or "").strip()]
        if not clean_paths:
            return {"success": True, "mode": "skipped", "message": "无需清理"}

        risk_info: Optional[Dict[str, Any]] = None
        if allow_delete:
            if self.del_file(clean_paths):
                return {
                    "success": True,
                    "mode": "deleted",
                    "deleted_paths": clean_paths,
                    "message": "原文件已从百度网盘删除",
                }
            risk_info = self.last_risk_control
            if self.last_errno != 132:
                return {
                    "success": False,
                    "mode": "failed",
                    "risk_control": risk_info,
                    "message": self.last_error or "百度网盘删除原文件失败",
                }

        # 触发 errno=132 或显式要求软删 -> 通过 opera=move 移入隔离目录
        month_tag = time.strftime("%Y-%m")
        base_q = "/" + str(quarantine_dir or "/__AY_待清理隔离区").strip().strip("/")
        target_q = f"{base_q}/{month_tag}"
        mv_res = self.move_file(clean_paths, target_q)
        if mv_res.get("success"):
            return {
                "success": True,
                "mode": "quarantined",
                "quarantine_dir": target_q,
                "moved_paths": mv_res.get("moved_paths") or [],
                "risk_control": risk_info,
                "message": (
                    f"百度删除触发安全风控(errno=132)，已自动通过 move 将原文件移入隔离目录 {target_q}，"
                    "对外分享目录已实时移除原文件（后续可在手机百度 App 批量清空隔离目录）。"
                    if risk_info
                    else f"已通过 move 将原文件移入隔离目录 {target_q}"
                ),
            }
        return {
            "success": False,
            "mode": "failed",
            "quarantine_dir": target_q,
            "risk_control": risk_info,
            "message": f"删除触发风控且自动移入隔离目录失败: {mv_res.get('message') or self.last_error}",
        }

    def upload_file(
        self,
        local_path: str,
        target_dir: str,
        remote_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        将本地文件按 4MB 分片流式上传到百度网盘指定目录（precreate -> superfile2 -> create）。
        流式分片读取，支持 200MB 级视频/压缩包且内存占用仅约 4MB。
        """
        self.last_error = ""
        if not local_path or not os.path.isfile(local_path):
            self.last_error = f"本地文件不存在: {local_path}"
            return None

        size = os.path.getsize(local_path)
        if size <= 0:
            self.last_error = "不能上传空文件"
            return None

        clean_name = (remote_name or os.path.basename(local_path)).strip().lstrip("/")
        norm_dir = "/" + str(target_dir or "").strip().strip("/")
        remote_path = f"{norm_dir.rstrip('/')}/{clean_name}" if norm_dir != "/" else f"/{clean_name}"

        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()

        if norm_dir != "/" and not self.ensure_dir(norm_dir):
            self.last_error = f"百度网盘创建目标目录失败: {norm_dir}"
            return None

        chunk_size = 4 * 1024 * 1024
        block_md5s: List[str] = []
        with open(local_path, "rb") as fh:
            while True:
                buf = fh.read(chunk_size)
                if not buf:
                    break
                block_md5s.append(hashlib.md5(buf).hexdigest())

        common_params = {
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }

        try:
            # 1. precreate
            pre_res = self._request(
                "POST",
                "https://pan.baidu.com/api/precreate",
                params=common_params,
                data={
                    "path": remote_path,
                    "size": str(size),
                    "isdir": "0",
                    "autoinit": "1",
                    "rtype": "3",
                    "block_list": json.dumps(block_md5s),
                },
            )
            pre_errno = pre_res.get("errno")
            if pre_errno != 0:
                self.last_error = f"百度网盘预上传失败: {get_baidu_errno_message(pre_errno)} (errno={pre_errno})"
                logger.error("%s (%s)", self.last_error, pre_res)
                return None

            # 秒传命中
            if pre_res.get("return_type") == 2:
                info = pre_res.get("info") or {}
                fs_id = info.get("fs_id") or self._get_file_id_by_path(info.get("path") or remote_path)
                if fs_id:
                    return {
                        "file_id": int(fs_id),
                        "name": clean_name,
                        "path": info.get("path") or remote_path,
                    }

            uploadid = str(pre_res.get("uploadid") or "").strip()
            if not uploadid:
                self.last_error = f"百度网盘预上传未返回 uploadid: {pre_res}"
                logger.error("%s", self.last_error)
                return None

            # 2. superfile2 按 4MB 流式分片上传（不能带 pan.baidu.com Host 头，且需传 type=tmpfile）
            uploaded_md5s: List[str] = []
            superfile_url = "https://c.pcs.baidu.com/rest/2.0/pcs/superfile2"
            with open(local_path, "rb") as fh:
                partseq = 0
                while True:
                    chunk = fh.read(chunk_size)
                    if not chunk:
                        break
                    up_params = {
                        "method": "upload",
                        "type": "tmpfile",
                        "app_id": 250528,
                        "channel": "chunlei",
                        "clienttype": 0,
                        "web": 1,
                        "path": remote_path,
                        "uploadid": uploadid,
                        "partseq": partseq,
                    }
                    up_headers = {
                        "Accept-Encoding": "identity",
                        "Origin": "https://pan.baidu.com",
                        "Referer": "https://pan.baidu.com/disk/main",
                    }
                    up_resp = self.session.post(
                        superfile_url,
                        params=up_params,
                        files={"file": (clean_name, chunk, "application/octet-stream")},
                        headers=up_headers,
                        timeout=180,
                    )
                    if up_resp.status_code >= 400:
                        # 回退 d.pcs.baidu.com 重试一次
                        fallback_resp = self.session.post(
                            "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2",
                            params=up_params,
                            files={"file": (clean_name, chunk, "application/octet-stream")},
                            headers=up_headers,
                            timeout=180,
                        )
                        if fallback_resp.status_code < 400:
                            up_resp = fallback_resp
                        else:
                            detail_body = (fallback_resp.text or up_resp.text or "")[:240]
                            self.last_error = f"百度网盘分片 {partseq} 上传失败 (HTTP {fallback_resp.status_code}): {detail_body}"
                            logger.error("%s", self.last_error)
                            return None
                    up_data = up_resp.json()
                    part_md5 = up_data.get("md5")
                    if not part_md5:
                        self.last_error = f"百度网盘分片 {partseq} 上传失败: {up_data}"
                        logger.error("%s", self.last_error)
                        return None
                    uploaded_md5s.append(str(part_md5))
                    partseq += 1

            # 3. create 合并落盘
            create_params = dict(common_params)
            create_params.update({"isdir": 0, "rtype": 3})
            create_res = self._request(
                "POST",
                "https://pan.baidu.com/api/create",
                params=create_params,
                data={
                    "path": remote_path,
                    "size": str(size),
                    "isdir": "0",
                    "rtype": "3",
                    "uploadid": uploadid,
                    "block_list": json.dumps(uploaded_md5s),
                },
            )
            c_errno = create_res.get("errno")
            if c_errno != 0:
                self.last_error = f"百度网盘合并文件失败: {get_baidu_errno_message(c_errno)} (errno={c_errno})"
                logger.error("%s (%s)", self.last_error, create_res)
                return None

            final_path = create_res.get("path") or remote_path
            fs_id = create_res.get("fs_id") or self._get_file_id_by_path(final_path)
            if not fs_id:
                self.last_error = f"百度网盘上传完成但未获取到 fs_id ({final_path})"
                logger.error("%s", self.last_error)
                return None

            logger.info("百度网盘上传文件成功: %s (fs_id=%s)", final_path, fs_id)
            return {"file_id": int(fs_id), "name": clean_name, "path": final_path}
        except Exception as exc:
            self.last_error = f"百度网盘上传文件异常: {exc}"
            logger.error("百度网盘上传文件异常 (%s): %s", remote_path, exc)
            return None

    def list_dir(self, dir_id_or_path: str = "/", limit: int = 100) -> Dict[str, Any]:
        """列出百度网盘指定目录的直接子文件夹与文件。"""
        from datetime import datetime

        self.last_error = ""
        norm_dir = "/" + str(dir_id_or_path or "").strip().strip("/")
        params = {
            "dir": norm_dir,
            "order": "name",
            "desc": 0,
            "web": 1,
            "limit": max(1, min(int(limit or 100), 200)),
            "channel": "chunlei",
            "clienttype": 0,
            "app_id": 250528,
        }
        try:
            data = self._request("GET", "https://pan.baidu.com/api/list", params=params)
            errno = data.get("errno")
            if errno != 0:
                err_msg = f"百度网盘列目录失败: {get_baidu_errno_message(errno)} (errno={errno})"
                self.last_error = err_msg
                return {"success": False, "dir": norm_dir, "items": [], "message": err_msg}

            items: List[Dict[str, Any]] = []
            for raw in data.get("list") or []:
                mtime = raw.get("server_mtime") or raw.get("local_mtime") or 0
                updated = ""
                if mtime:
                    try:
                        updated = datetime.fromtimestamp(int(mtime)).strftime("%Y-%m-%d %H:%M")
                    except Exception:
                        updated = ""
                is_flag, audit_st, audit_msg = self._extract_item_flag(raw)
                items.append({
                    "id": str(raw.get("fs_id") or ""),
                    "path": str(raw.get("path") or ""),
                    "name": str(raw.get("server_filename") or ""),
                    "is_dir": bool(raw.get("isdir")),
                    "size_bytes": int(raw.get("size") or 0),
                    "updated_at": updated,
                    "black_tag": int(raw.get("black_tag") or 0),
                    "unlist": int(raw.get("unlist") or 0),
                    "shareable": not is_flag,
                    "flagged": is_flag,
                    "audit_status": audit_st,
                    "audit_message": audit_msg,
                })
            items.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
            return {"success": True, "dir": norm_dir, "items": items, "message": "ok"}
        except Exception as exc:
            self.last_error = f"百度网盘列目录异常: {exc}"
            return {"success": False, "dir": norm_dir, "items": [], "message": self.last_error}

    def inspect_share(
        self,
        share_url: str,
        password: Optional[str] = None,
        max_depth: int = 2,
    ) -> Dict[str, Any]:
        """转存前透视外部百度分享链接内的文件与子目录树（含静态广告词命中标注）。"""
        from src.services.system_config_service import get_ad_filter_config

        self.last_error = ""
        surl, parsed_pwd = self._parse_share_url(share_url)
        pwd = str(password or parsed_pwd or "").strip()
        if not surl:
            self.last_error = f"无法解析百度分享链接: {share_url}"
            return {"success": False, "cloud_name": "百度网盘", "items": [], "summary": {}, "message": self.last_error}

        if pwd and not self._verify_pwd(surl, pwd):
            self.last_error = "百度分享提取码校验失败或链接已失效"
            return {"success": False, "cloud_name": "百度网盘", "items": [], "summary": {}, "message": self.last_error}

        self._last_share_list = []
        share_info = self._get_share_page_info(surl)
        if not share_info:
            self.last_error = "无法获取百度分享内容（可能已失效或缺少提取码）"
            return {"success": False, "cloud_name": "百度网盘", "items": [], "summary": {}, "message": self.last_error}

        share_id, from_uk, fs_id_list, file_names = share_info
        ad_cfg = get_ad_filter_config()
        depth_limit = max(1, min(int(max_depth or 2), 3))
        stats = {"total_items": 0, "ad_matched_count": 0, "dir_count": 0, "expanded_dirs": 0}

        raw_top = list(self._last_share_list or [])
        if not raw_top:
            raw_top = [
                {"fs_id": fid, "server_filename": fname, "isdir": 0, "size": 0, "path": f"/{fname}"}
                for fid, fname in zip(fs_id_list, file_names)
            ]

        def _build_nodes(raw_list: List[Dict[str, Any]], depth: int) -> List[Dict[str, Any]]:
            nodes: List[Dict[str, Any]] = []
            for raw in raw_list:
                name = str(raw.get("server_filename") or "").strip()
                path = str(raw.get("path") or "")
                is_dir = bool(int(raw.get("isdir") or 0))
                matched_kws = match_ad_keywords(name, config=ad_cfg)
                node: Dict[str, Any] = {
                    "id": str(raw.get("fs_id") or ""),
                    "name": name,
                    "path": path,
                    "is_dir": is_dir,
                    "size_bytes": int(raw.get("size") or 0),
                    "ad_matched": bool(matched_kws),
                    "matched_keywords": matched_kws,
                }
                stats["total_items"] += 1
                if matched_kws:
                    stats["ad_matched_count"] += 1
                if is_dir:
                    stats["dir_count"] += 1
                    if depth < depth_limit and path and stats["expanded_dirs"] < 10:
                        stats["expanded_dirs"] += 1
                        sub_raw = self._list_share_subdir(surl, share_id, from_uk, path) or []
                        node["children"] = _build_nodes(sub_raw, depth + 1)
                nodes.append(node)
            return nodes

        items = _build_nodes(raw_top, 1)
        return {
            "success": True,
            "cloud_name": "百度网盘",
            "surl": surl,
            "share_id": share_id,
            "items": items,
            "summary": stats,
            "message": "ok",
        }

    def rename_file(self, file_path: str, new_name: str) -> Dict[str, Any]:
        """重命名百度网盘中的文件或目录（filemanager?opera=rename）。"""
        self.last_error = ""
        clean_path = "/" + str(file_path or "").strip().strip("/")
        clean_new = sanitize_resource_folder_name(new_name, fallback="")
        if clean_path == "/" or not clean_new:
            self.last_error = "源路径或目标名称无效"
            return {"success": False, "message": self.last_error}

        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()

        params = {
            "async": 0,
            "onnest": "fail",
            "opera": "rename",
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        payload = {"filelist": self._to_json([{"path": clean_path, "newname": clean_new}])}
        try:
            data = self._request("POST", "https://pan.baidu.com/api/filemanager", params=params, data=payload)
            errno = (data or {}).get("errno")
            if errno == 0:
                parent_dir = clean_path.rsplit("/", 1)[0]
                new_path = f"{parent_dir}/{clean_new}" if parent_dir else f"/{clean_new}"
                return {
                    "success": True,
                    "old_path": clean_path,
                    "new_path": new_path,
                    "new_name": clean_new,
                    "message": "重命名成功",
                }
            err_msg = get_baidu_errno_message(errno)
            self.last_error = f"{err_msg} (errno={errno})"
            return {"success": False, "message": self.last_error}
        except Exception as exc:
            self.last_error = f"百度网盘重命名异常: {exc}"
            return {"success": False, "message": self.last_error}

    def mkdir(self, parent_dir: str = "/", dir_name: str = "") -> Dict[str, Any]:
        """在百度网盘指定父目录下创建新文件夹（已存在时平滑返回其路径与 fs_id）。"""
        self.last_error = ""
        clean_name = sanitize_resource_folder_name(dir_name, fallback="")
        if not clean_name:
            self.last_error = "目录名称不能为空"
            return {"success": False, "id": "", "path": "", "name": "", "message": self.last_error}

        base_parent = "/" + str(parent_dir or "").strip().strip("/")
        target_path = f"{base_parent.rstrip('/')}/{clean_name}" if base_parent != "/" else f"/{clean_name}"
        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()
        if base_parent != "/":
            self.ensure_dir(base_parent)

        params = {
            "a": "commit",
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
            "bdstoken": self.bdstoken,
        }
        payload = {
            "path": target_path,
            "isdir": 1,
            "size": 0,
            "block_list": "[]",
            "rtype": 0,
        }
        try:
            data = self._request("POST", "https://pan.baidu.com/api/create", params=params, data=payload)
            errno = (data or {}).get("errno")
            if errno == 0:
                created_path = str(data.get("path") or target_path)
                raw_fid = data.get("fs_id") or self._get_file_id_by_path(created_path)
                return {
                    "success": True,
                    "id": str(raw_fid or ""),
                    "path": created_path,
                    "name": clean_name,
                    "existed": False,
                    "message": "创建目录成功",
                }
            if errno == -8:
                raw_fid = self._get_file_id_by_path(target_path)
                return {
                    "success": True,
                    "id": str(raw_fid or ""),
                    "path": target_path,
                    "name": clean_name,
                    "existed": True,
                    "message": "目录已存在",
                }
            err_msg = get_baidu_errno_message(errno)
            self.last_error = f"{err_msg} (errno={errno})"
            return {"success": False, "id": "", "path": "", "name": clean_name, "message": self.last_error}
        except Exception as exc:
            self.last_error = f"百度网盘创建目录异常: {exc}"
            return {"success": False, "id": "", "path": "", "name": clean_name, "message": self.last_error}

    def move_file(self, file_ids_or_paths: Any, dest_dir: str) -> Dict[str, Any]:
        """将百度网盘内一个或多个文件/文件夹移动到目标目录（filemanager?opera=move）。"""
        self.last_error = ""
        raw_list = file_ids_or_paths if isinstance(file_ids_or_paths, list) else [file_ids_or_paths]
        clean_dest = "/" + str(dest_dir or "").strip().strip("/")
        ops = []
        for item in raw_list:
            p = "/" + str(item or "").strip().strip("/")
            if p == "/":
                continue
            name = p.rsplit("/", 1)[-1]
            ops.append({"path": p, "dest": clean_dest, "newname": name, "ondup": "newcopy"})
        if not ops:
            self.last_error = "缺少有效的源文件路径"
            return {"success": False, "message": self.last_error}

        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()
        if clean_dest != "/":
            self.ensure_dir(clean_dest)

        params = {
            "async": 0,
            "onnest": "fail",
            "opera": "move",
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/api/filemanager",
                params=params,
                data={"filelist": self._to_json(ops)},
            )
            errno = (data or {}).get("errno")
            if errno == 0:
                moved = [
                    f"{clean_dest.rstrip('/')}/{op['newname']}" if clean_dest != "/" else f"/{op['newname']}"
                    for op in ops
                ]
                return {"success": True, "dest_dir": clean_dest, "moved_paths": moved, "message": "移动成功"}
            err_msg = get_baidu_errno_message(errno)
            self.last_error = f"{err_msg} (errno={errno})"
            return {"success": False, "message": self.last_error}
        except Exception as exc:
            self.last_error = f"百度网盘移动文件异常: {exc}"
            return {"success": False, "message": self.last_error}

    def copy_file_op(self, file_ids_or_paths: Any, dest_dir: str, new_name: str = "") -> Dict[str, Any]:
        """在百度网盘内部复制一个或多个文件/文件夹到指定目标目录（filemanager?opera=copy）。"""
        self.last_error = ""
        raw_list = file_ids_or_paths if isinstance(file_ids_or_paths, list) else [file_ids_or_paths]
        clean_dest = "/" + str(dest_dir or "").strip().strip("/")
        ops = []
        for idx, item in enumerate(raw_list):
            p = "/" + str(item or "").strip().strip("/")
            if p == "/":
                continue
            target_name = (
                sanitize_resource_folder_name(new_name, fallback="")
                if (new_name and len(raw_list) == 1)
                else p.rsplit("/", 1)[-1]
            )
            ops.append({"path": p, "dest": clean_dest, "newname": target_name or p.rsplit("/", 1)[-1], "ondup": "newcopy"})
        if not ops:
            self.last_error = "缺少有效的源文件路径"
            return {"success": False, "message": self.last_error}

        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()
        if clean_dest != "/":
            self.ensure_dir(clean_dest)

        params = {
            "async": 0,
            "onnest": "fail",
            "opera": "copy",
            "bdstoken": self.bdstoken,
            "newVerify": 1,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/api/filemanager",
                params=params,
                data={"filelist": self._to_json(ops)},
            )
            errno = (data or {}).get("errno")
            if errno == 0:
                copied = [
                    f"{clean_dest.rstrip('/')}/{op['newname']}" if clean_dest != "/" else f"/{op['newname']}"
                    for op in ops
                ]
                return {"success": True, "dest_dir": clean_dest, "copied_paths": copied, "message": "复制成功"}
            err_msg = get_baidu_errno_message(errno)
            self.last_error = f"{err_msg} (errno={errno})"
            return {"success": False, "message": self.last_error}
        except Exception as exc:
            self.last_error = f"百度网盘复制文件异常: {exc}"
            return {"success": False, "message": self.last_error}

    def transfer_share_items(
        self,
        share_url: str,
        to_dir: str = "/",
        *,
        file_ids: Optional[List[str]] = None,
        source_dir: str = "",
        exclude_keywords: Optional[List[str]] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        纯原子转存：将外部百度分享链接中的全部或指定 fs_id（支持根目录或 source_dir 子目录）
        精准转存到指定目标目录 to_dir，不自动生成分享、不改写目录结构。
        """
        self.last_error = ""
        surl, parsed_pwd = self._parse_share_url(share_url)
        pwd = str(password or parsed_pwd or "").strip()
        if not surl:
            self.last_error = f"无法解析百度分享链接: {share_url}"
            return {"success": False, "transferred_ids": [], "transferred_names": [], "skipped_names": [], "message": self.last_error}

        if pwd and not self._verify_pwd(surl, pwd):
            self.last_error = "百度分享提取码校验失败或链接已失效"
            return {"success": False, "transferred_ids": [], "transferred_names": [], "skipped_names": [], "message": self.last_error}

        self._last_share_list = []
        share_info = self._get_share_page_info(surl)
        if not share_info:
            self.last_error = "无法获取百度分享详情"
            return {"success": False, "transferred_ids": [], "transferred_names": [], "skipped_names": [], "message": self.last_error}

        share_id, from_uk, root_fs_ids, root_names = share_info
        norm_to_dir = "/" + str(to_dir or "").strip().strip("/")
        if norm_to_dir != "/":
            self.ensure_dir(norm_to_dir)

        explicit_ids = [str(fid).strip() for fid in (file_ids or []) if str(fid).strip()]
        extra_kws = normalize_extra_keywords(exclude_keywords)

        # 若未显式传 file_ids，则从根目录或指定 source_dir 拉取候选列表
        candidate_pairs: List[Tuple[str, str]] = []
        if source_dir and str(source_dir).strip():
            sub_items = self._list_share_subdir(surl, share_id, from_uk, str(source_dir).strip()) or []
            for sub in sub_items:
                if sub.get("fs_id"):
                    candidate_pairs.append((str(sub["fs_id"]), str(sub.get("server_filename") or "")))
        else:
            candidate_pairs = list(zip([str(x) for x in root_fs_ids], [str(n) for n in root_names]))

        name_by_id = {fid: name for fid, name in candidate_pairs}
        skipped_names: List[str] = []
        selected_ids: List[str] = []
        selected_names: List[str] = []

        if explicit_ids:
            for fid in explicit_ids:
                fname = name_by_id.get(fid, "")
                if extra_kws and fname and is_ad_filename(fname, extra_keywords=extra_kws, config={"enabled": False}):
                    skipped_names.append(fname)
                    continue
                selected_ids.append(fid)
                if fname:
                    selected_names.append(fname)
        else:
            for fid, fname in candidate_pairs:
                if extra_kws and is_ad_filename(fname, extra_keywords=extra_kws, config={"enabled": False}):
                    skipped_names.append(fname)
                    continue
                selected_ids.append(fid)
                selected_names.append(fname)

        if not selected_ids:
            self.last_error = "过滤后无可转存的文件项"
            return {
                "success": False,
                "to_dir": norm_to_dir,
                "transferred_ids": [],
                "transferred_names": [],
                "skipped_names": skipped_names,
                "message": self.last_error,
            }

        for i in range(0, len(selected_ids), 100):
            chunk = selected_ids[i : i + 100]
            res, _ = self._transfer_file(share_id, from_uk, chunk, norm_to_dir, surl=surl)
            if not res:
                self.last_error = self.last_error or "百度网盘精准转存分批失败"
                return {
                    "success": False,
                    "to_dir": norm_to_dir,
                    "transferred_ids": [],
                    "transferred_names": [],
                    "skipped_names": skipped_names,
                    "message": self.last_error,
                }

        transferred_paths = [
            f"{norm_to_dir.rstrip('/')}/{name}" if norm_to_dir != "/" else f"/{name}"
            for name in selected_names
            if name
        ]
        return {
            "success": True,
            "cloud_name": "百度网盘",
            "to_dir": norm_to_dir,
            "transferred_ids": selected_ids,
            "transferred_names": selected_names,
            "transferred_paths": transferred_paths,
            "skipped_names": skipped_names,
            "message": f"已精准转存 {len(selected_ids)} 项至 {norm_to_dir}",
        }

    def _request(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        req_headers = {"Accept-Encoding": "identity"}
        if headers:
            req_headers.update(headers)
        response = self.session.request(method, url, params=params, data=data, headers=req_headers, timeout=20)
        response.raise_for_status()
        return response.json()

    def get_user_and_space_info(self) -> Dict[str, Any]:
        """
        获取百度网盘用户信息与空间容量配额。
        """
        info = {
            "username": "",
            "total_space_bytes": 0,
            "used_space_bytes": 0,
            "vip_status": 0,
        }
        try:
            quota_resp = self._request("GET", "https://pan.baidu.com/api/quota", params={"checkfree": 1, "checkexpire": 1})
            if quota_resp and quota_resp.get("errno") == 0:
                info["total_space_bytes"] = int(quota_resp.get("total") or 0)
                info["used_space_bytes"] = int(quota_resp.get("used") or 0)
        except Exception as e:
            logger.warning(f"百度网盘获取容量配额异常: {e}")

        try:
            uinfo_resp = self._request("GET", "https://pan.baidu.com/rest/2.0/xpan/nas", params={"method": "uinfo"})
            if uinfo_resp and uinfo_resp.get("errno") == 0:
                name = uinfo_resp.get("netdisk_name") or uinfo_resp.get("baidu_name") or ""
                if name:
                    info["username"] = name
                vip_type = int(uinfo_resp.get("vip_type", 0))
                info["vip_status"] = vip_type
        except Exception as e:
            logger.warning(f"百度网盘获取用户信息异常: {e}")

        return info

    def list_share_metrics(self, limit: int = 100) -> List[Dict[str, Any]]:
        """批量拉取百度网盘账号下分享记录的浏览/转存/下载数据。"""
        results: List[Dict[str, Any]] = []
        target = max(1, int(limit or 100))
        page = 1
        while len(results) < target:
            page_size = min(100, target - len(results))
            resp = self._request(
                "GET",
                "https://pan.baidu.com/share/record",
                params={
                    "clienttype": "0",
                    "app_id": "250528",
                    "web": "1",
                    "page": str(page),
                    "num": str(page_size),
                    "order": "ctime",
                    "desc": "1",
                },
            )
            if not isinstance(resp, dict) or resp.get("errno") != 0:
                logger.warning("百度网盘获取分享统计失败: %s", resp)
                break
            rows = resp.get("list") or []
            if not rows:
                break
            for item in rows:
                shorturl = str(item.get("shorturl") or "").strip()
                shortlink = str(item.get("shortlink") or "").strip()
                if not shorturl and shortlink:
                    m = re.search(r"/s/([^?#/]+)", shortlink)
                    shorturl = m.group(1) if m else ""
                if not shorturl:
                    continue
                if not shortlink:
                    shortlink = f"https://pan.baidu.com/s/{shorturl}"
                raw_status = item.get("status")
                status = "ok" if raw_status in (0, "0", None) else "expired"
                results.append(
                    {
                        "share_key": shorturl,
                        "share_url": shortlink,
                        "title": str(item.get("typicalPath") or ""),
                        "view_count": _safe_non_neg_int(item.get("vCnt")),
                        "save_count": _safe_non_neg_int(item.get("tCnt")),
                        "download_count": _safe_non_neg_int(item.get("dCnt")),
                        "status": status,
                    }
                )
            if len(rows) < page_size:
                break
            page += 1
        return results

    @staticmethod
    def _to_json(value: Any) -> str:
        import json

        return json.dumps(value, ensure_ascii=False)


def _safe_non_neg_int(val: Any) -> Optional[int]:
    try:
        num = int(val)
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None

