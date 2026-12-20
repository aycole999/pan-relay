"""广告文件净化与自定义引流广告植入（重点百度、迅雷及跨盘防串台）单元测试。"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import src.db.connection as conn_mod
from src.clients.aliyun_client import AliyunPanClient
from src.clients.baidu_client import BaiduPanClient
from src.clients.quark_client import QuarkPanClient
from src.clients.uc_client import UcPanClient
from src.clients.xunlei_client import XunleiPanClient
from src.services.system_config_service import (
    get_ad_share_url_for_disk,
    save_ad_filter_config,
    save_custom_ad_injection_config,
)


class TestAdFilterAndInjectionFixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_ad_fix_")
        self.db_path = os.path.join(self.tmpdir, "pan_relay.db")
        self.db_patcher = patch("src.db.connection.SQLITE_DB_PATH", self.db_path)
        self.seed_patcher = patch("src.services.system_config_service.init_default_search_sources", lambda: None)
        self.db_patcher.start()
        self.seed_patcher.start()
        conn_mod._db_initialized = False
        conn_mod.init_sqlite_db()

    def tearDown(self):
        self.seed_patcher.stop()
        self.db_patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_custom_ad_url_does_not_leak_across_netdisks(self):
        save_custom_ad_injection_config({
            "enabled": True,
            "ad_share_url": "https://pan.quark.cn/s/legacy_quark_only",
            "ad_share_urls": {
                "quark": "https://pan.quark.cn/s/quark_explicit",
                "baidu": "",
                "xunlei": "",
                "aliyun": "",
            },
        })
        self.assertEqual(get_ad_share_url_for_disk("quark"), "https://pan.quark.cn/s/quark_explicit")
        self.assertEqual(get_ad_share_url_for_disk("baidu"), "")
        self.assertEqual(get_ad_share_url_for_disk("xunlei"), "")
        self.assertEqual(get_ad_share_url_for_disk("aliyun"), "")

        # 旧版仅配置 ad_share_url 时，只对同网盘生效，不串给其他网盘
        save_custom_ad_injection_config({
            "enabled": True,
            "ad_share_url": "https://pan.quark.cn/s/legacy_quark_only",
            "ad_share_urls": {"quark": "", "baidu": ""},
        })
        self.assertEqual(get_ad_share_url_for_disk("quark"), "https://pan.quark.cn/s/legacy_quark_only")
        self.assertEqual(get_ad_share_url_for_disk("baidu"), "")

    def test_xunlei_add_ad_restores_external_share_into_folder(self):
        client = XunleiPanClient({"refresh_token": "fake_rt"})
        with patch.object(client, "_request_pan") as mock_req, \
             patch.object(client, "_wait_task", return_value={"progress": 100, "status": "COMPLETE"}) as mock_wait:
            mock_req.side_effect = [
                # 1. GET /drive/v1/files/{target_dir_id}
                {"id": "folder_target_1", "kind": "drive#folder", "name": "剧集目录"},
                # 2. GET /drive/v1/share (ad share link)
                {
                    "share_status": "OK",
                    "pass_code_token": "ad_pct_999",
                    "files": [{"id": "ad_src_fid_1", "name": "00_更多资源说明.jpg"}],
                },
                # 3. POST /drive/v1/share/restore
                {"restore_task_id": "ad_task_1"},
            ]
            ok = client.add_ad("folder_target_1", ad_share_url="https://pan.xunlei.com/s/VN_ad_share?pwd=8888")

        self.assertTrue(ok)
        mock_wait.assert_called_once_with("ad_task_1", retries=15)
        share_params = mock_req.call_args_list[1].kwargs["params"]
        self.assertEqual(share_params["share_id"], "VN_ad_share")
        self.assertEqual(share_params["pass_code"], "8888")
        restore_payload = mock_req.call_args_list[2].kwargs["payload"]
        self.assertEqual(restore_payload["parent_id"], "folder_target_1")
        self.assertEqual(restore_payload["file_ids"], ["ad_src_fid_1"])

    def test_xunlei_add_ad_skips_non_folder_target(self):
        client = XunleiPanClient({"refresh_token": "fake_rt"})
        with patch.object(client, "_request_pan", return_value={"id": "file_1", "kind": "drive#file", "name": "a.mp4"}) as mock_req:
            ok = client.add_ad("file_1", ad_share_url="https://pan.xunlei.com/s/VN_ad_share")
        self.assertFalse(ok)
        self.assertEqual(mock_req.call_count, 1)

    def test_xunlei_cleans_nested_subfolder_ads_before_add_ad(self):
        save_ad_filter_config({"enabled": True, "keywords": ["关注公众号", "扫码进群"]})
        client = XunleiPanClient({"refresh_token": "fake_rt"})

        with patch.object(client, "_request_pan") as mock_req, \
             patch.object(client, "del_file", return_value=True) as mock_del:
            mock_req.side_effect = [
                # 顶层文件夹信息
                {"id": "top_dir", "kind": "drive#folder", "name": "第十七个夏天"},
                # 顶层文件夹内子项（1 个正片 + 1 个广告图 + 1 个纯广告子目录）
                {
                    "files": [
                        {"id": "ep_1", "kind": "drive#file", "name": "01.mp4"},
                        {"id": "ad_img", "kind": "drive#file", "name": "关注公众号防失联.jpg"},
                        {"id": "ad_subdir", "kind": "drive#folder", "name": "福利合集"},
                    ]
                },
                # 子目录内仅含广告文件
                {
                    "files": [
                        {"id": "ad_qr", "kind": "drive#file", "name": "扫码进群看更多.png"},
                    ]
                },
            ]
            cleaned = client._clean_ad_files_and_folders(["top_dir"])

        self.assertEqual(cleaned, ["top_dir"])
        # 先删子目录内的广告文件，再删外层的广告图和变空的纯广告子目录
        deleted_batches = [call.args[0] for call in mock_del.call_args_list]
        self.assertEqual(deleted_batches, [["ad_qr"], ["ad_img", "ad_subdir"]])

    def test_xunlei_store_runs_clean_before_add_ad(self):
        client = XunleiPanClient({"refresh_token": "fake_rt"})
        call_order = []

        def _fake_clean(fids):
            call_order.append("clean")
            return fids

        def _fake_add_ad(fid):
            call_order.append("add_ad")
            return True

        with patch.object(client, "_get_access_token", return_value="at"), \
             patch.object(client, "_request_pan") as mock_pan, \
             patch.object(client, "_clean_ad_files_and_folders", side_effect=_fake_clean), \
             patch.object(client, "add_ad", side_effect=_fake_add_ad):
            mock_pan.side_effect = [
                {"share_status": "OK", "title": "测试剧", "pass_code_token": "pct", "files": [{"id": "f1", "name": "测试剧"}]},
                {"restore_task_id": "t1"},
                {"progress": 100, "status": "COMPLETE", "params": {"file_ids": ["saved_dir_1"]}},
                {"share_url": "https://pan.xunlei.com/s/new_ok", "pass_code": "1234"},
            ]
            fid, title, url = client.store("https://pan.xunlei.com/s/src_ok")

        self.assertEqual(fid, "saved_dir_1")
        self.assertEqual(call_order, ["clean", "add_ad"])

    def test_baidu_pre_transfer_ad_filter_avoids_filemanager_delete(self):
        save_ad_filter_config({"enabled": True, "keywords": ["关注公众号", "防失联"]})
        client = BaiduPanClient.__new__(BaiduPanClient)
        client.bdstoken = "tok"
        client.randsk = ""
        client.last_error = ""
        client._last_share_list = []

        def _fake_get_share_info(surl):
            client._last_share_list = [
                {"fs_id": 1001, "server_filename": "关注公众号.jpg", "isdir": 0, "path": "/关注公众号.jpg"},
                {"fs_id": 2001, "server_filename": "第十七个夏天", "isdir": 1, "path": "/第十七个夏天"},
            ]
            return "sid_1", "uk_1", ["1001", "2001"], ["关注公众号.jpg", "第十七个夏天"]

        sub_items = [
            {"fs_id": 3001, "server_filename": "01.mp4", "isdir": 0},
            {"fs_id": 3002, "server_filename": "02.mp4", "isdir": 0},
            {"fs_id": 3003, "server_filename": "防失联二维码.png", "isdir": 0},
        ]

        with patch.object(client, "_get_share_page_info", side_effect=_fake_get_share_info), \
             patch.object(client, "ensure_dir", return_value=True), \
             patch.object(client, "_list_share_subdir", return_value=sub_items), \
             patch.object(client, "_create_unique_dir", return_value=("/Pan-Relay分享/第十七个夏天", 9001)), \
             patch.object(client, "_transfer_file", return_value=(1, "/Pan-Relay分享/第十七个夏天/01.mp4")) as mock_transfer, \
             patch.object(client, "del_file") as mock_del, \
             patch.object(client, "add_ad", return_value=True) as mock_add_ad, \
             patch.object(client, "_create_share", return_value="https://pan.baidu.com/s/1clean?pwd=abcd"):
            full_path, fname, link = client.store("https://pan.baidu.com/s/1srcshare", to_dir="/Pan-Relay分享")

        self.assertEqual(full_path, "/Pan-Relay分享/第十七个夏天")
        self.assertEqual(fname, "第十七个夏天")
        self.assertEqual(link, "https://pan.baidu.com/s/1clean?pwd=abcd")
        # 关键断言：仅转存非广告子文件 [3001, 3002]，全程未调用容易触发 errno=132 的 del_file
        mock_transfer.assert_called_once_with("sid_1", "uk_1", ["3001", "3002"], "/Pan-Relay分享/第十七个夏天", surl="srcshare")
        mock_del.assert_not_called()
        mock_add_ad.assert_called_once_with("/Pan-Relay分享/第十七个夏天")

    def test_quark_uc_aliyun_add_ad_forward_passcode(self):
        # 1. Quark
        q_client = QuarkPanClient("fake_cookie")
        with patch.object(q_client, "get_stoken", return_value="") as mock_q_stoken:
            q_client.add_ad("dir_1", ad_share_url="https://pan.quark.cn/s/qad12345?pwd=6688")
        mock_q_stoken.assert_called_once_with("qad12345", passcode="6688")

        # 2. UC
        uc_client = UcPanClient("fake_cookie")
        with patch.object(uc_client, "_request", return_value={}) as mock_uc_req:
            uc_client.add_ad("dir_1", ad_share_url="https://drive.uc.cn/s/ucad1234?pwd=9988")
        self.assertEqual(mock_uc_req.call_args.args[2]["passcode"], "9988")

        # 3. Aliyun
        with patch.object(AliyunPanClient, "_refresh_access_token"):
            ali_client = AliyunPanClient("fake_rt")
            ali_client.drive_id = "drv_1"
        with patch.object(ali_client, "_post_anonymous", return_value={"file_infos": [{"file_id": "ad_f1"}]}) as mock_anon, \
             patch.object(ali_client, "_request", side_effect=[{"share_token": "st1"}, {"responses": [{"id": "ad-copy-0"}]}]) as mock_ali_req:
            ok = ali_client.add_ad("dir_1", ad_share_url="https://www.alipan.com/s/aliad123?pwd=7766")
        self.assertTrue(ok)
        self.assertEqual(mock_anon.call_args.args[1]["share_pwd"], "7766")
        self.assertEqual(mock_ali_req.call_args_list[0].args[2]["share_pwd"], "7766")


if __name__ == "__main__":
    unittest.main()
