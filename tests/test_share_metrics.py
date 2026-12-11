"""分享链接转化数据（客户端抓取、数据库迁移/聚合、同步服务、路由与页面）单元测试。"""

import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import src.db.connection as conn_mod
import src.db.migrations as migrations
import src.services.share_metrics_service as metrics_svc
from src.clients.baidu_client import BaiduPanClient
from src.clients.base_client import BasePanClient
from src.clients.quark_client import QuarkPanClient
from src.clients.xunlei_client import XunleiPanClient
from src.db.share_metrics import (
    get_resource_metrics_history,
    get_share_metrics_summary,
    save_resource_metrics_batch,
)


class _DummyClient(BasePanClient):
    def store(self, share_url, to_dir="/"):
        return None, None, None

    def del_file(self, file_ids):
        return True


class TestShareMetricsClients(unittest.TestCase):
    """网盘客户端 list_share_metrics 解析测试（纯 Mock，无外网请求）。"""

    def test_base_client_default_returns_empty(self):
        client = _DummyClient()
        self.assertEqual(client.list_share_metrics(), [])

    def test_baidu_list_share_metrics_parses_counts_and_pagination(self):
        with patch.object(BaiduPanClient, "_get_bdstoken", return_value="dummy_token"):
            client = BaiduPanClient(credential="BDUSS=test; STOKEN=test")
        page1 = {
            "errno": 0,
            "list": [
                {
                    "shorturl": "1DBFqWo6mfbMUXYTkWuleEA",
                    "shortlink": "https://pan.baidu.com/s/1DBFqWo6mfbMUXYTkWuleEA",
                    "typicalPath": "/短剧/测试剧A",
                    "vCnt": 42,
                    "tCnt": 9,
                    "dCnt": 3,
                    "status": 0,
                },
                {
                    "shorturl": "1ExpiredKey1234567890",
                    "typicalPath": "/短剧/已过期",
                    "vCnt": -1,
                    "tCnt": "5",
                    "dCnt": None,
                    "status": 1,
                },
            ],
        }
        with patch.object(client, "_request", return_value=page1) as mock_req:
            items = client.list_share_metrics(limit=10)

        mock_req.assert_called_once()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["share_key"], "1DBFqWo6mfbMUXYTkWuleEA")
        self.assertEqual(items[0]["view_count"], 42)
        self.assertEqual(items[0]["save_count"], 9)
        self.assertEqual(items[0]["download_count"], 3)
        self.assertEqual(items[0]["status"], "ok")

        # 负数计数应转为 None，状态非 0 映射为 expired
        self.assertIsNone(items[1]["view_count"])
        self.assertEqual(items[1]["save_count"], 5)
        self.assertIsNone(items[1]["download_count"])
        self.assertEqual(items[1]["status"], "expired")

    def test_xunlei_list_share_metrics_maps_negative_restore_to_none(self):
        client = XunleiPanClient(credential={"refresh_token": "rt_dummy"})
        page1 = {
            "data": [
                {
                    "share_id": "VP8YwdOWzo0F8OeVRuxRQPJbA1",
                    "share_url": "https://pan.xunlei.com/s/VP8YwdOWzo0F8OeVRuxRQPJbA1",
                    "title": "测试剧A",
                    "view_count": "18",
                    "restore_count": "-2",
                    "share_status": "OK",
                }
            ],
            "next_page_token": "tok_p2",
        }
        page2 = {
            "data": [
                {
                    "share_id": "VPDeleted000000000000000A1",
                    "title": "失效分享",
                    "view_count": "0",
                    "restore_count": "4",
                    "share_status": "DELETED",
                }
            ],
            "next_page_token": "",
        }
        with patch.object(client, "_request_pan", side_effect=[page1, page2]) as mock_req:
            items = client.list_share_metrics(limit=10)

        self.assertEqual(mock_req.call_count, 2)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["share_key"], "VP8YwdOWzo0F8OeVRuxRQPJbA1")
        self.assertEqual(items[0]["view_count"], 18)
        self.assertIsNone(items[0]["save_count"], "迅雷 restore_count=-2 必须保留为 None，不能记作 0")
        self.assertIsNone(items[0]["download_count"])
        self.assertEqual(items[0]["status"], "ok")

        self.assertEqual(items[1]["save_count"], 4)
        self.assertEqual(items[1]["status"], "deleted")

    def test_quark_list_share_metrics_fallbacks_visit_user_count(self):
        client = QuarkPanClient(credential="kps=test")
        resp = {
            "code": 0,
            "data": {
                "list": [
                    {
                        "pwd_id": "abc123456789",
                        "share_url": "https://pan.quark.cn/s/abc123456789",
                        "title": "夸克剧集",
                        "click_pv": -1,
                        "visit_user_count": 27,
                        "save_pv": 11,
                        "download_pv": 2,
                        "status": 1,
                    },
                    {
                        "pwd_id": "xyz987654321",
                        "title": "夸克正常PV",
                        "click_pv": 65,
                        "visit_user_count": 40,
                        "save_pv": 15,
                        "download_pv": 0,
                        "status": 2,
                    },
                ]
            },
        }
        with patch.object(client, "_request", return_value=resp):
            items = client.list_share_metrics(limit=10)

        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["view_count"], 27)
        self.assertEqual(items[0]["save_count"], 11)
        self.assertEqual(items[0]["download_count"], 2)
        self.assertEqual(items[0]["status"], "ok")

        self.assertEqual(items[1]["view_count"], 65)
        self.assertEqual(items[1]["status"], "expired")


