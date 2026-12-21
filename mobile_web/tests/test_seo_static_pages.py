# -*- coding: utf-8 -*-
"""列表驱动动态 SSR 页面、/group_help 折叠文本速览、纯只读防副作用、Nginx 契约与推送脚本单元测试。"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch
import urllib.parse
import xml.etree.ElementTree as ET

os.environ.setdefault("MOBILE_WEB_OFFLINE_MODE", "1")

MOBILE_WEB_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = MOBILE_WEB_DIR / "scripts"
if str(MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(MOBILE_WEB_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from tests.offline_support import install_offline_environment  # noqa: E402

install_offline_environment()

from fastapi.testclient import TestClient  # noqa: E402

from main import app  # noqa: E402
import push_seo_urls  # noqa: E402
from services import seo_ssr  # noqa: E402

FORBIDDEN_WORDS_RE = re.compile(
    r"全网最低|闭眼入|抄底福利|超值严选|精选好价|底价雷达|神车|发车|上车|"
    r"返现|返利|提现|余额|佣金|推手|折合到手|采集"
)

LEGACY_DEAL_SLUGS = (
    "chouzhi",
    "chunniunai",
    "xiyiye",
    "juanzhi",
    "shicezhi",
    "dami",
    "shiyongyou",
    "yinyongshui",
)
BRAND_DEAL_SLUGS = ("weida", "qingfeng", "telunsu", "jindian", "lanyueliang")
NON_BOX_SLUGS = (
    "xiyiningzhu",
    "lajidai",
    "xilianjin",
    "xijiejing",
    "xifashui",
    "weishengjin",
    "zhiniaoku",
    "yagao",
    "maoliang",
    "lanyueliang",
)


def _sample_products(keyword: str, count: int = 8):
    plats = [("taobao", "淘宝"), ("jd", "京东"), ("pdd", "拼多多")]
    rows = []
    for i in range(count):
        p_code, p_name = plats[i % len(plats)]
        xss_suffix = " <script>alert(1)</script>" if i == 0 else ""
        rows.append(
            {
                "platform": p_code,
                "platform_name": p_name,
                "name": f"{keyword}测试规格款{i + 1}（划算实惠装）{xss_suffix}",
                "price": round(9.9 + i * 3.5, 2),
                "original_price": round(19.9 + i * 3.5, 2),
                "coupon_amount": 10.0 if i % 2 == 0 else 0.0,
                "highlight_badge": f"隐藏券减10元 · 实算单价款{i + 1}" if i % 2 == 0 else "",
                "mall_name": f"官方旗舰店{i + 1}",
            }
        )
    return rows


def _sample_groups(count: int = 15):
    now_ts = 1797100000
    return [
        {
            "group_order_id": f"tok_sample_{i + 1:02d}",
            "goods_name": f"拼多多百亿补贴多人团测试商品{i + 1}",
            "group_price": round(6.5 + i * 1.2, 2),
            "remain_people": (i % 2) + 1,
            "created_at": now_ts - i * 60,
        }
        for i in range(count)
    ]


class SeoSsrAndRoutingTests(unittest.TestCase):
    def setUp(self):
        seo_ssr.clear_seo_ssr_caches()

    def tearDown(self):
        seo_ssr.clear_seo_ssr_caches()

    def test_topics_registry_has_24_curated_entries_without_gibberish(self):
        topics = seo_ssr.list_topics()
        self.assertEqual(len(topics), 24)
        by_slug = {t.slug: t for t in topics}
        self.assertEqual(len(by_slug), 24)

        for slug in LEGACY_DEAL_SLUGS + BRAND_DEAL_SLUGS:
            self.assertIn(slug, by_slug)

        for t in topics:
            self.assertRegex(t.slug, r"^[a-z0-9][a-z0-9_-]{0,60}$")
            self.assertIn(t.group, seo_ssr.GROUP_ORDER)
            self.assertTrue(t.keyword)
            self.assertTrue(t.unit_hint)
            self.assertTrue(t.custom_tip)
            self.assertTrue(t.sub_terms)
            self.assertFalse(FORBIDDEN_WORDS_RE.search(t.custom_tip), t.slug)

        for slug in NON_BOX_SLUGS:
            joined = " ".join(by_slug[slug].sub_terms)
            self.assertNotIn("整箱", joined, slug)

    def test_sitemap_deals_index_guides_and_404_routes(self):
        client = TestClient(app)

        for method in ("get", "head"):
            sm = getattr(client, method)("/sitemap.xml")
            self.assertEqual(sm.status_code, 200)
            self.assertIn("application/xml", sm.headers.get("content-type", ""))
        sm_get = client.get("/sitemap.xml")
        root = ET.fromstring(sm_get.text)
        locs = [el.text.strip() for el in root.iter() if el.tag.endswith("loc") and el.text]
        self.assertEqual(len(locs), 36)
        self.assertEqual(len(set(locs)), 36)
        self.assertIn("https://www.shop.easyeverything.cn/", locs)
        self.assertIn("https://www.shop.easyeverything.cn/group_help", locs)
        self.assertIn("https://www.shop.easyeverything.cn/deals/", locs)
        self.assertIn("https://www.shop.easyeverything.cn/deals/chouzhi.html", locs)
        self.assertIn("https://www.shop.easyeverything.cn/deals/weida.html", locs)
        self.assertIn("https://www.shop.easyeverything.cn/guide/pdd-duorentuan.html", locs)
        for calc_slug in (
            "chouzhi-jisuanqi.html",
            "niunai-jisuanqi.html",
            "xiyiye-jisuanqi.html",
            "zhiniaoku-jisuanqi.html",
        ):
            self.assertIn(f"https://www.shop.easyeverything.cn/guide/{calc_slug}", locs)

        for path in (
            "/deals",
            "/deals/",
            "/deals/chouzhi.html",
            "/deals/telunsu.html",
            "/guide/unit-price-guide.html",
            "/guide/chouzhi-jisuanqi.html",
            "/guide/niunai-jisuanqi.html",
            "/guide/xiyiye-jisuanqi.html",
            "/guide/zhiniaoku-jisuanqi.html",
            "/group_help",
        ):
            self.assertEqual(client.get(path).status_code, 200, f"GET {path}")
            self.assertEqual(client.head(path).status_code, 200, f"HEAD {path}")
            self.assertIn("utf-8", client.get(path).headers.get("content-type", "").lower())

        deals_idx = client.get("/deals/").text
        self.assertIn("好价商品", deals_idx)
        self.assertIn("蜀ICP备2026073570号-1", deals_idx)
        self.assertIn("川公网安备51010002000104号", deals_idx)
        self.assertIn("https://beian.mps.gov.cn/#/query/webSearch?code=51010002000104", deals_idx)
        self.assertIn("/static/icons/mps-beian.png", deals_idx)
        self.assertIn("/guide/chouzhi-jisuanqi.html", deals_idx)
        self.assertIn("/guide/niunai-jisuanqi.html", deals_idx)
        self.assertIn("/guide/xiyiye-jisuanqi.html", deals_idx)
        self.assertIn("/guide/zhiniaoku-jisuanqi.html", deals_idx)
        self.assertFalse(FORBIDDEN_WORDS_RE.search(deals_idx))
        for grp in seo_ssr.GROUP_ORDER:
            self.assertIn(grp, deals_idx)
        for topic in seo_ssr.list_topics():
            self.assertIn(f"/deals/{topic.slug}.html", deals_idx)

        for full_url in locs:
            path = urllib.parse.urlparse(full_url).path or "/"
            if path.startswith("/guide/"):
                resp = client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                self.assertIn("好价商品", resp.text, path)
                self.assertIn("蜀ICP备2026073570号-1", resp.text, path)
                self.assertIn("川公网安备51010002000104号", resp.text, path)
                self.assertIn("https://beian.mps.gov.cn/#/query/webSearch?code=51010002000104", resp.text, path)
                self.assertIn("/static/icons/mps-beian.png?v=20261111-1", resp.text, path)
                self.assertIn('property="og:image"', resp.text, path)
                self.assertNotIn("http://", resp.text, path)
                self.assertNotIn("更易", resp.text, path)
                if path.endswith("-jisuanqi.html"):
                    self.assertFalse(FORBIDDEN_WORDS_RE.search(resp.text), path)
                    ld_blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', resp.text, re.S)
                    self.assertEqual([json.loads(b)["@type"] for b in ld_blocks], ["WebApplication", "FAQPage"], path)

        for head_path in ("/", "/group_help", "/detail", "/health"):
            self.assertEqual(client.head(head_path).status_code, 200, head_path)

        detail_html = (MOBILE_WEB_DIR / "static" / "detail.html").read_text(encoding="utf-8")
        self.assertIn('property="og:image"', detail_html)
        self.assertIn('name="description"', detail_html)
        submit_html = (MOBILE_WEB_DIR / "static" / "submit_deal.html").read_text(encoding="utf-8")
        self.assertIn('name="robots" content="noindex, nofollow"', submit_html)

        for bad_path in (
            "/guide/../index.html",
            "/deals/../index.html",
            "/guide/not_exists.html",
            "/deals/not_exists.html",
            "/deals/BAD_UPPER.html",
        ):
            self.assertEqual(client.get(bad_path).status_code, 404, bad_path)

    def test_default_product_fetcher_is_pure_read_only_on_repo(self):
        repo_calls = []

        class _FakeRepo:
            def query_boom_products(self, **kwargs):
                repo_calls.append(kwargs)
                return {"status": "success", "data": _sample_products(kwargs["keyword"], count=6)}

        class _FakeProductService:
            repo = _FakeRepo()

            def get_boom_products(self, *args, **kwargs):
                raise AssertionError("must not call get_boom_products")

        with patch("api.home.product_service", _FakeProductService()):
            with patch.dict(os.environ, {"MOBILE_WEB_OFFLINE_MODE": "0"}):
                rows = seo_ssr._default_product_fetcher("抽纸", limit=15)

        self.assertEqual(len(rows), 6)
        self.assertEqual(len(repo_calls), 1)
        self.assertEqual(repo_calls[0]["keyword"], "抽纸")
        self.assertEqual(repo_calls[0]["sort_by"], "score")

    def test_deal_topic_ssr_rich_render_escaping_caches_and_no_noindex(self):
        calls = []

        def mock_fetcher(kw: str, limit: int):
            calls.append((kw, limit))
            return _sample_products(kw, count=8)

        for slug in ("chouzhi", "weida", "telunsu"):
            html_out = seo_ssr.render_deal_topic_html(
                slug,
                product_fetcher=mock_fetcher,
                now=1797100000.0,
            )
            self.assertIsNotNone(html_out)
            self.assertIn('<table class="g-table">', html_out)
            self.assertIn("¥9.9", html_out)
            self.assertIn("隐藏券减10元", html_out)
            self.assertIn("/?q=", html_out)
            self.assertIn("?tab=user", html_out)
            self.assertIn("/guide/unit-price-guide.html", html_out)
            self.assertIn("蜀ICP备2026073570号-1", html_out)
            self.assertIn("川公网安备51010002000104号", html_out)
            self.assertIn("https://beian.mps.gov.cn/#/query/webSearch?code=51010002000104", html_out)
            self.assertIn('property="og:image"', html_out)
            self.assertIn("必有人帮拼成", html_out)
            self.assertNotIn("/detail?item=", html_out)
            self.assertNotIn("http://", html_out)
            self.assertNotIn("noindex", html_out)
            self.assertNotIn("更易", html_out)
            self.assertNotIn("<script>alert(1)</script>", html_out)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)
            self.assertFalse(FORBIDDEN_WORDS_RE.search(html_out), f"forbidden word in {slug}")

            json_blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html_out, re.S)
            self.assertEqual(len(json_blocks), 2, slug)
            parsed_types = [json.loads(b)["@type"] for b in json_blocks]
            self.assertEqual(parsed_types, ["BreadcrumbList", "FAQPage"])

        # 有货页面写入 _DEAL_PAGE_CACHE，重复请求不触发 fetcher
        self.assertIsNotNone(seo_ssr._DEAL_PAGE_CACHE.get("weida"))
        before_cnt = len(calls)
        cached_out = seo_ssr.render_deal_topic_html("weida", product_fetcher=mock_fetcher)
        self.assertEqual(len(calls), before_cnt)
        self.assertIn("维达抽纸", cached_out)

        # 空结果进入短缓存 _DEAL_EMPTY_CACHE，且绝不输出 noindex
        seo_ssr.clear_seo_ssr_caches()
        empty_html = seo_ssr.render_deal_topic_html(
            "lanyueliang",
            product_fetcher=lambda kw, lim: [],
            now=1797100000.0,
        )
        self.assertIsNotNone(empty_html)
        self.assertIsNone(seo_ssr._DEAL_PAGE_CACHE.get("lanyueliang"))
        self.assertIsNotNone(seo_ssr._DEAL_EMPTY_CACHE.get("lanyueliang"))
        self.assertNotIn("noindex", empty_html)
        self.assertIn("/?q=", empty_html)

    def test_group_help_ssr_collapsed_details_and_cache(self):
        base_html = (MOBILE_WEB_DIR / "static" / "group_help.html").read_text(encoding="utf-8")
        self.assertNotIn("更易", base_html)
        gh_calls = []

        def mock_gh_fetcher(limit: int):
            gh_calls.append(limit)
            return _sample_groups(15)

        rendered = seo_ssr.render_group_help_page_html(
            base_html,
            group_help_fetcher=mock_gh_fetcher,
            now=1797100000.0,
        )
        self.assertIn('<details id="ghSsrSnapshot" class="gh-ssr-details">', rendered)
        self.assertNotIn('<details id="ghSsrSnapshot" class="gh-ssr-details" open', rendered)
        self.assertIn("查看大厅拼团文字速览（实时更新）", rendered)
        self.assertIn("自己开团必有人帮拼成", rendered)
        self.assertIn("拼多多百亿补贴多人团测试商品1", rendered)
        self.assertIn("拼多多百亿补贴多人团测试商品15", rendered)
        self.assertIn("/group_help?gid=tok_sample_01", rendered)
        self.assertIn("/group_help?gid=tok_sample_15", rendered)
        self.assertIn("差 1 人成团", rendered)
        self.assertIn("¥6.5", rendered)
        self.assertNotIn("http://", rendered)
        self.assertNotIn("更易", rendered)
        self.assertFalse(FORBIDDEN_WORDS_RE.search(rendered))
        self.assertGreater(rendered.index("site-icp-footer"), rendered.index("ghSsrSnapshot"))
        self.assertGreater(rendered.index("ghSsrSnapshot"), rendered.index("v-cloak"))

        # 缓存命中不重复打 fetcher
        seo_ssr.render_group_help_page_html(base_html, group_help_fetcher=mock_gh_fetcher)
        self.assertEqual(len(gh_calls), 1)

    def test_home_page_visible_h1_collapsed_ssr_and_sitemap_real_guide_mtime(self):
        base_html = (MOBILE_WEB_DIR / "static" / "index.html").read_text(encoding="utf-8")
        home_calls = []

        def mock_home_fetcher(kw: str, limit: int):
            home_calls.append((kw, limit))
            return _sample_products("抽纸", count=6)

        rendered = seo_ssr.render_home_page_html(
            base_html,
            product_fetcher=mock_home_fetcher,
            now=1797100000.0,
        )
        self.assertIn('<h1 class="site-footer-h1">', rendered)
        self.assertIn('<details id="homeSsrSnapshot" class="home-ssr-details">', rendered)
        self.assertNotIn('<details id="homeSsrSnapshot" class="home-ssr-details" open', rendered)
        self.assertIn("/guide/chouzhi-jisuanqi.html", rendered)
        self.assertIn("/guide/niunai-jisuanqi.html", rendered)
        self.assertIn("/guide/xiyiye-jisuanqi.html", rendered)
        self.assertIn("/guide/zhiniaoku-jisuanqi.html", rendered)
        self.assertIn("抽纸测试规格款1", rendered)
        self.assertNotIn("<script>alert(1)</script>", rendered)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
        self.assertGreater(rendered.index("site-icp-footer"), rendered.index("homeSsrSnapshot"))
        self.assertGreater(rendered.index("homeSsrSnapshot"), rendered.index("v-cloak"))
        self.assertGreater(rendered.index('<h1 class="site-footer-h1">'), rendered.index("site-icp-footer"))
        snippet = rendered[rendered.index('<details id="homeSsrSnapshot"'):rendered.index("</details>") + 10]
        self.assertFalse(FORBIDDEN_WORDS_RE.search(snippet))

        # 缓存命中不重复打 fetcher
        seo_ssr.render_home_page_html(base_html, product_fetcher=mock_home_fetcher)
        self.assertEqual(len(home_calls), 1)

        # 静态 /guide/*.html 使用真实文件 mtime，不跟随未来时间戳虚报每日改动
        seo_ssr.clear_seo_ssr_caches()
        future_ts = datetime(2030, 1, 15, 12, 0, 0).timestamp()
        xml_text = seo_ssr.render_sitemap_xml(now=future_ts)
        root = ET.fromstring(xml_text)
        ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        by_loc = {
            u.find("sm:loc", ns).text.strip(): u.find("sm:lastmod", ns).text.strip()
            for u in root.findall("sm:url", ns)
        }
        self.assertEqual(by_loc["https://www.shop.easyeverything.cn/"], "2030-01-15")
        self.assertEqual(by_loc["https://www.shop.easyeverything.cn/deals/chouzhi.html"], "2030-01-15")
        expected_guide_mtime = datetime.fromtimestamp(
            os.path.getmtime(MOBILE_WEB_DIR / "static" / "guide" / "unit-price-guide.html")
        ).strftime("%Y-%m-%d")
        self.assertEqual(by_loc["https://www.shop.easyeverything.cn/guide/unit-price-guide.html"], expected_guide_mtime)
        self.assertNotEqual(by_loc["https://www.shop.easyeverything.cn/guide/unit-price-guide.html"], "2030-01-15")

        # 独立主域名导航门户合规与结构校验
        portal_dir = MOBILE_WEB_DIR.parent / "site_portal"
        portal_html = (portal_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn("蜀ICP备2026073570号-1", portal_html)
        self.assertIn("川公网安备51010002000104号", portal_html)
        self.assertIn("https://www.shop.easyeverything.cn/", portal_html)
        self.assertIn("https://www.shop.easyeverything.cn/group_help", portal_html)
        self.assertNotIn("http://", portal_html)
        self.assertFalse(FORBIDDEN_WORDS_RE.search(portal_html))
        install_sh = (portal_dir / "install_portal.sh").read_bytes()
        self.assertNotIn(b"\r\n", install_sh, "install_portal.sh must use LF line endings")

    def test_nginx_app_backend_has_rate_limit_and_no_conflicting_cache_control(self):
        nginx_text = (MOBILE_WEB_DIR / "deploy" / "mobile_web.nginx.conf").read_text(encoding="utf-8")
        match = re.search(r"location\s+@app_backend\s*\{(.*?)\}", nginx_text, re.S)
        self.assertIsNotNone(match, "missing location @app_backend block")
        block = match.group(1)
        self.assertIn("limit_req zone=easyshop_page", block)
        self.assertNotIn("Cache-Control", block)
        self.assertIn("Disallow: /submit_deal", nginx_text)

    def test_unit_price_guide_has_no_backend_injection_markers(self):
        unit_guide = (MOBILE_WEB_DIR / "static" / "guide" / "unit-price-guide.html").read_text(encoding="utf-8")
        self.assertNotIn("LIVE_BENCHMARKS_START", unit_guide)
        self.assertNotIn("LIVE_BENCHMARKS_END", unit_guide)
        self.assertIn("/deals/chouzhi.html", unit_guide)
        self.assertIn("24 大高频刚需", unit_guide)

    def test_push_seo_urls_ssot_and_auto_rotation(self):
        urls = push_seo_urls.load_urls_from_sitemap()
        self.assertEqual(len(urls), 36)
        baidu_auto_day1 = push_seo_urls.select_baidu_batch(
            urls,
            limit=10,
            offset="auto",
            now=datetime(2026, 12, 13),
        )
        baidu_auto_day2 = push_seo_urls.select_baidu_batch(
            urls,
            limit=10,
            offset="auto",
            now=datetime(2026, 12, 14),
        )
        self.assertEqual(len(baidu_auto_day1), 10)
        self.assertEqual(len(baidu_auto_day2), 10)
        self.assertNotEqual(baidu_auto_day1, baidu_auto_day2)

        short_urls = [f"https://www.shop.easyeverything.cn/{i}" for i in range(15)]
        wrapped = push_seo_urls.select_baidu_batch(short_urls, limit=10, offset="auto", now=datetime(2026, 1, 1))
        self.assertEqual(len(wrapped), 10)
        self.assertEqual(wrapped[:5], short_urls[10:])
        self.assertEqual(wrapped[5:], short_urls[:5])

        baidu_dry = push_seo_urls.push_baidu(urls, "tok", dry_run=True, limit=10, offset="auto")
        self.assertEqual(baidu_dry["count"], 10)
        self.assertIn("site=https://www.shop.easyeverything.cn&token=tok", baidu_dry["endpoint"])
        self.assertNotIn("https%3A%2F%2F", baidu_dry["endpoint"])
        rc = push_seo_urls.main(["--dry-run", "--engine", "all", "--baidu-offset", "auto"])
        self.assertEqual(rc, 0)
        skipped_sm = push_seo_urls.push_shenma(urls, "", dry_run=False)
        self.assertTrue(skipped_sm["skipped"])

    def test_push_seo_urls_reads_credentials_from_config_local_json_without_cli_leaks(self):
        import io
        import tempfile
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.local.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "seo_push": {
                            "enabled": True,
                            "baidu_token": "secret-baidu-tok-999",
                            "baidu_limit": 7,
                            "indexnow_key": "secretindexnowkey12345678",
                            "shenma_push_url": "https://data.zhanzhang.sm.cn/push?site=demo&token=smsecret777",
                            "schedule": "*-*-* 03:15:00",
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 1. dry-run 读取 config.local.json 时对密钥打码，绝不打印真实 token 到终端
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = push_seo_urls.main(["--config", str(cfg_path), "--dry-run", "--engine", "all", "--baidu-offset", "auto"])
            self.assertEqual(rc, 0)
            out_text = buf.getvalue()
            self.assertNotIn("secret-baidu-tok-999", out_text)
            self.assertNotIn("secretindexnowkey12345678", out_text)
            self.assertNotIn("smsecret777", out_text)
            payload = json.loads(out_text)
            baidu_res = next(r for r in payload["results"] if r["engine"] == "baidu")
            self.assertEqual(baidu_res["count"], 7)

            # 2. 真实推送路径使用 config.local.json 里的真实凭证，且异常/响应中的密钥自动脱敏
            seen_posts = []

            def fake_http_post(url, body, content_type, timeout=15):
                seen_posts.append((url, body.decode("utf-8")))
                return {"ok": True, "status": 200, "body": f"ok echo {url}"}

            buf2 = io.StringIO()
            with patch.object(push_seo_urls, "_http_post", side_effect=fake_http_post):
                with redirect_stdout(buf2):
                    rc2 = push_seo_urls.main(["--config", str(cfg_path), "--engine", "all", "--baidu-offset", "auto"])
            self.assertEqual(rc2, 0)
            self.assertEqual(len(seen_posts), 3)
            self.assertTrue(any("secret-baidu-tok-999" in u for u, _ in seen_posts))
            self.assertTrue(any("secretindexnowkey12345678" in b for _, b in seen_posts))
            self.assertTrue(any("smsecret777" in u for u, _ in seen_posts))
            live_out = buf2.getvalue()
            self.assertNotIn("secret-baidu-tok-999", live_out)
            self.assertNotIn("secretindexnowkey12345678", live_out)
            self.assertNotIn("smsecret777", live_out)

            # 3. enabled=false 时定时推送干净跳过、零网络请求
            cfg_path.write_text(
                json.dumps({"seo_push": {"enabled": False, "baidu_token": "secret-baidu-tok-999"}}),
                encoding="utf-8",
            )
            seen_posts.clear()
            buf3 = io.StringIO()
            with patch.object(push_seo_urls, "_http_post", side_effect=fake_http_post):
                with redirect_stdout(buf3):
                    rc3 = push_seo_urls.main(["--config", str(cfg_path), "--engine", "all", "--baidu-offset", "auto"])
            self.assertEqual(rc3, 0)
            self.assertEqual(seen_posts, [])
            self.assertTrue(json.loads(buf3.getvalue())["skipped"])

            # 4. 百度今日额度用完 (400 over quota) 视为良性达上限，输出中文摘要且不触发 systemd 误报失败；真鉴权错误(401)仍返回 1
            cfg_path.write_text(
                json.dumps(
                    {
                        "seo_push": {
                            "enabled": True,
                            "baidu_token": "secret-baidu-tok-999",
                            "indexnow_key": "secretindexnowkey12345678",
                        }
                    }
                ),
                encoding="utf-8",
            )

            def fake_over_quota_post(url, body, content_type, timeout=15):
                if "indexnow.org" in url:
                    return {"ok": True, "status": 202, "body": ""}
                return {"ok": False, "status": 400, "body": '{"error":400,"message":"over quota"}'}

            buf4 = io.StringIO()
            with patch.object(push_seo_urls, "_http_post", side_effect=fake_over_quota_post):
                with redirect_stdout(buf4):
                    rc4 = push_seo_urls.main(["--config", str(cfg_path), "--engine", "all", "--baidu-offset", "auto"])
            self.assertEqual(rc4, 0)
            p4 = json.loads(buf4.getvalue())
            idx_r = next(r for r in p4["results"] if r["engine"] == "indexnow")
            bd_r = next(r for r in p4["results"] if r["engine"] == "baidu")
            self.assertIn("已受理", idx_r["summary"])
            self.assertTrue(bd_r.get("quota_exhausted"))
            self.assertIn("今日额度已用完", bd_r["summary"])

            def fake_auth_fail_post(url, body, content_type, timeout=15):
                if "indexnow.org" in url:
                    return {"ok": True, "status": 202, "body": ""}
                return {"ok": False, "status": 401, "body": '{"error":401,"message":"token is not valid"}'}

            buf5 = io.StringIO()
            with patch.object(push_seo_urls, "_http_post", side_effect=fake_auth_fail_post):
                with redirect_stdout(buf5):
                    rc5 = push_seo_urls.main(["--config", str(cfg_path), "--engine", "all", "--baidu-offset", "auto"])
            self.assertEqual(rc5, 1)
            p5 = json.loads(buf5.getvalue())
            bd_r5 = next(r for r in p5["results"] if r["engine"] == "baidu")
            self.assertFalse(bd_r5.get("quota_exhausted", False))
            self.assertIn("推送失败", bd_r5["summary"])


if __name__ == "__main__":
    unittest.main()
