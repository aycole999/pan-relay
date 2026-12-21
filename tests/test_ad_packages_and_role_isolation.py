"""引流专用小号隔离、百度/迅雷小文件上传与多文件分享、引流素材包管理及一键发布单元测试。"""

import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import panrelay_cli
import panrelay_client
import panrelay_mcp
import src.db.connection as conn_mod
from src.clients.baidu_client import BaiduPanClient
from src.clients.xunlei_client import XunleiPanClient, _calc_xunlei_gcid, _sign_aliyun_oss_put
from src.db.accounts import create_account, get_accounts_by_cloud
from src.db.api_tokens import create_api_token
from src.db.credentials import get_cookie_by_cloud_name
from src.services.account_pool_manager import AccountPoolManager
from src.services.ad_package_service import (
    apply_publication_link,
    audit_package_files,
    create_ad_package,
    delete_package_file,
    list_ad_packages,
    list_publications,
    publish_package_to_disk,
    sanitize_package_filename,
    save_package_text_file,
)
from src.services.system_config_service import (
    get_custom_ad_injection_config,
    save_ad_filter_config,
    save_custom_ad_injection_config,
)


class TestAdPackagesUploadAndRoleIsolation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_ad_pkg_")
        self.db_path = os.path.join(self.tmpdir, "pan_relay.db")
        self.db_patcher = patch("src.db.connection.SQLITE_DB_PATH", self.db_path)
        self.seed_patcher = patch(
            "src.services.system_config_service.init_default_search_sources", lambda: None
        )
        self.db_patcher.start()
        self.seed_patcher.start()
        conn_mod._db_initialized = False
        conn_mod.init_sqlite_db()

        import app as app_mod

        self.client = app_mod.app.test_client()
        self.search_token = create_api_token("search-only", ["search"])["token"]
        self.admin_token = create_api_token("admin-all", ["search", "transfer", "metrics", "admin"])["token"]

    def tearDown(self):
        self.seed_patcher.stop()
        self.db_patcher.stop()
        conn_mod._db_initialized = False
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_account_role_strict_isolation(self):
        transfer_id = create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度主转存号",
            "credential": "BDUSS=main_transfer; STOKEN=main_st",
            "account_role": "transfer",
            "is_active": 1,
            "is_valid": 1,
        })
        ad_id = create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度引流小号",
            "credential": "BDUSS=ad_small; STOKEN=ad_st",
            "account_role": "ad_source",
            "is_active": 1,
            "is_valid": 1,
        })
        self.assertIsNotNone(transfer_id)
        self.assertIsNotNone(ad_id)

        mgr = AccountPoolManager.get_instance()
        transfer_candidates = mgr.get_candidate_accounts("百度网盘")
        self.assertEqual([a["id"] for a in transfer_candidates], [transfer_id])

        ad_candidates = mgr.get_ad_source_accounts("百度网盘")
        self.assertEqual([a["id"] for a in ad_candidates], [ad_id])

        # 凭证兜底查询也不得返回引流小号
        fallback_cred = get_cookie_by_cloud_name("百度网盘")
        self.assertIn("main_transfer", fallback_cred)
        self.assertNotIn("ad_small", fallback_cred)

        # 未指定 role 时仍可查到该网盘下全部账号
        all_baidu = get_accounts_by_cloud("百度网盘")
        self.assertEqual(len(all_baidu), 2)

    def test_default_package_seeding_security_and_audit(self):
        pkgs = list_ad_packages(auto_seed=True)
        self.assertEqual(len(pkgs), 1)
        default_pkg = pkgs[0]
        self.assertTrue(default_pkg["is_default"])
        names = {f["name"] for f in default_pkg["files"]}
        self.assertIn("00-资源说明与补链指南.txt", names)
        self.assertIn("00-AY云盘搜-资源检索导航.png", names)
        # 默认包应通过无错误、无风控告警自检
        self.assertTrue(default_pkg["audit"]["ok"])
        self.assertEqual(default_pkg["audit"]["warnings"], [])

        # 路径穿越与不支持后缀被拒绝
        with self.assertRaises(ValueError):
            sanitize_package_filename("../secret.txt")
        with self.assertRaises(ValueError):
            sanitize_package_filename("malware.exe")

        # 命中自有过滤词与平台风控词时给出预警
        save_ad_filter_config({"enabled": True, "keywords": ["防失联", "广告"]})
        save_package_text_file(default_pkg["id"], "防失联说明.txt", "请加微信扫码进群领取资源")
        audit = audit_package_files(default_pkg["id"])
        self.assertTrue(audit["ok"])
        self.assertGreaterEqual(len(audit["warnings"]), 2)
        joined_warn = " ".join(w["message"] for w in audit["warnings"])
        self.assertIn("广告过滤词", joined_warn)
        self.assertIn("高风控词", joined_warn)

        delete_package_file(default_pkg["id"], "防失联说明.txt")

    def test_baidu_upload_and_multi_file_share(self):
        client = BaiduPanClient.__new__(BaiduPanClient)
        client.bdstoken = "fake_bds"
        client.last_error = ""
        client.session = MagicMock()

        tmp_file = os.path.join(self.tmpdir, "00-guide.txt")
        content = b"AY Cloud Search Guide"
        expected_md5 = hashlib.md5(content).hexdigest()
        with open(tmp_file, "wb") as fh:
            fh.write(content)

        with patch.object(BaiduPanClient, "_get_bdstoken", return_value="tok_init"):
            real_init_cli = BaiduPanClient("BDUSS=fake_bduss_123")
            self.assertNotIn("Host", real_init_cli.session.headers, "session 不得硬编码 Host 导致访问 pcs.baidu.com 返回 403")

        up_resp = MagicMock()
        up_resp.status_code = 200
        up_resp.raise_for_status.return_value = None
        up_resp.json.return_value = {"md5": expected_md5}
        client.session.post.return_value = up_resp

        with patch.object(client, "ensure_dir", return_value=True) as mock_mkdir, \
             patch.object(
                 client,
                 "_request",
                 side_effect=[
                     {"errno": 0, "uploadid": "up_123", "return_type": 1},
                     {"errno": 0, "fs_id": 556677, "path": "/AY引流素材/v1/00-guide.txt"},
                     {"errno": 0, "shorturl": "https://pan.baidu.com/s/1AdPkgShare"},
                 ],
             ) as mock_req:
            up_res = client.upload_file(tmp_file, "/AY引流素材/v1")
            self.assertEqual(up_res["file_id"], 556677)
            self.assertEqual(up_res["path"], "/AY引流素材/v1/00-guide.txt")
            mock_mkdir.assert_called_once_with("/AY引流素材/v1")
            post_params = client.session.post.call_args.kwargs["params"]
            self.assertEqual(post_params["type"], "tmpfile")
            self.assertEqual(post_params["method"], "upload")

            share_link = client.create_share_for_files([556677, 889900])
            self.assertIsNotNone(share_link)
            self.assertTrue(share_link.startswith("https://pan.baidu.com/s/1AdPkgShare?pwd="))
            share_data = mock_req.call_args_list[2].kwargs["data"]
            self.assertEqual(share_data["fid_list"], "[556677, 889900]")
            self.assertEqual(share_data["period"], 0)

    def test_xunlei_gcid_oss_upload_and_multi_file_share(self):
        gcid = _calc_xunlei_gcid(b"hello xunlei promo")
        self.assertEqual(len(gcid), 40)
        self.assertEqual(gcid, gcid.upper())

        auth = _sign_aliyun_oss_put(
            access_key_id="ak_test",
            access_key_secret="sk_test",
            security_token="sts_tok",
            bucket="xl-bucket",
            key="dir/file.txt",
            content_type="text/plain",
            date_str="Sun, 20 Dec 2026 14:00:00 GMT",
        )
        self.assertTrue(auth.startswith("OSS ak_test:"))

        client = XunleiPanClient.__new__(XunleiPanClient)
        client.last_error = ""

        tmp_file = os.path.join(self.tmpdir, "00-guide.txt")
        with open(tmp_file, "wb") as fh:
            fh.write(b"hello xunlei promo")

        oss_resp = MagicMock(status_code=200, text="ok")
        with patch.object(
            client,
            "_request_pan",
            side_effect=[
                {
                    "upload_type": "UPLOAD_TYPE_RESUMABLE",
                    "file": {"id": "xl_fid_1", "phase": "PHASE_TYPE_PENDING"},
                    "resumable": {
                        "params": {
                            "access_key_id": "ak_1",
                            "access_key_secret": "sk_1",
                            "security_token": "sts_1",
                            "bucket": "pan-bucket",
                            "endpoint": "oss-cn-shenzhen.aliyuncs.com",
                            "key": "uploads/obj1",
                        }
                    },
                },
                {
                    "share_url": "https://pan.xunlei.com/s/VXunleiAdPkg",
                    "pass_code": "ab12",
                },
            ],
        ), patch("src.clients.xunlei_client.requests.put", return_value=oss_resp) as mock_put:
            up = client.upload_file(tmp_file, "ver_dir_id")
            self.assertEqual(up["file_id"], "xl_fid_1")
            mock_put.assert_called_once()
            put_url = mock_put.call_args.args[0]
            put_headers = mock_put.call_args.kwargs["headers"]
            self.assertEqual(put_url, "https://pan-bucket.oss-cn-shenzhen.aliyuncs.com/uploads/obj1")
            self.assertEqual(put_headers["x-oss-security-token"], "sts_1")
            self.assertTrue(put_headers["Authorization"].startswith("OSS ak_1:"))

            link = client.create_share_for_files(["xl_fid_1", "xl_fid_2"], title="引流包")
            self.assertEqual(link, "https://pan.xunlei.com/s/VXunleiAdPkg?pwd=ab12")

    def test_publish_auto_apply_rollback_and_mcp_api_v1(self):
        pkgs = list_ad_packages(auto_seed=True)
        pkg_id = pkgs[0]["id"]

        # 1) 尚未配置引流小号时，返回清晰提示
        fail_res = publish_package_to_disk(pkg_id, "baidu")
        self.assertFalse(fail_res["success"])
        self.assertIn("引流专用小号", fail_res["message"])

        # 2) 添加百度引流小号，并预存一个迅雷链接确保局部更新不会覆盖其他盘
        save_custom_ad_injection_config({
            "enabled": False,
            "ad_share_url": "",
            "ad_share_urls": {"xunlei": "https://pan.xunlei.com/s/VKeepExisting"},
        })
        create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度小号A",
            "credential": "BDUSS=small_a; STOKEN=st_a",
            "account_role": "ad_source",
            "is_active": 1,
            "is_valid": 1,
        })

        fake_client = MagicMock()
        fake_client.ensure_dir.return_value = True
        uploaded_contents = {}

        def _fake_upload(local_path, target_dir, remote_name=None):
            if remote_name and remote_name.endswith(".txt"):
                uploaded_contents[remote_name] = open(local_path, "r", encoding="utf-8").read()
            return {"file_id": len(uploaded_contents) + 100, "name": remote_name, "path": f"{target_dir}/{remote_name}"}

        fake_client.upload_file.side_effect = _fake_upload
        fake_client.create_share_for_files.return_value = "https://pan.baidu.com/s/1PubV1?pwd=1111"

        with patch.object(AccountPoolManager, "create_client_for_account", return_value=fake_client):
            pub1 = publish_package_to_disk(pkg_id, "百度网盘", auto_apply=True, enable_injection=True)
        self.assertTrue(pub1["success"])
        self.assertEqual(pub1["share_url"], "https://pan.baidu.com/s/1PubV1?pwd=1111")
        # 文本占位符已被替换为 AY云盘搜，未调用 del_file
        self.assertIn("AY云盘搜", uploaded_contents["00-资源说明与补链指南.txt"])
        self.assertNotIn("{site_name}", uploaded_contents["00-资源说明与补链指南.txt"])
        fake_client.del_file.assert_not_called()

        cfg = get_custom_ad_injection_config()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["ad_share_urls"]["baidu"], "https://pan.baidu.com/s/1PubV1?pwd=1111")
        self.assertEqual(cfg["ad_share_urls"]["xunlei"], "https://pan.xunlei.com/s/VKeepExisting")

        # 3) 二次发布后可一键回滚回第一次发布的链接
        fake_client.create_share_for_files.return_value = "https://pan.baidu.com/s/1PubV2?pwd=2222"
        with patch.object(AccountPoolManager, "create_client_for_account", return_value=fake_client):
            pub2 = publish_package_to_disk(pkg_id, "baidu", auto_apply=True)
        self.assertTrue(pub2["success"])
        self.assertEqual(get_custom_ad_injection_config()["ad_share_urls"]["baidu"], "https://pan.baidu.com/s/1PubV2?pwd=2222")

        rb = apply_publication_link(pub1["publication_id"])
        self.assertTrue(rb["success"])
        self.assertEqual(get_custom_ad_injection_config()["ad_share_urls"]["baidu"], "https://pan.baidu.com/s/1PubV1?pwd=1111")

        # 4) API v1 权限隔离 & MCP / CLI 调用
        self.assertEqual(self.client.get("/api/v1/ad-packages").status_code, 401)
        self.assertEqual(
            self.client.get("/api/v1/ad-packages", headers={"Authorization": f"Bearer {self.search_token}"}).status_code,
            403,
        )
        r_list = self.client.get("/api/v1/ad-packages", headers={"Authorization": f"Bearer {self.admin_token}"})
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.get_json()["data"]["packages"]), 1)

        server = panrelay_mcp.build_mcp_server(
            base_url="http://127.0.0.1:5004",
            default_token="pr_secret_should_not_leak",
            require_request_token=True,
        )
        empty_ctx = SimpleNamespace(headers={})
        admin_ctx = SimpleNamespace(headers={"Authorization": "Bearer pr_admin_caller"})
        captured = {}

        def _fake_pub(self, package_id, **kwargs):
            captured["token"] = self.token
            captured["pkg"] = package_id
            captured["kwargs"] = kwargs
            return {"success": True, "message": "ok", "data": {"results": []}}

        with patch.object(panrelay_client.PanRelayClient, "publish_ad_package", _fake_pub):
            fn = server._tool_manager.get_tool("pan_publish_ad_package").fn
            self.assertEqual(fn(package_id=pkg_id, clouds=["baidu"], ctx=empty_ctx)["status_code"], 401)
            ok = fn(package_id=pkg_id, clouds=["baidu"], enable_injection=True, ctx=admin_ctx)
            self.assertTrue(ok["success"])
            self.assertEqual(captured["token"], "pr_admin_caller")
            self.assertTrue(captured["kwargs"]["enable_injection"])

        buf = io.StringIO()
        with patch.object(
            panrelay_client.PanRelayClient,
            "publish_ad_package",
            return_value={"success": True, "message": "发布完成", "data": {"results": []}},
        ) as mock_cli_pub:
            with redirect_stdout(buf):
                rc = panrelay_cli.main(["ad-package", "publish", str(pkg_id), "--clouds", "baidu", "xunlei", "--enable", "--json"])
        self.assertEqual(rc, 0)
        mock_cli_pub.assert_called_once_with(
            pkg_id, clouds=["baidu", "xunlei"], account_id=None, auto_apply=True, enable_injection=True
        )

    def test_nested_folders_rename_batch_delete_and_recursive_publish(self):
        from src.services.ad_package_service import (
            create_package_folder,
            delete_package_entries,
            list_package_entries,
            rename_package_entry,
            sanitize_package_relpath,
        )

        pkg = create_ad_package("多级目录测试包", "测试子文件夹递归发布")
        pkg_id = pkg["id"]

        # 路径安全校验
        with self.assertRaises(ValueError):
            sanitize_package_relpath("../escape", allow_empty=False)
        with self.assertRaises(ValueError):
            sanitize_package_relpath("/abs/dir", allow_empty=False)

        # 建子文件夹 -> 写文件 -> 重命名 -> 列目录与面包屑
        create_package_folder(pkg_id, "", "00-指南目录")
        save_package_text_file(pkg_id, "说明.txt", "访问 {site_name}: {site_url}", rel_dir="00-指南目录")
        save_package_text_file(pkg_id, "00-顶层必看.txt", "顶层提示 {site_name}")

        rename_package_entry(pkg_id, "00-指南目录/说明.txt", "01-使用说明.txt")
        sub_view = list_package_entries(pkg_id, "00-指南目录")
        self.assertEqual([b["name"] for b in sub_view["breadcrumbs"]], ["多级目录测试包", "00-指南目录"])
        self.assertEqual([e["name"] for e in sub_view["entries"]], ["01-使用说明.txt"])

        # 递归发布到百度：顶层文件 + 顶层子目录 fs_id 一起分享
        create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度递归小号",
            "credential": "BDUSS=rec; STOKEN=rec_st",
            "account_role": "ad_source",
            "is_active": 1,
            "is_valid": 1,
        })
        fake_baidu = MagicMock()
        fake_baidu.ensure_dir.return_value = True
        fake_baidu.upload_file.side_effect = lambda local_path, target_dir, remote_name=None: {
            "file_id": 1001 if remote_name == "00-顶层必看.txt" else 1002,
            "name": remote_name,
            "path": f"{target_dir}/{remote_name}",
        }
        fake_baidu._get_file_id_by_path.return_value = 2001
        fake_baidu.create_share_for_files.return_value = "https://pan.baidu.com/s/1RecPub?pwd=9999"

        with patch.object(AccountPoolManager, "create_client_for_account", return_value=fake_baidu):
            res = publish_package_to_disk(pkg_id, "baidu", auto_apply=True)
        self.assertTrue(res["success"])
        # 顶层分享 ID 应包含顶层文件 1001 与顶层子目录 2001（不含子目录内部文件 1002，避免重复平铺）
        shared_ids = fake_baidu.create_share_for_files.call_args.args[0]
        self.assertEqual(shared_ids, [1001, 2001])

        # 批量删除
        del_res = delete_package_entries(pkg_id, ["00-顶层必看.txt", "00-指南目录"])
        self.assertEqual(del_res["deleted_count"], 2)
        self.assertEqual(list_package_entries(pkg_id, "")["entries"], [])

    def test_cloud_browser_list_dir_share_and_admin_studio_page(self):
        from src.services.ad_package_service import (
            browse_ad_account_dir,
            create_ad_account_folder,
            delete_ad_account_items,
            share_ad_account_items,
        )
        from src.utils.auth_utils import create_jwt_token

        # 1) 测试百度与迅雷客户端 list_dir 排序与过滤
        b_client = BaiduPanClient.__new__(BaiduPanClient)
        b_client.last_error = ""
        with patch.object(
            b_client,
            "_request",
            return_value={
                "errno": 0,
                "list": [
                    {"fs_id": 2, "path": "/b.txt", "server_filename": "b.txt", "isdir": 0, "size": 100},
                    {"fs_id": 1, "path": "/AY引流素材", "server_filename": "AY引流素材", "isdir": 1, "size": 0},
                ],
            },
        ):
            b_list = b_client.list_dir("/")
        self.assertTrue(b_list["success"])
        self.assertEqual([i["name"] for i in b_list["items"]], ["AY引流素材", "b.txt"])
        self.assertTrue(b_list["items"][0]["is_dir"])

        x_client = XunleiPanClient.__new__(XunleiPanClient)
        x_client.last_error = ""
        with patch.object(
            x_client,
            "_request_pan",
            return_value={
                "files": [
                    {"id": "f_trash", "name": "deleted.txt", "kind": "drive#file", "trashed": True},
                    {"id": "f_file", "name": "guide.txt", "kind": "drive#file", "size": 50, "trashed": False},
                    {"id": "f_dir", "name": "AY引流素材", "kind": "drive#folder", "trashed": False},
                ]
            },
        ):
            x_list = x_client.list_dir("")
        self.assertTrue(x_list["success"])
        self.assertEqual([i["name"] for i in x_list["items"]], ["AY引流素材", "guide.txt"])

        # 2) 云端浏览服务（browse / mkdir / share / delete）
        xl_acc_id = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "迅雷引流小号",
            "credential": json.dumps({"refresh_token": "rt_xl_small"}),
            "account_role": "ad_source",
            "is_active": 1,
            "is_valid": 1,
        })
        fake_xl = MagicMock()
        fake_xl.list_dir.return_value = {"success": True, "dir": "", "items": [{"id": "d1", "path": "d1", "name": "AY引流素材", "is_dir": True}]}
        fake_xl.get_or_create_dir.return_value = "d_new"
        fake_xl.create_share_for_files.return_value = "https://pan.xunlei.com/s/VCloudDirect?pwd=7788"
        fake_xl.del_file.return_value = True

        with patch.object(AccountPoolManager, "create_client_for_account", return_value=fake_xl):
            br = browse_ad_account_dir(xl_acc_id, "")
            self.assertTrue(br["success"])
            self.assertEqual(br["items"][0]["name"], "AY引流素材")

            mk = create_ad_account_folder(xl_acc_id, "", "新目录")
            self.assertTrue(mk["success"])

            sh = share_ad_account_items(xl_acc_id, ["d1"], file_names=["AY引流素材"], auto_apply=True, enable_injection=True)
            self.assertTrue(sh["success"])
            self.assertEqual(get_custom_ad_injection_config()["ad_share_urls"]["xunlei"], "https://pan.xunlei.com/s/VCloudDirect?pwd=7788")

            dl = delete_ad_account_items(xl_acc_id, ["d_new"])
            self.assertTrue(dl["success"])

        # 3) 管理后台 /admin/ad-studio 页面渲染正常
        token = create_jwt_token("admin")
        self.client.set_cookie("token", token)
        resp = self.client.get("/admin/ad-studio")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("引流素材工作台", html)
        self.assertIn("ad_studio.js", html)


if __name__ == "__main__":
    unittest.main()
