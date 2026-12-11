import unittest
from unittest.mock import patch

from src.clients.aliyun_client import AliyunPanClient


class TestAliyunResourceDrive(unittest.TestCase):
    def setUp(self):
        self.cache_patch = patch("src.clients.aliyun_client._ALIYUN_ACCESS_TOKEN_CACHE", {})
        self.cache_patch.start()
        self.addCleanup(self.cache_patch.stop)

    def test_resource_drive_used_for_directory_copy_share_and_cache(self):
        """默认盘为备份盘时，建目录、转存、分享和缓存均使用资源库。"""
        token_data = {
            "access_token": "test-access-token",
            "default_drive_id": "backup-drive",
            "backup_drive_id": "backup-drive",
            "resource_drive_id": "resource-drive",
            "expires_in": 7200,
        }
        with patch.object(AliyunPanClient, "_post_anonymous", return_value=token_data) as refresh:
            client = AliyunPanClient("test-refresh-token")
            cached_client = AliyunPanClient("test-refresh-token")
            self.assertEqual(client.drive_id, "resource-drive")
            self.assertEqual(cached_client.drive_id, "resource-drive")
            refresh.assert_called_once()

        with patch.object(client, "_request") as request, \
                patch.object(client, "_post_anonymous", return_value={
                    "file_infos": [{"file_id": "source-file", "name": "测试文件.txt"}],
                    "share_name": "测试资源",
                }), \
                patch.object(client, "add_ad"), \
                patch.object(client, "_clean_ad_files_and_folders", return_value=["copied-file"]):
            request.side_effect = [
                {"file_id": "target-folder"},
                {"share_token": "test-share-token"},
                {"responses": [{"body": {"file_id": "copied-file"}}]},
                {"share_url": "https://www.alipan.com/s/new-share"},
            ]
            folder = client.get_or_create_dir("Pan-Relay分享")
            _, _, share_url = client.store("https://www.alipan.com/s/source-share", to_dir=folder)

        self.assertEqual(share_url, "https://www.alipan.com/s/new-share")
        self.assertEqual(request.call_args_list[0].args[2]["drive_id"], "resource-drive")
        copy_body = request.call_args_list[2].args[2]["requests"][0]["body"]
        self.assertEqual(copy_body["to_drive_id"], "resource-drive")
        self.assertEqual(copy_body["to_parent_file_id"], "target-folder")
        self.assertEqual(request.call_args_list[3].args[2]["drive_id"], "resource-drive")

    def test_token_without_resource_drive_uses_user_info(self):
        """真实登录令牌仅返回备份盘时，通过网页用户信息接口发现资源库。"""
        with patch.object(AliyunPanClient, "_post_anonymous", return_value={
            "access_token": "test-access-token",
            "default_drive_id": "backup-drive",
        }), patch.object(AliyunPanClient, "_request", return_value={
            "default_drive_id": "backup-drive",
            "backup_drive_id": "backup-drive",
            "resource_drive_id": "resource-drive",
        }) as user_info:
            client = AliyunPanClient("test-refresh-token")
            cached_client = AliyunPanClient("test-refresh-token")
        self.assertEqual(client.drive_id, "resource-drive")
        self.assertEqual(cached_client.drive_id, "resource-drive")
        user_info.assert_called_once_with("POST", "https://user.aliyundrive.com/v2/user/get", {})
        self.assertEqual(client.session.headers["Authorization"], "Bearer test-access-token")

    def test_backup_drive_without_resource_drive_is_rejected(self):
        """缺少资源库时，不将文件静默转存到已知的备份盘。"""
        for default_drive in (None, "backup-drive"):
            with self.subTest(default_drive=default_drive):
                with patch.object(AliyunPanClient, "_post_anonymous", return_value={
                    "access_token": "test-access-token",
                    "default_drive_id": default_drive,
                    "backup_drive_id": "backup-drive",
                }), patch.object(AliyunPanClient, "_request", return_value={
                    "default_drive_id": default_drive,
                    "backup_drive_id": "backup-drive",
                }):
                    with self.assertRaisesRegex(ValueError, "资源库|drive_id"):
                        AliyunPanClient("test-refresh-token")

    def test_user_info_failure_does_not_fall_back_to_default_drive(self):
        """资源库查询失败时停止，不能继续将文件存入默认备份盘。"""
        with patch.object(AliyunPanClient, "_post_anonymous", return_value={
            "access_token": "test-access-token",
            "default_drive_id": "backup-drive",
        }), patch.object(AliyunPanClient, "_request", side_effect=RuntimeError("服务不可用")):
            with self.assertRaisesRegex(ValueError, "获取资源库信息失败"):
                AliyunPanClient("test-refresh-token")


if __name__ == "__main__":
    unittest.main()
