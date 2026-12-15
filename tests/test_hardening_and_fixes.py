"""集中回归测试：迅雷/阿里多账号 Token 轮换与并发锁、device_id 一致性、容量自动刷新、
system_config 缓存、AES-256-GCM 凭证静态加密、改密 Cookie 安全属性、MCP 域名白名单。
"""

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import panrelay_mcp
import src.clients.aliyun_client as aliyun_mod
import src.clients.xunlei_client as xunlei_mod
import src.db.connection as conn_mod
import src.db.system_configs as syscfg_mod
from src.clients.aliyun_client import AliyunPanClient
from src.clients.xunlei_client import XunleiPanClient
from src.db.accounts import (
    create_account,
    encrypt_plaintext_accounts,
    get_account_by_id,
    get_all_accounts,
)
from src.services.account_pool_manager import AccountPoolManager
from src.utils.crypto_utils import (
    ENC_PREFIX,
    decrypt_credential,
    encrypt_credential,
    is_encrypted_credential,
)


class TestHardeningAndFixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_hardening_")
        self.db_path = os.path.join(self.tmpdir, "pan_relay.db")
        self.db_patcher = patch("src.db.connection.SQLITE_DB_PATH", self.db_path)
        self.seed_patcher = patch(
            "src.services.system_config_service.init_default_search_sources", lambda: None
        )
        self.db_patcher.start()
        self.seed_patcher.start()
        conn_mod._db_initialized = False
        conn_mod.init_sqlite_db()
        syscfg_mod.clear_config_cache()
        xunlei_mod._XUNLEI_ACCESS_TOKEN_CACHE.clear()
        xunlei_mod._XUNLEI_CAPTCHA_TOKEN_CACHE.clear()
        xunlei_mod._XUNLEI_ACCOUNT_LATEST_RT.clear()
        xunlei_mod._XUNLEI_SUPERSEDED_RT.clear()
        aliyun_mod._ALIYUN_ACCESS_TOKEN_CACHE.clear()
        aliyun_mod._ALIYUN_ACCOUNT_LATEST_RT.clear()
        aliyun_mod._ALIYUN_SUPERSEDED_RT.clear()

    def tearDown(self):
        syscfg_mod.clear_config_cache()
        self.seed_patcher.stop()
        self.db_patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _raw_credential(self, account_id: int) -> str:
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT credential FROM cloud_accounts WHERE id = ?", (account_id,)).fetchone()[0]
        finally:
            conn.close()

    # --- P0 #1: 迅雷 device_id 与 captcha_token 一致性 ---
    def test_xunlei_captcha_uses_client_device_id(self):
        custom_dev = "11223344556677889900aabbccddeeff"
        client = XunleiPanClient(
            {"refresh_token": "rt_dev_test", "device_id": custom_dev, "user_id": "1001"},
            account_id=10,
        )
        captured = {}

        class _FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"captcha_token": "cap_ok", "expires_in": 300}

        def fake_post(url, json=None, headers=None, timeout=20):
            captured["json"] = json
            captured["headers"] = headers
            return _FakeResp()

        with patch("src.clients.xunlei_client.requests.post", side_effect=fake_post):
            tok = client._get_captcha_token("GET:/drive/v1/about")

        self.assertEqual(tok, "cap_ok")
        self.assertEqual(captured["json"]["device_id"], custom_dev)
        self.assertEqual(captured["headers"]["x-device-id"], custom_dev)
        self.assertEqual(client.session.headers["x-device-id"], custom_dev)

    # --- P0 #2: 多账号池下迅雷轮换仅写自身，绝不污染主号 ---
    def test_xunlei_rotation_updates_only_target_account_id(self):
        acc1 = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "迅雷主号",
            "credential": json.dumps({"refresh_token": "rt_primary_1", "device_id": "dev1"}),
            "priority": 0,
        })
        acc2 = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "迅雷副号",
            "credential": json.dumps({"refresh_token": "rt_secondary_old", "device_id": "dev2"}),
            "priority": 10,
        })

        client2 = AccountPoolManager.get_instance().create_client_for_account(get_account_by_id(acc2))
        self.assertEqual(client2.account_id, acc2)

        class _FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "access_token": "at_sec_new",
                    "refresh_token": "rt_secondary_rotated",
                    "expires_in": 7200,
                    "user_id": "2002",
                }

        with patch("src.clients.xunlei_client.requests.post", return_value=_FakeResp()):
            at = client2._get_access_token()

        self.assertEqual(at, "at_sec_new")
        self.assertEqual(json.loads(get_account_by_id(acc1)["credential"])["refresh_token"], "rt_primary_1")
        self.assertEqual(json.loads(get_account_by_id(acc2)["credential"])["refresh_token"], "rt_secondary_rotated")

    # --- P0 #3: 迅雷并发刷新互斥锁，2 线程只发 1 次 HTTP 刷新 ---
    def test_xunlei_concurrent_token_refresh_is_serialized(self):
        acc_id = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "并发迅雷号",
            "credential": json.dumps({"refresh_token": "rt_conc_0", "device_id": "devc"}),
        })
        call_count = 0
        count_lock = threading.Lock()

        class _SlowResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "access_token": "at_conc_1",
                    "refresh_token": "rt_conc_1",
                    "expires_in": 7200,
                }

        def slow_post(*args, **kwargs):
            nonlocal call_count
            with count_lock:
                call_count += 1
            time.sleep(0.08)
            return _SlowResp()

        results = []
        barrier = threading.Barrier(2)

        def worker():
            c = XunleiPanClient({"refresh_token": "rt_conc_0", "device_id": "devc"}, account_id=acc_id)
            barrier.wait()
            results.append(c._get_access_token())

        with patch("src.clients.xunlei_client.requests.post", side_effect=slow_post):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        self.assertEqual(call_count, 1, "并发过期刷新应受互斥锁保护，只发出 1 次请求")
        self.assertEqual(results, ["at_conc_1", "at_conc_1"])

    # --- P0 #2 & #3: 阿里云盘回写新 refresh_token ---
    def test_aliyun_rotation_persists_new_refresh_token(self):
        acc_id = create_account({
            "cloud_name": "阿里云盘",
            "account_name": "阿里主号",
            "credential": "ali_rt_old",
        })

        def fake_post_anon(self_client, url, payload):
            return {
                "access_token": "ali_at_1",
                "refresh_token": "ali_rt_new",
                "resource_drive_id": "drv_res_1",
                "expires_in": 7200,
            }

        with patch.object(AliyunPanClient, "_post_anonymous", fake_post_anon):
            c = AccountPoolManager.get_instance().create_client_for_account(get_account_by_id(acc_id))

        self.assertEqual(c.refresh_token, "ali_rt_new")
        self.assertEqual(get_account_by_id(acc_id)["credential"], "ali_rt_new")

    # --- 容量自动刷新 ---
    def test_refresh_account_space_updates_db_and_ignores_zero_failure(self):
        acc_id = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "容量测试号",
            "credential": json.dumps({"refresh_token": "rt_sp"}),
            "total_space_bytes": 10 * 1024**3,
            "used_space_bytes": 0,
        })
        mgr = AccountPoolManager.get_instance()
        fake_client = MagicMock()
        fake_client.get_user_and_space_info.return_value = {
            "username": "UID:999",
            "total_space_bytes": 10 * 1024**3,
            "used_space_bytes": 6 * 1024**3,
            "vip_status": 0,
        }
        ok = mgr.refresh_account_space(acc_id, client=fake_client, async_mode=False)
        self.assertTrue(ok)
        updated = get_account_by_id(acc_id)
        self.assertEqual(updated["used_space_bytes"], 6 * 1024**3)
        self.assertEqual(updated["left_space_bytes"], 4 * 1024**3)

        # 若下次拉取失败返回 total=0，不得覆盖既有有效配额
        fake_client.get_user_and_space_info.return_value = {"username": "", "total_space_bytes": 0, "used_space_bytes": 0}
        ok2 = mgr.refresh_account_space(acc_id, client=fake_client, async_mode=False)
        self.assertFalse(ok2)
        self.assertEqual(get_account_by_id(acc_id)["used_space_bytes"], 6 * 1024**3)

    # --- P1 #7: system_config 缓存命中与写失效 ---
    def test_system_config_cache_hits_and_invalidates(self):
        self.assertTrue(syscfg_mod.set_config_value("cache_probe", {"v": 1}))
        with patch.object(syscfg_mod, "get_db_connection", side_effect=AssertionError("命中缓存不应再建 DB 连接")):
            self.assertEqual(json.loads(syscfg_mod.get_config_value("cache_probe")), {"v": 1})

        self.assertTrue(syscfg_mod.set_config_value("cache_probe", {"v": 2}))
        self.assertEqual(json.loads(syscfg_mod.get_config_value("cache_probe")), {"v": 2})

        self.assertTrue(syscfg_mod.delete_config_value("cache_probe"))
        self.assertIsNone(syscfg_mod.get_config_value("cache_probe"))

    # --- P2 #11: AES-256-GCM 凭证静态加密与老明文兼容 ---
    def test_credential_encryption_at_rest_and_plaintext_migration(self):
        enc = encrypt_credential("BDUSS=secret_cookie_123")
        self.assertTrue(enc.startswith(ENC_PREFIX))
        self.assertEqual(encrypt_credential(enc), enc, "加密操作应幂等")
        self.assertEqual(decrypt_credential(enc), "BDUSS=secret_cookie_123")
        self.assertEqual(decrypt_credential("legacy_plain_cookie"), "legacy_plain_cookie")

        # 通过 accounts.create_account 写入时数据库必须存密文、读取自动还明文
        acc_id = create_account({
            "cloud_name": "百度网盘",
            "account_name": "加密百度号",
            "credential": "BDUSS=real_secret; STOKEN=abc",
        })
        raw_stored = self._raw_credential(acc_id)
        self.assertTrue(is_encrypted_credential(raw_stored))
        self.assertNotIn("real_secret", raw_stored)
        self.assertEqual(get_account_by_id(acc_id)["credential"], "BDUSS=real_secret; STOKEN=abc")
        self.assertEqual(get_all_accounts()[0]["credential"], "BDUSS=real_secret; STOKEN=abc")

        # 模拟历史遗留明文行，验证 encrypt_plaintext_accounts 原地升级
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO cloud_accounts (cloud_name, account_name, credential) VALUES (?, ?, ?)",
                ("夸克网盘", "老明文号", "kps=legacy_plain"),
            )
            legacy_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(get_account_by_id(legacy_id)["credential"], "kps=legacy_plain")
        upgraded = encrypt_plaintext_accounts()
        self.assertEqual(upgraded, 1)
        self.assertTrue(is_encrypted_credential(self._raw_credential(legacy_id)))
        self.assertEqual(get_account_by_id(legacy_id)["credential"], "kps=legacy_plain")

    # --- P2 #9 & MCP 域名反代 ---
    def test_mcp_transport_security_allowed_hosts(self):
        self.assertIsNone(panrelay_mcp.build_transport_security(host="127.0.0.1"))
        sec = panrelay_mcp.build_transport_security(
            host="0.0.0.0",
            allowed_hosts_raw="pan.example.com, pan.example.com:*",
            allowed_origins_raw="https://pan.example.com",
        )
        self.assertIsNotNone(sec)
        self.assertTrue(sec.enable_dns_rebinding_protection)
        self.assertIn("pan.example.com", sec.allowed_hosts)
        self.assertIn("https://pan.example.com", sec.allowed_origins)

    def test_change_password_cookie_has_samesite_lax(self):
        from app import app
        from src.utils.auth_utils import create_jwt_token

        client = app.test_client()
        client.set_cookie("token", create_jwt_token())
        with patch("src.routes.auth_routes.change_admin_password", return_value=(True, "ok")), \
             patch("src.routes.auth_routes.insert_system_log") as mock_log:
            resp = client.post(
                "/admin/api/change-password",
                json={"old_password": "old", "new_password": "newpassword123", "confirm_password": "newpassword123"},
                headers={"X-Forwarded-For": "203.0.113.9"},
            )
        self.assertEqual(resp.status_code, 200)
        set_cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertTrue(mock_log.called)

    # --- 回归：后台替换新迅雷/阿里凭证绝不被进程内旧轮换缓存覆写 ---
    def test_xunlei_new_credential_not_overwritten_by_stale_rotation_cache(self):
        from src.db.accounts import update_account

        acc_id = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "迅雷主号回归",
            "credential": json.dumps({"refresh_token": "rt_old_0", "device_id": "dev_a"}),
        })

        # 1. 首次刷新成功并轮换为 rt_old_1，写入内存态
        class _RespRotate:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {"access_token": "at_1", "refresh_token": "rt_old_1", "expires_in": 7200}

        c1 = AccountPoolManager.get_instance().create_client_for_account(get_account_by_id(acc_id))
        with patch("src.clients.xunlei_client.requests.post", return_value=_RespRotate()):
            self.assertEqual(c1._get_access_token(), "at_1")
        self.assertEqual(xunlei_mod._XUNLEI_ACCOUNT_LATEST_RT.get(acc_id), "rt_old_1")

        # 2. 模拟 rt_old_1 过期后返回 HTTP 400（带真实迅雷错误体）
        xunlei_mod._XUNLEI_ACCESS_TOKEN_CACHE.clear()
        class _Resp400:
            status_code = 400
            text = '{"error":"invalid_grant","error_description":"refresh token expired"}'
            def raise_for_status(self): raise AssertionError("4xx 应在 raise_for_status 前解析报错体")
            def json(self):
                return {"error": "invalid_grant", "error_description": "refresh token expired"}

        c_fail = AccountPoolManager.get_instance().create_client_for_account(get_account_by_id(acc_id))
        with patch("src.clients.xunlei_client.requests.post", return_value=_Resp400()):
            self.assertEqual(c_fail._get_access_token(), "")
        self.assertIn("refresh token expired", c_fail.last_auth_error)
        self.assertNotIn(acc_id, xunlei_mod._XUNLEI_ACCOUNT_LATEST_RT)

        # 3. 即使内存中仍滞留旧轮换态（如未触发 400 时直接改凭证），新手机令牌也绝不被旧缓存覆盖
        xunlei_mod._XUNLEI_ACCOUNT_LATEST_RT[acc_id] = "rt_old_1"
        update_account(acc_id, {"credential": json.dumps({"refresh_token": "rt_mobile_fresh", "device_id": "dev_a"})})

        sent_rts = []
        class _RespFresh:
            status_code = 200
            def raise_for_status(self): return None
            def json(self):
                return {"access_token": "at_mobile_ok", "refresh_token": "rt_mobile_next", "expires_in": 7200}

        def capture_post(url, json=None, headers=None, timeout=20):
            sent_rts.append((json or {}).get("refresh_token"))
            return _RespFresh()

        c2 = AccountPoolManager.get_instance().create_client_for_account(get_account_by_id(acc_id))
        with patch("src.clients.xunlei_client.requests.post", side_effect=capture_post):
            self.assertEqual(c2._get_access_token(), "at_mobile_ok")
        self.assertEqual(sent_rts, ["rt_mobile_fresh"])
        self.assertEqual(json.loads(get_account_by_id(acc_id)["credential"])["refresh_token"], "rt_mobile_next")

    def test_xunlei_credential_takes_precedence_over_stale_extra_data(self):
        acc_id = create_account({
            "cloud_name": "迅雷网盘",
            "account_name": "extra_data 优先级回归",
            "credential": json.dumps({"refresh_token": "rt_from_credential", "device_id": "dev_new"}),
            "extra_data": json.dumps({"refresh_token": "rt_stale_extra", "user_id": "1613331152"}),
        })
        c = AccountPoolManager.get_instance().create_client_for_account(get_account_by_id(acc_id))
        self.assertEqual(c.refresh_token, "rt_from_credential")
        self.assertEqual(c.device_id, "dev_new")
        self.assertEqual(c.user_id, "1613331152")

    def test_xunlei_invalidate_account_cache_clears_memory(self):
        xunlei_mod._XUNLEI_ACCOUNT_LATEST_RT[99] = "rt_cached"
        xunlei_mod._XUNLEI_SUPERSEDED_RT[99] = {"rt_prev"}
        xunlei_mod._XUNLEI_ACCESS_TOKEN_CACHE["rt_cached"] = {"access_token": "at_x", "expires_at": time.time() + 3600}
        xunlei_mod.invalidate_xunlei_account_cache(99)
        self.assertNotIn(99, xunlei_mod._XUNLEI_ACCOUNT_LATEST_RT)
        self.assertNotIn(99, xunlei_mod._XUNLEI_SUPERSEDED_RT)
        self.assertNotIn("rt_cached", xunlei_mod._XUNLEI_ACCESS_TOKEN_CACHE)

    def test_aliyun_new_credential_not_overwritten_by_stale_rotation_cache(self):
        from src.db.accounts import update_account

        acc_id = create_account({
            "cloud_name": "阿里云盘",
            "account_name": "阿里新凭证覆盖回归",
            "credential": "ali_rt_0",
        })
        sent_rts = []

        def fake_post_anon(self_client, url, payload):
            sent_rts.append(payload.get("refresh_token"))
            rt_in = payload.get("refresh_token")
            return {
                "access_token": f"at_for_{rt_in}",
                "refresh_token": f"{rt_in}_next",
                "resource_drive_id": "drv_res_9",
                "expires_in": 7200,
            }

        with patch.object(AliyunPanClient, "_post_anonymous", fake_post_anon):
            AccountPoolManager.get_instance().create_client_for_account(get_account_by_id(acc_id))
            update_account(acc_id, {"credential": "ali_rt_brand_new"})
            c2 = AccountPoolManager.get_instance().create_client_for_account(get_account_by_id(acc_id))

        self.assertEqual(sent_rts, ["ali_rt_0", "ali_rt_brand_new"])
        self.assertEqual(c2.refresh_token, "ali_rt_brand_new_next")


if __name__ == "__main__":
    unittest.main()
