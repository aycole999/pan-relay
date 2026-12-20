"""物理网盘删除链路、客户端错误回传、后台路由反馈与 CLI/MCP 删除扩展单元测试。"""

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

import panrelay_cli
import panrelay_client
import src.db.connection as conn_mod
from src.clients.aliyun_client import AliyunPanClient
from src.clients.baidu_client import BaiduPanClient
from src.clients.quark_client import QuarkPanClient
from src.clients.uc_client import UcPanClient
from src.clients.xunlei_client import XunleiPanClient
from src.db.resources import get_resource_by_id, insert_resource, insert_resource_simple
from src.pan_operator import del_share, get_last_del_share_detail
from src.services.account_pool_manager import AccountPoolManager
from src.services.resource_service import delete_resource_with_report


class TestNetdiskClientDeleteDiagnostics(unittest.TestCase):
    """验证各网盘客户端 del_file 的错误回传与边界处理。"""

    def test_baidu_del_file_records_errno_132_risk_error(self):
        client = BaiduPanClient("BDUSS=mock_bduss")
        client.bdstoken = "tok123"
        with patch.object(
            client,
            "_request",
            return_value={
                "errno": 132,
                "info": [],
                "authwidget": {"safetpl": "filemanager"},
            },
        ):
            ok = client.del_file(["/Pan-Relay分享/测试目录"])
        self.assertFalse(ok)
        self.assertIn("132", client.last_error)
        self.assertIn("风控", client.last_error)

    def test_xunlei_del_file_handles_204_empty_body_and_already_deleted(self):
        client = XunleiPanClient({"refresh_token": "fake_rt"})

        # 1) 204 空响应体不应抛 JSONDecodeError
        empty_resp = MagicMock(ok=True, status_code=204, text="")
        empty_resp.json.side_effect = ValueError("No JSON")
        with patch.object(client, "_get_access_token", return_value="at"), \
             patch.object(client, "_get_captcha_token", return_value="ct"), \
             patch.object(client.session, "request", return_value=empty_resp):
            self.assertTrue(client.del_file(["fid_204"]))

        # 2) error_code=5 (文件不存在) 按已删除成功处理
        with patch.object(client, "_request_pan", return_value={"error_code": 5, "error_description": "文件(夹)不存在"}):
            self.assertTrue(client.del_file(["fid_gone"]))

        # 3) 批量删除中有一条失败时返回 False 并记录 last_error
        with patch.object(
            client,
            "_request_pan",
            side_effect=[{}, {"error_code": 403, "error_description": "forbidden"}],
        ):
            self.assertFalse(client.del_file(["fid_ok", "fid_bad"]))
        self.assertIn("forbidden", client.last_error)

    def test_aliyun_del_file_inspects_batch_item_status(self):
        with patch.object(AliyunPanClient, "_refresh_access_token"):
            client = AliyunPanClient("fake_rt")
            client.drive_id = "drv_res_1"

        # 子项 403 必须返回 False 并透出错误，不再误判 True
        with patch.object(
            client,
            "_request",
            return_value={"responses": [{"id": "trash-0", "status": 403, "body": {"code": "Forbidden", "message": "无权限"}}]},
        ):
            self.assertFalse(client.del_file(["f1"]))
        self.assertIn("无权限", client.last_error)

        # 子项 404 NotFound.File 视为已不存在 -> True
        with patch.object(
            client,
            "_request",
            return_value={"responses": [{"id": "trash-0", "status": 404, "body": {"code": "NotFound.File"}}]},
        ):
            self.assertTrue(client.del_file(["f_missing"]))

    def test_quark_and_uc_del_file_edge_cases(self):
        q_client = QuarkPanClient("fake_cookie")
        with patch.object(q_client, "_request", return_value={"status": 200, "data": {"finish": True}}):
            self.assertTrue(q_client.del_file("q_fid_1"))

        with patch.object(q_client, "_request", return_value={"status": 401, "message": "require login"}):
            self.assertFalse(q_client.del_file("q_fid_2"))
        self.assertIn("require login", q_client.last_error)

        uc_client = UcPanClient("fake_cookie")
        with patch.object(uc_client, "_request", return_value={"status": 200, "data": {"task_id": "uc_t1", "finish": False}}), \
             patch.object(uc_client, "_wait_task", return_value={"status": 2}) as mock_wait:
            self.assertTrue(uc_client.del_file(["uc_fid_1"]))
            mock_wait.assert_called_once_with("uc_t1")