class TestShareMetricsDbAndService(unittest.TestCase):
    """数据库 v3 迁移、聚合统计、增量计算与同步服务隔离测试。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_metrics_")
        self.db_path = os.path.join(self.tmpdir, "pan_relay.db")
        self.db_patcher = patch("src.db.connection.SQLITE_DB_PATH", self.db_path)
        self.seed_patcher = patch(
            "src.services.system_config_service.init_default_search_sources", lambda: None
        )
        self.db_patcher.start()
        self.seed_patcher.start()
        conn_mod._db_initialized = False
        conn_mod.init_sqlite_db()
        metrics_svc._last_sync_ts = 0.0

    def tearDown(self):
        metrics_svc._last_sync_ts = 0.0
        self.seed_patcher.stop()
        self.db_patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _exec(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _insert_resource(self, name, share_link, cloud_name, account_id=None):
        return self._exec(
            "INSERT INTO resources (name, share_link, cloud_name, account_id) VALUES (?, ?, ?, ?)",
            (name, share_link, cloud_name, account_id),
        )

    def test_v3_schema_columns_and_snapshot_table_exist(self):
        cols = {row[1] for row in self._query("PRAGMA table_info(resources);")}
        self.assertTrue({"view_count", "save_count", "download_count", "metrics_updated_at"} <= cols)
        tables = {row[0] for row in self._query("SELECT name FROM sqlite_master WHERE type='table';")}
        self.assertIn("share_metrics_snapshots", tables)
        ver = self._query("PRAGMA user_version;")[0][0]
        self.assertEqual(ver, migrations.LATEST_VERSION)

    def test_summary_excludes_unsupported_save_cloud_from_rate_denominator(self):
        # 百度支持转存数：100 浏览 / 20 转存（转存率 20.0%）
        r_baidu = self._insert_resource(
            "测试百度资源", "https://pan.baidu.com/s/1BaiduKey00001?pwd=abcd", "百度网盘", account_id=2
        )
        # 迅雷不公开转存数：50 浏览 / None 转存（不得混入总转存率分母）
        r_xunlei = self._insert_resource(
            "测试迅雷资源", "https://pan.xunlei.com/s/VPXunleiKey01?pwd=efgh", "迅雷网盘", account_id=4
        )

        now = datetime.now()
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d 12:00:00")
        today_early = now.strftime("%Y-%m-%d 00:05:00")
        today_now = now.strftime("%Y-%m-%d %H:%M:%S")
        expired_old = (now - timedelta(days=100)).strftime("%Y-%m-%d 00:00:00")

        # 写入过期快照（>90天），验证后续批量写入时会被自动清理
        self._exec(
            """
            INSERT INTO share_metrics_snapshots
            (resource_id, account_id, cloud_name, view_count, save_count, download_count, captured_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (r_baidu, 2, "百度网盘", 1, 0, 0, expired_old),
        )

        # 昨日基线快照
        save_resource_metrics_batch(
            [
                {
                    "resource_id": r_baidu,
                    "account_id": 2,
                    "cloud_name": "百度网盘",
                    "view_count": 60,
                    "save_count": 10,
                    "download_count": 2,
                },
                {
                    "resource_id": r_xunlei,
                    "account_id": 4,
                    "cloud_name": "迅雷网盘",
                    "view_count": 30,
                    "save_count": None,
                    "download_count": None,
                },
            ],
            captured_at=yesterday,
        )

        # 今日两次快照
        save_resource_metrics_batch(
            [
                {
                    "resource_id": r_baidu,
                    "account_id": 2,
                    "cloud_name": "百度网盘",
                    "view_count": 80,
                    "save_count": 15,
                    "download_count": 3,
                }
            ],
            captured_at=today_early,
        )
        save_resource_metrics_batch(
            [
                {
                    "resource_id": r_baidu,
                    "account_id": 2,
                    "cloud_name": "百度网盘",
                    "view_count": 100,
                    "save_count": 20,
                    "download_count": 5,
                },
                {
                    "resource_id": r_xunlei,
                    "account_id": 4,
                    "cloud_name": "迅雷网盘",
                    "view_count": 50,
                    "save_count": None,
                    "download_count": None,
                },
            ],
            captured_at=today_now,
        )

        # 验证过期快照已被清理
        old_left = self._query(
            "SELECT COUNT(*) FROM share_metrics_snapshots WHERE captured_at = ?", (expired_old,)
        )[0][0]
        self.assertEqual(old_left, 0)

        summary = get_share_metrics_summary(days=7, top_limit=5)
        self.assertEqual(summary["tracked_count"], 2)
        self.assertEqual(summary["total_views"], 150)
        self.assertEqual(summary["total_saves"], 20)
        self.assertEqual(summary["total_downloads"], 5)
        # 严格校验转存率分母仅包含有转存数的百度 100 浏览，而非 150
        self.assertEqual(summary["save_rate_views_base"], 100)
        self.assertEqual(summary["save_rate"], 20.0)

        # 今日增量：相对昨日基线，百度 +40 浏览 / +10 转存，迅雷 +20 浏览 / 无转存
        self.assertEqual(summary["today_views_delta"], 60)
        self.assertEqual(summary["today_saves_delta"], 10)

        # 分网盘明细
        by_cloud = {item["cloud_name"]: item for item in summary["cloud_breakdown"]}
        self.assertEqual(by_cloud["百度网盘"]["total_views"], 100)
        self.assertEqual(by_cloud["百度网盘"]["total_saves"], 20)
        self.assertEqual(by_cloud["百度网盘"]["save_rate"], 20.0)
        self.assertEqual(by_cloud["迅雷网盘"]["total_views"], 50)
        self.assertIsNone(by_cloud["迅雷网盘"]["total_saves"])
        self.assertIsNone(by_cloud["迅雷网盘"]["save_rate"])

        # Top 排行：有转存数的百度排在前面
        self.assertEqual(summary["top_resources"][0]["id"], r_baidu)
        self.assertEqual(summary["top_resources"][1]["id"], r_xunlei)

        # 单资源历史趋势按时间正序返回
        detail = get_resource_metrics_history(r_baidu)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["resource"]["save_rate"], 20.0)
        self.assertEqual(len(detail["snapshots"]), 3)
        self.assertEqual([s["view_count"] for s in detail["snapshots"]], [60, 80, 100])

    def test_sync_share_metrics_matches_baidu_prefix_legacy_and_debounce(self):
        # 1) 百度老记录未填 account_id，且链接带前导 '1'，客户端返回不带 '1' 的 shorturl
        r_baidu_legacy = self._insert_resource(
            "老百度剧", "https://pan.baidu.com/s/1LegacyShortKey123?pwd=aaaa", "百度网盘", account_id=None
        )
        # 2) 迅雷绑定 account_id=4
        r_xunlei = self._insert_resource(
            "新迅雷剧", "https://pan.xunlei.com/s/VPNewXunleiKey99?pwd=bbbb", "迅雷网盘", account_id=4
        )

        mock_accounts = [
            {"id": 2, "cloud_name": "百度网盘", "is_active": 1, "is_valid": 1},
            {"id": 4, "cloud_name": "迅雷网盘", "is_active": 1, "is_valid": 1},
            {"id": 3, "cloud_name": "阿里云盘", "is_active": 1, "is_valid": 1},  # 不在白名单中，应跳过
        ]

        baidu_client = MagicMock()
        baidu_client.list_share_metrics.return_value = [
            {
                "share_key": "LegacyShortKey123",  # 故意省略前导 1，验证双键兼容
                "view_count": 33,
                "save_count": 7,
                "download_count": 1,
            }
        ]
        xunlei_client = MagicMock()
        xunlei_client.list_share_metrics.return_value = [
            {
                "share_key": "VPNewXunleiKey99",
                "view_count": 12,
                "save_count": None,
                "download_count": None,
            }
        ]

        mock_pool = MagicMock()
        mock_pool.create_client_for_account.side_effect = lambda acc: (
            baidu_client if acc["id"] == 2 else xunlei_client
        )

        with patch.object(metrics_svc, "get_all_accounts", return_value=mock_accounts), \
             patch.object(metrics_svc.AccountPoolManager, "get_instance", return_value=mock_pool):
            res = metrics_svc.sync_share_metrics(force=True)

            self.assertFalse(res["skipped"])
            self.assertEqual(res["accounts_checked"], 2)
            self.assertEqual(res["fetched_records"], 2)
            self.assertEqual(res["matched_resources"], 2)
            self.assertEqual(res["updated_resources"], 2)
            self.assertEqual(res["errors"], [])

            # 验证老资源的 account_id 已被自动回填为 2
            row = self._query(
                "SELECT account_id, view_count, save_count, download_count FROM resources WHERE id = ?",
                (r_baidu_legacy,),
            )[0]
            self.assertEqual(row, (2, 33, 7, 1))

            row_xl = self._query(
                "SELECT view_count, save_count FROM resources WHERE id = ?",
                (r_xunlei,),
            )[0]
            self.assertEqual(row_xl, (12, None))

            # 15 秒防抖测试：非 force 立即重调应返回 skipped=True
            res_debounced = metrics_svc.sync_share_metrics(force=False)
            self.assertTrue(res_debounced["skipped"])


