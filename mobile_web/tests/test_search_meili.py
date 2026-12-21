# -*- coding: utf-8 -*-
"""
Meilisearch 全文搜索引擎客户端与仓储集成单元测试
涵盖主键清洗、文档转换、健康状态缓存、搜索过滤、排序降级与写穿透同步。
"""
import threading
import unittest
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
import datetime

import infrastructure.search_meili as search_meili
from infrastructure.search_meili import (
    MEILI_SCHEMA_VERSION,
    MeiliSyncWorker,
    _extract_doc_sync_ts,
    ensure_index_configured,
    extract_core_entities,
    make_meili_doc_id,
    format_meili_doc,
    is_meili_available,
    partition_search_candidates,
    search_products,
    select_relevant_candidates,
    sync_all_products,
    sync_products_diff,
)
from repositories.product_repo import ProductRepository


class TestSearchMeili(unittest.TestCase):

    def test_make_meili_doc_id_sanitization(self):
        """测试 Meilisearch 主键清洗：仅保留 a-zA-Z0-9-_，非法字符安全转为下划线"""
        self.assertEqual(make_meili_doc_id("pdd", "123456"), "pdd_123456")
        self.assertEqual(make_meili_doc_id("jd", "100.200:300"), "jd_100_200_300")
        self.assertEqual(make_meili_doc_id("taobao", "a/b@c+d"), "taobao_a_b_c_d")
        self.assertEqual(make_meili_doc_id("pdd", "商品123"), "pdd___123")

    def test_format_meili_doc_valid(self):
        """测试正常商品文档转换为 Meilisearch 索引结构"""
        doc = {
            "platform": "pdd",
            "product_id": "P1001",
            "name": "可口可乐 1.25L 大瓶装",
            "brand": "可口可乐",
            "mall_name": "可口可乐自营旗舰店",
            "category": "饮料",
            "price": 45.0,
            "activity_price": 38.5,
            "saved_price": 6.5,
            "is_off_promotion": False,
            "channel_type": 1,
            "deal_info": {"is_deal_tip": True},
            "image_url": "https://example.com/coke.jpg",
            "updated_at": datetime.datetime(2026, 11, 18, 12, 0, 0),
        }
        res = format_meili_doc(doc)
        self.assertIsNotNone(res)
        self.assertEqual(res["id"], "pdd_P1001")
        self.assertEqual(res["product_id"], "P1001")
        self.assertEqual(res["platform"], "pdd")
        self.assertEqual(res["name"], "可口可乐 1.25L 大瓶装")
        self.assertEqual(res["price"], 45.0)
        self.assertEqual(res["activity_price"], 38.5)
        self.assertEqual(res["saved_price"], 6.5)
        self.assertFalse(res["is_off_promotion"])
        self.assertTrue(res["is_deal_tip"])
        self.assertFalse(res["is_user_collected"])
        self.assertFalse(res["is_reliable"])
        self.assertEqual(res["channel_type"], 1)
        self.assertEqual(MEILI_SCHEMA_VERSION, 6)
        self.assertTrue(format_meili_doc({
            "platform": "pdd", "product_id": "P_UC", "name": "万能转链品", "is_user_collected": True,
        })["is_user_collected"])

        self.assertTrue(format_meili_doc({
            "platform": "pdd", "product_id": "P_NO_DEAL", "name": "官方商品", "channel_type": 5,
        })["is_reliable"])
        self.assertTrue(format_meili_doc({
            "platform": "jd", "product_id": "J_SRC_REL", "name": "高可靠来源线报",
            "deal_info": {"is_deal_tip": True, "reliability_score": 20, "price_is_reliable": False},
        })["is_reliable"])
        self.assertTrue(format_meili_doc({
            "platform": "jd", "product_id": "J_PRICE_REL", "name": "高可靠价格线报",
            "deal_info": {"is_deal_tip": True, "reliability_score": 10, "price_is_reliable": True},
        })["is_reliable"])

    def test_format_meili_doc_invalid(self):
        """测试不合法或缺失关键字段的文档安全返回 None"""
        self.assertIsNone(format_meili_doc(None))
        self.assertIsNone(format_meili_doc({}))
        self.assertIsNone(format_meili_doc({"platform": "pdd"}))  # 无 product_id 与 name
        self.assertIsNone(format_meili_doc({"product_id": "123", "name": ""}))  # 空标题

    @patch("infrastructure.search_meili.get_meili_client")
    def test_is_meili_available_caching(self, mock_get_client):
        """测试健康检测状态缓存，不会对不可用实例产生持续阻塞"""
        mock_client = MagicMock()
        mock_client.health.return_value = {"status": "available"}
        mock_get_client.return_value = mock_client

        # 首次强制检查返回 True
        self.assertTrue(is_meili_available(force_check=True))

        # 客户端异常时
        mock_client.health.side_effect = Exception("Connection refused")
        self.assertFalse(is_meili_available(force_check=True))

    def test_search_products_empty_keyword(self):
        """空关键词直接返回 None，不执行检索"""
        self.assertIsNone(search_products(""))
        self.assertIsNone(search_products("   "))

    @patch("infrastructure.search_meili.is_meili_available", return_value=False)
    def test_search_products_fallback_when_unavailable(self, mock_avail):
        """当 Meilisearch 处于不可用状态时，优雅返回 None 促使上游回退数据库"""
        self.assertIsNone(search_products("康师傅"))

    @patch("infrastructure.search_meili.is_meili_available", return_value=True)
    @patch("infrastructure.search_meili.get_meili_client")
    def test_search_products_query_building(self, mock_get_client, mock_avail):
        """测试 search_products 组装 filter 与 sort 参数（严格 matchingStrategy=all 且无阈值兜底）"""
        mock_client = MagicMock()
        mock_index = MagicMock()
        mock_index.search.return_value = {"hits": [{"platform": "pdd", "product_id": "101"}]}
        mock_client.index.return_value = mock_index
        mock_get_client.return_value = mock_client

        hits = search_products(
            keyword="可乐",
            platform="pdd",
            category="饮料",
            sort_by="price_asc",
            limit=10,
            offset=0,
        )
        self.assertEqual(len(hits), 1)
        mock_index.search.assert_called_once()
        args, _kwargs = mock_index.search.call_args
        self.assertEqual(args[0], "可乐")
        params = args[1]
        self.assertIn('platform = "pdd"', params["filter"])
        self.assertIn('category = "饮料"', params["filter"])
        self.assertIn("NOT is_off_promotion = true", params["filter"])
        self.assertEqual(params["sort"], ["is_reliable:desc", "activity_price:asc"])
        self.assertEqual(params["limit"], 10)
        self.assertEqual(params["matchingStrategy"], "all")
        self.assertNotIn("rankingScoreThreshold", params)

    @patch("infrastructure.search_meili.is_meili_available", return_value=True)
    @patch("infrastructure.search_meili.get_meili_client")
    def test_search_products_empty_does_not_fallback_to_last_strategy(self, mock_get_client, mock_avail):
        """空命中时绝不放宽为 matchingStrategy=last（防止丢失中文核心中心词）"""
        mock_client = MagicMock()
        mock_index = MagicMock()
        mock_index.search.return_value = {"hits": []}
        mock_client.index.return_value = mock_index
        mock_get_client.return_value = mock_client

        hits = search_products(keyword="鲜牛肉", limit=100, offset=0)
        self.assertEqual(hits, [])
        mock_index.search.assert_called_once()

    @patch("infrastructure.search_meili.is_meili_available", return_value=True)
    @patch("infrastructure.search_meili.get_meili_client")
    def test_ensure_index_configured_sets_cjk_no_typo_and_minimal_fields(self, mock_get_client, _mock_avail):
        """验证索引配置关闭中文容错、开启 cmn 分词并剔除 mall_name/category 脏检索字段"""
        mock_client = MagicMock()
        mock_index = MagicMock()
        mock_client.index.return_value = mock_index
        mock_get_client.return_value = mock_client

        self.assertTrue(ensure_index_configured(force=True))
        mock_index.update_settings.assert_called_once()
        cfg = mock_index.update_settings.call_args.args[0]
        self.assertEqual(cfg["searchableAttributes"], ["core_entity", "core_entity_alias", "brand", "name", "search_alias"])
        self.assertNotIn("mall_name", cfg["searchableAttributes"])
        self.assertNotIn("category", cfg["searchableAttributes"])
        self.assertIn("is_reliable", cfg["filterableAttributes"])
        self.assertIn("is_user_collected", cfg["filterableAttributes"])
        self.assertIn("is_reliable", cfg["sortableAttributes"])
        self.assertEqual(cfg["typoTolerance"], {"enabled": False})
        self.assertEqual(cfg["localizedAttributes"], [{"attributePatterns": ["*"], "locales": ["cmn"]}])
        self.assertIn("鲜牛肉", cfg["synonyms"])


