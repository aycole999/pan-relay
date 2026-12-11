"""分级应用令牌（api_tokens）、REST v1 权限控制、自有链接短路、CLI 与 MCP Server 单元测试。"""

import asyncio
import io
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import panrelay_cli
import panrelay_client
import panrelay_mcp
import src.db.connection as conn_mod
import src.services.security_service as sec_mod
from src.db.api_tokens import (
    create_api_token,
    delete_api_token,
    get_token_by_raw,
    list_api_tokens,
    normalize_scopes,
    update_api_token_status,
)


class TestApiTokensDb(unittest.TestCase):
    """分级应用令牌哈希持久化与生命周期隔离测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_tokens_")
        self.db_path = os.path.join(self.tmpdir, "pan_relay.db")
        self.db_patcher = patch("src.db.connection.SQLITE_DB_PATH", self.db_path)
        self.seed_patcher = patch(
            "src.services.system_config_service.init_default_search_sources", lambda: None
        )
        self.db_patcher.start()
        self.seed_patcher.start()
        conn_mod._db_initialized = False
        conn_mod.init_sqlite_db()

    def tearDown(self):
        self.seed_patcher.stop()
        self.db_patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_token_hashed_at_rest_and_lifecycle(self):
        self.assertEqual(normalize_scopes(["metrics", "invalid", "search", "search"]), ["search", "metrics"])

        created = create_api_token("外部只读助手", ["search", "metrics"], rate_limit_per_min=30, expires_in_days=7)
        self.assertIsNotNone(created)
        raw_token = created["token"]
        self.assertTrue(raw_token.startswith("pr_"))
        self.assertEqual(created["scopes"], ["search", "metrics"])
        self.assertTrue(created["is_active"])
        self.assertFalse(created["is_expired"])

        # 数据库中绝不存储明文令牌
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT token_hash, token_prefix FROM api_tokens WHERE id = ?", (created["id"],)).fetchone()
        finally:
            conn.close()
        self.assertNotEqual(row[0], raw_token)
        self.assertEqual(len(row[0]), 64)
        self.assertNotIn(raw_token, row[1])

        # 列表输出绝不包含明文或哈希
        listed = list_api_tokens()
        self.assertEqual(len(listed), 1)
        self.assertNotIn("token", listed[0])
        self.assertNotIn("token_hash", listed[0])

        # 按明文查找命中
        found = get_token_by_raw(raw_token)
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], created["id"])

        # 停用与吊销
        self.assertTrue(update_api_token_status(created["id"], False))
        self.assertFalse(get_token_by_raw(raw_token)["is_active"])
        self.assertTrue(delete_api_token(created["id"]))
        self.assertIsNone(get_token_by_raw(raw_token))


class TestScopedAuthAndRoutes(unittest.TestCase):
    """REST v1 分级 Scope 鉴权、单令牌限流、后台令牌管理与自有链接短路测试。"""

    def setUp(self):
        from app import app
        from src.services.system_config_service import (
            save_api_mode_config,
            save_public_search_api_config,
        )
        from src.utils.auth_utils import create_jwt_token

        self.client = app.test_client()
        self.admin_jwt = create_jwt_token()
        self._save_api_mode_config = save_api_mode_config
        self._save_public_search_api_config = save_public_search_api_config
        save_public_search_api_config(True)
        save_api_mode_config(api_only=False, enable_frontend=True, search_scope="all", transfer_api_key="")
        with sec_mod._token_rate_lock:
            sec_mod._token_rate_records.clear()
        self._created_token_ids = []

    def tearDown(self):
        for tid in self._created_token_ids:
            delete_api_token(tid)
        with sec_mod._token_rate_lock:
            sec_mod._token_rate_records.clear()
        self._save_api_mode_config(api_only=False, enable_frontend=True, search_scope="all", transfer_api_key="")
        self._save_public_search_api_config(True)

    def _issue_token(self, name, scopes, rate_limit_per_min=60):
        created = create_api_token(name, scopes, rate_limit_per_min=rate_limit_per_min)
        self._created_token_ids.append(created["id"])
        return created

    def test_scope_enforcement_across_v1_endpoints(self):
        search_only = self._issue_token("只读搜索", ["search"])
        transfer_tok = self._issue_token("合作换链", ["search", "transfer"])
        admin_tok = self._issue_token("站长本机", ["admin"])

        h_search = {"Authorization": f"Bearer {search_only['token']}"}
        h_transfer = {"Authorization": f"Bearer {transfer_tok['token']}"}
        h_admin = {"Authorization": f"Bearer {admin_tok['token']}"}

        # 1) auth/me 校验
        self.assertEqual(self.client.get("/api/v1/auth/me").status_code, 401)
        me_resp = self.client.get("/api/v1/auth/me", headers=h_search)
        self.assertEqual(me_resp.status_code, 200)
        self.assertEqual(me_resp.get_json()["data"]["scopes"], ["search"])

        # 2) search_only 越权访问 transfer / metrics / resources / accounts / save / metrics/sync 全部 403
        self.assertEqual(
            self.client.post("/api/v1/transfer", json={"url": "https://pan.baidu.com/s/1abc"}, headers=h_search).status_code,
            403,
        )
        self.assertEqual(self.client.get("/api/v1/metrics", headers=h_search).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/resources", headers=h_search).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/accounts", headers=h_search).status_code, 403)
        self.assertEqual(
            self.client.post("/api/v1/save", json={"url": "https://pan.baidu.com/s/1abc", "title": "测试"}, headers=h_search).status_code,
            403,
        )
        self.assertEqual(self.client.post("/api/v1/metrics/sync", json={}, headers=h_search).status_code, 403)

        # 3) transfer_tok 可以调 transfer，但不能调 metrics 或 admin 接口
        with patch("src.routes.api_v1_routes.check_link", return_value={"state": "ok"}), \
             patch("src.routes.api_v1_routes.resolve_view_url", return_value={"url": "https://pan.baidu.com/s/1new", "mode": "temp_share", "netdisk_name": "百度网盘"}):
            tr_ok = self.client.post(
                "/api/v1/transfer",
                json={"url": "https://pan.baidu.com/s/1src", "title": "演示"},
                headers=h_transfer,
            )
            self.assertEqual(tr_ok.status_code, 200)
        self.assertEqual(self.client.get("/api/v1/metrics", headers=h_transfer).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/accounts", headers=h_transfer).status_code, 403)

        # 4) admin_tok 具备全部权限，/accounts 严格脱敏不返回 credential，/save 返回完整 data
        acc_resp = self.client.get("/api/v1/accounts", headers=h_admin)
        self.assertEqual(acc_resp.status_code, 200)
        for acc in acc_resp.get_json()["data"]["accounts"]:
            self.assertNotIn("credential", acc)

        with patch("src.pan_operator.create_share", return_value={"id": 88, "file_id": "f88", "account_id": 2, "share_link": "https://pan.baidu.com/s/1saved88"}):
            save_resp = self.client.post(
                "/api/v1/save",
                json={"url": "https://pan.baidu.com/s/1orig88", "title": "持久化剧集"},
                headers=h_admin,
            )
            self.assertEqual(save_resp.status_code, 200)
            self.assertEqual(save_resp.get_json()["data"]["id"], 88)
            self.assertEqual(save_resp.get_json()["data"]["share_link"], "https://pan.baidu.com/s/1saved88")

        # 5) 停用令牌立即返回 401
        update_api_token_status(search_only["id"], False)
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=h_search).status_code, 401)

    def test_token_rate_limit_enforced(self):
        limited = self._issue_token("限流测试", ["metrics"], rate_limit_per_min=2)
        headers = {"Authorization": f"Bearer {limited['token']}"}
        self.assertEqual(self.client.get("/api/v1/metrics", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/metrics", headers=headers).status_code, 200)
        third = self.client.get("/api/v1/metrics", headers=headers)
        self.assertEqual(third.status_code, 429)

    def test_admin_tokens_crud_and_page_ui(self):
        self.assertEqual(self.client.get("/admin/api/tokens").status_code, 401)
        self.client.set_cookie("token", self.admin_jwt)

        # 页面包含令牌管理面板及 CLI & MCP 接入指南 Tab
        page = self.client.get("/admin/api-config?tab=agent")
        self.assertEqual(page.status_code, 200)
        page_html = page.get_data(as_text=True)
        self.assertIn("apiTokensPanel", page_html)
        self.assertIn("tab-pane-agent", page_html)
        self.assertIn("panrelay-mcp", page_html)
        self.assertIn("pan_transfer_and_save", page_html)

        # 公开文档 HTML 与 JSON 规范均包含 CLI & MCP 指南
        docs_html = self.client.get("/api/v1/docs").get_data(as_text=True)
        self.assertIn("sec-agent-cli-mcp", docs_html)
        docs_json = self.client.get("/api/v1/docs?format=json").get_json()
        self.assertIn("cli_and_mcp", docs_json)
        self.assertEqual(docs_json["cli_and_mcp"]["guide_page"], "/admin/api-config?tab=agent")

        # 创建 -> 列表 -> 停用 -> 删除
        create_resp = self.client.post(
            "/admin/api/tokens",
            json={"name": "后台创建测试", "scopes": ["search", "metrics"], "rate_limit_per_min": 50},
        )
        self.assertEqual(create_resp.status_code, 201)
        data = create_resp.get_json()["data"]
        tid = data["id"]
        self._created_token_ids.append(tid)
        self.assertTrue(data["token"].startswith("pr_"))

        list_resp = self.client.get("/admin/api/tokens")
        self.assertEqual(list_resp.status_code, 200)
        ids = [item["id"] for item in list_resp.get_json()["data"]["tokens"]]
        self.assertIn(tid, ids)

        self.assertEqual(
            self.client.patch(f"/admin/api/tokens/{tid}", json={"is_active": False}).status_code,
            200,
        )
        self.assertEqual(self.client.delete(f"/admin/api/tokens/{tid}").status_code, 200)
        self._created_token_ids.remove(tid)

    def test_create_share_route_includes_data_and_own_link_short_circuits(self):
        from src.services.temp_share_service import resolve_view_url

        # 1) POST /create_share 向后兼容返回 data
        self.client.set_cookie("token", self.admin_jwt)
        with patch("src.routes.search_routes.create_share", return_value={"id": 12, "file_id": "f12", "account_id": 2, "share_link": "https://pan.baidu.com/s/1cs12"}):
            resp = self.client.post("/create_share", json={"title": "演示", "share_url": "https://pan.baidu.com/s/1orig"})
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertTrue(body["success"])
            self.assertEqual(body["data"]["share_link"], "https://pan.baidu.com/s/1cs12")

        # 2) resolve_view_url 命中站长自有资源时直接短路，不触发二次转存
        own_url = "https://pan.baidu.com/s/1OwnResourceAlreadySaved?pwd=abcd"
        with patch("src.services.system_config_service.get_frontend_link_mode", return_value="view"), \
             patch("src.services.system_config_service.get_allowed_dynamic_transfer_netdisks", return_value={"百度网盘"}), \
             patch("src.services.temp_share_service.get_resource_by_share_link", return_value={"id": 9, "share_link": own_url}), \
             patch("src.services.temp_share_service.create_share") as mock_create:
            resolved = resolve_view_url("自有剧集", own_url, "百度网盘")
            self.assertEqual(resolved["mode"], "own_resource")
            self.assertEqual(resolved["url"], own_url)
            mock_create.assert_not_called()


class TestCliAndMcpServer(unittest.TestCase):
    """共用客户端、CLI 与 MCP Server（含远程请求头透传鉴权隔离）测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_cli_mcp_")
        self.cfg_path = os.path.join(self.tmpdir, "config.json")
        self.env_patcher = patch.dict(
            os.environ,
            {
                "PAN_RELAY_CONFIG": self.cfg_path,
                "PAN_RELAY_URL": "",
                "PAN_RELAY_TOKEN": "",
                "PAN_RELAY_API_KEY": "",
            },
            clear=False,
        )
        self.env_patcher.start()

    def tearDown(self):
        self.env_patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_config_permissions_and_cli_commands(self):
        saved_path = panrelay_client.save_local_config("http://127.0.0.1:5004/", "pr_local_secret_1")
        mode = stat.S_IMODE(os.stat(saved_path).st_mode)
        self.assertEqual(mode, 0o600, "本地令牌配置文件必须严格为 0600 权限")

        # 优先级：显式参数 > 环境变量 > 本地配置
        conn_cfg = panrelay_client.resolve_connection()
        self.assertEqual(conn_cfg["token"], "pr_local_secret_1")
        self.assertEqual(conn_cfg["token_source"], "config")
        conn_arg = panrelay_client.resolve_connection(token="pr_override")
        self.assertEqual(conn_arg["token"], "pr_override")
        self.assertEqual(conn_arg["token_source"], "arg")

        # CLI --json 正常输出与 403 失败退出码
        buf = io.StringIO()
        with patch.object(
            panrelay_client.PanRelayClient,
            "metrics_summary",
            return_value={"success": True, "data": {"total_views": 37, "total_saves": 2, "days": 7}},
        ):
            with redirect_stdout(buf):
                rc = panrelay_cli.main(["metrics", "summary", "--days", "7", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["data"]["total_views"], 37)

        err_buf = io.StringIO()
        with patch.object(
            panrelay_client.PanRelayClient,
            "list_accounts",
            side_effect=panrelay_client.PanRelayAPIError(403, "当前授权令牌缺少 'admin' 权限"),
        ):
            with redirect_stderr(err_buf):
                rc_err = panrelay_cli.main(["accounts", "--json"])
        self.assertEqual(rc_err, 1)
        err_json = json.loads(err_buf.getvalue())
        self.assertEqual(err_json["status_code"], 403)

    def test_mcp_tools_registry_and_remote_token_isolation(self):
        # 1) Header 提取逻辑
        self.assertEqual(
            panrelay_mcp.extract_bearer_from_headers({"Authorization": "Bearer pr_abc123"}),
            "pr_abc123",
        )
        self.assertEqual(
            panrelay_mcp.extract_bearer_from_headers({"x-api-key": "pr_xyz789"}),
            "pr_xyz789",
        )

        # 2) 构建远程模式 MCP Server（require_request_token=True，故意传入本机默认令牌验证绝不泄漏）
        server = panrelay_mcp.build_mcp_server(
            base_url="http://127.0.0.1:5004",
            default_token="pr_owner_admin_secret",
            require_request_token=True,
        )
        tools = asyncio.run(server.list_tools())
        tool_names = {t.name for t in tools}
        expected = {
            "pan_status",
            "pan_search_resources",
            "pan_check_link",
            "pan_transfer_and_save",
            "pan_list_resources",
            "pan_get_metrics_summary",
            "pan_get_resource_metrics",
            "pan_sync_share_metrics",
            "pan_list_accounts",
        }
        self.assertEqual(tool_names, expected)
        for t in tools:
            self.assertFalse(t.annotations.destructive_hint, f"MCP 工具 {t.name} 不应暴露破坏性操作")

        # 3) 远程模式无请求头调用受保护工具时，直接 401，绝不借用 default_token
        captured = {}

        def _fake_summary(self, *, days=7, limit=10):
            captured["token"] = self.token
            return {"success": True, "data": {"total_views": 99}}

        empty_ctx = SimpleNamespace(headers={})
        with patch.object(panrelay_client.PanRelayClient, "metrics_summary", _fake_summary):
            fn = server._tool_manager.get_tool("pan_get_metrics_summary").fn
            res_unauth = fn(days=7, limit=10, ctx=empty_ctx)
            self.assertFalse(res_unauth["success"])
            self.assertEqual(res_unauth["status_code"], 401)
            self.assertNotIn("token", captured)

            # 携带调用方自己的 Bearer Token 时精准透传
            user_ctx = SimpleNamespace(headers={"Authorization": "Bearer pr_guest_metrics_token"})
            res_authed = fn(days=7, limit=10, ctx=user_ctx)
            self.assertTrue(res_authed["success"])
            self.assertEqual(captured["token"], "pr_guest_metrics_token")


if __name__ == "__main__":
    unittest.main()
