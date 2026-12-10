# -*- coding: utf-8 -*-
"""SEO 静态指南页、配置驱动聚合页生成器与推送脚本单元测试。"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from fastapi.testclient import TestClient

MOBILE_WEB_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = MOBILE_WEB_DIR / "scripts"
if str(MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(MOBILE_WEB_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from main import app  # noqa: E402
from public_boundary import decode_item_code  # noqa: E402
import generate_seo_hubs as hubs_gen  # noqa: E402
import push_seo_urls  # noqa: E402


class _FakeCollection:
    def __init__(self, docs: List[Dict[str, Any]]):
        self._docs = list(docs)
        self.find_calls = 0
        self.last_projection: Dict[str, Any] = {}

    def find(self, query: Dict[str, Any], projection: Dict[str, Any] = None):
        self.find_calls += 1
        self.last_projection = dict(projection or {})
        return list(self._docs)


class _FakeDB:
    def __init__(self, products: List[Dict[str, Any]]):
        self.products_col = _FakeCollection(products)

    def get_collection(self, name: str):
        if name == "products":
            return self.products_col
        return _FakeCollection([])


def _make_tissue_doc(idx: int, *, brand: str = "维达", name: str = "") -> Dict[str, Any]:
    return {
        "platform": "jd",
        "product_id": f"10000{idx}",
        "name": name or f"{brand}抽纸超韧3层100抽24包整箱装#{idx}",
        "brand": brand,
        "mall_name": f"{brand}京东自营旗舰店",
        "image_url": "https://img.example.com/p.jpg",
        "price": 39.9,
        "activity_price": 29.9 + (idx % 5),
        "coupon_amount": 10.0,
        "format_status": "success",
        "format_info": {
            "core_entities": [{"name": "抽纸"}],
            "pricing_basis": {"total_value": 2400, "base_unit": "抽"},
        },
        "deal_info": {"is_deal_tip": True, "deal_price": 26.9 + (idx % 4), "price_is_reliable": True},
        "user_stats": {"unbuyable": 0},
    }


def _make_milk_doc(idx: int, *, name: str = "") -> Dict[str, Any]:
    return {
        "platform": "taobao",
        "product_id": f"88000{idx}",
        "name": name or f"伊利纯牛奶250ml*24盒整箱#{idx}",
        "brand": "伊利",
        "mall_name": "天猫超市",
        "image_url": "https://img.example.com/milk.jpg",
        "price": 59.9,
        "activity_price": 46.9 + (idx % 4),
        "coupon_amount": 8.0,
        "format_status": "success",
        "format_info": {
            "core_entities": [{"name": "纯牛奶"}],
            "pricing_basis": {"total_value": 6000, "base_unit": "ml"},
        },
        "deal_info": {"is_deal_tip": True, "deal_price": 44.9, "price_is_reliable": True},
        "user_stats": {"unbuyable": 0},
    }


class SeoStaticAndHubTests(unittest.TestCase):
    def test_static_seo_routes_serve_200_and_block_traversal(self):
        client = TestClient(app)

        sm = client.get("/sitemap.xml")
        self.assertEqual(sm.status_code, 200)
        self.assertIn("https://www.shop.easyeverything.cn/guide/pdd-duorentuan.html", sm.text)

        for path in (
            "/guide/guide.css",
            "/guide/pdd-duorentuan.html",
            "/guide/hidden-coupon.html",
            "/guide/unit-price-guide.html",
            "/guide/manjian-coudan.html",
            "/guide/extension-privacy.html",
            "/deals/",
        ):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 200, path)

        self.assertEqual(client.get("/guide/../index.html").status_code, 404)
        self.assertEqual(client.get("/deals/../index.html").status_code, 404)
        self.assertEqual(client.get("/guide/not_exists.html").status_code, 404)

    def test_generate_seo_hubs_enforces_gates_escaping_and_benchmarks(self):
        products = [_make_tissue_doc(i, brand="维达") for i in range(1, 16)]
        # 插入应被 exclude_keywords 过滤的沐浴露与不可购商品，以及 XSS 标题
        products.append({**_make_tissue_doc(90, brand="维达", name="维达湿巾80抽便携装"), "format_info": {"core_entities": [{"name": "湿巾"}]}})
        products.append({**_make_milk_doc(91, name="牛奶沐浴露500ml大瓶"), "format_info": {"core_entities": [{"name": "沐浴露"}]}})
        products.append({
            **_make_milk_doc(92, name="伊利纯牛奶<script>alert(1)</script>250ml*24盒"),
            "product_id": "8800092",
        })
        for i in range(1, 16):
            products.append(_make_milk_doc(i))
        # 冷门词仅有 3 个，低于 min_items=10 应跳过
        for i in range(1, 4):
            products.append({
                "platform": "pdd",
                "product_id": f"77000{i}",
                "name": f"冷门咖啡豆500g#{i}",
                "price": 39.0,
                "user_stats": {"unbuyable": 0},
            })

        config = {
            "brand_name": "好价商品",
            "site_origin": "https://www.shop.easyeverything.cn",
            "default_min_items": 10,
            "default_max_overlap": 0.60,
            "max_items_per_page": 18,
            "hubs": [
                {
                    "slug": "chouzhi",
                    "keyword": "抽纸",
                    "group": "刚需单价榜",
                    "staple_group": "抽纸",
                    "match_entities": ["抽纸"],
                    "exclude_keywords": ["湿巾"],
                },
                {
                    # 与 chouzhi 完全重合（15/15=1.0 > 0.60），应被重合度门禁拦截
                    "slug": "weida",
                    "keyword": "维达",
                    "group": "国民品牌好价",
                    "exclude_keywords": ["湿巾"],
                },
                {
                    "slug": "chunniunai",
                    "keyword": "纯牛奶",
                    "group": "刚需单价榜",
                    "staple_group": "纯牛奶",
                    "match_entities": ["纯牛奶"],
                    "exclude_keywords": ["沐浴露"],
                },
                {
                    "slug": "kafeidou",
                    "keyword": "冷门咖啡豆",
                    "group": "低量跳过测试",
                },
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deals_dir = tmp_path / "deals"
            guide_dir = tmp_path / "guide"
            seo_dir = tmp_path / "seo"
            public_dir = tmp_path / "public"
            deals_dir.mkdir(parents=True, exist_ok=True)
            guide_dir.mkdir(parents=True, exist_ok=True)
            sentinel_deals_index = deals_dir / "index.html"
            sentinel_deals_index.write_text("SENTINEL_REPO_DEALS_INDEX", encoding="utf-8")
            shutil.copy2(MOBILE_WEB_DIR / "static" / "guide" / "unit-price-guide.html", guide_dir / "unit-price-guide.html")
            shutil.copy2(MOBILE_WEB_DIR / "static" / "guide" / "pdd-duorentuan.html", guide_dir / "pdd-duorentuan.html")
            original_guide_bytes = (guide_dir / "unit-price-guide.html").read_bytes()

            fake_db = _FakeDB(products)
            report = hubs_gen.generate_seo_hubs(
                fake_db,
                config,
                deals_dir=deals_dir,
                guide_dir=guide_dir,
                seo_dir=seo_dir,
                public_dir=public_dir,
            )

            self.assertEqual(fake_db.products_col.find_calls, 1)
            self.assertNotIn("deal_info", fake_db.products_col.last_projection)
            self.assertNotIn("format_info", fake_db.products_col.last_projection)
            self.assertEqual(report["generated_slugs"], ["chouzhi", "chunniunai"])
            self.assertEqual([x["slug"] for x in report["skipped_low_count"]], ["kafeidou"])
            self.assertEqual([x["slug"] for x in report["skipped_overlap"]], ["weida"])

            # 传入 --public-dir 时，绝不改写 Git 跟踪目录中的任何文件
            self.assertEqual(sentinel_deals_index.read_text(encoding="utf-8"), "SENTINEL_REPO_DEALS_INDEX")
            self.assertFalse((deals_dir / "chouzhi.html").exists())
            self.assertFalse((seo_dir / "sitemap.xml").exists())
            self.assertEqual((guide_dir / "unit-price-guide.html").read_bytes(), original_guide_bytes)

            chouzhi_html = (public_dir / "deals" / "chouzhi.html").read_text(encoding="utf-8")
            self.assertNotIn("维达湿巾", chouzhi_html)
            self.assertIn("元/100抽", chouzhi_html)
            # 确认出站详情链接使用了加密 item_code，未裸露 product_id
            self.assertNotIn("100001", chouzhi_html)
            import re
            m = re.search(r'/detail\?item=([^"&]+)', chouzhi_html)
            self.assertIsNotNone(m)
            plat, cid = decode_item_code(m.group(1))
            self.assertEqual(plat, "jd")
            self.assertTrue(cid.startswith("10000"))

            milk_html = (public_dir / "deals" / "chunniunai.html").read_text(encoding="utf-8")
            self.assertNotIn("牛奶沐浴露", milk_html)
            self.assertNotIn("<script>alert(1)</script>", milk_html)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", milk_html)

            sitemap_text = (public_dir / "seo" / "sitemap.xml").read_text(encoding="utf-8")
            self.assertIn("/deals/chouzhi.html", sitemap_text)
            self.assertIn("/deals/chunniunai.html", sitemap_text)
            self.assertNotIn("/deals/weida.html", sitemap_text)
            self.assertNotIn("/deals/kafeidou.html", sitemap_text)

            unit_guide_text = (public_dir / "guide" / "unit-price-guide.html").read_text(encoding="utf-8")
            self.assertIn("样本 15 款", unit_guide_text)
            self.assertIn("样本 16 款", unit_guide_text)

    def test_hub_invariants_entity_brand_sort_dedupe_and_price_floor(self):
        products = [
            # 1. 咖啡榜：有 core_entities=猫砂 的标题干扰品，即使没配排除词也必须被实体闸门拦截
            {
                "platform": "taobao",
                "product_id": "550001",
                "name": "肉垫猫砂咖啡渣燕麦豆腐混合猫砂",
                "mall_name": "肉垫旗舰店",
                "price": 99.0,
                "activity_price": 49.0,
                "coupon_amount": 241.0,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "猫砂"}]},
                "user_stats": {"unbuyable": 0},
            },
            {
                "platform": "taobao",
                "product_id": "550002",
                "name": "隅田川进口黑咖啡冻干咖啡粉2g*30条",
                "mall_name": "隅田川官方旗舰店",
                "price": 39.9,
                "activity_price": 29.9,
                "coupon_amount": 10.0,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "黑咖啡"}]},
                "user_stats": {"unbuyable": 0},
            },
            # 2. 可乐榜：有 core_entities=鸡翅 的生鲜鸡翅，不得混入可乐榜
            {
                "platform": "jd",
                "product_id": "550003",
                "name": "圣农可乐鸡翅生鲜鸡翅中2kg",
                "mall_name": "圣农京东自营旗舰店",
                "price": 83.9,
                "activity_price": 69.9,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "鸡翅"}]},
                "user_stats": {"unbuyable": 0},
            },
            {
                "platform": "jd",
                "product_id": "550004",
                "name": "百事可乐无糖汽水330ml*24罐",
                "mall_name": "百事可乐京东自营旗舰店",
                "price": 45.9,
                "activity_price": 39.9,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "碳酸饮料"}]},
                "user_stats": {"unbuyable": 0},
            },
            # 3. 品牌榜：清风 match_brand=True 拒绝“一默四件套 清风觅影”
            {
                "platform": "jd",
                "product_id": "550005",
                "name": "一默四件套纯棉床上用品 清风觅影 床单款",
                "brand": "一默",
                "mall_name": "一默家居家纺旗舰店",
                "price": 199.0,
                "activity_price": 119.0,
                "coupon_amount": 119.0,
                "user_stats": {"unbuyable": 0},
            },
            {
                "platform": "jd",
                "product_id": "550006",
                "name": "清风抽纸原木纯品3层100抽*24包整箱",
                "brand": "清风",
                "mall_name": "清风京东自营旗舰店",
                "price": 49.9,
                "activity_price": 39.9,
                "coupon_amount": 5.0,
                "user_stats": {"unbuyable": 0},
            },
            # 4. 牙膏榜：非权威店虚标 ¥410 大券 + C/E/N 后缀刷屏，必须排在权威官旗之后且折叠为 1 张卡
            {
                "platform": "taobao",
                "product_id": "550007",
                "name": "【口腔协会研发】COUNT KASHI美白牙膏C",
                "mall_name": "CountKashi旗舰店",
                "price": 439.9,
                "activity_price": 29.4,
                "coupon_amount": 410.0,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "牙膏"}]},
                "user_stats": {"unbuyable": 0},
            },
            {
                "platform": "taobao",
                "product_id": "550008",
                "name": "【口腔协会研发】COUNT KASHI美白牙膏E",
                "mall_name": "CountKashi旗舰店",
                "price": 439.9,
                "activity_price": 29.9,
                "coupon_amount": 410.0,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "牙膏"}]},
                "user_stats": {"unbuyable": 0},
            },
            {
                "platform": "taobao",
                "product_id": "550009",
                "name": "【口腔协会研发】COUNT KASHI美白牙膏N",
                "mall_name": "CountKashi旗舰店",
                "price": 439.9,
                "activity_price": 29.9,
                "coupon_amount": 410.0,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "牙膏"}]},
                "user_stats": {"unbuyable": 0},
            },
            {
                "platform": "taobao",
                "product_id": "550010",
                "name": "云南白药薄荷护龈牙膏210g*2支官方正品",
                "mall_name": "云南白药官方旗舰店",
                "price": 49.9,
                "activity_price": 38.9,
                "coupon_amount": 10.0,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "牙膏"}]},
                "user_stats": {"unbuyable": 0},
            },
            # 5. ¥0.01 试用装脏价必须在入口直接过滤，不得拉低起价
            {
                "platform": "taobao",
                "product_id": "550011",
                "name": "超低价牙膏1分钱试用装",
                "mall_name": "云南白药官方旗舰店",
                "price": 0.01,
                "activity_price": 0.01,
                "format_status": "success",
                "format_info": {"core_entities": [{"name": "牙膏"}]},
                "user_stats": {"unbuyable": 0},
            },
        ]
        # 追加 16 条权威店抽纸样本以激活基准线展示与单价排序
        for i in range(1, 17):
            products.append(_make_tissue_doc(200 + i, brand="维达"))

        config = {
            "brand_name": "好价商品",
            "site_origin": "https://www.shop.easyeverything.cn",
            "default_min_items": 1,
            "default_max_overlap": 0.80,
            "max_items_per_page": 18,
            "hubs": [
                {"slug": "kafei", "keyword": "咖啡", "group": "高频日用品", "match_entities": ["咖啡", "黑咖啡"]},
                {"slug": "kele", "keyword": "可乐", "group": "刚需单价榜", "match_entities": ["碳酸饮料", "可乐"]},
                {"slug": "qingfeng", "keyword": "清风", "group": "国民品牌好价", "match_brand": True},
                {"slug": "yagao", "keyword": "牙膏", "group": "高频日用品", "match_entities": ["牙膏"]},
                {"slug": "chouzhi", "keyword": "抽纸", "group": "刚需单价榜", "staple_group": "抽纸", "match_entities": ["抽纸"]},
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            public_dir = tmp_path / "public"
            report = hubs_gen.generate_seo_hubs(
                _FakeDB(products),
                config,
                deals_dir=tmp_path / "deals",
                guide_dir=tmp_path / "guide",
                seo_dir=tmp_path / "seo",
                public_dir=public_dir,
            )
            self.assertEqual(set(report["generated_slugs"]), {"kafei", "kele", "qingfeng", "yagao", "chouzhi"})

            kafei_html = (public_dir / "deals" / "kafei.html").read_text(encoding="utf-8")
            self.assertIn("隅田川进口黑咖啡", kafei_html)
            self.assertNotIn("肉垫猫砂", kafei_html)

            kele_html = (public_dir / "deals" / "kele.html").read_text(encoding="utf-8")
            self.assertIn("百事可乐无糖汽水", kele_html)
            self.assertNotIn("圣农可乐鸡翅", kele_html)

            qingfeng_html = (public_dir / "deals" / "qingfeng.html").read_text(encoding="utf-8")
            self.assertIn("清风抽纸原木纯品", qingfeng_html)
            self.assertNotIn("一默四件套", qingfeng_html)

            yagao_html = (public_dir / "deals" / "yagao.html").read_text(encoding="utf-8")
            self.assertNotIn("0.01", yagao_html)
            # 权威官方旗舰店排在前面，且 C/E/N 刷屏只保留 1 张卡（共 2 张商品卡）
            self.assertLess(yagao_html.index("云南白药薄荷护龈牙膏"), yagao_html.index("COUNT KASHI美白牙膏"))
            self.assertEqual(yagao_html.count('<div class="deal-title">【口腔协会研发】COUNT KASHI美白牙膏'), 1)
            self.assertEqual(yagao_html.count('<a class="deal-item"'), 2)
            self.assertIn("券后参考起价</div><div class=\"deal-stat-val\">¥29.40", yagao_html)

            chouzhi_html = (public_dir / "deals" / "chouzhi.html").read_text(encoding="utf-8")
            self.assertIn("权威店低价参考线", chouzhi_html)
            self.assertIn("权威店中位单价", chouzhi_html)

    def test_push_seo_urls_dry_run_reads_default_sitemap(self):
        urls = push_seo_urls.load_urls_from_sitemap(push_seo_urls.DEFAULT_SITEMAP)
        self.assertGreaterEqual(len(urls), 8)
        self.assertIn("https://www.shop.easyeverything.cn/", urls)
        rc = push_seo_urls.main(["--dry-run", "--engine", "all"])
        self.assertEqual(rc, 0)
        skipped_sm = push_seo_urls.push_shenma(urls, "", dry_run=False)
        self.assertTrue(skipped_sm["skipped"])


if __name__ == "__main__":
    unittest.main()
