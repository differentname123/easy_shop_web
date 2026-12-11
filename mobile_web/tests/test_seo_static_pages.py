# -*- coding: utf-8 -*-
"""纯静态 SEO 指南页、常青分类导航页、Sitemap 与主动推送脚本单元测试。"""
from __future__ import annotations

import sys
import unittest
import urllib.parse
from pathlib import Path

from fastapi.testclient import TestClient

MOBILE_WEB_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = MOBILE_WEB_DIR / "scripts"
if str(MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(MOBILE_WEB_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from main import app  # noqa: E402
import push_seo_urls  # noqa: E402


class SeoStaticPagesTests(unittest.TestCase):
    def test_all_sitemap_urls_and_static_routes_serve_cleanly(self):
        client = TestClient(app)

        sm = client.get("/sitemap.xml")
        self.assertEqual(sm.status_code, 200)

        urls = push_seo_urls.load_urls_from_sitemap(push_seo_urls.DEFAULT_SITEMAP)
        self.assertEqual(len(urls), 16)
        self.assertIn("https://www.shop.easyeverything.cn/", urls)
        self.assertIn("https://www.shop.easyeverything.cn/deals/chouzhi.html", urls)
        self.assertIn("https://www.shop.easyeverything.cn/guide/pdd-duorentuan.html", urls)

        css_resp = client.get("/guide/guide.css")
        self.assertEqual(css_resp.status_code, 200)

        for full_url in urls:
            path = urllib.parse.urlparse(full_url).path or "/"
            resp = client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            body = resp.text
            self.assertIn("好价商品", body, path)
            self.assertIn("蜀ICP备2026073570号-1", body, path)
            self.assertIn('property="og:image"', body, path)
            self.assertNotIn("http://", body, f"{path} should not contain insecure http:// URLs")
            if path.startswith("/deals/") and path != "/deals/":
                self.assertIn("/?q=", body, f"{path} should route directly to main search")
                self.assertIn("?tab=user", body, f"{path} should expose coupon lookup entry")
                self.assertNotIn("/detail?item=", body, f"{path} must stay 0-DB decoupled")

        for head_path in ("/", "/group_help", "/detail", "/health"):
            self.assertEqual(client.head(head_path).status_code, 200, head_path)

        detail_html = (MOBILE_WEB_DIR / "static" / "detail.html").read_text(encoding="utf-8")
        self.assertIn('property="og:image"', detail_html)
        self.assertIn('name="description"', detail_html)

        for bad_path in (
            "/guide/../index.html",
            "/deals/../index.html",
            "/guide/not_exists.html",
            "/deals/not_exists.html",
        ):
            self.assertEqual(client.get(bad_path).status_code, 404, bad_path)

    def test_unit_price_guide_has_no_backend_injection_markers(self):
        unit_guide = (MOBILE_WEB_DIR / "static" / "guide" / "unit-price-guide.html").read_text(encoding="utf-8")
        self.assertNotIn("LIVE_BENCHMARKS_START", unit_guide)
        self.assertNotIn("LIVE_BENCHMARKS_END", unit_guide)
        self.assertIn("/deals/chouzhi.html", unit_guide)

    def test_push_seo_urls_dry_run_reads_all_16_sitemap_urls(self):
        urls = push_seo_urls.load_urls_from_sitemap(push_seo_urls.DEFAULT_SITEMAP)
        self.assertEqual(len(urls), 16)
        baidu_dry = push_seo_urls.push_baidu(urls, "tok", dry_run=True, limit=10, offset=0)
        self.assertIn("site=https://www.shop.easyeverything.cn&token=tok", baidu_dry["endpoint"])
        self.assertNotIn("https%3A%2F%2F", baidu_dry["endpoint"])
        baidu_tail = push_seo_urls.push_baidu(urls, "tok", dry_run=True, limit=10, offset=10)
        self.assertEqual(baidu_tail["count"], 6)
        rc = push_seo_urls.main(["--dry-run", "--engine", "all"])
        self.assertEqual(rc, 0)
        skipped_sm = push_seo_urls.push_shenma(urls, "", dry_run=False)
        self.assertTrue(skipped_sm["skipped"])


if __name__ == "__main__":
    unittest.main()
