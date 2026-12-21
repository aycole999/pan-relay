"""前台 Web 社群引流二维码（持久化上传、魔数安全校验、旧图清理、REST API v1 与三套主题渲染）测试。"""

import io
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import src.db.connection as conn_mod
from src.db.api_tokens import create_api_token
from src.db.resources import insert_resource
from src.services.system_config_service import (
    get_community_qr_config,
    get_community_qr_dir,
    save_community_qr_config,
    save_community_qr_upload,
    save_frontend_seo_config,
)
from src.services.theme_service import switch_theme

# 最小合法 1x1 PNG 魔数载荷
VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _DummyUpload:
    def __init__(self, filename: str, content: bytes):
        self.filename = filename
        self.stream = io.BytesIO(content)


class TestCommunityQrFrontend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pan_relay_cqr_")
        self.db_path = os.path.join(self.tmpdir, "pan_relay.db")
        self.db_patcher = patch("src.db.connection.SQLITE_DB_PATH", self.db_path)
        self.seed_patcher = patch("src.services.system_config_service.init_default_search_sources", lambda: None)
        self.db_patcher.start()
        self.seed_patcher.start()
        conn_mod._db_initialized = False
        conn_mod.init_sqlite_db()

        import app as app_mod
        self.app = app_mod.app
        self.client = self.app.test_client()
        self.search_token = create_api_token("ro-search", ["search"])["token"]
        self.admin_token = create_api_token("full-admin", ["search", "transfer", "metrics", "admin"])["token"]
        self.admin_headers = {"Authorization": f"Bearer {self.admin_token}"}

    def tearDown(self):
        self.seed_patcher.stop()
        self.db_patcher.stop()
        conn_mod._db_initialized = False
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_upload_magic_validation_persistence_and_orphan_cleanup(self):
        # 1) 默认关闭时，首页不输出悬浮组件
        cfg0 = get_community_qr_config()
        self.assertFalse(cfg0["enabled"])
        self.assertFalse(cfg0["is_visible"])
        home0 = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("ayCommunityQrFab", home0)

        # 2) 安全拦截：伪装 .png 的 HTML/JS、非法扩展名、超限文件
        with self.assertRaises(ValueError):
            save_community_qr_upload(_DummyUpload("fake.png", b"<script>alert(1)</script>"), slot="primary")
        with self.assertRaises(ValueError):
            save_community_qr_upload(_DummyUpload("evil.svg", b"<svg></svg>"), slot="primary")
        with patch("src.services.system_config_service.MAX_COMMUNITY_QR_BYTES", 20):
            with self.assertRaises(ValueError):
                save_community_qr_upload(_DummyUpload("big.png", VALID_PNG_BYTES), slot="primary")

        # 3) 上传合法 PNG 至持久化 data/community_qr/ 目录，公开只读路由可正常读取且防路径穿越
        up1 = save_community_qr_upload(_DummyUpload("group1.png", VALID_PNG_BYTES), slot="primary")
        url1 = up1["url"]
        self.assertTrue(url1.startswith("/media/community-qr/qr_primary_"))
        fname1 = url1.split("/")[-1]
        disk_path1 = os.path.join(get_community_qr_dir(), fname1)
        self.assertTrue(os.path.isfile(disk_path1))

        with self.client.get(url1) as resp_media:
            self.assertEqual(resp_media.status_code, 200)
            self.assertEqual(resp_media.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp_media.data, VALID_PNG_BYTES)

        self.assertEqual(self.client.get("/media/community-qr/../pan_relay.db").status_code, 404)
        self.assertEqual(self.client.get("/media/community-qr/not_exists.png").status_code, 404)

        # 4) 替换主二维码后，旧图自动清理
        up2 = save_community_qr_upload(_DummyUpload("group2.png", VALID_PNG_BYTES), slot="primary")
        url2 = up2["url"]
        self.assertNotEqual(url1, url2)
        self.assertFalse(os.path.exists(disk_path1), "被替换的旧二维码文件应自动清理")

        # 5) 上传副二维码后自动标记 is_dual_qr=True
        up_sec = save_community_qr_upload(_DummyUpload("backup.png", VALID_PNG_BYTES), slot="secondary")
        self.assertTrue(up_sec["config"]["is_dual_qr"])

        # 清空副二维码时清理副图文件
        sec_fname = up_sec["url"].split("/")[-1]
        sec_disk = os.path.join(get_community_qr_dir(), sec_fname)
        self.assertTrue(os.path.isfile(sec_disk))
        cleared = save_community_qr_config({"secondary_qr_url": ""})
        self.assertFalse(cleared["is_dual_qr"])
        self.assertFalse(os.path.exists(sec_disk))

    def test_api_v1_auth_xss_and_all_three_themes_rendering(self):
        # 1) REST API v1 鉴权与 URL 注入拦截
        self.assertEqual(self.client.get("/api/v1/community-qr-config").status_code, 401)
        self.assertEqual(
            self.client.put(
                "/api/v1/community-qr-config",
                headers={"Authorization": f"Bearer {self.search_token}"},
                json={"enabled": True},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                "/api/v1/community-qr-config",
                headers=self.admin_headers,
                json={"primary_qr_url": "javascript:alert(1)"},
            ).status_code,
            400,
        )

        # 2) 上传双码并开启展示，同时写入微信号与含尖括号测试文案验证 Jinja 转义
        up_p = save_community_qr_upload(_DummyUpload("p.png", VALID_PNG_BYTES), slot="primary")
        up_s = save_community_qr_upload(_DummyUpload("s.png", VALID_PNG_BYTES), slot="secondary")
        r_put = self.client.put(
            "/api/v1/community-qr-config",
            headers=self.admin_headers,
            json={
                "enabled": True,
                "button_text": "加入资源群",
                "title": "AY社群<script>bad</script>",
                "description": "每日上新补链",
                "contact_label": "微信号",
                "contact_value": "AY_helper_888",
                "show_floating": True,
                "show_in_detail": True,
                "show_in_request": True,
            },
        )
        self.assertEqual(r_put.status_code, 200)
        cfg = r_put.get_json()["data"]
        self.assertTrue(cfg["is_visible"])
        self.assertTrue(cfg["is_dual_qr"])

        # 开启资源详情页 SEO 并插入一条公开资源用于测试三套主题详情页
        save_frontend_seo_config({"detail": {"enabled": True}})
        res_id = insert_resource({
            "file_id": "/Pan-Relay分享/测试资源",
            "name": "测试剧集4K",
            "share_link": "https://pan.baidu.com/s/1DemoDetail?pwd=abcd",
            "cloud_name": "百度网盘",
            "origin_type": "manual",
            "is_replaced": 0,
        })

        for theme_id in ("aurora", "cinema", "classic"):
            self.assertTrue(switch_theme(theme_id))
            home_html = self.client.get("/").get_data(as_text=True)
            self.assertIn("ayCommunityQrFab", home_html, f"{theme_id} 首页应渲染悬浮入口")
            self.assertIn("ay-cqr-modal is-dual", home_html, f"{theme_id} 首页双码应启用 is-dual")
            self.assertIn(up_p["url"], home_html)
            self.assertIn(up_s["url"], home_html)
            self.assertIn("AY_helper_888", home_html)
            self.assertNotIn("<script>bad</script>", home_html, "文案必须严格 HTML 转义")
            self.assertIn("ay-cqr-req-tip", home_html, f"{theme_id} 求片弹窗应渲染加群引导条")

            detail_html = self.client.get(f"/r/{res_id}").get_data(as_text=True)
            self.assertIn("ay-cqr-inline-banner", detail_html, f"{theme_id} 详情页应渲染底部补链引导条")
            self.assertIn("ayCommunityQrModal", detail_html, f"{theme_id} 详情页应渲染弹窗组件")

        # 3) 关闭 show_floating 后仅隐藏悬浮按钮，详情页与弹窗依然可用
        save_community_qr_config({"show_floating": False})
        detail_no_fab = self.client.get(f"/r/{res_id}").get_data(as_text=True)
        self.assertNotIn('id="ayCommunityQrFab"', detail_no_fab)
        self.assertIn("ay-cqr-inline-banner", detail_no_fab)
        self.assertIn("ayCommunityQrModal", detail_no_fab)


if __name__ == "__main__":
    unittest.main()