class TestShareMetricsRoutesAndUi(unittest.TestCase):
    """后台与开放 API 路由以及页面渲染测试（含去业务耦合检查）。"""

    def setUp(self):
        from app import app
        from src.services.system_config_service import (
            save_api_mode_config,
            save_public_search_api_config,
        )
        from src.utils.auth_utils import create_jwt_token

        self.app = app
        self.client = app.test_client()
        self.token = create_jwt_token()
        self._save_api_mode_config = save_api_mode_config
        self._save_public_search_api_config = save_public_search_api_config
        save_public_search_api_config(True)
        save_api_mode_config(api_only=False, enable_frontend=True, search_scope="all", transfer_api_key="")

    def tearDown(self):
        self._save_api_mode_config(api_only=False, enable_frontend=True, search_scope="all", transfer_api_key="")
        self._save_public_search_api_config(True)

    def test_admin_metrics_endpoints_require_auth(self):
        self.assertEqual(self.client.post("/admin/api/resources/sync-metrics").status_code, 401)
        self.assertEqual(self.client.get("/admin/api/metrics/summary").status_code, 401)
        self.assertEqual(self.client.get("/admin/api/resources/999999/metrics").status_code, 401)

    @patch("src.services.share_metrics_service.sync_share_metrics")
    def test_admin_sync_and_summary_and_sort_routes(self, mock_sync):
        mock_sync.return_value = {
            "skipped": False,
            "accounts_checked": 2,
            "fetched_records": 10,
            "matched_resources": 3,
            "updated_resources": 3,
            "duration_ms": 120,
            "errors": [],
        }
        self.client.set_cookie("token", self.token)

        resp = self.client.post("/admin/api/resources/sync-metrics", json={"force": True})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["data"]["updated_resources"], 3)
        mock_sync.assert_called_once_with(account_id=None, limit_per_account=200, force=True)

        resp_sum = self.client.get("/admin/api/metrics/summary?days=7&limit=8")
        self.assertEqual(resp_sum.status_code, 200)
        sum_body = resp_sum.get_json()
        self.assertTrue(sum_body["success"])
        self.assertIn("total_views", sum_body["data"])
        self.assertIn("cloud_breakdown", sum_body["data"])

        # 按 view_count 排序可用
        resp_sort = self.client.get("/admin/api/resources?sort_by=view_count&order=desc")
        self.assertEqual(resp_sort.status_code, 200)
        self.assertTrue(resp_sort.get_json()["success"])

        # 不存在的资源返回 404
        resp_404 = self.client.get("/admin/api/resources/999999/metrics")
        self.assertEqual(resp_404.status_code, 404)

    def test_api_v1_metrics_security_and_response(self):
        resp_ok = self.client.get("/api/v1/metrics?days=7&limit=5")
        self.assertEqual(resp_ok.status_code, 200)
        data = resp_ok.get_json()
        self.assertTrue(data["success"])
        self.assertIn("total_views", data["data"])

        # 关闭公开 API 后应返回 403
        self._save_public_search_api_config(False)
        resp_off = self.client.get("/api/v1/metrics")
        self.assertEqual(resp_off.status_code, 403)
        self._save_public_search_api_config(True)

        # 配置 API Key 后缺少密钥应返回 401，带正确密钥返回 200
        self._save_api_mode_config(
            api_only=False, enable_frontend=True, search_scope="all", transfer_api_key="key-metrics-1"
        )
        self.assertEqual(self.client.get("/api/v1/metrics").status_code, 401)
        resp_authed = self.client.get("/api/v1/metrics", headers={"X-API-Key": "key-metrics-1"})
        self.assertEqual(resp_authed.status_code, 200)

    def test_dashboard_and_resources_pages_render_generic_conversion_ui(self):
        self.client.set_cookie("token", self.token)

        dash_resp = self.client.get("/admin/dashboard")
        self.assertEqual(dash_resp.status_code, 200)
        dash_html = dash_resp.get_data(as_text=True)
        self.assertIn("分享转化概览", dash_html)
        self.assertIn("分享转化排行", dash_html)
        self.assertNotIn("虎推", dash_html, "Pan-Relay 保持通用网盘定位，不应包含第三方平台文案")

        res_resp = self.client.get("/admin/resources")
        self.assertEqual(res_resp.status_code, 200)
        res_html = res_resp.get_data(as_text=True)
        self.assertIn("同步转化", res_html)
        self.assertIn("分享总浏览", res_html)
        self.assertIn("resourceMetricsModal", res_html)
        self.assertNotIn("虎推", res_html)


if __name__ == "__main__":
    unittest.main()