class TestProductRepoMeiliIntegration(unittest.TestCase):

    def setUp(self):
        self.col = MagicMock()
        self.col.__class__.__name__ = "Collection"  # 模拟持久化集合类型
        self.db = SimpleNamespace(get_collection=lambda name: self.col)
        self.repo = ProductRepository(db_instance=self.db)
        self.repo._force_meili_enabled = True

    @patch("repositories.product_repo.search_products")
    def test_query_boom_products_uses_meili_hits(self, mock_search):
        """测试 query_boom_products 优先采用 Meilisearch 命中并保持相关性顺序"""
        mock_search.return_value = [
            {"platform": "pdd", "product_id": "P1"},
            {"platform": "pdd", "product_id": "P2"},
        ]
        self.col.find.return_value = [
            {"platform": "pdd", "product_id": "P2", "name": "可口可乐 P2", "price": 20.0},
            {"platform": "pdd", "product_id": "P1", "name": "可口可乐 P1", "price": 10.0},
        ]

        res = self.repo.query_boom_products(platform="pdd", keyword="可乐", sort_by="latest")
        self.assertEqual(res["status"], "success")
        self.assertEqual(len(res["data"]), 2)
        # 结果必须按照 Meilisearch hits 的相关性顺序 [P1, P2] 排布，而非 MongoDB 游标乱序
        self.assertEqual([d["product_id"] for d in res["data"]], ["P1", "P2"])

    @patch("repositories.product_repo.search_products")
    def test_query_boom_products_falls_back_when_meili_returns_none(self, mock_search):
        """当 Meilisearch 返回 None (不可用) 时，优雅回退到 Mongo 游标查询"""
        mock_search.return_value = None
        # Mongo cursor mock
        cursor_mock = MagicMock()
        cursor_mock.sort.return_value = cursor_mock
        cursor_mock.skip.return_value = cursor_mock
        cursor_mock.limit.return_value = cursor_mock
        cursor_mock.max_time_ms.return_value = [
            {"platform": "pdd", "product_id": "FALLBACK_1", "name": "降级商品", "price": 15.0}
        ]
        self.col.find.return_value = cursor_mock

        res = self.repo.query_boom_products(platform="pdd", keyword="可乐", sort_by="latest")
        self.assertEqual(res["status"], "success")
        self.assertEqual([d["product_id"] for d in res["data"]], ["FALLBACK_1"])

    @patch("repositories.product_repo.search_products")
    def test_rank_boom_products_by_cost_performance_empty_hits(self, mock_search):
        """当 Meilisearch 返回 0 命中时，坚守防误杀准则，返回空列表，不模糊兜底错乱商品"""
        mock_search.return_value = []
        res = self.repo.rank_boom_products_by_cost_performance(keyword="完全不存在的商品999")
        self.assertEqual(res, [])

    def test_format_meili_doc_with_deal_info_and_entities(self):
        """测试 format_meili_doc 优先提取官方 format_info 本体并支持线报兜底与中文右中心语展开"""
        # 1. 官方顶层 SKU 清洗 + 线报清洗共存：官方为主本体，线报作为别名补充
        doc_official = {
            "platform": "jd",
            "product_id": "J100",
            "name": "大伊 原切牛腱子 4斤",
            "price": 169.9,
            "format_info": {
                "J100_0": {
                    "core_entities": [{"name": "牛腱子", "score": 10}],
                }
            },
            "deal_info": {
                "is_deal_tip": True,
                "raw_tip_title": "169元抢牛腱子",
                "format_info": {
                    "core_entities": [{"name": "牛腱子", "score": 10}, {"name": "生鲜牛肉", "score": 8}],
                },
            },
        }
        res1 = format_meili_doc(doc_official)
        self.assertIsNotNone(res1)
        self.assertEqual(res1["core_entities_raw"], ["牛腱子"])
        self.assertEqual(res1["core_entities_alias_raw"], ["生鲜牛肉"])
        self.assertIn("生鲜牛肉", res1["core_entity_alias"])
        self.assertIn("鲜牛肉", res1["core_entity_alias"])
        self.assertIn("牛肉", res1["core_entity_alias"])
        self.assertEqual(res1["schema_ver"], MEILI_SCHEMA_VERSION)
        self.assertNotIn("search_keywords", res1)

        # 2. 仅有线报清洗数据时安全兜底
        doc_deal_only = {
            "platform": "pdd",
            "product_id": "P6635",
            "name": "可口可乐多口味装包邮",
            "price": 33.4,
            "deal_info": {
                "is_deal_tip": True,
                "format_info": {
                    "core_entities": [
                        {"name": "可口可乐", "score": 10},
                        {"name": "碳酸饮料", "score": 7},
                    ],
                },
            },
        }
        res2 = format_meili_doc(doc_deal_only)
        self.assertEqual(res2["core_entities_raw"], ["可口可乐"])
        self.assertEqual(res2["core_entities_alias_raw"], ["碳酸饮料"])
        self.assertIn("可乐", res2["core_entity"])

        # 3. 无任何清洗字段时不报错且安全返回空本体
        doc_plain = {"platform": "pdd", "product_id": "P_RAW", "name": "未清洗新品牛肉", "format_info": "bad_type"}
        res3 = format_meili_doc(doc_plain)
        self.assertEqual(res3["core_entity"], "")
        self.assertEqual(res3["core_entities_raw"], [])
        self.assertEqual(extract_core_entities(None), ([], []))

    @patch("repositories.product_repo.UpdateOne")
    def test_repo_upsert_cleaned_deal_products_ssot(self, _mock_u1):
        """测试正式商品库好价线报统一入库中枢"""
        from repositories.product_repo import upsert_cleaned_products_to_formal_table
        with patch.object(self.col, "bulk_write", return_value=SimpleNamespace(upserted_count=1, modified_count=0, matched_count=0)):
            product_docs = [{"platform": "pdd", "product_id": "P999", "name": "测试商品", "deal_info": {"is_deal_tip": True, "source_site": "guangdiu", "source_item_id": "gd_1"}}]
            res = upsert_cleaned_products_to_formal_table(self.col, product_docs)
            self.assertEqual(res["upserted"], 1)

    def test_format_meili_doc_sync_ts_deterministic_and_naive_utc(self):
        """sync_ts 确定性取更新/格式化相关 UTC 时间最大值，全缺失时固定为 0"""
        no_ts = format_meili_doc({"platform": "pdd", "product_id": "P0", "name": "无时间戳"})
        self.assertEqual(no_ts["sync_ts"], 0)
        self.assertEqual(no_ts["updated_at"], 0)

        t1 = datetime.datetime(2026, 11, 21, 10, 0, 0)  # naive UTC
        t2 = datetime.datetime(2026, 11, 21, 12, 30, 0, tzinfo=datetime.timezone.utc)
        doc = {
            "platform": "taobao",
            "product_id": "T1",
            "name": "格式更新商品",
            "updated_at": t1,
            "deal_info": {"is_deal_tip": True, "format_updated_at": t2},
        }
        expected_t1 = int(datetime.datetime(2026, 11, 21, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
        expected_t2 = int(t2.timestamp())
        res = format_meili_doc(doc)
        self.assertEqual(res["updated_at"], expected_t1)
        self.assertEqual(res["sync_ts"], expected_t2)
        self.assertEqual(_extract_doc_sync_ts(doc), expected_t2)

    @patch("infrastructure.search_meili.ensure_index_configured", return_value=True)
    @patch("infrastructure.search_meili.is_meili_available", return_value=True)
    @patch("infrastructure.search_meili.get_meili_client")
    def test_sync_products_diff_bidirectional_upsert_update_skip_and_delete(
        self, mock_get_client, _mock_avail, _mock_cfg
    ):
        """验证单一差量同步能同时完成：跳过一致、补齐缺失、刷新格式化变更、清理下架与幽灵"""
        t_keep = datetime.datetime(2026, 11, 21, 1, 0, 0, tzinfo=datetime.timezone.utc)
        t_new = datetime.datetime(2026, 11, 21, 2, 0, 0, tzinfo=datetime.timezone.utc)
        t_fmt = datetime.datetime(2026, 11, 21, 3, 0, 0, tzinfo=datetime.timezone.utc)
        t_legacy = datetime.datetime(2026, 11, 21, 4, 0, 0, tzinfo=datetime.timezone.utc)

        store = [
            {"platform": "pdd", "product_id": "KEEP_1", "name": "保持商品", "updated_at": t_keep},
            {"platform": "jd", "product_id": "MISSING_2", "name": "新增推荐流", "updated_at": t_new},
            {
                "platform": "taobao",
                "product_id": "UPDATED_3",
                "name": "已重新格式化",
                "updated_at": t_keep,
                "format_updated_at": t_fmt,
                "deal_info": {
                    "is_deal_tip": True,
                    "format_info": {"core_entities": [{"name": "新实体词"}]},
                },
            },
            {"platform": "pdd", "product_id": "LEGACY_4", "name": "旧索引缺sync_ts", "updated_at": t_legacy},
            {"platform": "jd", "product_id": "OFF_5", "name": "已下架商品", "is_off_promotion": True, "updated_at": t_new},
            {"platform": "jd", "product_id": "SUP_6", "name": "已被替代", "superseded_by": "NEW_6", "updated_at": t_new},
        ]

        def fake_find(query=None, projection=None):
            query = query or {}
            out = []
            for d in store:
                if query.get("is_off_promotion") == {"$ne": True} and d.get("is_off_promotion") is True:
                    continue
                if query.get("superseded_by") == {"$exists": False} and "superseded_by" in d:
                    continue
                if "platform" in query and d.get("platform") != query["platform"]:
                    continue
                if "product_id" in query and isinstance(query["product_id"], dict):
                    if d.get("product_id") not in query["product_id"].get("$in", []):
                        continue
                out.append(d)
            return out

        col = MagicMock()
        col.find.side_effect = fake_find
        mongo_db = SimpleNamespace(get_collection=lambda _name: col)

        mock_client = MagicMock()
        mock_index = MagicMock()
        mock_client.index.return_value = mock_index
        mock_get_client.return_value = mock_client

        mock_index.get_documents.side_effect = [
            SimpleNamespace(
                results=[
                    SimpleNamespace(
                        id="pdd_KEEP_1",
                        sync_ts=int(t_keep.timestamp()),
                        schema_ver=MEILI_SCHEMA_VERSION,
                    ),
                    SimpleNamespace(
                        id="taobao_UPDATED_3",
                        sync_ts=int(t_keep.timestamp()),
                        schema_ver=MEILI_SCHEMA_VERSION,
                    ),
                    SimpleNamespace(
                        id="jd_OFF_5",
                        sync_ts=int(t_new.timestamp()),
                        schema_ver=MEILI_SCHEMA_VERSION,
                    ),
                ],
                total=5,
            ),
            {
                "results": [
                    {"id": "pdd_LEGACY_4"},  # 旧索引无 sync_ts 与 schema_ver
                    {"id": "taobao_GHOST"},
                ],
                "total": 5,
            },
        ]

        res = sync_products_diff(mongo_db, page_size=3, batch_size=2, delete_batch_size=1)
        self.assertEqual(res, {"upserted": 3, "deleted": 2, "skipped": 1})

        deleted_ids = {cid for call in mock_index.delete_documents.call_args_list for cid in call.args[0]}
        self.assertEqual(deleted_ids, {"jd_OFF_5", "taobao_GHOST"})

        pushed_docs = {doc["id"]: doc for call in mock_index.add_documents.call_args_list for doc in call.args[0]}
        self.assertEqual(set(pushed_docs.keys()), {"jd_MISSING_2", "taobao_UPDATED_3", "pdd_LEGACY_4"})
        self.assertNotIn("pdd_KEEP_1", pushed_docs)
        self.assertIn("新实体词", pushed_docs["taobao_UPDATED_3"]["core_entity"])
        self.assertEqual(pushed_docs["taobao_UPDATED_3"]["sync_ts"], int(t_fmt.timestamp()))
        self.assertEqual(pushed_docs["taobao_UPDATED_3"]["schema_ver"], MEILI_SCHEMA_VERSION)

    @patch("infrastructure.search_meili.is_meili_available", return_value=True)
    @patch("infrastructure.search_meili.get_meili_client")
    def test_sync_products_diff_rebuilds_when_index_not_found(self, mock_get_client, _mock_avail):
        """索引不存在（Meili 重建/清库）时，自动强制建索引并全量补齐"""
        ts = datetime.datetime(2026, 11, 21, 5, 0, 0, tzinfo=datetime.timezone.utc)
        col = MagicMock()
        col.find.return_value = [{"platform": "pdd", "product_id": "NEW_1", "name": "自动建索引商品", "updated_at": ts}]
        mongo_db = SimpleNamespace(get_collection=lambda _name: col)

        mock_client = MagicMock()
        mock_index = MagicMock()
        mock_client.index.return_value = mock_index
        mock_get_client.return_value = mock_client

        mock_index.get_raw_info.side_effect = Exception("index_not_found")
        mock_client.create_index.return_value = {"taskUid": 7}
        mock_index.get_documents.side_effect = Exception("index_not_found")

        search_meili._INDEX_CONFIGURED = True
        res = sync_products_diff(mongo_db)
        self.assertEqual(res, {"upserted": 1, "deleted": 0, "skipped": 0})
        mock_client.create_index.assert_called_once()
        mock_client.wait_for_task.assert_called_once_with(7, timeout_in_ms=5000)
        mock_index.add_documents.assert_called_once()
        self.assertEqual(mock_index.add_documents.call_args.args[0][0]["id"], "pdd_NEW_1")

    @patch("infrastructure.search_meili.ensure_index_configured", return_value=True)
    @patch("infrastructure.search_meili.is_meili_available", return_value=True)
    @patch("infrastructure.search_meili.get_meili_client")
    def test_sync_products_diff_fail_closed_on_mongo_error_and_incomplete_scan(
        self, mock_get_client, _mock_avail, _mock_cfg
    ):
        """Fail-Closed：Mongo 异常或 Meili 分页未扫描完整时，绝不删除任何文档"""
        mock_client = MagicMock()
        mock_index = MagicMock()
        mock_client.index.return_value = mock_index
        mock_get_client.return_value = mock_client

        col = MagicMock()
        col.find.side_effect = RuntimeError("mongo down")
        mongo_db = SimpleNamespace(get_collection=lambda _name: col)
        self.assertEqual(sync_products_diff(mongo_db), {"upserted": 0, "deleted": 0, "skipped": 0})
        mock_index.get_documents.assert_not_called()
        mock_index.delete_documents.assert_not_called()

        col.find.side_effect = None
        col.find.return_value = [{"platform": "pdd", "product_id": "KEEP", "name": "保留"}]
        with patch("infrastructure.search_meili._fetch_meili_sync_map", return_value=({"ghost": 1}, False)):
            res = sync_products_diff(mongo_db)
        self.assertEqual(res, {"upserted": 0, "deleted": 0, "skipped": 0})
        mock_index.delete_documents.assert_not_called()
        mock_index.add_documents.assert_not_called()

    @patch("infrastructure.search_meili.is_meili_available", return_value=False)
    def test_sync_products_diff_unavailable_and_mark_unavailable_resets_config(self, _mock_avail):
        search_meili._INDEX_CONFIGURED = True
        search_meili._mark_unavailable()
        self.assertFalse(search_meili._INDEX_CONFIGURED)

        mongo_db = SimpleNamespace(get_collection=lambda _name: MagicMock())
        self.assertEqual(sync_products_diff(mongo_db), {"upserted": 0, "deleted": 0, "skipped": 0})

    @patch("infrastructure.search_meili.ensure_index_configured", return_value=True)
    @patch("infrastructure.search_meili.is_meili_available", return_value=True)
    @patch("infrastructure.search_meili.get_meili_client")
    def test_sync_all_products_pushes_active_and_cleans_stale(self, mock_get_client, _mock_avail, _mock_cfg):
        mock_client = MagicMock()
        mock_index = MagicMock()
        mock_client.index.return_value = mock_index
        mock_get_client.return_value = mock_client

        cursor_mock = MagicMock()
        cursor_mock.batch_size.return_value = [
            {"platform": "pdd", "product_id": "A1", "name": "商品A1"},
        ]
        col = MagicMock()
        col.count_documents.return_value = 1
        col.find.return_value = cursor_mock
        mongo_db = SimpleNamespace(get_collection=lambda _name: col)

        mock_index.get_documents.return_value = {
            "results": [{"id": "pdd_A1"}, {"id": "jd_GHOST"}],
            "total": 2,
        }
        synced = sync_all_products(mongo_db, batch_size=100)
        self.assertEqual(synced, 1)
        mock_index.delete_documents.assert_called_once_with(["jd_GHOST"])

    def test_meili_sync_worker_runs_periodically_and_stops_cleanly(self):
        calls = []
        done_two = threading.Event()

        def fake_sync(target, stop_event=None):
            calls.append((target, stop_event))
            if len(calls) >= 2:
                done_two.set()
            return {"upserted": 0, "deleted": 0, "skipped": 0}

        worker = MeiliSyncWorker(lambda: "repo-obj", interval_seconds=0.05, initial_delay_seconds=0.0)
        with patch("infrastructure.search_meili.sync_products_diff", side_effect=fake_sync):
            worker.start()
            self.assertTrue(done_two.wait(timeout=3.0), "MeiliSyncWorker 未能按周期触发同步")
            thread = worker._thread
            worker.stop()
        self.assertIsNotNone(thread)
        self.assertFalse(thread.is_alive())
        self.assertTrue(all(t == "repo-obj" for t, _ in calls))

    @patch("infrastructure.search_meili.ensure_index_configured", return_value=True)
    @patch("infrastructure.search_meili.is_meili_available", return_value=True)
    @patch("infrastructure.search_meili.get_meili_client")
    def test_sync_products_diff_upgrades_outdated_schema_ver(self, mock_get_client, _mock_avail, _mock_cfg):
        """即使 sync_ts 相同，旧文档缺少或低于当前 schema_ver 时也必须触发增量升级"""
        ts = datetime.datetime(2026, 11, 21, 6, 0, 0, tzinfo=datetime.timezone.utc)
        col = MagicMock()
        col.find.return_value = [{"platform": "pdd", "product_id": "OLD_SCHEMA", "name": "旧版本索引商品", "updated_at": ts}]
        mongo_db = SimpleNamespace(get_collection=lambda _name: col)

        mock_client = MagicMock()
        mock_index = MagicMock()
        mock_client.index.return_value = mock_index
        mock_get_client.return_value = mock_client
        mock_index.get_documents.return_value = {
            "results": [{"id": "pdd_OLD_SCHEMA", "sync_ts": int(ts.timestamp()), "schema_ver": 1}],
            "total": 1,
        }

        res = sync_products_diff(mongo_db)
        self.assertEqual(res, {"upserted": 1, "deleted": 0, "skipped": 0})
        pushed = mock_index.add_documents.call_args.args[0]
        self.assertEqual(pushed[0]["schema_ver"], MEILI_SCHEMA_VERSION)

    def test_partition_search_candidates_all_scenarios(self):
        """验证极简分桶函数在各类真实电商场景与无清洗数据降级下表现精确"""
        # 1. 鲜牛肉：生鲜牛肉进 L1/L2，狗粮与牛奶小芋头隔离进 L3
        beef_docs = [
            {"product_id": "B1", "name": "大伊 原切牛腱子 生鲜牛肉", "core_entities_raw": ["生鲜牛肉"], "core_entities_alias_raw": []},
            {"product_id": "B2", "name": "猫超 和牛牛腩块 生鲜牛肉", "core_entities_raw": ["牛腩块"], "core_entities_alias_raw": ["生鲜牛肉"]},
            {"product_id": "DOG", "name": "比乐原味鲜狗粮10kg牛肉味", "core_entities_raw": ["狗粮"], "core_entities_alias_raw": []},
            {"product_id": "TARO", "name": "京鲜生 云南牛奶小芋头", "core_entities_raw": ["小芋头"], "core_entities_alias_raw": []},
        ]
        l1, l2, l3 = partition_search_candidates("鲜牛肉", beef_docs)
        self.assertEqual([d["product_id"] for d in l1], ["B1"])
        self.assertEqual([d["product_id"] for d in l2], ["B2"])
        self.assertEqual([d["product_id"] for d in l3], ["DOG", "TARO"])

        # 2. 苹果手机：真 iPhone 进 L1，充电线/手机壳隔离进 L3；数量充足时屏蔽 L3
        phone_docs = [
            {"product_id": f"IP{i}", "name": f"Apple/苹果 iPhone 17 #{i}", "brand": "Apple", "core_entities_raw": ["手机"], "core_entities_alias_raw": []}
            for i in range(5)
        ] + [
            {"product_id": "CABLE", "name": "适用苹果手机数据线快充线", "core_entities_raw": ["数据线"], "core_entities_alias_raw": []},
            {"product_id": "CASE", "name": "苹果17手机壳防摔", "core_entities_raw": ["手机壳"], "core_entities_alias_raw": []},
        ]
        buckets = select_relevant_candidates("苹果手机", phone_docs, min_primary=5)
        kept_ids = [d["product_id"] for b in buckets for d in b]
        self.assertEqual(kept_ids, [f"IP{i}" for i in range(5)])

        # 3. 咖啡：真咖啡进 L1，咖啡味猫砂隔离进 L3
        coffee_docs = [
            {"product_id": "CF1", "name": "瑞幸浓缩黑咖啡", "core_entities_raw": ["黑咖啡"], "core_entities_alias_raw": []},
            {"product_id": "LITTER", "name": "肉垫速净咖啡纯木薯猫砂", "core_entities_raw": ["猫砂"], "core_entities_alias_raw": []},
        ]
        l1, l2, l3 = partition_search_candidates("咖啡", coffee_docs)
        self.assertEqual([d["product_id"] for d in l1], ["CF1"])
        self.assertEqual([d["product_id"] for d in l3], ["LITTER"])

        # 4. 牛肉：真酱牛肉进 L1，牛肉丸/牛肉辣酱进 L2，狗粮/方便面进 L3
        beef_broad = [
            {"product_id": "RAW", "name": "内蒙古酱牛肉500g", "core_entities_raw": ["酱牛肉"], "core_entities_alias_raw": []},
            {"product_id": "BALL", "name": "潮汕牛肉丸", "core_entities_raw": ["牛肉丸"], "core_entities_alias_raw": []},
            {"product_id": "NOODLE", "name": "康师傅红烧牛肉面", "core_entities_raw": ["方便面"], "core_entities_alias_raw": []},
        ]
        l1, l2, l3 = partition_search_candidates("牛肉", beef_broad)
        self.assertEqual([d["product_id"] for d in l1], ["RAW"])
        self.assertEqual([d["product_id"] for d in l2], ["BALL"])
        self.assertEqual([d["product_id"] for d in l3], ["NOODLE"])

        # 5. 无清洗数据新品（无 format_info / core_entities_raw）：绝不报错且正常进入 L1
        mixed_docs = [
            {"product_id": "FMT", "name": "伊利纯牛奶", "format_info": {"0": {"core_entities": [{"name": "纯牛奶", "score": 10}]}}},
            {"product_id": "NEW_RAW", "name": "光明鲜纯牛奶新品未清洗", "format_info": None},
        ]
        l1, l2, l3 = partition_search_candidates("纯牛奶", mixed_docs)
        self.assertEqual([d["product_id"] for d in l1], ["FMT", "NEW_RAW"])
        self.assertEqual(l3, [])

        # 6. 纯品牌词自适应提升：即使拼多多商品缺少 brand 且少数线报漏了品牌前缀，也不误杀无 brand 同品牌商品
        brand_docs = [
            {"product_id": "JD_B", "name": "维达抽纸100抽", "brand": "维达", "core_entities_raw": ["抽纸"], "core_entities_alias_raw": []},
            {"product_id": "PDD_NOBRAND", "name": "维达超韧卷纸", "brand": "", "core_entities_raw": ["卷纸"], "core_entities_alias_raw": ["维达卷纸"]},
        ]
        l1, l2, l3 = partition_search_candidates("维达", brand_docs)
        self.assertEqual([d["product_id"] for d in l1], ["JD_B", "PDD_NOBRAND"])
        self.assertEqual(l3, [])

        # 7. 冷门/型号词（L1+L2 < 5）：自动附带 L3 兜底，不返回空列表
        niche_docs = [
            {"product_id": "ACC1", "name": "适用iPhone 17磁吸手机壳", "core_entities_raw": ["手机壳"], "core_entities_alias_raw": []},
        ]
        buckets_niche = select_relevant_candidates("iPhone 17", niche_docs, min_primary=5)
        self.assertEqual([d["product_id"] for b in buckets_niche for d in b], ["ACC1"])

    def test_partition_search_candidates_variety_brand_model_and_accessory_isolation(self):
        """验证品种/米种、子品牌/系列、型号召回修复及跨类目/配件/纯本体隔离。"""
        # 1. 品种词“稻花香2号”与“稻花香2”：
        #    即便少数商品将“稻花香2号”误写入次本体，同品类“大米”商品（品种直击或标题共识）也必须全部进入 L1；
        #    跨类目电饭煲（无品种/品牌共识）隔离在 L3。
        rice_docs = [
            {
                "product_id": "R1_SEC",
                "name": "五稻田五常大米原粮稻花香2号5kg",
                "brand": "五稻田",
                "format_info": {"core_entities": [{"name": "五常大米", "score": 10}, {"name": "稻花香2号", "score": 8}], "decision_keywords": [{"attribute_name": "品种", "attribute_value": "稻花香2号", "score": 8}]},
            },
            {
                "product_id": "R2_DK",
                "name": "十月稻田原粮稻花香2号2.5kg",
                "brand": "十月稻田",
                "format_info": {"core_entities": [{"name": "大米", "score": 10}], "decision_keywords": [{"attribute_name": "品种", "attribute_value": "稻花香2号", "score": 9}]},
            },
            {
                "product_id": "R3_DK",
                "name": "七鲜特等五常大米5kg 2026新米稻花香2号",
                "brand": "",
                "format_info": {"core_entities": [{"name": "大米", "score": 10}], "decision_keywords": [{"attribute_name": "品种", "attribute_value": "稻花香2号", "score": 9}]},
            },
            {
                "product_id": "R4_DK_MIZHONG",
                "name": "十月稻田寒地五常大米10斤 原粮稻花香2号",
                "brand": "",
                "format_info": {"core_entities": [{"name": "大米", "score": 10}, {"name": "五常大米", "score": 9}], "decision_keywords": [{"attribute_name": "米种", "attribute_value": "稻花香2号", "score": 9}]},
            },
            {
                "product_id": "R5_TRUNC_DK",
                "name": "猫超臻选五常大米原粮稻花香2号5kg",
                "brand": "五米常香",
                "format_info": {"core_entities": [{"name": "大米", "score": 10}], "decision_keywords": [{"attribute_name": "品种", "attribute_value": "稻花香", "score": 10}]},
            },
            {
                "product_id": "COOKER_NOISE",
                "name": "稻花香2号专用煮饭锅电饭煲4L",
                "brand": "",
                "format_info": {"core_entities": [{"name": "电饭煲", "score": 10}], "decision_keywords": [{"attribute_name": "适用米种", "attribute_value": "稻花香2号", "score": 6}]},
            },
        ]
        for kw in ("稻花香2号", "稻花香2"):
            l1, l2, l3 = partition_search_candidates(kw, rice_docs)
            self.assertEqual([d["product_id"] for d in l1], ["R1_SEC", "R2_DK", "R3_DK", "R4_DK_MIZHONG", "R5_TRUNC_DK"], kw)
            self.assertEqual(l2, [], kw)
            self.assertEqual([d["product_id"] for d in l3], ["COOKER_NOISE"], kw)
            buckets = select_relevant_candidates(kw, rice_docs, min_primary=1)
            self.assertEqual([d["product_id"] for b in buckets for d in b], ["R1_SEC", "R2_DK", "R3_DK", "R4_DK_MIZHONG", "R5_TRUNC_DK"], kw)

        # 2. 子品牌/系列（平台 brand 为空，系列在 decision_keywords）及跨类目噪音隔离：
        series_docs = [
            {
                "product_id": "T_SEC",
                "name": "蒙牛特仑苏纯牛奶250ml*12盒",
                "brand": "",
                "format_info": {"core_entities": [{"name": "牛奶", "score": 10}], "decision_keywords": [{"attribute_name": "系列", "attribute_value": "特仑苏", "score": 9}]},
            },
            {
                "product_id": "T_BRAND",
                "name": "特仑苏低脂纯牛奶250ml*12盒",
                "brand": "",
                "format_info": {"core_entities": [{"name": "纯牛奶", "score": 10}], "decision_keywords": [{"attribute_name": "品牌", "attribute_value": "特仑苏", "score": 9}]},
            },
            {
                "product_id": "T_OMIT_DK",
                "name": "蒙牛特仑苏纯牛奶利乐梦幻盖250ml*10包",
                "brand": "",
                "format_info": {"core_entities": [{"name": "特仑苏纯牛奶", "score": 10}], "decision_keywords": [{"attribute_name": "品牌", "attribute_value": "蒙牛", "score": 9}]},
            },
            {
                "product_id": "T_PLAIN_MILK_OMIT",
                "name": "特仑苏全脂纯牛奶250ml*16盒",
                "brand": "",
                "format_info": {"core_entities": [{"name": "纯牛奶", "score": 10}], "decision_keywords": [{"attribute_name": "脂肪类型", "attribute_value": "全脂", "score": 8}]},
            },
            {
                "product_id": "T_COOKIE_NOISE",
                "name": "牛乳特仑苏曲奇饼干网红零食",
                "brand": "",
                "format_info": {"core_entities": [{"name": "曲奇饼干", "score": 10}], "decision_keywords": [{"attribute_name": "口味", "attribute_value": "牛乳特仑苏", "score": 7}]},
            },
        ]
        l1, l2, l3 = partition_search_candidates("特仑苏", series_docs)
        self.assertEqual([d["product_id"] for d in l1], ["T_SEC", "T_BRAND", "T_OMIT_DK", "T_PLAIN_MILK_OMIT"])
        self.assertEqual(l2, [])
        self.assertEqual([d["product_id"] for d in l3], ["T_COOKIE_NOISE"])

        # 3. 型号查询“iPhone 17”与“iphone”：真手机进 L1，适配机型手机壳隔离进 L3
        iphone_docs = [
            {
                "product_id": "IP17_PRO",
                "name": "Apple/苹果 iPhone 17 Pro 256GB 银色 5G手机",
                "brand": "",
                "format_info": {"core_entities": [{"name": "手机", "score": 10}], "decision_keywords": [{"attribute_name": "品牌", "attribute_value": "Apple", "score": 10}, {"attribute_name": "型号", "attribute_value": "iPhone 17 Pro", "score": 10}]},
            },
            {
                "product_id": "IP17_OMIT_MODEL",
                "name": "Apple/苹果 iPhone 17 256GB 白色 移动联通电信5G",
                "brand": "",
                "format_info": {"core_entities": [{"name": "手机", "score": 10}], "decision_keywords": [{"attribute_name": "品牌", "attribute_value": "Apple", "score": 10}]},
            },
            {
                "product_id": "IP_CASE_NOISE",
                "name": "适用iPhone 17 Pro Max磁吸手机壳保护壳",
                "brand": "",
                "format_info": {"core_entities": [{"name": "手机壳", "score": 10}], "decision_keywords": [{"attribute_name": "适配机型", "attribute_value": "iPhone 17 Pro Max", "score": 9}]},
            },
        ]
        for kw in ("iPhone 17", "iphone"):
            l1, l2, l3 = partition_search_candidates(kw, iphone_docs)
            self.assertEqual([d["product_id"] for d in l1], ["IP17_PRO", "IP17_OMIT_MODEL"], kw)
            self.assertEqual(l2, [], kw)
            self.assertEqual([d["product_id"] for d in l3], ["IP_CASE_NOISE"], kw)

        # 4. 纯本体词“牛奶”：真牛奶主导 head_entity_hits，杂项品种“牛奶哈密瓜”“牛奶小芋头”绝不漏入 L1/L2
        milk_docs = [
            {"product_id": "M1", "name": "伊利纯牛奶250ml*16盒", "format_info": {"core_entities": [{"name": "纯牛奶", "score": 10}]}},
            {"product_id": "M2", "name": "蒙牛纯牛奶250ml*24盒", "format_info": {"core_entities": [{"name": "纯牛奶", "score": 10}]}},
            {
                "product_id": "MELON_NOISE",
                "name": "现摘新鲜海南牛奶哈密瓜",
                "format_info": {"core_entities": [{"name": "哈密瓜", "score": 10}], "decision_keywords": [{"attribute_name": "品种", "attribute_value": "牛奶哈密瓜", "score": 8}]},
            },
            {
                "product_id": "TARO_NOISE",
                "name": "云南农家现挖牛奶小芋头软糯",
                "format_info": {"core_entities": [{"name": "芋头", "score": 10}], "decision_keywords": [{"attribute_name": "品种", "attribute_value": "牛奶", "score": 7}]},
            },
        ]
        l1, l2, l3 = partition_search_candidates("牛奶", milk_docs)
        self.assertEqual([d["product_id"] for d in l1], ["M1", "M2"])
        self.assertEqual(l2, [])
        self.assertEqual([d["product_id"] for d in l3], ["MELON_NOISE", "TARO_NOISE"])

    def test_partition_mixed_cjk_alnum_synonyms_same_category_and_search_alias(self):
        """验证无空格中英数混写（可乐888/iphone17）、同品类实体免杀（可口可乐雪碧）及 search_alias 索引构造。"""
        # 1. 可乐888 / 可乐 888 / 可口可乐雪碧 / 可口可乐雪碧888ml*12瓶 口味任选：拼多多粘连标题均不误杀
        coke_docs = [
            {
                "platform": "jd",
                "product_id": "JD_SPRITE_500",
                "name": "可口可乐雪碧柠檬味汽水碳酸饮料500ml*24瓶",
                "brand": "Coca-Cola/可口可乐",
                "format_info": {
                    "core_entities": [{"name": "雪碧", "score": 10}, {"name": "碳酸饮料", "score": 9}],
                    "decision_keywords": [{"attribute_name": "品牌", "attribute_value": "可口可乐", "score": 9}],
                },
            },
            {
                "platform": "jd",
                "product_id": "JD_888_2",
                "name": "可口可乐 可乐汽水 碳酸饮料 888ml 无糖的可乐888ml*2瓶",
                "brand": "",
                "format_info": {
                    "core_entities": [{"name": "碳酸饮料", "score": 10}, {"name": "可乐", "score": 8}],
                    "decision_keywords": [{"attribute_name": "品牌", "attribute_value": "可口可乐", "score": 9}],
                },
            },
            {
                "platform": "pdd",
                "product_id": "PDD_888_12",
                "name": "【新日期可口可乐雪碧芬达】888ml12瓶整箱装碳酸饮料夏日必备",
                "brand": "Coca-Cola/可口可乐",
                "format_info": {
                    "core_entities": [{"name": "碳酸饮料", "score": 10}, {"name": "汽水", "score": 9}],
                    "decision_keywords": [{"attribute_name": "品牌", "attribute_value": "可口可乐、雪碧、芬达", "score": 10}],
                },
                "deal_info": {
                    "is_deal_tip": True,
                    "raw_tip_title": "可口可乐雪碧888ml*12瓶 口味任选",
                    "clean_title": "可口可乐雪碧芬达888ml*12瓶整箱装口味任选",
                    "tutorial_text": "不可被收入检索的高噪教程文案",
                },
            },
            {
                "platform": "jd",
                "product_id": "CANDY_NOISE",
                "name": "可口可乐雪碧味气泡糖果软糖",
                "brand": "",
                "format_info": {"core_entities": [{"name": "糖果", "score": 10}]},
            },
        ]
        for kw in ("可乐888", "可乐 888"):
            l1, _l2, l3 = partition_search_candidates(kw, coke_docs[1:3])
            self.assertEqual([d["product_id"] for d in l1], ["JD_888_2", "PDD_888_12"], kw)
            self.assertEqual(l3, [], kw)

        l1_exact, _l2_exact, l3_exact = partition_search_candidates("可口可乐雪碧888ml*12瓶 口味任选", coke_docs[1:3])
        self.assertEqual([d["product_id"] for d in l1_exact], ["PDD_888_12"])
        self.assertEqual([d["product_id"] for d in l3_exact], ["JD_888_2"])

        l1_mix, _l2_mix, l3_mix = partition_search_candidates("可口可乐雪碧", [coke_docs[0], coke_docs[2], coke_docs[3]])
        self.assertEqual([d["product_id"] for d in l1_mix], ["JD_SPRITE_500", "PDD_888_12"])
        self.assertEqual([d["product_id"] for d in l3_mix], ["CANDY_NOISE"])

        # 2. iphone17 无空格型号同样隔离手机壳
        iphone_docs = [
            {
                "product_id": "IP17",
                "name": "Apple/苹果 iPhone 17 256GB 手机",
                "format_info": {"core_entities": [{"name": "手机", "score": 10}], "decision_keywords": [{"attribute_name": "型号", "attribute_value": "iPhone 17", "score": 10}]},
            },
            {
                "product_id": "IP17_CASE",
                "name": "适用iphone17磁吸防摔手机壳",
                "format_info": {"core_entities": [{"name": "手机壳", "score": 10}], "decision_keywords": [{"attribute_name": "适配机型", "attribute_value": "iPhone 17", "score": 9}]},
            },
        ]
        l1_ip, _l2_ip, l3_ip = partition_search_candidates("iphone17", iphone_docs)
        self.assertEqual([d["product_id"] for d in l1_ip], ["IP17"])
        self.assertEqual([d["product_id"] for d in l3_ip], ["IP17_CASE"])

        # 3. format_meili_doc 的 search_alias 仅保留粘连规格切分与活跃线报短标题，绝不泄漏教程文案或已过期线报
        meili_active = format_meili_doc(coke_docs[2])
        self.assertIn("888ml 12瓶", meili_active["search_alias"])
        self.assertIn("可口可乐雪碧888ml*12瓶 口味任选", meili_active["search_alias"])
        self.assertNotIn("高噪教程文案", meili_active["search_alias"])

        expired_doc = {**coke_docs[2], "deal_info": {**coke_docs[2]["deal_info"], "is_deal_tip": False}}
        meili_expired = format_meili_doc(expired_doc)
        self.assertIn("888ml 12瓶", meili_expired["search_alias"])
        self.assertNotIn("口味任选", meili_expired["search_alias"])

    def test_partition_search_candidates_anti_pollution_and_domain_guards(self):
        """验证单点防污染、第一主本体分层、假后缀隔离、跨场景降级及品牌/上位词界限。"""
        from infrastructure.search_meili import _expand_cjk_right_suffixes

        # 1. 方便面/泡面：绝不被单条含“面条”的方便面污染而把挂面捞进 L1；干脆面作为伴生主本体入 L2
        noodle_docs = [
            {"product_id": "N1", "name": "今麦郎方便面泡面袋装", "core_entities_raw": ["方便面", "泡面"]},
            {"product_id": "N2", "name": "白象方便面大骨面", "core_entities_raw": ["方便面", "泡面"]},
            {"product_id": "N3", "name": "康师傅红烧牛肉面整箱", "core_entities_raw": ["方便面", "泡面"]},
            {"product_id": "N4", "name": "统一汤达人方便面", "core_entities_raw": ["方便面"]},
            {"product_id": "N_OUTLIER", "name": "白象早餐面鸡蛋味一箱", "core_entities_raw": ["早餐面", "方便面", "面条"]},
            {"product_id": "GUA1", "name": "金沙河原味挂面早餐速食面5斤", "core_entities_raw": ["挂面", "面条"]},
            {"product_id": "GUA2", "name": "金龙鱼空心挂面早餐方便速食面条", "core_entities_raw": ["挂面", "面条"]},
            {"product_id": "SNACK", "name": "比比赞掌心干脆面干吃方便面", "core_entities_raw": ["干脆面", "方便面"]},
        ]
        for kw in ("方便面", "泡面"):
            l1, l2, l3 = partition_search_candidates(kw, noodle_docs)
            l1_ids = [d["product_id"] for d in l1]
            self.assertEqual(l1_ids, ["N1", "N2", "N3", "N4"], kw)
            self.assertEqual([d["product_id"] for d in l2], ["N_OUTLIER", "SNACK"], kw)
            self.assertEqual([d["product_id"] for d in l3], ["GUA1", "GUA2"], kw)

        # 2. 卷纸 & 抽纸 & 维达 抽纸：拦截手帕纸/跨品类抽纸
        tissue_docs = [
            {"product_id": "ROLL", "name": "雨森无芯卷纸卫生纸12卷", "core_entities_raw": ["卷纸", "卫生纸"], "brand": "雨森"},
            {"product_id": "DRAW", "name": "维达细韧抽纸24包卫生纸", "core_entities_raw": ["抽纸", "面巾纸"], "brand": "维达"},
            {"product_id": "HANK", "name": "维达手帕纸小包纸巾迷你抽纸卫生纸", "core_entities_raw": ["手帕纸", "纸巾"], "brand": "维达"},
        ]
        l1_r, _l2_r, l3_r = partition_search_candidates("卷纸", tissue_docs)
        self.assertEqual([d["product_id"] for d in l1_r], ["ROLL"])
        self.assertNotIn("HANK", [d["product_id"] for d in l1_r])
        self.assertNotIn("DRAW", [d["product_id"] for d in l1_r])

        for kw in ("抽纸", "维达 抽纸"):
            l1_d, _l2_d, _l3_d = partition_search_candidates(kw, tissue_docs)
            self.assertEqual([d["product_id"] for d in l1_d], ["DRAW"], kw)

        # 3. 牛肉干 & 鲜牛肉：拆分修饰词要求 >=2 字，防“牛+肉干”误中猪肉干及“鲜+牛肉”误中锁鲜熟牛肉
        meat_docs = [
            {"product_id": "PORK", "name": "恒臣珍风干猪肉干边角料鸡牛肉干", "core_entities_raw": ["风干猪肉干", "猪肉条"]},
            {"product_id": "BEEF_JERKY", "name": "张飞麻辣牛肉干500g", "core_entities_raw": ["麻辣牛肉干", "牛肉干"]},
            {"product_id": "FRESH_RAW", "name": "四方小灶进口原切牛肋条肉1kg生鲜牛肉", "core_entities_raw": ["牛肋条肉", "生鲜牛肉"]},
            {"product_id": "FRESH_B2", "name": "大庄园进口原切牛腱子生鲜牛肉", "core_entities_raw": ["牛腱子", "生鲜牛肉"]},
            {"product_id": "COOKED_LOCK", "name": "保真正宗五香牛肉真空锁鲜即食熟食牛肉", "core_entities_raw": ["牛肉"]},
        ]
        l1_bj, _l2_bj, l3_bj = partition_search_candidates("牛肉干", meat_docs[:2])
        self.assertEqual([d["product_id"] for d in l1_bj], ["BEEF_JERKY"])
        self.assertEqual([d["product_id"] for d in l3_bj], ["PORK"])

        l1_fb, _l2_fb, _l3_fb = partition_search_candidates("鲜牛肉", meat_docs[2:])
        self.assertEqual([d["product_id"] for d in l1_fb], ["FRESH_RAW", "FRESH_B2"])
        self.assertNotIn("COOKED_LOCK", [d["product_id"] for d in l1_fb])

        # 4. 假后缀隔离 & 跨场景降级：自动洗手机、豆奶粉、儿童玩具手机、宠物羊奶粉、擦鞋湿巾
        self.assertNotIn("手机", _expand_cjk_right_suffixes(["自动洗手机"]).split())
        self.assertNotIn("奶粉", _expand_cjk_right_suffixes(["豆奶粉"]).split())

        phone_guard_docs = [
            {"product_id": "PH1", "name": "朵唯4G学生手机", "core_entities_raw": ["手机", "学生手机"]},
            {"product_id": "WASH", "name": "米家自动洗手机泡沫洗手机", "core_entities_raw": ["自动洗手机"]},
            {"product_id": "TOY", "name": "儿童仿真手机玩具早教电话", "core_entities_raw": ["儿童仿真手机玩具", "玩具手机"]},
        ]
        l1_ph, l2_ph, l3_ph = partition_search_candidates("手机", phone_guard_docs)
        self.assertEqual([d["product_id"] for d in l1_ph], ["PH1"])
        self.assertIn("WASH", [d["product_id"] for d in l3_ph])
        self.assertIn("TOY", [d["product_id"] for d in l2_ph])

        milk_powder_docs = [
            {"product_id": "MP1", "name": "京东京造纯牛奶粉1kg", "core_entities_raw": ["牛奶粉", "奶粉"]},
            {"product_id": "SOY", "name": "维维豆奶粉660g*2袋", "core_entities_raw": ["豆奶粉"]},
            {"product_id": "PET_MP", "name": "幼犬宠物羊奶粉400g", "core_entities_raw": ["宠物羊奶粉", "羊奶粉"]},
        ]
        l1_mp, l2_mp, l3_mp = partition_search_candidates("奶粉", milk_powder_docs)
        self.assertEqual([d["product_id"] for d in l1_mp], ["MP1"])
        self.assertIn("PET_MP", [d["product_id"] for d in l2_mp])
        self.assertIn("SOY", [d["product_id"] for d in l3_mp])
        # 显式搜索限定词必须留在 L1
        self.assertEqual([d["product_id"] for d in partition_search_candidates("豆奶粉", milk_powder_docs)[0]], ["SOY"])
        self.assertEqual([d["product_id"] for d in partition_search_candidates("宠物羊奶粉", milk_powder_docs)[0]], ["PET_MP"])

        wipe_docs = [
            {"product_id": "W1", "name": "德佑便携纯水湿巾30包", "core_entities_raw": ["湿巾", "湿纸巾"]},
            {"product_id": "SHOE_W", "name": "答菲擦鞋湿巾小白鞋清洁湿巾", "core_entities_raw": ["擦鞋湿巾"]},
            {"product_id": "TOILET_W", "name": "丝飘湿厕纸清洁湿巾", "core_entities_raw": ["湿厕纸", "湿巾"]},
        ]
        l1_w, l2_w, _ = partition_search_candidates("湿巾", wipe_docs)
        self.assertEqual([d["product_id"] for d in l1_w], ["W1"])
        self.assertEqual({d["product_id"] for d in l2_w}, {"SHOE_W", "TOILET_W"})
        self.assertEqual([d["product_id"] for d in partition_search_candidates("擦鞋湿巾", wipe_docs)[0]], ["SHOE_W"])

        # 5. 少数派一次性用品降级 vs 多数派保留
        underwear_docs = [
            {"product_id": f"UW{i}", "name": f"纯棉男士内裤#{i}", "core_entities_raw": ["内裤"]}
            for i in range(4)
        ] + [
            {"product_id": "UW_DISP", "name": "一次性内裤旅行免洗5条", "core_entities_raw": ["一次性内裤"]},
        ]
        l1_uw, l2_uw, _ = partition_search_candidates("内裤", underwear_docs)
        self.assertEqual([d["product_id"] for d in l1_uw], [f"UW{i}" for i in range(4)])
        self.assertEqual([d["product_id"] for d in l2_uw], ["UW_DISP"])
        self.assertEqual([d["product_id"] for d in partition_search_candidates("一次性内裤", underwear_docs)[0]], ["UW_DISP"])

        cup_docs = [
            {"product_id": "C1", "name": "加厚纸杯50只", "core_entities_raw": ["纸杯"]},
            {"product_id": "C_DISP", "name": "加厚一次性纸杯100只", "core_entities_raw": ["一次性纸杯", "纸杯"]},
        ]
        l1_cup, _, _ = partition_search_candidates("纸杯", cup_docs)
        self.assertEqual([d["product_id"] for d in l1_cup], ["C1", "C_DISP"])

        # 6. 可乐/品牌前缀/上位词/共识免杀/未清洗降级
        cola_docs = [
            {"product_id": "COKE", "name": "百事可乐300ml*24瓶", "core_entities_raw": ["可乐", "汽水"], "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "百事可乐"}]}},
            {"product_id": "ELEC", "name": "百事可乐维动力电解质水450ml*15瓶", "core_entities_raw": ["电解质水", "运动饮料"], "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "百事可乐"}]}},
            {"product_id": "FANTA", "name": "芬达橙味888ml*12瓶", "brand": "Coca-Cola/可口可乐", "core_entities_raw": ["碳酸饮料"], "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "芬达"}]}},
        ]
        l1_coke, _, l3_coke = partition_search_candidates("可乐", cola_docs)
        self.assertEqual([d["product_id"] for d in l1_coke], ["COKE"])
        self.assertEqual({d["product_id"] for d in l3_coke}, {"ELEC", "FANTA"})

        power_docs = [
            {"product_id": "PB1", "name": "科希帝充电宝20000毫安", "core_entities_raw": ["充电宝", "移动电源"]},
            {"product_id": "WARM", "name": "迪士尼暖手宝充电宝二合一", "core_entities_raw": ["暖手宝", "充电宝"]},
        ]
        l1_pb, l2_pb, _ = partition_search_candidates("充电宝", power_docs)
        self.assertEqual([d["product_id"] for d in l1_pb], ["PB1"])
        self.assertEqual([d["product_id"] for d in l2_pb], ["WARM"])

        oil_docs = [
            {"product_id": "O1", "name": "福临门食用油调和油5L", "core_entities_raw": ["食用油"]},
            {"product_id": "O2", "name": "金龙鱼花生油食用油5L", "core_entities_raw": ["花生油", "食用油"]},
            {"product_id": "O3", "name": "鲁花菜籽油食用油5L", "core_entities_raw": ["菜籽油", "食用油"]},
        ]
        l1_oil, _, _ = partition_search_candidates("食用油", oil_docs)
        self.assertEqual([d["product_id"] for d in l1_oil], ["O1", "O2", "O3"])

        brand_prefix_docs = [
            {"product_id": "MANGO_REAL", "name": "海南小台农芒果4.5斤", "core_entities_raw": ["芒果"]},
            {"product_id": "MANGO_TV", "name": "芒果TV会员年卡", "core_entities_raw": ["视频会员"], "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "芒果TV"}]}},
            {"product_id": "LUCKIN", "name": "瑞幸咖啡浓缩咖啡液", "core_entities_raw": ["浓缩咖啡液"], "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "瑞幸咖啡"}]}},
        ]
        l1_mg, _, l3_mg = partition_search_candidates("芒果", brand_prefix_docs[:2])
        self.assertEqual([d["product_id"] for d in l1_mg], ["MANGO_REAL"])
        self.assertEqual([d["product_id"] for d in l3_mg], ["MANGO_TV"])
        l1_lk, _, _ = partition_search_candidates("瑞幸", brand_prefix_docs[2:])
        self.assertEqual([d["product_id"] for d in l1_lk], ["LUCKIN"])

        # 7. 红烧牛肉面高占比共识留存 & 苹果隔离第三方有线耳机 & 未清洗商品分流
        flavor_docs = [
            {"product_id": f"IML{i}", "name": f"康师傅红烧牛肉面#{i}", "core_entities_raw": ["方便面", "泡面"]}
            for i in range(4)
        ] + [
            {"product_id": "LI_XIAN_SHENG", "name": "李先生招牌红烧牛肉面", "core_entities_raw": ["红烧牛肉面"]},
        ]
        l1_fl, _, _ = partition_search_candidates("红烧牛肉面", flavor_docs)
        self.assertEqual(len(l1_fl), 5)

        apple_docs = [
            {"product_id": f"AP{i}", "name": f"陕西红富士苹果#{i}", "core_entities_raw": ["苹果"]}
            for i in range(4)
        ] + [
            {"product_id": "EAR", "name": "品胜有线耳机适用安卓苹果", "brand": "品胜", "core_entities_raw": ["有线耳机"]},
        ]
        l1_ap, _, l3_ap = partition_search_candidates("苹果", apple_docs)
        self.assertEqual([d["product_id"] for d in l1_ap], [f"AP{i}" for i in range(4)])
        self.assertEqual([d["product_id"] for d in l3_ap], ["EAR"])

        unfmt_docs = [
            {"product_id": f"FM{i}", "name": f"海南芒果#{i}", "core_entities_raw": ["芒果"]}
            for i in range(3)
        ] + [
            {"product_id": "CANDY_RAW", "name": "网红芒果软糖未清洗", "format_info": None},
        ]
        l1_uf, l2_uf, _ = partition_search_candidates("芒果", unfmt_docs)
        self.assertEqual([d["product_id"] for d in l1_uf], ["FM0", "FM1", "FM2"])
        self.assertEqual([d["product_id"] for d in l2_uf], ["CANDY_RAW"])

    def test_partition_numeric_and_alnum_model_token_boundaries(self):
        """中英数混写型号检索必须守住数字与SKU边界，不放行 15000/15%/PG15/P15ZM/2026 等伪命中。"""
        xiaomi_docs = [
            {
                "product_id": "XM15_FMT",
                "name": "小米（MI）15/15Pro手机正品徕卡光学镜头",
                "core_entities_raw": ["手机"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "小米"}, {"attribute_name": "型号", "attribute_value": "小米15"}]},
            },
            {
                "product_id": "XM15_RAW",
                "name": "小米（MI）15 256GB 白色手机",
                "format_info": None,
            },
            {
                "product_id": "PB_15000",
                "name": "酷态科CP26电能块自带线电芯15000毫安时适用小米",
                "brand": "酷态科",
                "core_entities_raw": ["充电宝"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "酷态科"}]},
            },
            {
                "product_id": "AC_PG15",
                "name": "小米空调 巨省电 26款 1.5匹挂机 35GW-PG15/V1A1",
                "core_entities_raw": ["空调挂机", "空调"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "小米"}, {"attribute_name": "型号", "attribute_value": "35GW-PG15/V1A1"}]},
            },
            {
                "product_id": "PB_P15ZM",
                "name": "小米自带线充电宝10000 22.5w便携",
                "core_entities_raw": ["充电宝"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "小米"}, {"attribute_name": "型号", "attribute_value": "P15ZM"}]},
            },
            {
                "product_id": "NB_15PCT",
                "name": "【国补至高15%】小米红米笔记本电脑 REDMI Book 14",
                "core_entities_raw": ["笔记本电脑"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "小米"}]},
            },
            {
                "product_id": "WASHER_DEC15",
                "name": "小米米家Pro波轮洗衣机大容量10kg",
                "deal_info": {"is_deal_tip": True, "raw_tip_title": "券后764.15元 小米洗衣机"},
                "core_entities_raw": ["波轮洗衣机", "洗衣机"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "小米"}]},
            },
        ]
        l1_xm, l2_xm, l3_xm = partition_search_candidates("小米15", xiaomi_docs)
        self.assertEqual({d["product_id"] for d in l1_xm}, {"XM15_FMT", "XM15_RAW"})
        for bad_id in ("PB_15000", "AC_PG15", "PB_P15ZM", "NB_15PCT", "WASHER_DEC15"):
            self.assertNotIn(bad_id, [d["product_id"] for d in l1_xm])
        self.assertIn("PB_15000", [d["product_id"] for d in l3_xm])
        self.assertIn("WASHER_DEC15", [d["product_id"] for d in l3_xm])

        iphone_docs = [
            {
                "product_id": "IP17_GLUED",
                "name": "Apple iPhone17 Pro 256GB 银色手机",
                "brand": "Apple/苹果",
                "core_entities_raw": ["iPhone 17 Pro", "手机"],
                "format_info": {"decision_keywords": [{"attribute_name": "型号", "attribute_value": "iPhone17 Pro"}]},
            },
            {
                "product_id": "IP17_SPACED",
                "name": "Apple/苹果 iPhone 17 256GB 黑色",
                "brand": "Apple/苹果",
                "core_entities_raw": ["iPhone 17", "手机"],
            },
        ]
        l1_ip, _, _ = partition_search_candidates("iPhone 17", iphone_docs)
        self.assertEqual([d["product_id"] for d in l1_ip], ["IP17_GLUED", "IP17_SPACED"])

        cola888_docs = [
            {
                "product_id": "C888_A",
                "name": "可口可乐 888ml*12瓶整箱",
                "core_entities_raw": ["可乐", "碳酸饮料"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "可口可乐"}]},
            },
            {
                "product_id": "C888_B",
                "name": "【可口可乐雪碧芬达】888ml12瓶整箱",
                "core_entities_raw": ["碳酸饮料"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "可口可乐"}]},
            },
        ]
        l1_c888, _, _ = partition_search_candidates("可乐888", cola888_docs)
        self.assertEqual([d["product_id"] for d in l1_c888], ["C888_A", "C888_B"])
        l1_c12, _, _ = partition_search_candidates("可乐 12瓶", cola888_docs)
        self.assertEqual([d["product_id"] for d in l1_c12], ["C888_A", "C888_B"])

        rice_docs = [
            {
                "product_id": "RICE_2",
                "name": "十月稻田五常大米稻花香2号 5kg",
                "core_entities_raw": ["稻花香2号大米", "五常大米"],
            },
            {
                "product_id": "RICE_2026",
                "name": "2026年新米十月稻田稻花香大米 5kg号装",
                "core_entities_raw": ["五常大米"],
            },
        ]
        l1_rice, _, l3_rice = partition_search_candidates("稻花香2号", rice_docs)
        self.assertEqual([d["product_id"] for d in l1_rice], ["RICE_2"])
        self.assertEqual([d["product_id"] for d in l3_rice], ["RICE_2026"])

    def test_partition_query_word_order_and_unspaced_compound_normalization(self):
        """验证反序无空格/有空格查询（如 方便面康师傅 / 方便面 康师傅 / 泡面整箱）统一对齐，同时不误伤配件与复合实体词。"""
        # 1. 方便面康师傅 / 方便面 康师傅 / 康师傅方便面 / 康师傅 方便面：含 1 条脏本体也不误杀其余 3 条真品
        ksf_docs = [
            {
                "product_id": "KSF_DIRTY",
                "name": "康师傅方便面泡面劲爽桶装红烧牛肉面",
                "brand": "",
                "core_entities_raw": ["方便面", "康师傅"],  # 脏数据：品牌误入次主本体
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "康师傅"}]},
            },
            {
                "product_id": "KSF_1",
                "name": "康师傅方便面经典红烧牛肉面24袋整箱",
                "brand": "康师傅",
                "core_entities_raw": ["方便面", "泡面"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "康师傅"}]},
            },
            {
                "product_id": "KSF_2",
                "name": "康师傅方便面老坛酸菜牛肉桶面12桶",
                "brand": "康师傅",
                "core_entities_raw": ["方便面"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "康师傅"}]},
            },
            {
                "product_id": "KSF_3",
                "name": "康师傅经典红烧牛肉12桶装整箱泡面",
                "brand": "康师傅",
                "core_entities_raw": ["桶装方便面", "方便面"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "康师傅"}]},
            },
            {
                "product_id": "KSF_GIFT_NOISE",
                "name": "巨型康师傅方便面网红生日礼盒空箱",
                "brand": "",
                "core_entities_raw": ["生日礼盒"],
                "format_info": {"decision_keywords": [{"attribute_name": "品牌", "attribute_value": "康师傅"}]},
            },
        ]
        for kw in ("方便面康师傅", "方便面 康师傅", "康师傅方便面", "康师傅 方便面"):
            l1, _l2, l3 = partition_search_candidates(kw, ksf_docs)
            self.assertEqual(
                {d["product_id"] for d in l1},
                {"KSF_DIRTY", "KSF_1", "KSF_2", "KSF_3"},
                kw,
            )
            self.assertIn("KSF_GIFT_NOISE", [d["product_id"] for d in l3], kw)

        # 2. 泡面整箱 / 方便面整箱 / 整箱泡面 / 泡面 整箱：无空格与同义词反序均不误杀
        box_noodle_docs = [
            {"product_id": "BN1", "name": "【整箱24袋】经典红烧牛肉面方便面整箱批发泡面", "core_entities_raw": ["方便面", "泡面"]},
            {"product_id": "BN2", "name": "白象方便面大骨面整箱批发24袋", "core_entities_raw": ["方便面"]},
            {"product_id": "BN3", "name": "统一老坛酸菜牛肉面24袋整箱装", "core_entities_raw": ["方便面", "泡面"]},
        ]
        for kw in ("泡面整箱", "泡面 整箱", "方便面整箱", "方便面 整箱", "整箱泡面", "整箱方便面"):
            l1, _l2, l3 = partition_search_candidates(kw, box_noodle_docs)
            self.assertEqual({d["product_id"] for d in l1}, {"BN1", "BN2", "BN3"}, kw)
            self.assertEqual(l3, [], kw)

        # 3. 反例安全保护：手机支架 / 牛奶巧克力 / 牛肉方便面绝不被反拆而放进手机/纯牛奶/生鲜牛肉
        bracket_docs = [
            {"product_id": "STAND_1", "name": "铝合金桌面手机支架折叠懒人支架", "core_entities_raw": ["手机支架"]},
            {"product_id": "STAND_2", "name": "磁吸车载手机支架导航架", "core_entities_raw": ["手机支架"]},
            {"product_id": "PHONE_TRAP", "name": "小米5G智能手机买即送桌面支架", "core_entities_raw": ["手机"]},
        ]
        l1_st, _l2_st, l3_st = partition_search_candidates("手机支架", bracket_docs)
        self.assertEqual({d["product_id"] for d in l1_st}, {"STAND_1", "STAND_2"})
        self.assertEqual([d["product_id"] for d in l3_st], ["PHONE_TRAP"])

        choco_docs = [
            {"product_id": "CH1", "name": "德芙丝滑牛奶巧克力252g", "core_entities_raw": ["牛奶巧克力", "巧克力"]},
            {"product_id": "CH2", "name": "健达缤纷乐牛奶巧克力零食", "core_entities_raw": ["牛奶巧克力"]},
            {"product_id": "MILK_TRAP", "name": "伊利纯牛奶巧克力风味早餐奶", "core_entities_raw": ["牛奶"]},
        ]
        l1_ch, _l2_ch, l3_ch = partition_search_candidates("牛奶巧克力", choco_docs)
        self.assertEqual({d["product_id"] for d in l1_ch}, {"CH1", "CH2"})
        self.assertEqual([d["product_id"] for d in l3_ch], ["MILK_TRAP"])


if __name__ == "__main__":
    unittest.main()
