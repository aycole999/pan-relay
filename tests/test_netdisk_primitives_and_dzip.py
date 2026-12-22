"""纯网盘底层原语（百度/迅雷）、.dzip/.mp4 与 200MB 素材扩展、REST v1 / CLI / MCP 24 工具回归测试。"""

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import src.db.connection as conn_mod
from src.clients.baidu_client import BaiduPanClient
from src.clients.xunlei_client import XunleiPanClient, _calc_xunlei_gcid, _calc_xunlei_gcid_file
from src.db.accounts import create_account
from src.db.api_tokens import create_api_token
from src.db.resources import get_resource_by_id, insert_resource
from src.services.account_pool_manager import AccountPoolManager
from src.services.ad_package_service import (
    ALLOWED_FILE_EXTS,
    MAX_FILE_SIZE_BYTES,
    create_ad_package,
    list_package_entries,
    save_package_uploaded_file,
)
from src.services.system_config_service import get_custom_ad_injection_config, save_ad_filter_config


class TestNetdiskPrimitivesAndDzip(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_prim_")
        self.db_path = os.path.join(self.tmpdir, "pan_relay.db")
        self.db_patcher = patch("src.db.connection.SQLITE_DB_PATH", self.db_path)
        self.seed_patcher = patch("src.services.system_config_service.init_default_search_sources", lambda: None)
        self.db_patcher.start()
        self.seed_patcher.start()
        conn_mod._db_initialized = False
        conn_mod.init_sqlite_db()

        import app as app_mod
        self.client = app_mod.app.test_client()
        self.search_token = create_api_token("ro-search", ["search"])["token"]
        self.admin_token = create_api_token("full-admin", ["search", "transfer", "metrics", "admin"])["token"]
        self.admin_headers = {"Authorization": f"Bearer {self.admin_token}"}

    def tearDown(self):
        self.seed_patcher.stop()
        self.db_patcher.stop()
        conn_mod._db_initialized = False
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # ==================== 1. 百度底层原语测试 ====================

    def test_baidu_primitives_inspect_transfer_ops_share_and_multi_ad(self):
        save_ad_filter_config({"enabled": True, "keywords": ["关注公众号"]})
        cli = BaiduPanClient.__new__(BaiduPanClient)
        cli.bdstoken = "tok1"
        cli.randsk = ""
        cli.last_error = ""
        cli._last_share_list = []

        # 1) inspect_share 递归展开 2 层并标注静态广告词
        def _fake_share_info(surl):
            cli._last_share_list = [
                {"fs_id": 10, "server_filename": "乙女游戏合集", "isdir": 1, "size": 0, "path": "/乙女游戏合集"},
                {"fs_id": 11, "server_filename": "关注公众号防失联.jpg", "isdir": 0, "size": 1024, "path": "/关注公众号防失联.jpg"},
            ]
            return "sid_bd", "uk_bd", ["10", "11"], ["乙女游戏合集", "关注公众号防失联.jpg"]

        sub_children = [
            {"fs_id": 101, "server_filename": "本体.dzip", "isdir": 0, "size": 9999, "path": "/乙女游戏合集/本体.dzip"},
            {"fs_id": 102, "server_filename": "嘟嘟裙子和蕾蕾裙子", "isdir": 1, "size": 0, "path": "/乙女游戏合集/嘟嘟裙子和蕾蕾裙子"},
        ]
        with patch.object(cli, "_get_share_page_info", side_effect=_fake_share_info), \
             patch.object(cli, "_list_share_subdir", return_value=sub_children):
            insp = cli.inspect_share("https://pan.baidu.com/s/1TestInspect", max_depth=2)
        self.assertTrue(insp["success"])
        self.assertEqual(len(insp["items"]), 2)
        self.assertTrue(insp["items"][1]["ad_matched"])
        self.assertEqual(len(insp["items"][0]["children"]), 2)
        self.assertEqual(insp["items"][0]["children"][0]["name"], "本体.dzip")

        # 2) transfer_share_items 支持 source_dir + exclude_keywords 精准跳过谐音同行广告
        with patch.object(cli, "_get_share_page_info", side_effect=_fake_share_info), \
             patch.object(cli, "_list_share_subdir", return_value=sub_children), \
             patch.object(cli, "ensure_dir", return_value=True), \
             patch.object(cli, "_transfer_file", return_value=(1, "/Pan-Relay分享/干净目录/本体.dzip")) as mock_tr:
            tr = cli.transfer_share_items(
                "https://pan.baidu.com/s/1TestInspect",
                to_dir="/Pan-Relay分享/干净目录",
                source_dir="/乙女游戏合集",
                exclude_keywords=["嘟嘟裙子"],
            )
        self.assertTrue(tr["success"])
        self.assertEqual(tr["transferred_ids"], ["101"])
        self.assertEqual(tr["skipped_names"], ["嘟嘟裙子和蕾蕾裙子"])
        mock_tr.assert_called_once_with("sid_bd", "uk_bd", ["101"], "/Pan-Relay分享/干净目录", surl="TestInspect")

        # 3) mkdir / rename / move / copy
        with patch.object(cli, "ensure_dir", return_value=True), \
             patch.object(cli, "_request", side_effect=[
                 {"errno": 0, "path": "/Pan-Relay分享/新目录", "fs_id": 555},
                 {"errno": 0},
                 {"errno": 0},
                 {"errno": 0},
             ]):
            mk = cli.mkdir("/Pan-Relay分享", "新目录")
            self.assertTrue(mk["success"])
            self.assertEqual(mk["id"], "555")
            rn = cli.rename_file("/Pan-Relay分享/新目录", "整理后目录")
            self.assertTrue(rn["success"])
            self.assertEqual(rn["new_path"], "/Pan-Relay分享/整理后目录")
            mv = cli.move_file(["/Pan-Relay分享/a.dzip"], "/Pan-Relay分享/整理后目录")
            self.assertTrue(mv["success"])
            cp = cli.copy_file_op(["/引流模板/00-解压参考"], "/Pan-Relay分享/整理后目录")
            self.assertTrue(cp["success"])

        # 4) create_share_for_files 支持直接传入百度 /路径 自动解析 fs_id
        with patch.object(cli, "_get_file_id_by_path", return_value=7777), \
             patch.object(cli, "_request", return_value={"errno": 0, "shorturl": "https://pan.baidu.com/s/1FinalDir"}):
            link = cli.create_share_for_files(["/Pan-Relay分享/整理后目录"])
        self.assertTrue(link.startswith("https://pan.baidu.com/s/1FinalDir?pwd="))

        # 5) add_ad 完整转存引流分享内全部顶层项（修复只取第 0 项问题）
        with patch.object(cli, "_get_share_page_info", return_value=("s_ad", "uk_ad", ["901", "902"], ["图.png", "说明.txt"])), \
             patch.object(cli, "_transfer_file", return_value=(1, "/dst")) as mock_ad_tr:
            ok_ad = cli.add_ad("/Pan-Relay分享/目标", ad_share_url="https://pan.baidu.com/s/1MyAd")
        self.assertTrue(ok_ad)
        mock_ad_tr.assert_called_once_with("s_ad", "uk_ad", ["901", "902"], "/Pan-Relay分享/目标", surl="MyAd")

    # ==================== 2. 迅雷底层原语与流式上传测试 ====================

    def test_xunlei_primitives_and_streaming_gcid(self):
        cli = XunleiPanClient({"refresh_token": "fake_rt"})

        # 1) 流式 gcid 与内存 gcid 结果完全一致
        tmp_f = os.path.join(self.tmpdir, "demo.dzip")
        sample_data = os.urandom(300 * 1024)
        with open(tmp_f, "wb") as fh:
            fh.write(sample_data)
        self.assertEqual(_calc_xunlei_gcid(sample_data), _calc_xunlei_gcid_file(tmp_f))

        # 2) inspect_share + transfer_share_items + mkdir/rename/move/copy
        with patch.object(cli, "_request_pan") as mock_req, \
             patch.object(cli, "_wait_task", return_value={"progress": 100, "status": "COMPLETE", "params": {"file_ids": ["new_xl_1"]}}):
            mock_req.side_effect = [
                # inspect_share root
                {"share_status": "OK", "title": "演示包", "pass_code_token": "pct", "files": [
                    {"id": "d1", "kind": "drive#folder", "name": "正片目录"},
                    {"id": "ad1", "kind": "drive#file", "name": "嘟嘟裙子.jpg"},
                ]},
                # inspect_share child
                {"files": [{"id": "f1", "kind": "drive#file", "name": "视频.mp4", "size": 2048}]},
                # transfer_share_items get share
                {"share_status": "OK", "pass_code_token": "pct", "files": [
                    {"id": "d1", "kind": "drive#folder", "name": "正片目录"},
                    {"id": "ad1", "kind": "drive#file", "name": "嘟嘟裙子.jpg"},
                ]},
                # transfer_share_items restore
                {"restore_task_id": "t_tr"},
                # mkdir
                {"file": {"id": "mk_dir_1", "name": "新目录"}},
                # rename
                {"id": "mk_dir_1", "name": "改名目录"},
                # move
                {"task_id": "t_mv"},
                # copy
                {"task_id": "t_cp"},
            ]
            insp = cli.inspect_share("https://pan.xunlei.com/s/VShare1", max_depth=2)
            self.assertTrue(insp["success"])
            self.assertEqual(insp["items"][0]["children"][0]["name"], "视频.mp4")
            # 确认子目录展开必须调用 GET /drive/v1/share/detail 而非 /drive/v1/share（避免忽略 parent_id 套娃）
            sub_call = mock_req.call_args_list[1]
            self.assertEqual(sub_call.args[1], "https://api-pan.xunlei.com/drive/v1/share/detail")
            self.assertEqual(sub_call.kwargs["params"]["parent_id"], "d1")
            self.assertEqual(sub_call.kwargs["action"], "GET:/drive/v1/share/detail")

            tr = cli.transfer_share_items(
                "https://pan.xunlei.com/s/VShare1",
                to_dir="dest_dir_1",
                exclude_keywords=["嘟嘟裙子"],
            )
            self.assertTrue(tr["success"])
            self.assertEqual(tr["transferred_ids"], ["new_xl_1"])
            self.assertEqual(tr["skipped_names"], ["嘟嘟裙子.jpg"])
            restore_payload = mock_req.call_args_list[3].kwargs["payload"]
            self.assertEqual(restore_payload["file_ids"], ["d1"])
            self.assertEqual(restore_payload["parent_id"], "dest_dir_1")

            self.assertEqual(cli.mkdir("root_p", "新目录")["id"], "mk_dir_1")
            self.assertTrue(cli.rename_file("mk_dir_1", "改名目录")["success"])
            self.assertTrue(cli.move_file(["f1"], "mk_dir_1")["success"])
            self.assertTrue(cli.copy_file_op(["ad_dir"], "mk_dir_1")["success"])

        # 3) 迅雷 inspect_share 防重复/自递归套娃 & transfer_share_items(source_dir) 走 /drive/v1/share/detail
        with patch.object(cli, "_request_pan") as mock_loop_req, \
             patch.object(cli, "_wait_task", return_value={"progress": 100, "status": "COMPLETE", "params": {"file_ids": ["sub_new_1"]}}):
            mock_loop_req.side_effect = [
                # inspect_share root
                {"share_status": "OK", "title": "防套娃演示", "pass_code_token": "pct_loop", "files": [
                    {"id": "d_top", "kind": "drive#folder", "name": "00-解压参考"},
                ]},
                # 模拟异常接口把自身 d_top 和一个重复子目录回吐出来
                {"files": [
                    {"id": "d_top", "kind": "drive#folder", "name": "00-解压参考"},
                    {"id": "f_real", "kind": "drive#file", "name": "说明.txt", "size": 512},
                ]},
                # transfer_share_items(source_dir="d_top") root
                {"share_status": "OK", "pass_code_token": "pct_loop", "files": [
                    {"id": "d_top", "kind": "drive#folder", "name": "00-解压参考"},
                ]},
                # transfer_share_items(source_dir="d_top") detail
                {"files": [{"id": "f_real", "kind": "drive#file", "name": "说明.txt", "size": 512}]},
                # restore
                {"restore_task_id": "t_sub_tr"},
            ]
            insp_safe = cli.inspect_share("https://pan.xunlei.com/s/VLoop", max_depth=3)
            self.assertTrue(insp_safe["success"])
            # 自身 d_top 必须被过滤，不产生套娃递归，仅保留真实子文件
            self.assertEqual(len(insp_safe["items"][0]["children"]), 1)
            self.assertEqual(insp_safe["items"][0]["children"][0]["id"], "f_real")

            tr_sub = cli.transfer_share_items("https://pan.xunlei.com/s/VLoop", to_dir="dst_sub", source_dir="d_top")
            self.assertTrue(tr_sub["success"])
            self.assertEqual(mock_loop_req.call_args_list[3].args[1], "https://api-pan.xunlei.com/drive/v1/share/detail")
            self.assertEqual(mock_loop_req.call_args_list[3].kwargs["params"]["parent_id"], "d_top")

        # 4) 迅雷 add_ad 完整转存全部顶层引流项
        with patch.object(cli, "_request_pan") as mock_ad_req, \
             patch.object(cli, "_wait_task", return_value={"progress": 100, "status": "COMPLETE"}):
            mock_ad_req.side_effect = [
                {"id": "dst_f", "kind": "drive#folder"},
                {"share_status": "OK", "pass_code_token": "pct_ad", "files": [
                    {"id": "ad_1", "name": "图.jpg"},
                    {"id": "ad_2", "name": "指南.txt"},
                ]},
                {"restore_task_id": "t_ad"},
            ]
            self.assertTrue(cli.add_ad("dst_f", ad_share_url="https://pan.xunlei.com/s/VAdMulti"))
            self.assertEqual(mock_ad_req.call_args_list[2].kwargs["payload"]["file_ids"], ["ad_1", "ad_2"])

    # ==================== 3. .dzip/.mp4 与 200MB 素材工作台测试 ====================

    def test_ad_studio_extended_formats_and_200mb_limit(self):
        self.assertEqual(MAX_FILE_SIZE_BYTES, 200 * 1024 * 1024)
        for ext in (".dzip", ".zip", ".7z", ".rar", ".mp4", ".mov", ".gif", ".docx", ".html"):
            self.assertIn(ext, ALLOWED_FILE_EXTS)

        pkg = create_ad_package("多格式验证包", "支持 dzip 与 mp4")
        pkg_id = pkg["id"]

        save_package_uploaded_file(pkg_id, "解压示例.dzip", io.BytesIO(b"PK\x03\x04fake-dzip-payload"))
        save_package_uploaded_file(pkg_id, "怎么解压视频.mp4", io.BytesIO(b"\x00\x00\x00\x18ftypmp42"))

        listing = list_package_entries(pkg_id, "")
        by_name = {e["name"]: e for e in listing["entries"]}
        self.assertTrue(by_name["解压示例.dzip"]["is_archive"])
        self.assertTrue(by_name["怎么解压视频.mp4"]["is_video"])

        # 超限流式拦截测试（临时将阈值 patch 成 10 字节验证流式截断，不占用真实大内存）
        with patch("src.services.ad_package_service.MAX_FILE_SIZE_BYTES", 10):
            with self.assertRaises(ValueError):
                save_package_uploaded_file(pkg_id, "oversize.dzip", io.BytesIO(b"0123456789ABCDEF"))

    # ==================== 4. API v1、CLI 与 MCP 24 工具集成测试 ====================

    def test_netdisk_primitives_api_v1_cli_and_mcp(self):
        import panrelay_cli
        import panrelay_client
        import panrelay_mcp

        # 1) 鉴权隔离：未认证 -> 401，非 admin -> 403
        self.assertEqual(self.client.post("/api/v1/netdisk/inspect-share", json={"url": "https://pan.baidu.com/s/1x"}).status_code, 401)
        self.assertEqual(
            self.client.get("/api/v1/netdisk/files", headers={"Authorization": f"Bearer {self.search_token}"}).status_code,
            403,
        )

        # 2) 创建百度主号 + 1 条资源记录，验证 6 个新 REST API 端到端链路
        acc_id = create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度主号",
            "credential": "BDUSS=main_bduss_1234567890; STOKEN=st_main",
            "account_role": "transfer",
            "is_active": 1,
            "is_valid": 1,
        })
        res_id = insert_resource({
            "file_id": "/Pan-Relay分享/旧目录",
            "name": "老资源",
            "share_link": "https://pan.baidu.com/s/1OldLink",
            "cloud_name": "百度网盘",
            "account_id": acc_id,
            "is_replaced": 1,
        })

        fake_client = MagicMock()
        fake_client.inspect_share.return_value = {"success": True, "items": [{"id": "1", "name": "a.dzip"}], "summary": {"total_items": 1}}
        fake_client.list_dir.return_value = {"success": True, "dir": "/Pan-Relay分享/旧目录", "items": [{"id": "2", "name": "a.dzip", "is_dir": False}]}
        fake_client.mkdir.return_value = {"success": True, "id": "300", "path": "/Pan-Relay分享/新整理", "name": "新整理"}
        fake_client.transfer_share_items.return_value = {"success": True, "to_dir": "/Pan-Relay分享/新整理", "transferred_ids": ["1"], "transferred_names": ["a.dzip"], "skipped_names": []}
        fake_client.create_share_for_files.return_value = "https://pan.baidu.com/s/1NewOrganized?pwd=6688"

        with patch.object(AccountPoolManager, "create_client_for_account", return_value=fake_client), \
             patch.object(AccountPoolManager, "refresh_account_space", return_value=None):
            r_ins = self.client.post("/api/v1/netdisk/inspect-share", headers=self.admin_headers, json={"url": "https://pan.baidu.com/s/1Src"})
            self.assertEqual(r_ins.status_code, 200)
            self.assertEqual(r_ins.get_json()["data"]["items"][0]["name"], "a.dzip")

            r_ls = self.client.get(f"/api/v1/netdisk/files?resource_id={res_id}", headers=self.admin_headers)
            self.assertEqual(r_ls.status_code, 200)
            self.assertEqual(r_ls.get_json()["data"]["dir"], "/Pan-Relay分享/旧目录")

            r_mk = self.client.post("/api/v1/netdisk/file-op", headers=self.admin_headers, json={
                "action": "mkdir", "cloud_name": "baidu", "parent_dir": "/Pan-Relay分享", "dir_name": "新整理",
            })
            self.assertEqual(r_mk.status_code, 200)
            self.assertEqual(r_mk.get_json()["data"]["path"], "/Pan-Relay分享/新整理")

            r_tr = self.client.post("/api/v1/netdisk/transfer-items", headers=self.admin_headers, json={
                "url": "https://pan.baidu.com/s/1Src", "to_dir": "/Pan-Relay分享/新整理", "file_ids": ["1"],
            })
            self.assertEqual(r_tr.status_code, 200)
            self.assertEqual(r_tr.get_json()["data"]["transferred_ids"], ["1"])

            r_sh = self.client.post("/api/v1/netdisk/share", headers=self.admin_headers, json={
                "cloud_name": "baidu",
                "file_ids": ["/Pan-Relay分享/新整理"],
                "title": "整理后资源",
                "update_resource_id": res_id,
                "apply_as_ad_source": True,
            })
            self.assertEqual(r_sh.status_code, 200)
            self.assertEqual(r_sh.get_json()["data"]["share_url"], "https://pan.baidu.com/s/1NewOrganized?pwd=6688")

        # 校验数据库资源链接 & 自定义引流链接已同步更新
        _, _, updated_res = get_resource_by_id(res_id)
        self.assertEqual(updated_res["share_link"], "https://pan.baidu.com/s/1NewOrganized?pwd=6688")
        self.assertEqual(get_custom_ad_injection_config()["ad_share_urls"]["baidu"], "https://pan.baidu.com/s/1NewOrganized?pwd=6688")

        # 3) /api/v1/ad-packages/manage 建包 -> 建子目录 -> 保存文本 -> 读文本 -> 重命名 -> 删除
        r_pkg = self.client.post("/api/v1/ad-packages/manage", headers=self.admin_headers, json={
            "action": "create_package", "name": "Muse素材包", "description": "Skill 管理",
        })
        self.assertEqual(r_pkg.status_code, 200)
        new_pkg_id = r_pkg.get_json()["data"]["package"]["id"]

        r_sub = self.client.post("/api/v1/ad-packages/manage", headers=self.admin_headers, json={
            "action": "mkdir", "package_id": new_pkg_id, "folder_name": "00-解压参考",
        })
        self.assertEqual(r_sub.status_code, 200)

        self.client.post(f"/api/v1/ad-packages/{new_pkg_id}/files/text", headers=self.admin_headers, json={
            "filename": "00-解压参考/说明.txt", "content": "欢迎访问 {site_name}",
        })
        r_rd = self.client.post("/api/v1/ad-packages/manage", headers=self.admin_headers, json={
            "action": "read_text", "package_id": new_pkg_id, "rel_path": "00-解压参考/说明.txt",
        })
        self.assertEqual(r_rd.status_code, 200)
        self.assertIn("{site_name}", r_rd.get_json()["data"]["content"])

        r_rn = self.client.post("/api/v1/ad-packages/manage", headers=self.admin_headers, json={
            "action": "rename", "package_id": new_pkg_id, "rel_path": "00-解压参考/说明.txt", "new_name": "00-指南.txt",
        })
        self.assertEqual(r_rn.status_code, 200)

        r_del = self.client.post("/api/v1/ad-packages/manage", headers=self.admin_headers, json={
            "action": "delete_entries", "package_id": new_pkg_id, "rel_paths": ["00-解压参考/00-指南.txt"],
        })
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.get_json()["data"]["deleted_count"], 1)

        # 4) MCP 远程鉴权隔离与新工具透传 + CLI netdisk 子命令验证
        server = panrelay_mcp.build_mcp_server(
            base_url="http://127.0.0.1:5004",
            default_token="pr_owner_never_leak",
            require_request_token=True,
        )
        empty_ctx = SimpleNamespace(headers={})
        admin_ctx = SimpleNamespace(headers={"Authorization": "Bearer pr_muse_token"})
        captured = {}

        def _fake_transfer_items(self, url, to_dir="", **kwargs):
            captured["token"] = self.token
            captured["args"] = (url, to_dir, kwargs)
            return {"success": True, "message": "ok", "data": {"transferred_ids": ["1"]}}

        with patch.object(panrelay_client.PanRelayClient, "transfer_share_items", _fake_transfer_items):
            fn = server._tool_manager.get_tool("pan_transfer_share_items").fn
            self.assertEqual(fn(url="https://pan.baidu.com/s/1x", to_dir="/dst", ctx=empty_ctx)["status_code"], 401)
            ok = fn(url="https://pan.baidu.com/s/1x", to_dir="/dst", file_ids=["1"], exclude_keywords=["裙子"], ctx=admin_ctx)
            self.assertTrue(ok["success"])
            self.assertEqual(captured["token"], "pr_muse_token")
            self.assertEqual(captured["args"][2]["exclude_keywords"], ["裙子"])

        buf = io.StringIO()
        with patch.object(
            panrelay_client.PanRelayClient,
            "netdisk_file_op",
            return_value={"success": True, "message": "创建目录成功"},
        ) as mock_cli_op:
            with redirect_stdout(buf):
                rc = panrelay_cli.main([
                    "netdisk", "file-op", "mkdir",
                    "--cloud", "百度网盘",
                    "--parent-dir", "/Pan-Relay分享",
                    "--dir-name", "整理目录",
                    "--json",
                ])
        self.assertEqual(rc, 0)
        mock_cli_op.assert_called_once()

    # ==================== 5. 审查修复专项安全与边界回归测试 ====================

    def test_security_and_edge_case_review_fixes(self):
        from src.db.accounts import get_account_by_id
        from src.db.credentials import delete_cookie, save_cookie
        from src.utils.auth_utils import create_jwt_token

        # 1) .html 素材强制附件下载 + Content-Security-Policy: sandbox（防同源 XSS），图片保持内联
        pkg = create_ad_package("安全预览验证包")
        save_package_uploaded_file(pkg["id"], "demo.html", b"<html><script>alert(1)</script></html>")
        save_package_uploaded_file(pkg["id"], "01#说明.png", b"\x89PNG\r\n\x1a\nfake")

        admin_jwt = create_jwt_token("admin")
        self.client.set_cookie("token", admin_jwt)
        r_html = self.client.get(f"/admin/api/ad-packages/{pkg['id']}/files/demo.html")
        self.assertEqual(r_html.status_code, 200)
        self.assertIn("attachment", (r_html.headers.get("Content-Disposition") or "").lower())
        self.assertEqual(r_html.headers.get("Content-Security-Policy"), "sandbox")
        self.assertEqual(r_html.headers.get("X-Content-Type-Options"), "nosniff")

        r_img = self.client.get(f"/admin/api/ad-packages/{pkg['id']}/files/01%23%E8%AF%B4%E6%98%8E.png")
        self.assertEqual(r_img.status_code, 200)
        self.assertNotIn("attachment", (r_img.headers.get("Content-Disposition") or "").lower())

        # 2) 旧版 save_cookie / delete_cookie 严格隔离 ad_source 引流小号（即使小号 priority 更小）
        small_id = create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度小号_高优",
            "credential": "BDUSS=small_keep_safe_1234567890",
            "account_role": "ad_source",
            "priority": 1,
            "is_active": 1,
            "is_valid": 1,
        })
        main_id = create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度主号_低优",
            "credential": "BDUSS=main_old_1234567890",
            "account_role": "transfer",
            "priority": 50,
            "is_active": 1,
            "is_valid": 1,
        })
        ok_save, _ = save_cookie("百度网盘", "BDUSS=main_updated_9999999999")
        self.assertTrue(ok_save)
        self.assertEqual(get_account_by_id(small_id)["credential"], "BDUSS=small_keep_safe_1234567890")
        self.assertEqual(get_account_by_id(main_id)["credential"], "BDUSS=main_updated_9999999999")

        ok_del, _ = delete_cookie("百度网盘")
        self.assertTrue(ok_del)
        self.assertIsNotNone(get_account_by_id(small_id))
        self.assertIsNone(get_account_by_id(main_id))

        # 3) 迅雷 move_file / copy_file_op 异步任务失败时必须返回 success=False
        xl = XunleiPanClient({"refresh_token": "fake_rt"})
        with patch.object(xl, "_request_pan", return_value={"task_id": "t_fail"}), \
             patch.object(xl, "_wait_task", return_value={"progress": 20, "status": "PHASE_TYPE_ERROR", "message": "目标目录不存在"}):
            mv_fail = xl.move_file(["f1"], "bad_dir")
            cp_fail = xl.copy_file_op(["f1"], "bad_dir")
        self.assertFalse(mv_fail["success"])
        self.assertIn("目标目录不存在", mv_fail["message"])
        self.assertFalse(cp_fail["success"])

        # 4) 百度 _transfer_file 失败时回填 last_error & ensure_dir 逐级建目录
        bd = BaiduPanClient.__new__(BaiduPanClient)
        bd.bdstoken = ""
        bd.randsk = ""
        bd.last_error = ""
        bd._last_share_list = []
        created_paths = []

        def _fake_bd_req(method, url, params=None, data=None, headers=None):
            if "api/create" in url:
                created_paths.append(data["path"])
                return {"errno": 0}
            return {"errno": -10}

        with patch.object(bd, "_get_bdstoken", return_value="tok_auto"), \
             patch.object(bd, "_request", side_effect=_fake_bd_req):
            self.assertTrue(bd.ensure_dir("/AY引流素材/v1/子目录"))
            self.assertEqual(created_paths, ["/AY引流素材", "/AY引流素材/v1", "/AY引流素材/v1/子目录"])
            t_res, _ = bd._transfer_file("sid", "uk", ["1"], "/dst")
            self.assertIsNone(t_res)
            self.assertIn("errno=-10", bd.last_error)

        # 5) 迅雷逗号分隔 file_id 资源在 list_netdisk_dir 中正确拆解，且非法 max_depth / account_id 返回 400
        xl_acc_id = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "迅雷主号",
            "credential": json.dumps({"refresh_token": "rt_xl_1"}),
            "account_role": "transfer",
            "is_active": 1,
            "is_valid": 1,
        })
        xl_res_id = insert_resource({
            "file_id": "xl_dir_first,xl_dir_second",
            "name": "迅雷多文件资源",
            "share_link": "https://pan.xunlei.com/s/VMulti",
            "cloud_name": "迅雷网盘",
            "account_id": xl_acc_id,
            "is_replaced": 1,
        })
        fake_xl = MagicMock()
        fake_xl.list_dir.return_value = {"success": True, "dir": "xl_dir_first", "items": []}
        fake_xl.create_share_for_files.return_value = "https://pan.xunlei.com/s/VMainAd"
        with patch.object(AccountPoolManager, "create_client_for_account", return_value=fake_xl):
            r_xl_ls = self.client.get(f"/api/v1/netdisk/files?resource_id={xl_res_id}", headers=self.admin_headers)
            self.assertEqual(r_xl_ls.status_code, 200)
            fake_xl.list_dir.assert_called_once_with("xl_dir_first", limit=100)
            self.assertEqual(r_xl_ls.get_json()["data"]["resource"]["file_ids"], ["xl_dir_first", "xl_dir_second"])

            # 主号 apply_as_ad_source=True 时返回风控提醒 warning
            r_warn = self.client.post("/api/v1/netdisk/share", headers=self.admin_headers, json={
                "cloud_name": "xunlei",
                "file_ids": ["xl_dir_first"],
                "apply_as_ad_source": True,
            })
            self.assertEqual(r_warn.status_code, 200)
            self.assertIn("warning", r_warn.get_json()["data"])

        # 非法整数参数返回 400 而非 500
        self.assertEqual(
            self.client.post("/api/v1/netdisk/inspect-share", headers=self.admin_headers, json={"url": "https://pan.baidu.com/s/1x", "max_depth": "bad"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/ad-packages/{pkg['id']}/publish", headers=self.admin_headers, json={"account_id": "bad"}).status_code,
            400,
        )

    # ==================== 6. 网盘账号管理 REST v1 / CLI / MCP 全链路测试 ====================

    def test_account_management_api_cli_mcp_and_secret_safety(self):
        import panrelay_cli
        import panrelay_client
        import panrelay_mcp
        from src.db.accounts import get_account_by_id

        secret_rt = "SUPER_SECRET_XL_REFRESH_TOKEN_123456"
        updated_rt = "SUPER_SECRET_XL_REFRESH_TOKEN_999999"

        # 1) 鉴权拦截：未认证 401、非 admin 403
        self.assertEqual(self.client.post("/api/v1/accounts", json={"cloud_name": "xunlei", "credential": "x"}).status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/v1/accounts",
                headers={"Authorization": f"Bearer {self.search_token}"},
                json={"cloud_name": "xunlei", "credential": "x"},
            ).status_code,
            403,
        )

        # 2) 参数校验：不支持网盘 / 空凭据 / 非法 role -> 400
        self.assertEqual(
            self.client.post("/api/v1/accounts", headers=self.admin_headers, json={"cloud_name": "unknown", "credential": "abc"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/v1/accounts", headers=self.admin_headers, json={"cloud_name": "xunlei", "credential": ""}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/v1/accounts", headers=self.admin_headers, json={"cloud_name": "xunlei", "credential": "rt", "account_role": "bad_role"}).status_code,
            400,
        )

        # 3) 新增迅雷引流小号（支持 dict 凭证 + 同步测活，且响应绝不泄露明文凭据）
        with patch.object(
            AccountPoolManager,
            "inspect_and_refresh_account",
            return_value=(True, "凭证有效，空间配额与账号信息已同步", {"username": "xl_small", "total_space_bytes": 1000, "used_space_bytes": 100, "left_space_bytes": 900}),
        ) as mock_inspect:
            r_create = self.client.post(
                "/api/v1/accounts",
                headers=self.admin_headers,
                json={
                    "cloud_name": "xunlei",
                    "account_name": "迅雷小号API",
                    "credential": {"refresh_token": secret_rt, "device_id": "dev1"},
                    "account_role": "ad_source",
                    "priority": 5,
                    "weight": 20,
                    "test_now": True,
                },
            )
        self.assertEqual(r_create.status_code, 200)
        self.assertNotIn(secret_rt, r_create.get_data(as_text=True), "响应体绝不允许回显明文凭据")
        c_data = r_create.get_json()["data"]
        acc_id = c_data["account"]["id"]
        self.assertEqual(c_data["account"]["cloud_name"], "迅雷网盘")
        self.assertEqual(c_data["account"]["account_role"], "ad_source")
        self.assertTrue(c_data["account"]["has_credential"])
        self.assertTrue(c_data["test_result"]["tested"])
        self.assertTrue(c_data["test_result"]["ok"])
        mock_inspect.assert_called_once_with(acc_id)
        # DB 中实际存储已正确序列化
        self.assertIn(secret_rt, get_account_by_id(acc_id)["credential"])

        # 4) GET /api/v1/accounts 支持简称归一化 + account_role 过滤 + 返回脱敏扩展字段
        r_list = self.client.get("/api/v1/accounts?cloud_name=xunlei&account_role=ad_source", headers=self.admin_headers)
        self.assertEqual(r_list.status_code, 200)
        self.assertNotIn(secret_rt, r_list.get_data(as_text=True))
        accs = r_list.get_json()["data"]["accounts"]
        self.assertEqual(len(accs), 1)
        self.assertEqual(accs[0]["id"], acc_id)
        self.assertEqual(accs[0]["weight"], 20)
        self.assertIn("invalid_reason", accs[0])

        # 5) 局部更新非凭证字段（默认不触发测活，原凭证保持不变）
        with patch.object(AccountPoolManager, "inspect_and_refresh_account") as mock_no_test:
            r_meta = self.client.put(
                f"/api/v1/accounts/{acc_id}",
                headers=self.admin_headers,
                json={"account_name": "迅雷小号改名", "priority": 2, "is_active": False},
            )
        self.assertEqual(r_meta.status_code, 200)
        mock_no_test.assert_not_called()
        self.assertEqual(r_meta.get_json()["data"]["account"]["account_name"], "迅雷小号改名")
        self.assertFalse(r_meta.get_json()["data"]["account"]["is_active"])
        self.assertIn(secret_rt, get_account_by_id(acc_id)["credential"])

        # 尝试用空凭据覆盖或跨网盘修改 -> 400
        self.assertEqual(
            self.client.put(f"/api/v1/accounts/{acc_id}", headers=self.admin_headers, json={"credential": ""}).status_code,
            400,
        )
        self.assertEqual(
            self.client.put(f"/api/v1/accounts/{acc_id}", headers=self.admin_headers, json={"cloud_name": "baidu"}).status_code,
            400,
        )

        # 6) 更新凭证：自动清缓存 + 默认触发同步测活 + 不回显新凭证
        with patch("src.clients.xunlei_client.invalidate_xunlei_account_cache") as mock_inv_xl, \
             patch("src.clients.aliyun_client.invalidate_aliyun_account_cache") as mock_inv_ali, \
             patch.object(
                 AccountPoolManager,
                 "inspect_and_refresh_account",
                 return_value=(True, "凭证有效", {"username": "xl_small_v2"}),
             ) as mock_retest:
            r_cred = self.client.put(
                f"/api/v1/accounts/{acc_id}",
                headers=self.admin_headers,
                json={"credential": {"refresh_token": updated_rt}, "is_active": True},
            )
        self.assertEqual(r_cred.status_code, 200)
        self.assertNotIn(updated_rt, r_cred.get_data(as_text=True))
        mock_inv_xl.assert_called_once_with(acc_id)
        mock_inv_ali.assert_called_once_with(acc_id)
        mock_retest.assert_called_once_with(acc_id)
        self.assertIn(updated_rt, get_account_by_id(acc_id)["credential"])

        # 7) 单账号测活 + 全量保活 + 删除
        with patch.object(AccountPoolManager, "inspect_and_refresh_account", return_value=(False, "测试失败: token 已过期", {})):
            r_test = self.client.post(f"/api/v1/accounts/{acc_id}/test", headers=self.admin_headers)
        self.assertEqual(r_test.status_code, 200)
        self.assertFalse(r_test.get_json()["data"]["ok"])

        with patch.object(AccountPoolManager, "keepalive_all_accounts", return_value={"total_checked": 1, "refreshed": 1, "failed": 0}):
            r_ka = self.client.post("/api/v1/accounts/keepalive", headers=self.admin_headers)
        self.assertEqual(r_ka.status_code, 200)
        self.assertEqual(r_ka.get_json()["data"]["refreshed"], 1)

        with patch("src.clients.xunlei_client.invalidate_xunlei_account_cache") as mock_del_inv:
            r_del = self.client.delete(f"/api/v1/accounts/{acc_id}", headers=self.admin_headers)
        self.assertEqual(r_del.status_code, 200)
        mock_del_inv.assert_called_once_with(acc_id)
        self.assertIsNone(get_account_by_id(acc_id))
        self.assertEqual(self.client.delete(f"/api/v1/accounts/{acc_id}", headers=self.admin_headers).status_code, 404)

        # 8) CLI 与 MCP pan_manage_account 端到端校验（含远程模式未授权 401）
        buf = io.StringIO()
        with patch.object(panrelay_client.PanRelayClient, "update_account", return_value={"success": True, "message": "账号更新成功", "data": {"account": {"id": 6, "cloud_name": "百度网盘", "account_name": "小号", "is_active": True, "is_valid": True}}}) as mock_cli_upd:
            with redirect_stdout(buf):
                rc = panrelay_cli.main(["account", "update", "6", "--credential", "BDUSS=new_ck", "--priority", "1", "--json"])
        self.assertEqual(rc, 0)
        mock_cli_upd.assert_called_once()

        server = panrelay_mcp.build_mcp_server(
            base_url="http://127.0.0.1:5004",
            default_token="pr_owner",
            require_request_token=True,
        )
        fn_manage = server._tool_manager.get_tool("pan_manage_account").fn
        res_unauth = fn_manage(action="test", account_id=6, ctx=SimpleNamespace(headers={}))
        self.assertFalse(res_unauth["success"])
        self.assertEqual(res_unauth["status_code"], 401)

        with patch.object(panrelay_client.PanRelayClient, "update_account", return_value={"success": True, "message": "ok"}) as mock_mcp_upd:
            res_ok = fn_manage(
                action="update",
                account_id=6,
                credential="BDUSS=fresh",
                priority=0,
                ctx=SimpleNamespace(headers={"Authorization": "Bearer pr_caller_admin"}),
            )
        self.assertTrue(res_ok["success"])
        mock_mcp_upd.assert_called_once()

    # ==================== 7. 百度/迅雷建分享上游透传、拦截分类与 flagged_files 扫雷测试 ====================

    def test_share_error_diagnostics_and_flagged_files_xunlei_and_baidu(self):
        import panrelay_client
        import panrelay_mcp

        xl_acc_id = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "迅雷分享测试号",
            "credential": json.dumps({"refresh_token": "rt_share_diag"}),
            "account_role": "transfer",
            "is_active": 1,
            "is_valid": 1,
        })
        bd_acc_id = create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度分享测试号",
            "credential": "BDUSS=bd_share_diag_1234567890",
            "account_role": "transfer",
            "is_active": 1,
            "is_valid": 1,
        })

        # 1) 迅雷：建分享失败 (400 暂无法分享) + 递归扫出嵌套子目录中被标记的 368.mov
        xl_cli = XunleiPanClient({"refresh_token": "rt_share_diag"})

        def _fake_xl_pan(method, url, payload=None, params=None, action=""):
            if method == "POST" and url.endswith("/drive/v1/share"):
                xl_cli._last_http_status = 400
                return {
                    "error_code": 9,
                    "error": "share_forbid",
                    "error_description": "暂无法分享",
                    "error_details": [{"reason": "contains_unshareable_file"}],
                }
            if method == "GET" and url.endswith("/drive/v1/files/dir_root"):
                return {"id": "dir_root", "name": "《顶j差距》373+番外+补车", "kind": "drive#folder", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK", "message": "正常资源"}}
            if method == "GET" and url.endswith("/drive/v1/files"):
                self.assertEqual((params or {}).get("with_audit"), "true")
                pid = (params or {}).get("parent_id")
                if pid == "dir_root":
                    return {"files": [
                        {"id": "dir_sub", "name": "356-373集（最新）", "kind": "drive#folder", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK"}},
                    ]}
                if pid == "dir_sub":
                    return {"files": [
                        {"id": "f_367", "name": "367.mp4", "kind": "drive#file", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK", "message": "正常资源"}},
                        {"id": "f_368", "name": "368.mov", "kind": "drive#file", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_BANNED", "message": "该文件不可分享"}},
                    ]}
            return {}

        with patch.object(xl_cli, "_request_pan", side_effect=_fake_xl_pan), \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli):
            # 1a) list_dir 直接暴露 shareable=False 与 flagged_files
            r_ls = self.client.get(f"/api/v1/netdisk/files?account_id={xl_acc_id}&dir=dir_sub", headers=self.admin_headers)
            self.assertEqual(r_ls.status_code, 200)
            ls_data = r_ls.get_json()["data"]
            self.assertEqual(ls_data["flagged_count"], 1)
            self.assertEqual(ls_data["flagged_files"][0]["file_id"], "f_368")
            by_id = {it["id"]: it for it in ls_data["items"]}
            self.assertTrue(by_id["f_367"]["shareable"])
            self.assertFalse(by_id["f_368"]["shareable"])
            self.assertEqual(by_id["f_368"]["audit_status"], "STATUS_BANNED")

            # 1b) 建分享失败透传 upstream_code/message/details + block_type=file_flagged + 递归路径
            r_fail = self.client.post("/api/v1/netdisk/share", headers=self.admin_headers, json={
                "account_id": xl_acc_id,
                "file_ids": ["dir_root"],
                "title": "《顶j差距》373+番外+补车",
            })
            self.assertEqual(r_fail.status_code, 400)
            f_data = r_fail.get_json()["data"]
            self.assertEqual(f_data["upstream_code"], 9)
            self.assertEqual(f_data["upstream_error"], "share_forbid")
            self.assertEqual(f_data["upstream_message"], "暂无法分享")
            self.assertEqual(f_data["upstream_details"], [{"reason": "contains_unshareable_file"}])
            self.assertEqual(f_data["block_type"], "file_flagged")
            self.assertEqual(f_data["flagged_count"], 1)
            self.assertEqual(f_data["flagged_files"][0]["file_id"], "f_368")
            self.assertEqual(f_data["flagged_files"][0]["name"], "368.mov")
            self.assertEqual(f_data["flagged_files"][0]["path"], "/《顶j差距》373+番外+补车/356-373集（最新）/368.mov")

        # 2) 迅雷：整包建链成功但上游原生 share_error_files 返回不可分享文件（即便 with_audit 没标红也能抓到！）
        def _fake_xl_partial_native(method, url, payload=None, params=None, action=""):
            if method == "POST" and url.endswith("/drive/v1/share"):
                xl_cli._last_http_status = 200
                return {
                    "share_url": "https://pan.xunlei.com/s/VPartialDir",
                    "pass_code": "abcd",
                    "share_error_files": [
                        {"id": "f_368", "name": "368.mov", "kind": "drive#file", "message": "文件不可分享"},
                    ],
                }
            if method == "GET" and url.endswith("/drive/v1/files/dir_root"):
                return {"id": "dir_root", "name": "《顶j差距》373+番外+补车", "kind": "drive#folder", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK"}}
            return {"files": []}

        with patch.object(xl_cli, "_request_pan", side_effect=_fake_xl_partial_native), \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli):
            r_ok_warn = self.client.post("/api/v1/netdisk/share", headers=self.admin_headers, json={
                "account_id": xl_acc_id,
                "file_ids": ["dir_root"],
                "title": "《顶j差距》373+番外+补车",
            })
            self.assertEqual(r_ok_warn.status_code, 200)
            ok_data = r_ok_warn.get_json()["data"]
            self.assertEqual(ok_data["share_url"], "https://pan.xunlei.com/s/VPartialDir?pwd=abcd")
            self.assertEqual(ok_data["flagged_count"], 1)
            self.assertEqual(ok_data["flagged_files"][0]["file_id"], "f_368")
            self.assertEqual(ok_data["flagged_files"][0]["name"], "368.mov")
            self.assertEqual(ok_data["block_type"], "file_flagged")
            self.assertIn("368.mov", ok_data.get("warning", ""))

        # 3) 迅雷：目录名命中敏感词返回 400 error_code=14 share_illegal_files -> 归类 title_keyword_or_flagged 且归因到该目录
        def _fake_xl_title_block(method, url, payload=None, params=None, action=""):
            if method == "POST" and url.endswith("/drive/v1/share"):
                xl_cli._last_http_status = 400
                return {"error_code": 14, "error": "share_illegal_files", "error_description": "暂无法分享"}
            if method == "GET" and url.endswith("/drive/v1/files/dir_clean"):
                return {"id": "dir_clean", "name": "顶级差距", "kind": "drive#folder", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK"}}
            return {"files": []}

        with patch.object(xl_cli, "_request_pan", side_effect=_fake_xl_title_block), \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli):
            r_tb = self.client.post("/api/v1/netdisk/share", headers=self.admin_headers, json={
                "account_id": xl_acc_id,
                "file_ids": ["dir_clean"],
                "title": "正常标题",
            })
            self.assertEqual(r_tb.status_code, 400)
            tb_data = r_tb.get_json()["data"]
            self.assertEqual(tb_data["upstream_code"], 14)
            self.assertEqual(tb_data["upstream_error"], "share_illegal_files")
            self.assertEqual(tb_data["block_type"], "title_keyword_or_flagged")
            self.assertEqual(len(tb_data["flagged_files"]), 1)
            self.assertEqual(tb_data["flagged_files"][0]["name"], "顶级差距")
            self.assertTrue(tb_data["flagged_files"][0]["is_dir"])

        # 3b) 迅雷：整目录建链 200 成功、with_audit 全 STATUS_OK 且 share_error_files 为空，但分享页暗藏 368.mov -> 同步树差集精准抓出！
        def _fake_xl_silent_hide(method, url, payload=None, params=None, action=""):
            if method == "POST" and url.endswith("/drive/v1/share"):
                xl_cli._last_http_status = 200
                return {"share_id": "VHideShare", "share_url": "https://pan.xunlei.com/s/VHideShare", "pass_code": "1234", "share_error_files": []}
            if method == "GET" and url.endswith("/drive/v1/files/dir_root"):
                return {"id": "dir_root", "name": "合集目录", "kind": "drive#folder", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK"}}
            if method == "GET" and url.endswith("/drive/v1/files"):
                pid = (params or {}).get("parent_id")
                if pid == "dir_root":
                    return {"files": [{"id": "dir_sub", "name": "356-373", "kind": "drive#folder", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK"}}]}
                if pid == "dir_sub":
                    return {"files": [
                        {"id": "f_ok", "name": "说明.txt", "kind": "drive#file", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK"}},
                        {"id": "f_368", "name": "368.mov", "kind": "drive#file", "phase": "PHASE_TYPE_COMPLETE", "audit": {"status": "STATUS_OK"}},
                    ]}
            if method == "GET" and url.endswith("/drive/v1/share"):
                return {"share_status": "OK", "pass_code_token": "pct", "files": [{"id": "dir_root", "name": "合集目录", "kind": "drive#folder"}]}
            if method == "GET" and url.endswith("/drive/v1/share/detail"):
                pid = (params or {}).get("parent_id")
                if pid == "dir_root":
                    return {"files": [{"id": "dir_sub", "name": "356-373", "kind": "drive#folder"}]}
                if pid == "dir_sub":
                    # 分享页中 368.mov 被迅雷静默隐藏，只剩说明.txt！
                    return {"files": [{"id": "f_ok", "name": "说明.txt", "kind": "drive#file"}]}
            return {}

        with patch.object(xl_cli, "_request_pan", side_effect=_fake_xl_silent_hide), \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli):
            r_hide = self.client.post("/api/v1/netdisk/share", headers=self.admin_headers, json={
                "account_id": xl_acc_id,
                "file_ids": ["dir_root"],
                "title": "合集目录",
            })
            self.assertEqual(r_hide.status_code, 200)
            h_data = r_hide.get_json()["data"]
            self.assertEqual(h_data["flagged_count"], 1)
            self.assertEqual(h_data["flagged_files"][0]["file_id"], "f_368")
            self.assertEqual(h_data["flagged_files"][0]["name"], "368.mov")
            self.assertEqual(h_data["flagged_files"][0]["path"], "/合集目录/356-373/368.mov")
            self.assertEqual(h_data["flagged_files"][0]["status"], "hidden_in_share")
            self.assertEqual(h_data["block_type"], "file_flagged")
            self.assertIn("368.mov", h_data.get("warning", ""))

        # 4) 百度：errno=108 标题敏感词拦截 & errno=115 文件违规 + 递归扫出 black_tag!=0 文件
        bd_cli = BaiduPanClient.__new__(BaiduPanClient)
        bd_cli.bdstoken = "tok_bd"
        bd_cli.randsk = ""
        bd_cli.last_error = ""
        bd_cli.last_share_detail = {}
        bd_cli._last_share_list = []

        def _fake_bd_108(method, url, params=None, data=None, headers=None):
            if "share/set" in url:
                return {"errno": 108, "show_msg": "文件名有敏感词，优化一下吧", "request_id": 123456}
            return {"errno": 0, "list": []}

        with patch.object(bd_cli, "_get_file_id_by_path", return_value=9001), \
             patch.object(bd_cli, "_request", side_effect=_fake_bd_108), \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=bd_cli):
            r_bd108 = self.client.post("/api/v1/netdisk/share", headers=self.admin_headers, json={
                "account_id": bd_acc_id,
                "file_ids": ["/01-BL漫剧主库/敏感标题"],
            })
            self.assertEqual(r_bd108.status_code, 400)
            d108 = r_bd108.get_json()["data"]
            self.assertEqual(d108["upstream_code"], 108)
            self.assertEqual(d108["upstream_message"], "文件名有敏感词，优化一下吧")
            self.assertEqual(d108["block_type"], "title_keyword")

        def _fake_bd_115(method, url, params=None, data=None, headers=None):
            if "share/set" in url:
                return {"errno": 115, "show_msg": "该文件禁止分享", "request_id": 654321}
            if "api/list" in url:
                d = (params or {}).get("dir")
                if d == "/01-BL漫剧主库":
                    return {"errno": 0, "list": [
                        {"fs_id": 9001, "server_filename": "测试合集", "path": "/01-BL漫剧主库/测试合集", "isdir": 1, "black_tag": 0, "unlist": 0},
                    ]}
                if d == "/01-BL漫剧主库/测试合集":
                    return {"errno": 0, "list": [
                        {"fs_id": 9002, "server_filename": "368.mov", "path": "/01-BL漫剧主库/测试合集/368.mov", "isdir": 0, "black_tag": 1, "unlist": 0},
                    ]}
            return {"errno": 0, "list": []}

        with patch.object(bd_cli, "_get_file_id_by_path", return_value=9001), \
             patch.object(bd_cli, "_request", side_effect=_fake_bd_115), \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=bd_cli):
            r_bd115 = self.client.post("/api/v1/netdisk/share", headers=self.admin_headers, json={
                "account_id": bd_acc_id,
                "file_ids": ["/01-BL漫剧主库/测试合集"],
            })
            self.assertEqual(r_bd115.status_code, 400)
            d115 = r_bd115.get_json()["data"]
            self.assertEqual(d115["upstream_code"], 115)
            self.assertEqual(d115["upstream_message"], "该文件禁止分享")
            self.assertEqual(d115["block_type"], "file_flagged")
            self.assertEqual(d115["flagged_count"], 1)
            self.assertEqual(d115["flagged_files"][0]["file_id"], "9002")
            self.assertEqual(d115["flagged_files"][0]["path"], "/01-BL漫剧主库/测试合集/368.mov")
            self.assertEqual(d115["flagged_files"][0]["status"], "black_tag:1")

        # 5) MCP 工具层完整透传失败响应里的 data（upstream_code / block_type / flagged_files）
        server = panrelay_mcp.build_mcp_server(base_url="http://127.0.0.1:5004", default_token="pr_owner", require_request_token=True)
        fn_share = server._tool_manager.get_tool("pan_create_netdisk_share").fn
        mock_err = panrelay_client.PanRelayAPIError(
            400,
            "迅雷网盘创建分享失败: 暂无法分享 (code=9)",
            {"success": False, "data": {"upstream_code": 9, "block_type": "file_flagged", "flagged_files": [{"file_id": "f_368", "name": "368.mov", "path": "/合集/368.mov"}]}},
        )
        with patch.object(panrelay_client.PanRelayClient, "create_netdisk_share", side_effect=mock_err):
            mcp_res = fn_share(
                file_ids=["dir_root"],
                cloud_name="迅雷网盘",
                ctx=SimpleNamespace(headers={"Authorization": "Bearer pr_admin"}),
            )
        self.assertFalse(mcp_res["success"])
        self.assertEqual(mcp_res["data"]["upstream_code"], 9)
        self.assertEqual(mcp_res["data"]["block_type"], "file_flagged")
        self.assertEqual(mcp_res["data"]["flagged_files"][0]["name"], "368.mov")

    # ==================== 8. 下载直链 / 迅雷慢节点切换 / 服务端加密改包 / 百度132软删隔离 / abort_if_flagged ====================

    def test_download_link_repack_quarantine_and_abort_if_flagged(self):
        import zipfile as _zf
        from types import SimpleNamespace
        import panrelay_cli
        import panrelay_mcp
        from src.clients.baidu_client import BaiduPanClient
        from src.clients.xunlei_client import XunleiPanClient, _DOWNLOAD_USER_AGENT
        from src.db.accounts import create_account

        xl_acc_id = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "迅雷主号下载测试",
            "credential": json.dumps({"refresh_token": "rt_xl_dl_secret"}),
            "account_role": "transfer",
            "is_active": 1,
            "is_valid": 1,
        })
        bd_secret = "BDUSS=SUPER_SECRET_BDUSS_DO_NOT_LEAK_999; STOKEN=SECRET_STOKEN_888"
        bd_acc_id = create_account({
            "cloud_name": "百度网盘",
            "account_name": "百度主号下载测试",
            "credential": bd_secret,
            "account_role": "transfer",
            "is_active": 1,
            "is_valid": 1,
        })

        # 1) 鉴权拦截（401 / 403）
        self.assertEqual(self.client.post("/api/v1/netdisk/download-link", json={"target": "f1"}).status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/v1/netdisk/repack",
                headers={"Authorization": f"Bearer {self.search_token}"},
                json={"target": "f1"},
            ).status_code,
            403,
        )

        # 2) 直链获取：迅雷返回 http:// 优选直链 + AndroidDownloadManager UA；百度绝不泄露 Cookie/BDUSS
        xl_cli = XunleiPanClient({"refresh_token": "rt_xl_dl_secret"}, account_id=xl_acc_id)
        with patch.object(
            xl_cli,
            "_request_pan",
            return_value={
                "id": "f_368",
                "name": "368.mov",
                "parent_id": "dir_356",
                "kind": "drive#file",
                "size": "135487091",
                "web_content_link": "https://vod3459-aliyun04-vip-lixian.xunlei.com/download/?fid=abc&vip=SVIP",
            },
        ), patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli):
            r_xl_dl = self.client.post(
                "/api/v1/netdisk/download-link",
                headers=self.admin_headers,
                json={"account_id": xl_acc_id, "target": "f_368"},
            )
            self.assertEqual(r_xl_dl.status_code, 200)
            xd = r_xl_dl.get_json()["data"]
            self.assertTrue(xd["download_url"].startswith("http://vod3459-aliyun04-vip-lixian.xunlei.com/"))
            self.assertEqual(xd["recommended_headers"]["User-Agent"], _DOWNLOAD_USER_AGENT)
            self.assertEqual(xd["parent_dir"], "dir_356")
            self.assertFalse(xd["requires_account_cookie"])

        bd_cli = BaiduPanClient.__new__(BaiduPanClient)
        bd_cli.session = MagicMock()
        bd_cli.session.cookies = {"BDUSS": "SUPER_SECRET_BDUSS_DO_NOT_LEAK_999"}
        bd_cli.bdstoken = "tok_bd_dl"
        bd_cli.randsk = ""
        bd_cli.last_error = ""
        bd_cli.last_errno = None
        bd_cli.last_risk_control = None
        bd_cli.last_share_detail = {}
        bd_cli._last_share_list = []

        with patch.object(
            bd_cli,
            "_request",
            return_value={
                "errno": 0,
                "info": [{
                    "fs_id": 575924,
                    "filename": "368.mov",
                    "path": "/01-BL漫剧主库/合集/368.mov",
                    "isdir": 0,
                    "size": 102400,
                    "dlink": "https://d.pcs.baidu.com/file/fake_dlink",
                }],
            },
        ), patch.object(AccountPoolManager, "create_client_for_account", return_value=bd_cli):
            r_bd_dl = self.client.post(
                "/api/v1/netdisk/download-link",
                headers=self.admin_headers,
                json={"account_id": bd_acc_id, "target": "/01-BL漫剧主库/合集/368.mov"},
            )
            self.assertEqual(r_bd_dl.status_code, 200)
            raw_text = r_bd_dl.get_data(as_text=True)
            self.assertNotIn("SUPER_SECRET_BDUSS", raw_text)
            self.assertNotIn("SECRET_STOKEN", raw_text)
            bdata = r_bd_dl.get_json()["data"]
            self.assertEqual(bdata["recommended_headers"]["User-Agent"], "pan.baidu.com")
            self.assertTrue(bdata["requires_account_cookie"])
            self.assertEqual(bdata["parent_dir"], "/01-BL漫剧主库/合集")

        # 3) 迅雷 download_file 断连/换节点 + Range 续传验证
        payload_bytes = b"A" * 4096 + b"B" * 4096
        fetch_calls = []

        def _fake_xl_fetch(fid, prefer_http=True):
            idx = len(fetch_calls)
            fetch_calls.append(idx)
            host = "vod3429-aliyun04-vip-lixian.xunlei.com" if idx == 0 else "vod3459-aliyun04-vip-lixian.xunlei.com"
            return {
                "success": True,
                "file_id": fid,
                "name": "sample.bin",
                "path": fid,
                "parent_dir": "dir_p",
                "size_bytes": len(payload_bytes),
                "download_url": f"http://{host}/download/?fid={idx}",
                "fallback_url": f"https://{host}/download/?fid={idx}",
                "cdn_host": host,
                "recommended_headers": {"User-Agent": _DOWNLOAD_USER_AGENT},
            }

        req_ranges = []

        class _FakeResp:
            def __init__(self, status_code, chunks):
                self.status_code = status_code
                self._chunks = chunks

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def iter_content(self, chunk_size=65536):
                for c in self._chunks:
                    if isinstance(c, Exception):
                        raise c
                    yield c

        def _fake_requests_get(url, headers=None, **kwargs):
            req_ranges.append((url, (headers or {}).get("Range"), (headers or {}).get("User-Agent")))
            if "vod3429" in url:
                # 首次连接下发前 4096 字节后断开，触发换节点 + Range=bytes=4096- 续传
                return _FakeResp(200, [payload_bytes[:4096], ConnectionError("RemoteDisconnected")])
            return _FakeResp(206, [payload_bytes[4096:]])

        out_dl_path = os.path.join(self.tmpdir, "xl_resume_out.bin")
        with patch.object(xl_cli, "get_download_info", side_effect=_fake_xl_fetch), \
             patch("src.clients.xunlei_client.requests.get", side_effect=_fake_requests_get):
            dl_ok = xl_cli.download_file("f_resume", out_dl_path, max_node_switches=3, slow_window_sec=0)
        self.assertTrue(dl_ok["success"])
        self.assertEqual(dl_ok["node_switches"], 1)
        self.assertEqual(dl_ok["cdn_host"], "vod3459-aliyun04-vip-lixian.xunlei.com")
        self.assertEqual(req_ranges[1][1], "bytes=4096-")
        self.assertEqual(req_ranges[1][2], _DOWNLOAD_USER_AGENT)
        with open(out_dl_path, "rb") as fh:
            self.assertEqual(fh.read(), payload_bytes)

        # 4) POST /api/v1/netdisk/repack：迅雷端打包成 .zip（无密码纯标准库可跨平台跑通）并验证原目录回传 + 删除原文件
        raw_video_bytes = b"\x00\x00\x00\x14ftypqt  fake-mov-data-" + b"X" * 2048
        uploaded_captures = []

        def _fake_xl_dl_file(target, local_path, max_size_bytes=None):
            with open(local_path, "wb") as fh:
                fh.write(raw_video_bytes)
            return {
                "success": True,
                "file_id": "f_368",
                "name": "368.mov",
                "path": "f_368",
                "parent_dir": "dir_356",
                "size_bytes": len(raw_video_bytes),
                "local_path": local_path,
                "duration_sec": 0.2,
                "speed_mbps": 10.5,
                "cdn_host": "vod3459-aliyun04-vip-lixian.xunlei.com",
                "node_switches": 0,
            }

        def _fake_xl_upload(local_path, target_dir, remote_name=None):
            with open(local_path, "rb") as fh:
                data = fh.read()
            uploaded_captures.append({"target_dir": target_dir, "remote_name": remote_name, "bytes": data})
            return {"file_id": "f_new_zip", "name": remote_name, "path": "f_new_zip"}

        with patch.object(
            xl_cli,
            "get_download_info",
            return_value={"success": True, "file_id": "f_368", "name": "368.mov", "path": "f_368", "parent_dir": "dir_356", "size_bytes": len(raw_video_bytes)},
        ), patch.object(xl_cli, "download_file", side_effect=_fake_xl_dl_file), \
             patch.object(xl_cli, "upload_file", side_effect=_fake_xl_upload), \
             patch.object(xl_cli, "del_file", return_value=True) as mock_xl_del, \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli), \
             patch.object(AccountPoolManager, "refresh_account_space"):
            r_rp = self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={
                    "account_id": xl_acc_id,
                    "target": "f_368",
                    "archive_format": "zip",
                    "password": "",
                    "delete_source": True,
                },
            )
        self.assertEqual(r_rp.status_code, 200)
        rp_data = r_rp.get_json()["data"]
        self.assertEqual(rp_data["output"]["name"], "368.zip")
        self.assertEqual(rp_data["output"]["dest_dir"], "dir_356")
        self.assertEqual(rp_data["source_cleanup"]["status"], "deleted")
        mock_xl_del.assert_called_once_with(["f_368"])
        self.assertEqual(len(uploaded_captures), 1)
        self.assertEqual(uploaded_captures[0]["target_dir"], "dir_356")
        # 校验上传的 zip 文件内完整包含 368.mov 原字节
        check_zip_path = os.path.join(self.tmpdir, "verify_repack.zip")
        with open(check_zip_path, "wb") as fh:
            fh.write(uploaded_captures[0]["bytes"])
        with _zf.ZipFile(check_zip_path, "r") as zf:
            self.assertEqual(zf.namelist(), ["368.mov"])
            self.assertEqual(zf.read("368.mov"), raw_video_bytes)

        # 5) 百度 repack：模拟 7z 打包成 .dzip + 删除遇 errno=132 自动软删 move 移入隔离目录
        captured_7z_cmds = []

        def _fake_7z_run(cmd, cwd=None, capture_output=True, text=True, timeout=180):
            captured_7z_cmds.append(list(cmd))
            # 倒数第二个参数是 staged_out，写出合法模拟 7z 魔数内容
            out_file = cmd[-2]
            with open(out_file, "wb") as fh:
                fh.write(b"7z\xbc\xaf\x27\x1cENCRYPTED_PAYLOAD")
            return SimpleNamespace(returncode=0, stdout="Everything is Ok", stderr="")

        def _fake_bd_req_132(method, url, params=None, data=None, headers=None):
            if "filemanager" in url and (params or {}).get("opera") == "delete":
                return {"errno": 132, "verify_scene": 0, "authwidget": {"safetpl": "filemanager"}}
            if "filemanager" in url and (params or {}).get("opera") == "move":
                return {"errno": 0, "info": []}
            if "api/create" in url:
                return {"errno": 0}
            return {"errno": 0}

        def _fake_bd_dl_file(target, local_path, max_size_bytes=None):
            with open(local_path, "wb") as fh:
                fh.write(raw_video_bytes)
            return {
                "success": True,
                "file_id": "575924",
                "name": "368.mov",
                "path": "/01-BL漫剧主库/合集/368.mov",
                "parent_dir": "/01-BL漫剧主库/合集",
                "size_bytes": len(raw_video_bytes),
                "local_path": local_path,
                "duration_sec": 0.1,
                "speed_mbps": 10.6,
            }

        with patch("src.services.netdisk_primitive_service.shutil.which", return_value="/usr/bin/7zz"), \
             patch("src.services.netdisk_primitive_service.subprocess.run", side_effect=_fake_7z_run), \
             patch.object(
                 bd_cli,
                 "get_download_info",
                 return_value={
                     "success": True,
                     "file_id": "575924",
                     "name": "368.mov",
                     "path": "/01-BL漫剧主库/合集/368.mov",
                     "parent_dir": "/01-BL漫剧主库/合集",
                     "size_bytes": len(raw_video_bytes),
                 },
             ), \
             patch.object(bd_cli, "download_file", side_effect=_fake_bd_dl_file), \
             patch.object(bd_cli, "upload_file", return_value={"file_id": 888999, "name": "368.dzip", "path": "/01-BL漫剧主库/合集/368.dzip"}), \
             patch.object(bd_cli, "_request", side_effect=_fake_bd_req_132), \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=bd_cli), \
             patch.object(AccountPoolManager, "refresh_account_space"):
            r_bd_rp = self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={
                    "account_id": bd_acc_id,
                    "target": "/01-BL漫剧主库/合集/368.mov",
                    "password": "888",
                    "delete_source": True,
                },
            )
        self.assertEqual(r_bd_rp.status_code, 200)
        b_rp = r_bd_rp.get_json()["data"]
        self.assertEqual(b_rp["output"]["name"], "368.dzip")
        self.assertEqual(b_rp["output"]["archive_format"], "dzip")
        self.assertEqual(b_rp["output"]["container"], "7z")
        self.assertTrue(b_rp["output"]["encrypted"])
        self.assertEqual(b_rp["source_cleanup"]["status"], "quarantined")
        self.assertEqual(b_rp["source_cleanup"]["risk_control"]["code"], "RISK_CONTROL_VERIFY_REQUIRED")
        self.assertTrue(b_rp["source_cleanup"]["quarantine_dir"].startswith("/__AY_待清理隔离区/"))
        self.assertIn("-mx=0", captured_7z_cmds[0])
        self.assertIn("-mhe=on", captured_7z_cmds[0])
        self.assertIn("-p888", captured_7z_cmds[0])

        # 6) 上传失败时绝不删除/移动原云盘文件
        with patch.object(
            xl_cli,
            "get_download_info",
            return_value={"success": True, "file_id": "f_368", "name": "368.mov", "path": "f_368", "parent_dir": "dir_356", "size_bytes": len(raw_video_bytes)},
        ), patch.object(xl_cli, "download_file", side_effect=_fake_xl_dl_file), \
             patch.object(xl_cli, "upload_file", return_value=None), \
             patch.object(xl_cli, "del_file") as mock_never_del, \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli):
            r_up_fail = self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={"account_id": xl_acc_id, "target": "f_368", "archive_format": "zip", "password": ""},
            )
        self.assertEqual(r_up_fail.status_code, 400)
        self.assertEqual(r_up_fail.get_json()["data"]["stage"], "upload")
        mock_never_del.assert_not_called()

        # 7) create_account_share(..., abort_if_flagged=True) 检出隐藏文件时自动撤回残缺分享链接
        with patch.object(xl_cli, "create_share_for_files", return_value="https://pan.xunlei.com/s/VAbort1?pwd=abcd"), \
             patch.object(xl_cli, "scan_flagged_files", return_value={"flagged_files": [], "scanned_dirs": 1, "scan_truncated": False, "target_items": []}), \
             patch.object(
                 xl_cli,
                 "diff_share_hidden_files",
                 return_value={
                     "hidden_files": [{"file_id": "f_368", "name": "368.mov", "path": "/合集/368.mov", "is_dir": False, "status": "hidden_in_share", "reason": "隐藏"}],
                     "compared_dirs": 1,
                     "truncated": False,
                 },
             ), \
             patch.object(xl_cli, "cancel_share", return_value=True) as mock_cancel, \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli):
            xl_cli.last_share_detail = {"success": True, "share_id": "VAbort1", "share_url": "https://pan.xunlei.com/s/VAbort1?pwd=abcd"}
            r_abort = self.client.post(
                "/api/v1/netdisk/share",
                headers=self.admin_headers,
                json={
                    "account_id": xl_acc_id,
                    "file_ids": ["dir_root"],
                    "title": "合集",
                    "abort_if_flagged": True,
                },
            )
        self.assertEqual(r_abort.status_code, 400)
        ab_data = r_abort.get_json()["data"]
        self.assertTrue(ab_data["aborted_incomplete_share"])
        self.assertTrue(ab_data["cancelled_share"])
        self.assertEqual(ab_data["flagged_count"], 1)
        mock_cancel.assert_called_once_with("VAbort1")

        # 8) MCP 工具注册（共 27 个，含 pan_get_download_link & pan_repack_netdisk_file）与 CLI 参数解析校验
        server = panrelay_mcp.build_mcp_server(base_url="http://127.0.0.1:5004", default_token="pr_owner", require_request_token=True)
        tool_names = set(server._tool_manager._tools.keys())
        self.assertIn("pan_get_download_link", tool_names)
        self.assertIn("pan_repack_netdisk_file", tool_names)

        parser = panrelay_cli._build_parser()
        a_dl = parser.parse_args(["netdisk", "download-link", "f_368", "--cloud", "xunlei", "--https"])
        self.assertEqual(a_dl.netdisk_cmd, "download-link")
        self.assertTrue(a_dl.prefer_https)
        a_rp = parser.parse_args(["netdisk", "repack", "/a/368.mov", "--cloud", "baidu", "--password", "888", "--keep-source"])
        self.assertEqual(a_rp.netdisk_cmd, "repack")
        self.assertEqual(a_rp.archive_format, "dzip")
        self.assertTrue(a_rp.keep_source)
        a_sh = parser.parse_args(["netdisk", "share", "dir_1", "--cloud", "xunlei", "--abort-if-flagged"])
        self.assertTrue(a_sh.abort_if_flagged)

        # 9) 审查加固回归测试：
        #    (a) /api/v1/status 注册了新端点；
        #    (b) 字符串 "false" 不误判为 True；max_size_mb<=0 返回 400；非法密码/隔离目录穿越拦截；
        #    (c) @ 开头文件名剔除防止 7z listfile 注入 & 7z 报错密码脱敏；
        #    (d) 迅雷 Content-Range 错位偏移拒绝拼接并清理残缺文件；
        #    (e) 并发改包信号量满载返回 HTTP 429；
        #    (f) 百度数字 fs_id 缺真实 path 时拒绝盲目落根目录。
        import src.services.netdisk_primitive_service as nps

        r_st = self.client.get("/api/v1/status")
        st_eps = r_st.get_json()["endpoints"]
        self.assertEqual(st_eps["netdisk_download_link"], "/api/v1/netdisk/download-link")
        self.assertEqual(st_eps["netdisk_repack"], "/api/v1/netdisk/repack")

        self.assertEqual(nps._sanitize_archive_filename("@-..368.mov", "fb.mov"), "368.mov")
        self.assertEqual(
            self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={"account_id": xl_acc_id, "target": "f_368", "max_size_mb": 0},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={"account_id": xl_acc_id, "target": "f_368", "password": "bad\npwd"},
            ).status_code,
            400,
        )

        # 字符串 "false" 传给 delete_source 绝不触发 del_file
        with patch.object(
            xl_cli,
            "get_download_info",
            return_value={"success": True, "file_id": "f_368", "name": "368.mov", "path": "f_368", "parent_dir": "dir_356", "size_bytes": len(raw_video_bytes), "download_url": "http://vod/1"},
        ), patch.object(xl_cli, "download_file", side_effect=_fake_xl_dl_file), \
             patch.object(xl_cli, "upload_file", side_effect=_fake_xl_upload), \
             patch.object(xl_cli, "del_file") as mock_str_false_del, \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli), \
             patch.object(AccountPoolManager, "refresh_account_space"):
            r_sf = self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={
                    "account_id": xl_acc_id,
                    "target": "f_368",
                    "archive_format": "zip",
                    "password": "",
                    "delete_source": "false",
                },
            )
            self.assertEqual(r_sf.status_code, 200)
            self.assertEqual(r_sf.get_json()["data"]["source_cleanup"]["status"], "skipped")
            mock_str_false_del.assert_not_called()

        # 7z 报错输出必须脱敏密码
        secret_pwd = "MySecretPackPwd999"
        tmp_src_sec = os.path.join(self.tmpdir, "sec_in.mov")
        with open(tmp_src_sec, "wb") as fh:
            fh.write(b"1234")
        with patch("src.services.netdisk_primitive_service.shutil.which", return_value="/usr/bin/7z"), \
             patch(
                 "src.services.netdisk_primitive_service.subprocess.run",
                 return_value=SimpleNamespace(returncode=2, stdout="", stderr=f"Command Error with -p{secret_pwd} failed"),
             ):
            with self.assertRaises(RuntimeError) as ctx_err:
                nps._build_repack_archive(tmp_src_sec, os.path.join(self.tmpdir, "sec_out.dzip"), archive_format="dzip", password=secret_pwd)
            self.assertNotIn(secret_pwd, str(ctx_err.exception))
            self.assertIn("***", str(ctx_err.exception))

        # 百度隔离目录 .. 路径穿越或与源目录重合被拒绝
        with patch.object(
            bd_cli,
            "get_download_info",
            return_value={
                "success": True,
                "file_id": "575924",
                "name": "368.mov",
                "path": "/01-BL漫剧主库/合集/368.mov",
                "parent_dir": "/01-BL漫剧主库/合集",
                "size_bytes": 100,
                "download_url": "https://d.pcs.baidu.com/x",
            },
        ), patch.object(AccountPoolManager, "create_client_for_account", return_value=bd_cli):
            r_bad_q1 = self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={"account_id": bd_acc_id, "target": "/01-BL漫剧主库/合集/368.mov", "quarantine_dir": "/../escape"},
            )
            self.assertEqual(r_bad_q1.status_code, 400)
            r_bad_q2 = self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={"account_id": bd_acc_id, "target": "/01-BL漫剧主库/合集/368.mov", "quarantine_dir": "/01-BL漫剧主库/合集"},
            )
            self.assertEqual(r_bad_q2.status_code, 400)

        # 百度数字 fs_id 缺失真实 path 时拒绝盲目回退到 "/"
        with patch.object(
            bd_cli,
            "_request",
            return_value={"errno": 0, "info": [{"fs_id": 575924, "filename": "368.mov", "isdir": 0, "size": 100, "dlink": "https://d.pcs.baidu.com/x"}]},
        ):
            bad_meta = bd_cli.get_download_info("575924")
            self.assertFalse(bad_meta["success"])

        # 迅雷 Content-Range 起始偏移错位时拒绝拼接且清理失败残留文件
        class _BadRangeResp(_FakeResp):
            def __init__(self, status_code, chunks, headers=None):
                super().__init__(status_code, chunks)
                self.headers = headers or {}

        def _fake_bad_range_get(url, headers=None, **kwargs):
            if "vod3429" in url:
                return _BadRangeResp(200, [payload_bytes[:4096], ConnectionError("drop")])
            return _BadRangeResp(206, [payload_bytes[4096:]], headers={"Content-Range": "bytes 9999-10000/8192"})

        bad_out_path = os.path.join(self.tmpdir, "xl_bad_range.bin")
        fetch_calls.clear()
        with patch.object(xl_cli, "get_download_info", side_effect=_fake_xl_fetch), \
             patch("src.clients.xunlei_client.requests.get", side_effect=_fake_bad_range_get):
            bad_dl = xl_cli.download_file("f_bad_range", bad_out_path, max_node_switches=2, slow_window_sec=0)
        self.assertFalse(bad_dl["success"])
        self.assertFalse(os.path.exists(bad_out_path), "下载失败后必须清理本地残缺文件")

        # 并发信号量占满时返回 HTTP 429 busy
        import threading as _th
        zero_sem = _th.BoundedSemaphore(1)
        zero_sem.acquire()
        with patch.object(nps, "_REPACK_SEMAPHORE", zero_sem), \
             patch.object(nps, "_REPACK_ACQUIRE_TIMEOUT", 0.01), \
             patch.object(AccountPoolManager, "create_client_for_account", return_value=xl_cli):
            r_busy = self.client.post(
                "/api/v1/netdisk/repack",
                headers=self.admin_headers,
                json={"account_id": xl_acc_id, "target": "f_368"},
            )
            self.assertEqual(r_busy.status_code, 429)
            self.assertTrue(r_busy.get_json()["data"]["busy"])


if __name__ == "__main__":
    unittest.main()