class TestDeleteResourcePipeline(unittest.TestCase):
    """验证先物理删再删库、风控失败保库并透传 HTTP 502、无 file_id 跳过提示与 CLI 删除命令。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_del_flow_")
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

    def test_physical_delete_failure_preserves_db_record_and_returns_502(self):
        from app import app
        from src.utils.auth_utils import create_jwt_token

        res_id = insert_resource({
            "file_id": "/Pan-Relay分享/测试剧集",
            "name": "测试剧集",
            "share_link": "https://pan.baidu.com/s/1testrisk132?pwd=abcd",
            "cloud_name": "百度网盘",
            "account_id": 2,
        })
        self.assertIsNotNone(res_id)

        fake_baidu = BaiduPanClient.__new__(BaiduPanClient)
        fake_baidu.bdstoken = "tok"
        fake_baidu.last_error = ""
        fake_baidu._request = MagicMock(return_value={"errno": 132, "authwidget": {"safetpl": "filemanager"}})

        mock_pool = MagicMock()
        mock_pool.get_client_by_account_id.return_value = fake_baidu

        client = app.test_client()
        client.set_cookie("token", create_jwt_token())

        with patch.object(AccountPoolManager, "get_instance", return_value=mock_pool):
            resp = client.delete(f"/admin/api/resources/{res_id}?delete_netdisk_file=true")

        self.assertEqual(resp.status_code, 502)
        body = resp.get_json()
        self.assertFalse(body["success"])
        self.assertIn("132", body["message"])
        self.assertEqual(body["data"]["netdisk_status"], "failed")
        self.assertFalse(body["data"]["record_deleted"])

        # 数据库记录必须仍保留，方便用户完成验证后重试
        exists, _, rec = get_resource_by_id(res_id)
        self.assertTrue(exists)
        self.assertEqual(rec["file_id"], "/Pan-Relay分享/测试剧集")

        # 显式传入 force_delete_record=true 时可强制删除本地记录，但仍如实标注网盘删除失败
        with patch.object(AccountPoolManager, "get_instance", return_value=mock_pool):
            ok_force, msg_force, rep_force = delete_resource_with_report(
                res_id, delete_netdisk_file=True, force_delete_record=True
            )
        self.assertTrue(ok_force)
        self.assertTrue(rep_force["record_deleted"])
        self.assertFalse(rep_force["netdisk_deleted"])
        self.assertEqual(rep_force["netdisk_status"], "failed")
        self.assertIn("132", msg_force)
        self.assertFalse(get_resource_by_id(res_id)[0])

    def test_delete_without_file_id_reports_skipped_honestly(self):
        ok_ins, _, res_id = insert_resource_simple({
            "name": "手动录入外链",
            "share_link": "https://pan.baidu.com/s/1manualonly?pwd=1234",
            "cloud_name": "百度网盘",
        })
        self.assertTrue(ok_ins)

        ok, msg, report = delete_resource_with_report(res_id, delete_netdisk_file=True)
        self.assertTrue(ok)
        self.assertTrue(report["record_deleted"])
        self.assertFalse(report["netdisk_deleted"])
        self.assertEqual(report["netdisk_status"], "skipped")
        self.assertIn("file_id", msg)

    def test_del_share_falls_back_to_cloud_name_when_url_unrecognized(self):
        fake_client = MagicMock()
        fake_client.__class__ = XunleiPanClient
        fake_client.del_file.return_value = True

        mock_pool = MagicMock()
        mock_pool.get_client_by_account_id.return_value = None
        mock_pool.get_candidate_accounts.return_value = [{"id": 4, "cloud_name": "迅雷网盘"}]
        mock_pool.create_client_for_account.return_value = fake_client

        with patch.object(AccountPoolManager, "get_instance", return_value=mock_pool):
            ok = del_share({
                "share_url": "https://short.example.com/xyz",
                "file_id": "VP9TestFileId",
                "cloud_name": "迅雷网盘",
                "skip_db_delete": True,
            })
        self.assertTrue(ok)
        detail = get_last_del_share_detail()
        self.assertEqual(detail["cloud_name"], "迅雷网盘")
        self.assertEqual(detail["status"], "deleted")
        fake_client.del_file.assert_called_once_with(["VP9TestFileId"])

    def test_cli_delete_commands(self):
        buf = io.StringIO()
        with patch.object(
            panrelay_client.PanRelayClient,
            "delete_resource",
            return_value={"success": True, "message": "已成功从系统及物理网盘删除资源", "data": {"id": 63, "netdisk_status": "deleted"}},
        ) as mock_dr:
            with redirect_stdout(buf):
                rc = panrelay_cli.main(["delete-resource", "63", "--delete-netdisk", "--json"])
        self.assertEqual(rc, 0)
        mock_dr.assert_called_once_with(63, delete_netdisk_file=True, force_delete_record=False)
        self.assertEqual(json.loads(buf.getvalue())["data"]["netdisk_status"], "deleted")

        buf2 = io.StringIO()
        with patch.object(
            panrelay_client.PanRelayClient,
            "delete_netdisk_file",
            return_value={"success": True, "message": "已成功从 迅雷网盘 删除目标文件/文件夹", "data": {"status": "deleted"}},
        ) as mock_df:
            with redirect_stdout(buf2):
                rc2 = panrelay_cli.main(["delete-file", "--cloud", "迅雷网盘", "--file-id", "VP9xxx", "--json"])
        self.assertEqual(rc2, 0)
        mock_df.assert_called_once_with("迅雷网盘", "VP9xxx", account_id=None, share_url="", clean_db_record=True)


if __name__ == "__main__":
    unittest.main()
