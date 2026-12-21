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


class TestAdConfigApiCliMcpAndBranding(unittest.TestCase):
    """验证广告净化/自定义引流开放到 API v1、CLI、MCP，以及 AY云盘搜 品牌默认配置。"""

    def setUp(self):
        import tempfile
        import src.db.connection as conn_mod
        from src.db.api_tokens import create_api_token

        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_ad_mcp_")
        self.db_path = os.path.join(self.tmpdir, "test_ad_mcp.db")
        self.db_patcher = patch("src.db.connection.SQLITE_DB_PATH", self.db_path)
        self.seed_patcher = patch("src.services.system_config_service.init_default_search_sources", lambda: None)
        self.db_patcher.start()
        self.seed_patcher.start()
        conn_mod._db_initialized = False
        conn_mod.init_sqlite_db()

        import app as app_mod
        self.client = app_mod.app.test_client()
        self.search_token = create_api_token("readonly-search", ["search"])["token"]
        self.admin_token = create_api_token("site-admin", ["search", "transfer", "metrics", "admin"])["token"]

    def tearDown(self):
        import shutil
        import src.db.connection as conn_mod

        self.seed_patcher.stop()
        self.db_patcher.stop()
        conn_mod._db_initialized = False
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_branding_defaults_and_status_endpoints(self):
        from src.services.system_config_service import get_site_name

        self.assertEqual(get_site_name(), "AY云盘搜")
        resp_login = self.client.get("/login")
        self.assertEqual(resp_login.status_code, 200)
        login_html = resp_login.get_data(as_text=True)
        self.assertIn("AY云盘搜", login_html)
        self.assertIn("search_logo.png?v=2", login_html)

        resp_status = self.client.get("/api/v1/status")
        self.assertEqual(resp_status.status_code, 200)
        endpoints = resp_status.get_json()["endpoints"]
        self.assertEqual(endpoints["ad_filter_config"], "/api/v1/ad-filter-config")
        self.assertEqual(endpoints["custom_ad_injection_config"], "/api/v1/custom-ad-injection-config")

    def test_ad_filter_config_api_v1_auth_and_incremental_updates(self):
        # 1) 未带令牌 -> 401；非 admin 令牌 -> 403
        self.assertEqual(self.client.get("/api/v1/ad-filter-config").status_code, 401)
        self.assertEqual(
            self.client.get(
                "/api/v1/ad-filter-config",
                headers={"Authorization": f"Bearer {self.search_token}"},
            ).status_code,
            403,
        )

        admin_headers = {"Authorization": f"Bearer {self.admin_token}"}
        # 2) 开启并增量添加关键词
        resp_put = self.client.put(
            "/api/v1/ad-filter-config",
            headers=admin_headers,
            json={"enabled": True, "add_keywords": ["扫码进群", "广告测试词"], "title_filter_mode": "strict"},
        )
        self.assertEqual(resp_put.status_code, 200)
        data = resp_put.get_json()["data"]
        self.assertTrue(data["enabled"])
        self.assertEqual(data["title_filter_mode"], "strict")
        self.assertIn("扫码进群", data["keywords"])
        self.assertIn("广告测试词", data["keywords"])

        # 3) 增量移除单个关键词，其他配置保持不变
        resp_rm = self.client.put(
            "/api/v1/ad-filter-config",
            headers=admin_headers,
            json={"remove_keywords": ["广告测试词"]},
        )
        self.assertEqual(resp_rm.status_code, 200)
        data2 = resp_rm.get_json()["data"]
        self.assertTrue(data2["enabled"])
        self.assertEqual(data2["title_filter_mode"], "strict")
        self.assertIn("扫码进群", data2["keywords"])
        self.assertNotIn("广告测试词", data2["keywords"])

        # 4) 非法模式 -> 400
        resp_bad = self.client.put(
            "/api/v1/ad-filter-config",
            headers=admin_headers,
            json={"title_filter_mode": "invalid_mode"},
        )
        self.assertEqual(resp_bad.status_code, 400)

    def test_custom_ad_config_api_v1_partial_update_and_cross_drive_guard(self):
        self.assertEqual(self.client.get("/api/v1/custom-ad-injection-config").status_code, 401)
        admin_headers = {"Authorization": f"Bearer {self.admin_token}"}

        # 1) 使用中文网盘别名写入百度广告链接并开启开关
        r1 = self.client.put(
            "/api/v1/custom-ad-injection-config",
            headers=admin_headers,
            json={
                "enabled": True,
                "cloud_name": "百度网盘",
                "ad_share_url": "https://pan.baidu.com/s/1BaiduAdDemo?pwd=8888",
            },
        )
        self.assertEqual(r1.status_code, 200)
        d1 = r1.get_json()["data"]
        self.assertTrue(d1["enabled"])
        self.assertEqual(d1["ad_share_urls"]["baidu"], "https://pan.baidu.com/s/1BaiduAdDemo?pwd=8888")

        # 2) 单独写入迅雷链接，不能覆盖已设置的百度链接
        r2 = self.client.put(
            "/api/v1/custom-ad-injection-config",
            headers=admin_headers,
            json={"ad_share_urls": {"迅雷网盘": "https://pan.xunlei.com/s/VXunleiAdDemo?pwd=6666"}},
        )
        self.assertEqual(r2.status_code, 200)
        d2 = r2.get_json()["data"]
        self.assertEqual(d2["ad_share_urls"]["baidu"], "https://pan.baidu.com/s/1BaiduAdDemo?pwd=8888")
        self.assertEqual(d2["ad_share_urls"]["xunlei"], "https://pan.xunlei.com/s/VXunleiAdDemo?pwd=6666")

        # 3) 跨盘链接误填防呆：把夸克链接塞到百度槽位必须被 400 拦截
        r_cross = self.client.put(
            "/api/v1/custom-ad-injection-config",
            headers=admin_headers,
            json={"cloud_name": "baidu", "ad_share_url": "https://pan.quark.cn/s/wrongslot123"},
        )
        self.assertEqual(r_cross.status_code, 400)
        self.assertIn("跨盘串台", r_cross.get_json()["message"])

        # 4) 清空百度链接但保留迅雷
        r_clear = self.client.put(
            "/api/v1/custom-ad-injection-config",
            headers=admin_headers,
            json={"cloud_name": "baidu", "ad_share_url": ""},
        )
        self.assertEqual(r_clear.status_code, 200)
        d3 = r_clear.get_json()["data"]
        self.assertEqual(d3["ad_share_urls"]["baidu"], "")
        self.assertEqual(d3["ad_share_urls"]["xunlei"], "https://pan.xunlei.com/s/VXunleiAdDemo?pwd=6666")

    def test_mcp_and_cli_ad_config_tools(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        import panrelay_client
        import panrelay_cli
        import panrelay_mcp

        server = panrelay_mcp.build_mcp_server(
            base_url="http://127.0.0.1:5004",
            default_token="pr_owner_secret",
            require_request_token=True,
        )
        empty_ctx = SimpleNamespace(headers={})
        admin_ctx = SimpleNamespace(headers={"Authorization": "Bearer pr_caller_admin"})

        captured = {}

        def _fake_update_ad(self, **kwargs):
            captured["token"] = self.token
            captured["kwargs"] = kwargs
            return {"success": True, "data": {"enabled": True, "ad_share_urls": {"baidu": "https://pan.baidu.com/s/1abc"}}}

        with patch.object(panrelay_client.PanRelayClient, "update_custom_ad_config", _fake_update_ad):
            fn = server._tool_manager.get_tool("pan_update_custom_ad_config").fn
            unauth = fn(enabled=True, cloud_name="baidu", ad_share_url="https://pan.baidu.com/s/1abc", ctx=empty_ctx)
            self.assertFalse(unauth["success"])
            self.assertEqual(unauth["status_code"], 401)
            self.assertNotIn("token", captured)

            authed = fn(enabled=True, cloud_name="baidu", ad_share_url="https://pan.baidu.com/s/1abc", ctx=admin_ctx)
            self.assertTrue(authed["success"])
            self.assertEqual(captured["token"], "pr_caller_admin")
            self.assertEqual(captured["kwargs"]["cloud_name"], "baidu")

        # CLI ad-filter set & custom-ad set
        buf = io.StringIO()
        with patch.object(
            panrelay_client.PanRelayClient,
            "update_ad_filter_config",
            return_value={"success": True, "data": {"enabled": True, "keywords": ["测试词"], "title_filter_mode": "loose"}},
        ) as mock_cli_af:
            with redirect_stdout(buf):
                rc = panrelay_cli.main(["ad-filter", "set", "--enable", "--add", "测试词", "--json"])
        self.assertEqual(rc, 0)
        mock_cli_af.assert_called_once_with(
            enabled=True, keywords=None, add_keywords=["测试词"], remove_keywords=None, title_filter_mode=None
        )

        buf2 = io.StringIO()
        with patch.object(
            panrelay_client.PanRelayClient,
            "update_custom_ad_config",
            return_value={"success": True, "data": {"enabled": True, "ad_share_urls": {"baidu": "https://pan.baidu.com/s/1xxx"}}},
        ) as mock_cli_ca:
            with redirect_stdout(buf2):
                rc2 = panrelay_cli.main([
                    "custom-ad", "set", "--enable",
                    "--cloud", "百度网盘",
                    "--share-url", "https://pan.baidu.com/s/1xxx",
                    "--json",
                ])
        self.assertEqual(rc2, 0)
        mock_cli_ca.assert_called_once_with(
            enabled=True, cloud_name="百度网盘", ad_share_url="https://pan.baidu.com/s/1xxx"
        )


if __name__ == "__main__":
    unittest.main()
