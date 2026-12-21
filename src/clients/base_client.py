from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple, Union


class BasePanClient(ABC):
    """
    网盘客户端统一抽象基类。
    所有网盘客户端（百度、夸克、阿里、UC、迅雷等）均需实现该接口。
    """

    @abstractmethod
    def store(
        self, share_url: str, to_pdir_path: str = "/"
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        转存指定的网盘分享链接，并在个人网盘中生成新分享链接。

        :param share_url: 他人分享的网盘 URL
        :param to_pdir_path: 转存的目标网盘目录路径，默认为根目录 '/'
        :return: (file_id, file_name, new_share_url) 三元组，转存失败时相应项为 None
        """
        pass

    @abstractmethod
    def del_file(self, file_ids: Union[str, List[str]]) -> bool:
        """
        从个人网盘中删除指定的文件或目录。

        :param file_ids: 单个文件 ID/路径，或文件 ID/路径列表
        :return: 删除成功返回 True，失败返回 False
        """
        pass

    def delete_file(self, file_ids: Union[str, List[str]]) -> bool:
        """del_file 的规范命名别名"""
        return self.del_file(file_ids)

    def transfer_and_share(
        self, share_url: str, to_pdir_path: str = "/"
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """store 的规范命名别名"""
        return self.store(share_url, to_pdir_path=to_pdir_path)

    def get_or_create_dir(self, dir_name: str, parent_id: str = "0") -> str:
        """
        获取指定名称的文件夹 ID 或路径，若不存在则自动新建。
        各网盘客户端可重写此方法。默认返回传入的 parent_id。
        """
        return parent_id

    def add_ad(self, dir_id_or_path: str, ad_share_url: Optional[str] = None) -> bool:
        """
        向指定的转存目标目录/文件夹植入个人自定义引流文件。
        各网盘客户端可重写此方法。默认未实现返回 False。
        """
        return False

    def upload_file(
        self,
        local_path: str,
        target_dir: str,
        remote_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        将本地轻量文件上传至指定网盘目录（用于引流小号发布引流素材包）。
        返回格式：{"file_id": ..., "name": ..., "path": ...}，不支持或失败返回 None。
        """
        self.last_error = "当前网盘暂不支持后台直传文件"
        return None

    def create_share_for_files(
        self,
        file_ids: List[Any],
        title: str = "",
    ) -> Optional[str]:
        """
        将指定的一个或多个文件 ID 直接打包生成永久有效分享链接。
        不支持或失败返回 None。
        """
        self.last_error = "当前网盘暂不支持多文件创建永久分享"
        return None

    def list_dir(
        self,
        dir_id_or_path: str = "",
        limit: int = 100,
    ) -> Dict[str, Any]:
        """
        列出网盘指定目录的直接子文件夹与文件（用于云端引流小号或主号文件浏览）。
        返回格式：{"success": bool, "dir": str, "items": List[dict], "message": str}
        """
        self.last_error = "当前网盘暂不支持后台浏览云端目录"
        return {"success": False, "dir": dir_id_or_path, "items": [], "message": self.last_error}

    def inspect_share(
        self,
        share_url: str,
        password: Optional[str] = None,
        max_depth: int = 2,
    ) -> Dict[str, Any]:
        """
        在转存前透视外部网盘分享链接内的文件与子目录树（用于 AI 语义识别同行伪装广告）。
        返回格式：{"success": bool, "items": List[dict], "summary": dict, "message": str}
        """
        self.last_error = "当前网盘暂不支持转存前透视分享目录"
        return {"success": False, "items": [], "summary": {}, "message": self.last_error}

    def rename_file(
        self,
        file_id_or_path: str,
        new_name: str,
    ) -> Dict[str, Any]:
        """
        重命名网盘中的指定文件或文件夹。
        """
        self.last_error = "当前网盘暂不支持重命名云端文件"
        return {"success": False, "message": self.last_error}

    def mkdir(
        self,
        parent_dir: str = "",
        dir_name: str = "",
    ) -> Dict[str, Any]:
        """
        在网盘指定父目录下创建新文件夹。
        返回格式：{"success": bool, "id": str, "path": str, "name": str, "message": str}
        """
        self.last_error = "当前网盘暂不支持创建云端目录"
        return {"success": False, "id": "", "path": "", "name": dir_name, "message": self.last_error}

    def move_file(
        self,
        file_ids_or_paths: Union[str, List[str]],
        dest_dir: str,
    ) -> Dict[str, Any]:
        """
        将网盘内一个或多个文件/文件夹移动到指定目标目录。
        """
        self.last_error = "当前网盘暂不支持移动云端文件"
        return {"success": False, "message": self.last_error}

    def copy_file_op(
        self,
        file_ids_or_paths: Union[str, List[str]],
        dest_dir: str,
        new_name: str = "",
    ) -> Dict[str, Any]:
        """
        在网盘内部复制一个或多个文件/文件夹到指定目标目录。
        """
        self.last_error = "当前网盘暂不支持同盘复制云端文件"
        return {"success": False, "message": self.last_error}

    def transfer_share_items(
        self,
        share_url: str,
        to_dir: str = "",
        *,
        file_ids: Optional[List[str]] = None,
        source_dir: str = "",
        exclude_keywords: Optional[List[str]] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        纯原子转存：将外部网盘分享链接中的全部或指定文件/子目录转存到自有网盘的指定目录
        （不自动创建分享、不自动入库、不强行改写目录结构，由调用方自由编排）。
        """
        self.last_error = "当前网盘暂不支持按指定子项精准转存"
        return {"success": False, "transferred_ids": [], "transferred_names": [], "skipped_names": [], "message": self.last_error}

    def get_user_and_space_info(self) -> dict:
        """
        探测账号有效性并获取用户信息与空间容量配额。
        :return: 包含 username, total_space_bytes, used_space_bytes, vip_status 等的字典。
        """
        return {
            "username": "",
            "total_space_bytes": 0,
            "used_space_bytes": 0,
            "vip_status": 0,
        }

    def list_share_metrics(self, limit: int = 100) -> List[Dict[str, Any]]:
        """
        批量拉取当前账号下近期分享链接的转化指标（浏览/转存/下载）。
        返回元素格式：
        {
            "share_key": str,
            "share_url": str,
            "title": str,
            "view_count": Optional[int],
            "save_count": Optional[int],
            "download_count": Optional[int],
            "status": str,  # ok / expired / deleted / unknown
        }
        不支持的网盘默认返回空列表。
        """
        return []

