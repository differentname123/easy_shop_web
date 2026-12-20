# -*- coding: utf-8 -*-
"""商品仓储确定性回归测试：无外部 API、无真实 MongoDB。"""
import datetime
import re
import threading
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from bson import ObjectId
from bson.decimal128 import Decimal128
from pymongo.errors import DuplicateKeyError
from pymongo.results import UpdateResult

from config import PROMOTION_LINK_TTL
from repositories.product_repo import ProductRepository


class MemoryCursor:
    """仅实现仓储实际使用的排序、分页和超时链式接口。"""

    def __init__(self, docs, calls):
        self.docs = docs
        self.calls = calls
        self.offset = 0
        self.size = None

    def sort(self, spec):
        self.calls.append(("sort", spec))
        for key, direction in reversed(spec):
            self.docs.sort(
                key=lambda doc, k=key: (0, 0) if doc.get(k) is None else (1, doc.get(k)),
                reverse=direction < 0,
            )
        return self

    def skip(self, count):
        self.calls.append(("skip", count))
        self.offset = count
        return self

    def limit(self, count):
        self.calls.append(("limit", count))
        self.size = count
        return self

    def max_time_ms(self, milliseconds):
        self.calls.append(("max_time_ms", milliseconds))
        return self

    def __iter__(self):
        end = None if self.size is None else self.offset + self.size
        return iter(self.docs[self.offset:end])


class MemoryCollection:
    """覆盖本仓储使用的 Mongo 更新子集，并实际检查旧复合唯一索引。"""

    def __init__(self):
        self.docs = []
        self.indexes = []
        self.queries = []
        self.projections = []
        self.cursor_calls = []
        self.write_calls = []
        self.lock = threading.RLock()

    def create_index(self, keys, **kwargs):
        self.indexes.append((keys, kwargs))

    @staticmethod
    def get_path(doc, path):
        current = doc
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                return False, None
            current = current[part]
        return True, current

    @staticmethod
    def expression(doc, value, variables=None):
        """仅支持可展示价格条件使用的表达式；未知操作立即失败。"""
        variables = variables or {}
        if isinstance(value, str) and value.startswith("$$"):
            return variables[value[2:]]
        if isinstance(value, str) and value.startswith("$"):
            return MemoryCollection.get_path(doc, value[1:])[1]
        if not isinstance(value, dict):
            return value
        op, args = next(iter(value.items()))
        evaluate = lambda item: MemoryCollection.expression(doc, item, variables)
        if op == "$let":
            bindings = {key: evaluate(item) for key, item in args["vars"].items()}
            return MemoryCollection.expression(doc, args["in"], {**variables, **bindings})
        if op == "$ifNull":
            first = evaluate(args[0])
            return first if first is not None else evaluate(args[1])
        if op == "$convert":
            assert args["to"] == "double"
            number = evaluate(args["input"])
            if number is None:
                return args["onNull"]
            try:
                return float(number.to_decimal() if isinstance(number, Decimal128) else number)
            except (TypeError, ValueError, OverflowError):
                return args["onError"]
        if op == "$type":
            number = evaluate(args)
            for python_type, mongo_type in ((bool, "bool"), (str, "string"), (int, "int"),
                                            (float, "double"), (Decimal128, "decimal")):
                if isinstance(number, python_type):
                    return mongo_type
            return "null" if number is None else "unsupported"
        if op == "$and":
            return all(evaluate(item) for item in args)
        if op == "$or":
            return any(evaluate(item) for item in args)
        left, right = (evaluate(item) for item in args)
        if op == "$eq":
            return MemoryCollection.equal(left, right)
        if op == "$ne":
            return not MemoryCollection.equal(left, right)
        if op == "$in":
            return any(MemoryCollection.equal(left, candidate) for candidate in right)
        if op == "$gte":
            return left is not None and left >= right
        if op == "$lt":
            return left is not None and left < right
        raise AssertionError(f"unsupported expression: {op}")

    @staticmethod
    def _coerce_comparable(left, right):
        if isinstance(left, datetime.datetime) and isinstance(right, datetime.datetime):
            def bson_time(value):
                value = (value.replace(tzinfo=datetime.timezone.utc) if value.tzinfo is None
                         else value.astimezone(datetime.timezone.utc))
                return value.replace(microsecond=value.microsecond // 1000 * 1000)
            return bson_time(left), bson_time(right)
        return left, right

    @staticmethod
    def _is_mongo_type(val, type_name):
        if type_name == "number":
            return isinstance(val, (int, float, Decimal128)) and not isinstance(val, bool)
        if type_name == "string":
            return isinstance(val, str)
        if type_name in ("int", "long"):
            return isinstance(val, int) and not isinstance(val, bool)
        if type_name == "double":
            return isinstance(val, float)
        if type_name == "bool":
            return isinstance(val, bool)
        return False

    @staticmethod
    def matches(doc, query):
        for key, value in query.items():
            if key == "$and":
                matched = all(MemoryCollection.matches(doc, branch) for branch in value)
            elif key == "$or":
                matched = any(MemoryCollection.matches(doc, branch) for branch in value)
            elif key == "$nor":
                matched = not any(MemoryCollection.matches(doc, branch) for branch in value)
            elif key == "$expr":
                matched = MemoryCollection.expression(doc, value)
            elif isinstance(value, dict):
                exists, field_val = MemoryCollection.get_path(doc, key)
                matched = True
                for op, operand in value.items():
                    if op == "$regex":
                        flags = re.I if value.get("$options") == "i" else 0
                        values = field_val if isinstance(field_val, list) else [field_val]
                        matched = matched and any(isinstance(item, str) and re.search(operand, item, flags) for item in values)
                    elif op == "$exists":
                        matched = matched and (exists == operand)
                    elif op == "$eq":
                        matched = matched and MemoryCollection.equal(field_val, operand)
                    elif op == "$ne":
                        matched = matched and not MemoryCollection.equal(field_val, operand)
                    elif op == "$in":
                        matched = matched and any(MemoryCollection.equal(field_val, cand) for cand in operand)
                    elif op == "$type":
                        candidates = operand if isinstance(operand, list) else [operand]
                        matched = matched and any(MemoryCollection._is_mongo_type(field_val, t) for t in candidates)
                    elif op == "$gt":
                        l_v, r_v = MemoryCollection._coerce_comparable(field_val, operand)
                        if isinstance(l_v, datetime.datetime) and isinstance(r_v, datetime.datetime):
                            matched = matched and (l_v > r_v)
                        else:
                            matched = matched and (
                                isinstance(l_v, (int, float)) and not isinstance(l_v, bool)
                                and isinstance(r_v, (int, float)) and not isinstance(r_v, bool)
                                and l_v > r_v
                            )
                    elif op == "$gte":
                        l_v, r_v = MemoryCollection._coerce_comparable(field_val, operand)
                        if isinstance(l_v, datetime.datetime) and isinstance(r_v, datetime.datetime):
                            matched = matched and (l_v >= r_v)
                        else:
                            matched = matched and isinstance(l_v, (int, float)) and not isinstance(l_v, bool) and l_v >= r_v
                    elif op == "$lt":
                        l_v, r_v = MemoryCollection._coerce_comparable(field_val, operand)
                        if isinstance(l_v, datetime.datetime) and isinstance(r_v, datetime.datetime):
                            matched = matched and (l_v < r_v)
                        else:
                            matched = matched and isinstance(l_v, (int, float)) and not isinstance(l_v, bool) and l_v < r_v
                    elif op != "$options":
                        raise AssertionError(f"unsupported field operator: {op}")
            else:
                _, field_val = MemoryCollection.get_path(doc, key)
                matched = MemoryCollection.equal(field_val, value)
            if not matched:
                return False
        return True

    @staticmethod
    def equal(left, right):
        if isinstance(left, bool) != isinstance(right, bool):
            return False
        # Mongo 日期查询按 UTC 毫秒比较，不能依赖 Python aware/naive 相等。
        l_v, r_v = MemoryCollection._coerce_comparable(left, right)
        return l_v == r_v

    @staticmethod
    def project(doc, projection):
        if projection is None:
            return deepcopy(doc)
        result = {}
        for path, enabled in projection.items():
            if not enabled:
                continue
            found, value = MemoryCollection.get_path(doc, path)
            if not found:
                continue
            parts = path.split(".")
            target = result
            for part in parts[:-1]:
                if not isinstance(target.get(part), dict):
                    target[part] = {}
                target = target[part]
            target[parts[-1]] = deepcopy(value)
        return result

    def find_one(self, query, projection=None):
        with self.lock:
            self.queries.append(deepcopy(query))
            self.projections.append(deepcopy(projection))
            for doc in self.docs:
                if self.matches(doc, query):
                    # 直接注入的旧文档 fixture 也遵循 Mongo 文档总有 _id 的约定。
                    doc.setdefault("_id", ObjectId())
                    return self.project(doc, projection)
            return None

    def find(self, query, projection=None):
        self.queries.append(deepcopy(query))
        self.projections.append(deepcopy(projection))
        docs = [self.project(doc, projection) for doc in self.docs if self.matches(doc, query)]
        return MemoryCursor(docs, self.cursor_calls)

    def distinct(self, field, query):
        self.queries.append(deepcopy(query))
        return list(dict.fromkeys(doc.get(field) for doc in self.docs if self.matches(doc, query)))

    def count_documents(self, query, **_kwargs):
        self.queries.append(deepcopy(query))
        return sum(1 for doc in self.docs if self.matches(doc, query))

    def update_one(self, query, update, upsert=False):
        with self.lock:
            self.write_calls.append((deepcopy(query), deepcopy(update), upsert))
            if set(update.get("$set", {})) & set(update.get("$setOnInsert", {})):
                raise ValueError("MongoDB rejects conflicting update paths")
            index = next((i for i, doc in enumerate(self.docs) if self.matches(doc, query)), None)
            inserted = index is None
            if inserted and not upsert:
                return UpdateResult({"n": 0, "nModified": 0}, acknowledged=True)
            if inserted:
                doc = {key: deepcopy(value) for key, value in query.items()
                       if not key.startswith("$") and not isinstance(value, dict)}
                doc.update(deepcopy(update.get("$setOnInsert", {})))
            else:
                doc = deepcopy(self.docs[index])
            doc.update(deepcopy(update.get("$set", {})))
            doc.setdefault("_id", ObjectId())
            identity = (doc.get("platform"), doc.get("product_id"))
            for i, other in enumerate(self.docs):
                if i != index and (other.get("platform"), other.get("product_id")) == identity:
                    raise DuplicateKeyError("duplicate unique(platform, product_id)")
                if i != index and other.get("_id") == doc["_id"]:
                    raise DuplicateKeyError("duplicate unique(_id)")
            modified = not inserted and doc != self.docs[index]
            if inserted:
                self.docs.append(doc)
            else:
                self.docs[index] = doc
            raw_result = {"n": 1, "nModified": int(modified)}
            if inserted:
                raw_result["upserted"] = doc["_id"]
            return UpdateResult(raw_result, acknowledged=True)

    def bulk_write(self, operations, ordered=False):
        inserted = modified = 0
        for operation in operations:
            result = self.update_one(operation._filter, operation._doc, upsert=operation._upsert)
            inserted += int(result.upserted_id is not None)
            modified += result.modified_count
        return SimpleNamespace(upserted_count=inserted, modified_count=modified)


class TestProductRepository(unittest.TestCase):
    def setUp(self):
        self.col = MemoryCollection()
        db = SimpleNamespace(get_collection=lambda name: self.col)
        self.repo = ProductRepository(db_instance=db)

    def test_known_zero_values_do_not_fall_back_to_positive_fields(self):
        doc = {
            "platform": "pdd", "product_id": "100", "activity_price": 0,
            "price": 99, "original_price": 0, "saved_price": 0,
            "coupon_amount": 0, "has_coupon": False, "commission_amount": 0,
        }
        for normalize in (self.repo._normalize_doc_summary, self.repo._normalize_doc):
            result = normalize(doc)
            for key in ("price", "original_price", "saved_price", "coupon_amount", "commission_amount", "commission_rate"):
                self.assertEqual(result[key], 0, key)
            self.assertFalse(result["has_coupon"])
        explicit = self.repo._normalize_doc_summary({
            "product_id": "1", "activity_price": 10, "commission_amount": 0, "commission_rate": 0,
        })
        self.assertEqual(explicit["commission_rate"], 0)

    def test_zero_saved_price_and_false_coupon_are_not_inferred_from_discount(self):
        result = self.repo._normalize_doc_summary({
            "product_id": "1", "activity_price": 80, "original_price": 100,
            "saved_price": 0, "coupon_amount": 0, "has_coupon": False,
        })
        self.assertEqual(result["saved_price"], 0)
        self.assertEqual(result["coupon_amount"], 0)
        self.assertFalse(result["has_coupon"])

    def test_zero_or_missing_commission_does_not_create_a_payout(self):
        for commission in (0, None):
            self.assertEqual(self.repo._calc_commission(100, commission), (0.0, 0.0))
        self.assertEqual(self.repo._calc_commission(50, 5), (10.0, 5.0))
        self.assertEqual(self.repo._calc_commission(0, 5), (0.0, 5.0))

    def test_summary_and_detail_share_money_and_identity_mapping(self):
        payload = {
            "platform": "tb", "goods_id": "AB12", "goods_sign": "SIGN",
            "name": "真实商品", "price": 0, "min_group_price_yuan": 99,
            "original_price": 0, "coupon_amount": 0, "coupon_discount_yuan": 10,
            "has_coupon": False, "commission_amount": 0, "estimated_commission_yuan": 10,
            "brand_name": "真实品牌", "category_name": "食品", "sales_tip": 0,
        }
        summary_filter, summary = self.repo._build_product_update(payload, detail=False)
        detail_filter, detail = self.repo._build_product_update(payload, detail=True)
        self.assertEqual(summary_filter, detail_filter)
        for key in ("platform", "product_id", "goods_sign", "name", "activity_price", "price",
                    "original_price", "saved_price", "coupon_amount", "has_coupon",
                    "commission_amount", "brand", "category", "sales_tip"):
            self.assertEqual(summary["$set"][key], detail["$set"][key], key)
        self.assertEqual(summary["$set"]["activity_price"], 0)
        self.assertEqual(summary["$set"]["commission_amount"], 0)
        self.assertEqual(summary["$set"]["platform"], "taobao")
        self.assertEqual(summary["$setOnInsert"]["source"], "taobao_recommend_stream")
        self.assertNotIn("source", summary["$set"])

    def test_detail_roundtrip_preserves_real_provider_fields(self):
        detail = {
            "platform": "pdd", "goods_id": "100", "goods_sign": "SIGN100",
            "name": "商品", "price": 20, "original_price": 30,
            "coupon_amount": 10, "has_coupon": True, "commission_amount": 0,
            "commission_rate": 0, "brand_name": "真实品牌", "category_name": "食品",
            "mall_name": "真实店铺", "desc": "来源描述", "product_url": "https://example.com/100",
            "image_url": "https://img.example.com/1", "carousel_images": ["https://img.example.com/1", "https://img.example.com/2"],
            "detail_tags": ["来源标签"], "unified_tags": ["平台标签"],
            "service_guarantees": ["仅来源明确承诺"], "shop_ratings": {"desc_score": "3.2"},
            "specs": [{"label": "净重", "value": "500g"}],
            "coupon_info": {"coupon_remain_quantity": 0, "coupon_total_quantity": 7, "valid_tip": "已过期"},
            "search_id": "SEARCH-1",
        }
        self.assertTrue(self.repo.upsert_product_detail(detail))
        result = self.repo.get_product_detail("SIGN100", platform="pdd", key_type="sign")
        for key in ("desc", "product_url", "carousel_images", "detail_tags", "unified_tags",
                    "service_guarantees", "shop_ratings", "specs", "coupon_info", "search_id", "mall_name"):
            self.assertEqual(result[key], detail[key], key)
        self.assertEqual(result["goods_id"], "100")
        self.assertEqual(result["product_id"], "100")
        self.assertEqual(result["brand_name"], "真实品牌")
        self.assertEqual(result["category_name"], "食品")
        self.assertIsInstance(result["detail_updated_at"], datetime.datetime)
        self.assertNotIn("promotion_url", result)
        self.assertNotIn("_id", result)
        result["coupon_info"]["coupon_remain_quantity"] = 999
        self.assertEqual(self.col.docs[0]["coupon_info"]["coupon_remain_quantity"], 0)

    def test_unknown_detail_fields_are_empty_not_fixed_commercial_claims(self):
        result = self.repo._normalize_doc({"product_id": "1", "activity_price": 100})
        for key in ("detail_tags", "service_guarantees", "specs"):
            self.assertEqual(result[key], [])
        for key in ("shop_ratings", "coupon_info"):
            self.assertEqual(result[key], {})
        self.assertEqual(result["desc"], "")
        self.assertIsNone(result["detail_updated_at"])
        self.assertEqual(result["commission_amount"], 0)

    def test_summary_does_not_overwrite_missing_curated_or_rich_fields(self):
        self.repo.upsert_product_detail({
            "goods_id": "100", "goods_sign": "SIGN100", "name": "商品", "price": 10,
            "brand": "真实品牌", "category": "食品", "mall_name": "真实店铺",
            "desc": "来源详情", "product_url": "https://example.com/100",
            "carousel_images": ["https://img.example.com/a"],
            "detail_tags": ["真实标签"], "coupon_info": {"coupon_remain_quantity": 0},
        })
        before = deepcopy(self.col.docs[0])
        self.repo.upsert_home_products([{
            "goods_id": "100", "name": "新标题", "price": 9,
            "brand_name": "", "category": None,
            "desc": "摘要不得写入", "coupon_info": {"coupon_remain_quantity": 8900},
        }], channel_type=5)
        stored = self.col.docs[0]
        for key in ("brand", "category", "mall_name", "desc", "product_url", "goods_sign",
                    "carousel_images", "detail_tags", "coupon_info", "detail_updated_at"):
            self.assertEqual(stored[key], before[key], key)
        self.assertEqual(stored["name"], "新标题")
        self.assertEqual(stored["activity_price"], 9)
        self.assertEqual(stored["channel_type"], 5)

    def test_summary_can_update_explicit_brand_and_category(self):
        self.repo.upsert_home_products([{"goods_id": "100", "brand": "旧", "category": "旧类"}])
        self.repo.upsert_home_products([{"goods_id": "100", "brand_name": "新", "category_name": "新类"}])
        self.assertEqual(self.col.docs[0]["brand"], "新")
        self.assertEqual(self.col.docs[0]["category"], "新类")

    def test_partial_price_update_preserves_known_original_price(self):
        self.repo.upsert_home_products([{"goods_id": "100", "price": 80, "original_price": 100}])
        self.repo.upsert_home_products([{"goods_id": "100", "price": 0}])
        self.assertEqual(self.col.docs[0]["activity_price"], 0)
        self.assertEqual(self.col.docs[0]["price"], 100)
        self.assertEqual(self.col.docs[0]["original_price"], 100)

    def test_summary_material_url_is_persisted_without_creating_a_detail_clock(self):
        url = "https://item.jd.com/123.html"
        self.assertEqual(self.repo.upsert_home_products([{
            "platform": "jd", "goods_id": "123", "name": "摘要商品", "price": 10,
            "product_url": f"  {url}  ", "desc": "摘要不得冒充详情",
            "detail_updated_at": datetime.datetime(2020, 1, 1),
        }], channel_type=5), 1)
        stored = self.col.docs[0]
        self.assertEqual(stored["product_url"], url)
        self.assertNotIn("detail_updated_at", stored)
        self.assertNotIn("desc", stored)
        self.assertEqual(self.repo.query_boom_products(platform="jd")["data"][0]["product_url"], url)
        self.assertIsNone(self.repo.get_product_detail("123", platform="jd")["detail_updated_at"])

        old_detail_time = datetime.datetime(2020, 1, 1)
        self.assertTrue(self.repo.upsert_product_detail({
            "platform": "jd", "goods_id": "123", "desc": "真实详情",
            "detail_updated_at": old_detail_time,
        }))
        self.repo.upsert_home_products([{
            "platform": "jd", "goods_id": "123", "product_url": url + "?source=summary",
        }])
        self.assertEqual(self.col.docs[0]["detail_updated_at"], old_detail_time)
        self.assertEqual(self.col.docs[0]["desc"], "真实详情")
        self.assertEqual(self.col.docs[0]["product_url"], url + "?source=summary")

    def test_empty_detail_or_summary_material_url_does_not_erase_known_link(self):
        url = "https://item.jd.com/123.html"
        self.repo.upsert_home_products([{
            "platform": "jd", "goods_id": "123", "name": "商品", "price": 10, "product_url": url,
        }])
        for index, empty_url in enumerate(("", None, " \t ")):
            with self.subTest(product_url=empty_url):
                self.assertTrue(self.repo.upsert_product_detail({
                    "platform": "jd", "goods_id": "123", "product_url": empty_url,
                    "desc": "真实详情", "detail_updated_at": datetime.datetime(2020, 1, 1 + index),
                }))
                self.assertEqual(self.col.docs[0]["product_url"], url)
                self.repo.upsert_home_products([{
                    "platform": "jd", "goods_id": "123", "product_url": empty_url,
                }])
                self.assertEqual(self.col.docs[0]["product_url"], url)

    def test_sign_only_products_do_not_collide_under_existing_unique_index(self):
        count = self.repo.upsert_home_products([
            {"goods_id": 0, "goods_sign": "SIGN_A", "name": "A", "price": 10},
            {"goods_id": "0", "goods_sign": "SIGN_B", "name": "B", "price": 20},
            {"goods_id": None, "goods_sign": "SIGN_C", "name": "C", "price": 30},
        ])
        self.assertEqual(count, 3)
        self.assertEqual(len(self.col.docs), 3)
        self.assertEqual(len({doc["product_id"] for doc in self.col.docs}), 3)
        self.assertIn(([('platform', 1), ('product_id', 1)], {'unique': True, 'background': True}), self.col.indexes)
        for sign in ("SIGN_A", "SIGN_B", "SIGN_C"):
            result = self.repo.get_product_detail(sign, key_type="sign")
            self.assertEqual(result["goods_id"], "")
            self.assertEqual(result["product_id"], sign)
            self.assertEqual(result["goods_sign"], sign)

    def test_real_id_upgrades_sign_only_record_without_new_document(self):
        self.repo.upsert_home_products([{"goods_id": "0", "goods_sign": "SIGN_A", "name": "A"}])
        self.repo.upsert_product_detail({"goods_id": "123", "goods_sign": "SIGN_A", "price": 10})
        self.assertEqual(len(self.col.docs), 1)
        self.assertEqual(self.col.docs[0]["product_id"], "123")
        self.assertEqual(self.repo.get_product_detail("SIGN_A", key_type="sign")["goods_id"], "123")

    def test_sign_only_summary_never_replaces_existing_real_id(self):
        self.repo.upsert_product_detail({"goods_id": "123", "goods_sign": "SIGN_A", "price": 10})
        self.repo.upsert_home_products([{"goods_id": 0, "goods_sign": "SIGN_A", "price": 9}])
        self.assertEqual(len(self.col.docs), 1)
        self.assertEqual(self.col.docs[0]["product_id"], "123")

    def test_detail_lookup_is_always_platform_scoped(self):
        for platform in ("pdd", "jd", "taobao"):
            self.repo.upsert_product_detail({"platform": platform, "goods_id": "123", "goods_sign": "SAME_SIGN", "name": platform, "price": 10})
        self.assertEqual(self.repo.get_product_detail("123")["name"], "pdd")
        self.assertEqual(self.repo.get_product_detail("123", platform="jd", key_type="id")["name"], "jd")
        self.assertEqual(self.repo.get_product_detail("SAME_SIGN", platform="tb", key_type="sign")["name"], "taobao")
        self.assertEqual(self.col.queries[-1]["$and"][0], {"platform": "taobao", "goods_sign": "SAME_SIGN"})
        self.assertEqual(self.col.queries[-1]["$and"][1], self.repo._displayable_content_filter())
        self.repo.get_product_detail("123", platform="jd")
        self.assertEqual(self.col.queries[-1]["$and"][0], {"platform": "jd", "$or": [{"product_id": "123"}, {"goods_sign": "123"}]})

    def test_explicit_key_type_prevents_id_and_sign_ambiguity(self):
        self.repo.upsert_product_detail({"goods_id": "A", "goods_sign": "B", "name": "by-sign", "price": 10})
        self.repo.upsert_product_detail({"goods_id": "B", "goods_sign": "C", "name": "by-id", "price": 20})
        self.assertEqual(self.repo.get_product_detail("B", key_type="sign")["name"], "by-sign")
        self.assertEqual(self.repo.get_product_detail("B", key_type="id")["name"], "by-id")

    def test_invalid_identity_does_not_write_or_query_zero_as_id(self):
        self.assertEqual(self.repo.upsert_home_products([{"goods_id": 0}, {"goods_id": "0"}, {}, None]), 0)
        self.assertFalse(self.repo.upsert_product_detail({"goods_id": "0"}))
        self.assertIsNone(self.repo.get_product_detail("0", key_type="id"))
        self.assertIsNone(self.repo.get_product_detail("None", key_type="id"))
        self.assertEqual(self.col.docs, [])
        self.assertEqual(self.col.queries, [])

    def test_price_and_savings_sort_indexes_are_added_to_existing_indexes(self):
        self.assertEqual(self.col.indexes, [
            ([("platform", 1), ("product_id", 1)], {"unique": True, "background": True}),
            ("goods_sign", {"background": True}),
            ([("updated_at", -1)], {"background": True}),
            ([("platform", 1), ("updated_at", -1)], {"background": True}),
            ([("activity_price", 1)], {"background": True}),
            ([("platform", 1), ("activity_price", 1)], {"background": True}),
            ([("saved_price", -1), ("updated_at", -1)], {"background": True}),
            ([("platform", 1), ("saved_price", -1), ("updated_at", -1)], {"background": True}),
            ([("user_stats_score", -1), ("updated_at", -1)], {"background": True}),
            ([("platform", 1), ("user_stats_score", -1), ("updated_at", -1)], {"background": True}),
        ])

    def test_displayable_content_requires_name_and_known_valid_price(self):
        cases = [
            ({"activity_price": 0, "price": 99}, 0),
            ({"price": 0}, 0),
            ({"activity_price": None, "price": "12.50"}, 12.5),
            ({"activity_price": "0", "price": 99}, 0),
            ({"activity_price": 2}, 2),
            ({"activity_price": Decimal128("2.50")}, 2.5),
            ({"activity_price": None}, None),
            ({}, None),
            ({"activity_price": "", "price": 99}, None),
            ({"activity_price": "not-money", "price": 99}, None),
            ({"activity_price": -1, "price": 99}, None),
            ({"activity_price": True}, None),
            ({"activity_price": False}, None),
            ({"activity_price": float("nan")}, None),
            ({"activity_price": float("inf")}, None),
            ({"activity_price": float("-inf")}, None),
            ({"activity_price": []}, None),
            ({"activity_price": datetime.datetime(2026, 1, 1)}, None),
        ]
        for money, expected in cases:
            with self.subTest(money=money):
                self.col.docs = [{"platform": "pdd", "product_id": "001", "name": "商品", "channel_type": 5, **money}]
                listing = self.repo.query_boom_products()
                detail = self.repo.get_product_detail("001", key_type="id")
                self.assertEqual(listing["status"], "success")
                if expected is None:
                    self.assertEqual(listing["data"], [])
                    self.assertIsNone(detail)
                else:
                    self.assertEqual(listing["data"][0]["price"], expected)
                    self.assertEqual(detail["price"], expected)
        for name in (None, "", " \t\n", 0, ["商品"]):
            with self.subTest(name=name):
                self.col.docs = [{"platform": "pdd", "product_id": "001", "name": name, "price": 0, "channel_type": 5}]
                self.assertEqual(self.repo.query_boom_products()["data"], [])
                self.assertIsNone(self.repo.get_product_detail("001", key_type="id"))

    def test_bare_promotion_record_stays_hidden_until_real_content_arrives(self):
        self.assertTrue(self.repo.save_promotion_link_cache(
            "pdd", {"final_link": "https://example.com/123"}, goods_id="00123", goods_sign="SIGN",
        ))
        self.assertEqual(self.repo.query_boom_products()["data"], [])
        self.assertIsNone(self.repo.get_product_detail("00123", key_type="id"))
        self.assertIsNone(self.repo.get_product_detail("SIGN", key_type="sign"))
        self.assertIsNone(self.repo.get_product_detail("SIGN"))
        identity = self.repo.get_product_identity("SIGN")
        self.assertEqual(identity, {"platform": "pdd", "product_id": "00123", "goods_sign": "SIGN"})
        self.repo.upsert_home_products([{"goods_id": "00123", "name": "后补商品", "price": 0, "category": "食品"}], channel_type=5)
        self.assertEqual(len(self.col.docs), 1)
        self.assertEqual(self.repo.query_boom_products()["data"][0]["price"], 0)
        self.assertEqual(self.repo.get_product_detail("SIGN", key_type="sign")["goods_id"], "00123")
        self.assertIsNotNone(self.repo.get_promotion_link_cache("pdd", goods_id="00123"))

    def test_content_filter_runs_before_pagination_and_keeps_count_semantics(self):
        now = datetime.datetime(2026, 11, 3)
        for number in range(8):
            doc = {"platform": "pdd", "product_id": str(number + 1), "updated_at": now - datetime.timedelta(minutes=number), "channel_type": 5}
            if number % 2:
                doc.update(name=f"商品{number}", activity_price=number)
            self.col.docs.append(doc)
        page1 = self.repo.query_boom_products(page=1, page_size=2)
        self.assertEqual([row["product_id"] for row in page1["data"]], ["2", "4"])
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["total_count"], 3)
        page2 = self.repo.query_boom_products(page=2, page_size=2)
        self.assertEqual([row["product_id"] for row in page2["data"]], ["6", "8"])
        self.assertFalse(page2["has_more"])
        self.assertEqual(page2["total_count"], 4)
        self.assertIn(("skip", 2), self.col.cursor_calls)
        keyword = self.repo.query_boom_products(keyword="商品", page=2, page_size=2)
        self.assertEqual([row["product_id"] for row in keyword["data"]], ["6", "8"])
        self.assertEqual(keyword["total_count"], 4)
        self.assertFalse(keyword["has_more"])

    def test_boom_products_use_content_filter_and_platform_scope(self):
        self.col.docs = [
            {"platform": "pdd", "product_id": "p1", "name": "商品", "activity_price": 0, "category": "食品", "channel_type": 5},
            {"platform": "pdd", "product_id": "p2", "name": "缺价", "category": "推广裸类", "channel_type": 5},
            {"platform": "pdd", "product_id": "p3", "price": 0, "category": "无名类", "channel_type": 5},
            {"platform": "taobao", "product_id": "t1", "name": "另一平台", "price": "3", "category": "美妆", "channel_type": 1},
        ]
        self.assertEqual([item["product_id"] for item in self.repo.query_boom_products(platform="pdd")["data"]], ["p1"])
        self.assertEqual([item["product_id"] for item in self.repo.query_boom_products(platform="tb")["data"]], ["t1"])
        inner_clauses = self.col.queries[-1]["$and"][0]["$and"]
        self.assertEqual(inner_clauses[0], {"platform": "taobao"})
        self.assertEqual(inner_clauses[1], self.repo._boom_content_filter())

    def test_boom_products_only_query_ranking_data_excluding_search_and_detail_only_records(self):
        # 1. 搜索摘要入库 (channel_type=None) 与单商品详情入库均不得进入爆单推广
        self.repo.upsert_home_products([{
            "platform": "jd", "goods_id": "search-jd-1", "name": "京东搜索商品",
            "price": 39.9, "category": "搜索专属类目", "product_url": "https://item.jd.com/search-jd-1.html",
        }], channel_type=None)
        self.repo.upsert_product_detail({
            "platform": "taobao", "goods_id": "detail-tb-1", "name": "淘宝详情预取或散查商品",
            "price": 59.9, "category": "详情专属类目",
        })
        self.assertEqual(self.repo.query_boom_products()["data"], [])
        # 但详情缓存与物料链接反查仍可正常命中
        self.assertEqual(self.repo.get_product_detail("search-jd-1", platform="jd")["name"], "京东搜索商品")
        self.assertEqual(self.repo.get_product_detail("detail-tb-1", platform="taobao")["name"], "淘宝详情预取或散查商品")

        # 2. 非法 channel_type (None / bool / str / list) 同样被爆单查询排除
        for invalid_channel in (None, True, False, "5", [5]):
            with self.subTest(invalid_channel=invalid_channel):
                self.col.docs = [{
                    "platform": "pdd", "product_id": "bad-ch", "name": "脏频道商品",
                    "activity_price": 9.9, "category": "脏频道类目", "channel_type": invalid_channel,
                }]
                self.assertEqual(self.repo.query_boom_products()["data"], [])

        # 3. 榜单商品 (channel_type=1 或 5) 可被爆单推广和分类正常查询，且后续详情入库或搜索更新不会抹除其榜单属性
        self.col.docs = []
        self.repo.upsert_home_products([{
            "platform": "pdd", "goods_id": "rank-pdd-1", "name": "拼多多榜单爆品",
            "price": 19.9, "category": "百货",
        }], channel_type=5)
        self.repo.upsert_product_detail({
            "platform": "pdd", "goods_id": "rank-pdd-1", "name": "拼多多榜单爆品",
            "price": 19.9, "desc": "完整详情",
        })
        self.repo.upsert_home_products([{
            "platform": "pdd", "goods_id": "rank-pdd-1", "name": "拼多多榜单爆品",
            "price": 18.9,
        }], channel_type=None)
        boom_items = self.repo.query_boom_products()["data"]
        self.assertEqual([item["product_id"] for item in boom_items], ["rank-pdd-1"])
        self.assertEqual(boom_items[0]["price"], 18.9)

    def test_list_projection_preserves_complete_summary_but_not_rich_or_cache_fields(self):
        doc = {
            "_id": "mongo-id", "platform": "tb", "product_id": "AB", "goods_id": "AB",
            "goods_sign": "SIGN", "name": "商品", "brand": "品牌", "category": "类目",
            "activity_price": 0, "price": 90, "original_price": 100, "saved_price": 0,
            "coupon_amount": 0, "has_coupon": False, "commission_rate": 0, "commission_amount": 0,
            "sales_tip": "100人付款", "image_url": "https://example.com/a.png", "mall_name": "店铺",
            "updated_at": datetime.datetime(2026, 11, 3), "channel_type": 5, "desc": "大详情",
            "carousel_images": ["https://example.com/b.png"], "coupon_info": {"large": "detail"},
            "default_promotion": {"final_link": "https://example.com/private"},
            "default_promotion_expires_at": datetime.datetime(2026, 11, 4),
        }
        self.col.docs = [doc]
        result = self.repo.query_boom_products()["data"]
        self.assertEqual(result, [self.repo._normalize_doc_summary(doc)])
        self.assertEqual(self.col.projections[-1], {
            "_id": 0, **dict.fromkeys((
                "platform", "product_id", "goods_id", "goods_sign", "name", "brand", "category",
                "activity_price", "price", "original_price", "saved_price", "coupon_amount", "has_coupon",
                "commission_rate", "commission_amount", "sales_tip", "image_url", "mall_name", "updated_at",
                "product_url", "coupon_url",
                "deal_source", "deal_source_name", "user_stats_score", "user_stats.unbuyable",
                "has_super_rp", "default_promotion.link_type", "default_promotion.is_fallback",
                "format_status", "need_reformat", "format_activity_price", "format_name", "format_info",
                "deal_info.is_deal_tip", "deal_info.card_highlight",
                "deal_info.deal_price", "deal_info.format_deal_price",
                "deal_info.format_status", "deal_info.need_reformat", "deal_info.format_info",
                "deal_info.publish_ts", "deal_info.publish_time",
                "deal_info.source_site", "deal_info.source_site_name",
                "deal_info.reliability_score", "deal_info.price_is_reliable",
                "deal_info.official_snapshot.official_price",
            ), 1),
        })
        for heavy_field in ("deal_info.original_copywriting", "deal_info.tutorial_steps", "deal_info.coupon_links"):
            self.assertNotIn(heavy_field, self.col.projections[-1])
        for field in ("_id", "desc", "carousel_images", "default_promotion", "default_promotion_expires_at", "deal_tip", "deal_info"):
            self.assertNotIn(field, result[0])

    def test_identity_lookup_is_platform_scoped_and_does_not_fetch_content(self):
        self.col.docs = [
            {"platform": "pdd", "product_id": "00123", "goods_sign": "SAME", "desc": "不要读取"},
            {"platform": "taobao", "product_id": "AB", "goods_sign": "SAME", "name": "也不读取"},
            {"platform": "jd", "goods_id": "LEGACY", "goods_sign": "OLD"},
        ]
        self.assertEqual(self.repo.get_product_identity("SAME")["product_id"], "00123")
        self.assertEqual(self.repo.get_product_identity(" SAME ", "tb"), {
            "platform": "taobao", "product_id": "AB", "goods_sign": "SAME",
        })
        self.assertEqual(
            self.col.queries[-1],
            {"platform": "taobao", "goods_sign": "SAME", "superseded_by": {"$exists": False}},
        )
        self.assertEqual(self.col.projections[-1], {"_id": 0, "platform": 1, "product_id": 1, "goods_id": 1, "goods_sign": 1})
        self.assertEqual(self.repo.get_product_identity("OLD", "jd")["goods_id"], "LEGACY")
        self.assertIsNone(self.repo.get_product_identity("SAME", "jd"))
        before = len(self.col.queries)
        self.assertIsNone(self.repo.get_product_identity("  "))
        self.assertEqual(len(self.col.queries), before)

    def test_detail_query_keeps_string_id_type_under_and(self):
        self.col.docs = [
            {"platform": "pdd", "product_id": 123, "name": "数字ID不能误配", "price": 1},
            {"platform": "pdd", "product_id": "00123", "name": "字符串ID", "price": 2},
        ]
        self.assertIsNone(self.repo.get_product_detail("123", key_type="id"))
        self.assertEqual(self.repo.get_product_detail("00123", key_type="id")["name"], "字符串ID")
        self.assertEqual(self.col.queries[-1]["$and"][0], {"platform": "pdd", "product_id": "00123"})

    def test_sign_only_promotion_cache_uses_same_unique_identity_strategy(self):
        for sign in ("S1", "S2"):
            self.assertTrue(self.repo.save_promotion_link_cache(
                "pdd", {"final_link": f"https://example.com/{sign}", "from_cache": True}, goods_sign=sign,
            ))
            result = self.repo.get_promotion_link_cache("pdd", goods_sign=sign)
            self.assertEqual(result["final_link"], f"https://example.com/{sign}")
            self.assertTrue(result["from_cache"])
        self.assertEqual(len(self.col.docs), 2)
        self.assertNotIn("from_cache", self.col.docs[0]["default_promotion"])
        self.assertNotIn("detail_updated_at", self.col.docs[0])
        self.repo.upsert_product_detail({"goods_id": "123", "goods_sign": "S1", "price": 10})
        self.assertEqual(len(self.col.docs), 2)
        self.assertEqual(self.repo.get_promotion_link_cache("pdd", goods_id="123")["final_link"], "https://example.com/S1")

    def test_non_numeric_platform_ids_work_for_explicit_promotion_identity(self):
        self.assertTrue(self.repo.save_promotion_link_cache("tb", {"final_link": "https://example.com/AB"}, goods_id="AB"))
        self.assertEqual(self.repo.get_promotion_link_cache("taobao", goods_id="AB")["final_link"], "https://example.com/AB")
        self.assertEqual(self.col.docs[0]["platform"], "taobao")

    def test_explicit_numeric_sign_does_not_read_or_overwrite_same_numeric_id(self):
        self.assertTrue(self.repo.save_promotion_link_cache(
            "pdd", {"final_link": "https://example.com/by-id"}, goods_id="123", goods_sign="ID_SIGN",
        ))
        self.assertTrue(self.repo.save_promotion_link_cache(
            "pdd", {"final_link": "https://example.com/by-sign"}, goods_id="456", goods_sign="123",
        ))
        original_id_doc = deepcopy(self.col.docs[0])
        result = self.repo.get_promotion_link_cache("pdd", goods_sign="123", goods_key="123")
        self.assertEqual(result["final_link"], "https://example.com/by-sign")
        self.assertEqual(self.col.queries[-1], {"platform": "pdd", "goods_sign": "123"})
        self.assertTrue(self.repo.save_promotion_link_cache(
            "pdd", {"final_link": "https://example.com/updated-sign"}, goods_sign="123", goods_key="123",
        ))
        self.assertEqual(self.col.docs[0], original_id_doc)
        self.assertEqual(self.col.docs[1]["product_id"], "456")
        self.assertEqual(self.col.docs[1]["default_promotion"]["final_link"], "https://example.com/updated-sign")
        self.assertEqual(len(self.col.docs), 2)

    def test_explicit_non_numeric_id_does_not_invent_or_overwrite_sign(self):
        self.assertTrue(self.repo.save_promotion_link_cache(
            "taobao", {"final_link": "https://example.com/by-id"}, goods_id="sku-A", goods_sign="REAL_SIGN",
        ))
        self.assertTrue(self.repo.save_promotion_link_cache(
            "taobao", {"final_link": "https://example.com/by-sign"}, goods_id="sku-B", goods_sign="sku-A",
        ))
        original_sign_doc = deepcopy(self.col.docs[1])
        result = self.repo.get_promotion_link_cache("tb", goods_id="sku-A", goods_key="sku-A")
        self.assertEqual(result["final_link"], "https://example.com/by-id")
        self.assertEqual(self.col.queries[-1], {"platform": "taobao", "product_id": "sku-A"})
        self.assertTrue(self.repo.save_promotion_link_cache(
            "tb", {"final_link": "https://example.com/updated-id"}, goods_id="sku-A", goods_key="sku-A",
        ))
        self.assertEqual(self.col.docs[0]["goods_sign"], "REAL_SIGN")
        self.assertEqual(self.col.docs[0]["default_promotion"]["final_link"], "https://example.com/updated-id")
        self.assertEqual(self.col.docs[1], original_sign_doc)
        self.assertEqual(self.repo.get_promotion_link_cache("tb", goods_sign="sku-A")["final_link"], "https://example.com/by-sign")

    def test_explicit_invalid_id_is_not_reinterpreted_using_legacy_key(self):
        self.assertTrue(self.repo.save_promotion_link_cache(
            "pdd", {"final_link": "https://example.com/123"}, goods_id="123",
        ))
        before = deepcopy(self.col.docs)
        for invalid_id in ("0", "None"):
            with self.subTest(invalid_id=invalid_id):
                self.assertIsNone(self.repo.get_promotion_link_cache("pdd", goods_id=invalid_id, goods_key="123"))
                self.assertFalse(self.repo.save_promotion_link_cache(
                    "pdd", {"final_link": "https://example.com/wrong"}, goods_id=invalid_id, goods_key="123",
                ))
        self.assertEqual(self.col.docs, before)

    def test_promotion_cache_uses_utc_expiry_and_minimal_projection(self):
        now = 1_800_000_000.0
        with patch("repositories.product_repo.time.time", return_value=now):
            for timezone in (None, datetime.timezone.utc, datetime.timezone(datetime.timedelta(hours=8))):
                with self.subTest(timezone=timezone):
                    expiry = datetime.datetime.fromtimestamp(now + 60, datetime.timezone.utc)
                    expiry = expiry.replace(tzinfo=None) if timezone is None else expiry.astimezone(timezone)
                    self.col.docs = [{
                        "platform": "pdd", "product_id": "1", "default_promotion_expires_at": expiry,
                        "default_promotion": {"final_link": "https://example.com/1", "nested": {"value": 1}},
                        "default_promotion_updated_at": datetime.datetime(2000, 1, 1), "desc": "不要读取详情",
                    }]
                    result = self.repo.get_promotion_link_cache("pdd", goods_id="1")
                    self.assertEqual(result["final_link"], "https://example.com/1")
                    self.assertTrue(result["from_cache"])
                    self.assertIsInstance(result["_expires_at"], float)
                    self.assertEqual(result["_expires_at"], now + 60)
                    self.assertEqual(self.col.projections[-1], {
                        "_id": 0, "default_promotion": 1, "default_promotion_expires_at": 1,
                        "is_off_promotion": 1, "superseded_by": 1,
                    })
                    result["nested"]["value"] = 2
                    self.assertEqual(self.col.docs[0]["default_promotion"]["nested"]["value"], 1)

    def test_promotion_cache_rejects_missing_invalid_expired_or_distant_expiry(self):
        now = 1_800_000_000.0
        utc_dt = lambda seconds: datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
        expiries = (None, "2099-01-01", now + 60, {}, utc_dt(now - 1), utc_dt(now), utc_dt(now + PROMOTION_LINK_TTL + 1))
        with patch("repositories.product_repo.time.time", return_value=now):
            for expiry in expiries:
                with self.subTest(expiry=expiry):
                    self.col.docs = [{
                        "platform": "pdd", "product_id": "1",
                        "default_promotion": {"final_link": "https://example.com/1"},
                        "default_promotion_updated_at": utc_dt(now),
                    }]
                    if expiry is not None:
                        self.col.docs[0]["default_promotion_expires_at"] = expiry
                    self.assertIsNone(self.repo.get_promotion_link_cache("pdd", goods_id="1"))
            for seconds in (now + 0.001, now + PROMOTION_LINK_TTL):
                self.col.docs[0]["default_promotion_expires_at"] = utc_dt(seconds)
                self.assertIsNotNone(self.repo.get_promotion_link_cache("pdd", goods_id="1"))
            for payload in (None, "link", {}, {"final_link": ""}):
                self.col.docs[0]["default_promotion"] = payload
                self.assertIsNone(self.repo.get_promotion_link_cache("pdd", goods_id="1"))

    def test_promotion_save_keeps_supplied_expiry_without_renewing_and_strips_transient_fields(self):
        now = 1_800_000_000.0
        data = {
            "final_link": "https://example.com/1", "command_text": "请求级口令",
            "from_cache": True, "_expires_at": now + 5, "_debug": "internal",
        }
        with patch("repositories.product_repo.time.time", return_value=now):
            self.assertTrue(self.repo.save_promotion_link_cache("pdd", data, goods_id="1", expires_at=now + 10))
            stored = self.col.docs[0]
            self.assertEqual(stored["default_promotion"], {"final_link": "https://example.com/1"})
            self.assertEqual(stored["default_promotion_updated_at"], datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
            self.assertEqual(stored["default_promotion_expires_at"].timestamp(), now + 10)
            self.assertEqual(stored["default_promotion_expires_at"].utcoffset(), datetime.timedelta(0))
            self.assertIn("command_text", data)
        with patch("repositories.product_repo.time.time", return_value=now + 9):
            self.assertEqual(self.repo.get_promotion_link_cache("pdd", goods_id="1")["_expires_at"], now + 10)
        with patch("repositories.product_repo.time.time", return_value=now + 10):
            self.assertIsNone(self.repo.get_promotion_link_cache("pdd", goods_id="1"))

    def test_promotion_save_defaults_to_shared_ttl_and_preserves_legacy_goods_key_api(self):
        now = 1_800_000_000.123456
        expected_expiry = 1_800_000_000.123 + PROMOTION_LINK_TTL
        with patch("repositories.product_repo.time.time", return_value=now):
            self.assertTrue(self.repo.save_promotion_link_cache("pdd", {"final_link": "https://example.com/1"}, goods_key="001"))
            self.assertEqual(self.col.docs[0]["product_id"], "001")
            self.assertEqual(self.col.docs[0]["default_promotion_expires_at"].timestamp(), expected_expiry)
            self.assertEqual(self.repo.get_promotion_link_cache("pdd", goods_key="001")["_expires_at"], expected_expiry)
            self.assertTrue(self.repo.save_promotion_link_cache("pdd", {"final_link": "https://example.com/S"}, goods_key="SIGN"))
            self.assertEqual(self.col.docs[1]["goods_sign"], "SIGN")
            self.assertIsNotNone(self.repo.get_promotion_link_cache("pdd", goods_key="SIGN"))
            self.assertIsNone(self.repo.get_promotion_link_cache("jd", goods_key="SIGN"))

    def test_promotion_save_rejects_invalid_expiry_without_writing(self):
        now = 1_800_000_000.0
        with patch("repositories.product_repo.time.time", return_value=now):
            for expiry in (True, "1800000001", float("nan"), float("inf"), now - 1, now, now + PROMOTION_LINK_TTL + 1):
                with self.subTest(expiry=expiry):
                    self.assertFalse(self.repo.save_promotion_link_cache(
                        "pdd", {"final_link": "https://example.com/1"}, goods_id="1", expires_at=expiry,
                    ))
            self.assertEqual(self.col.docs, [])

    def test_taobao_and_jd_canonical_product_id_deduplicates_rotating_goods_signs(self):
        # 1. 淘宝：动态前缀变化但 `-` 后缀恒定时，入库合并为唯一 product_id，并刷新最新 goods_sign
        tb_sign_1 = "0AqROdBH7t8b9oJzGJT5n6C2t6-0v7DKOgI5JqnZd4Nhxd"
        tb_sign_2 = "7b4f7m5p92H8b6B69R97Yf6t6X-0v7DKOgI5JqnZd4Nhxd"
        self.repo.upsert_home_products([{
            "platform": "taobao", "goods_id": tb_sign_1, "goods_sign": tb_sign_1,
            "name": "淘宝同款商品", "price": 29.9,
        }])
        self.repo.upsert_home_products([{
            "platform": "taobao", "goods_id": tb_sign_2, "goods_sign": tb_sign_2,
            "name": "淘宝同款商品", "price": 26.9,
        }])
        tb_docs = [d for d in self.col.docs if d.get("platform") == "taobao"]
        self.assertEqual(len(tb_docs), 1)
        self.assertEqual(tb_docs[0]["product_id"], "0v7DKOgI5JqnZd4Nhxd")
        self.assertEqual(tb_docs[0]["goods_sign"], tb_sign_2)
        self.assertEqual(tb_docs[0]["activity_price"], 26.9)

        # 2. 京东：跨接口（榜单 itemId vs 搜索/详情 tao_id）拥有相同 360buyimg.com 主图 URL 时，
        #    统一提取 <parent_hash>_<file_stem> 作为唯一 product_id，并刷新最新 goods_sign
        jd_img = "https://img14.360buyimg.com/pop/jfs/t1/550472/38/9362/180494/6ae3f40fF84b3cfef/0083320320005d73.jpg"
        jd_rank_sign = "BWQ9383WurxZ8XgYyttv5GNgYyttv5_3rtcLEOl4l98a1A8AG"
        jd_search_sign = "H942Tfk1n9iTlRHE8K75IkKfe6mXtQ_3Mqe07A69i2lWGNpGd"
        self.repo.upsert_home_products([{
            "platform": "jd", "goods_id": jd_rank_sign, "goods_sign": jd_rank_sign,
            "name": "京东同款商品", "price": 99.0, "image_url": jd_img,
        }])
        self.repo.upsert_home_products([{
            "platform": "jd", "goods_id": jd_search_sign, "goods_sign": jd_search_sign,
            "name": "京东同款商品", "price": 89.0, "image_url": jd_img,
        }])
        jd_docs = [d for d in self.col.docs if d.get("platform") == "jd"]
        self.assertEqual(len(jd_docs), 1)
        self.assertEqual(jd_docs[0]["product_id"], "6ae3f40fF84b3cfef_0083320320005d73")
        self.assertEqual(jd_docs[0]["goods_sign"], jd_search_sign)
        self.assertEqual(jd_docs[0]["activity_price"], 89.0)

    def test_cost_performance_unit_normalization_and_frequency_grouping(self):
        now = datetime.datetime(2026, 11, 8, 12, 0, 0)
        # 质量类：2 个商品为“斤”，1 个商品为“kg” -> 同度量衡最多单位为“斤”（共 3 个商品归入“斤”组）
        # P1: 2 斤 @ 10 元 -> 0.2 斤/元
        # P2: 1 kg (= 2 斤) @ 5 元 -> 0.4 斤/元 (斤组第1)
        # P3: 1 斤 @ 10 元 -> 0.1 斤/元 (斤组第3)
        # 离散单位“包”：共 2 个商品（少于“斤”组的 3 个，排在“斤”组之后）
        # P4: 10 包 @ 20 元 -> 0.5 包/元 (包组第2)
        # P5: 30 包 @ 30 元 -> 1.0 包/元 (包组第1 -> P5 在 P4 前)
        self.col.docs = [
            {
                "platform": "pdd", "product_id": "P1", "name": "苹果2斤", "activity_price": 10.0,
                "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=5),
                "format_status": "success",
                "format_info": {
                    "price": 10.0,
                    "pricing_basis": {
                        "base_unit": "斤", "total_value": 2,
                        "structure": [{"unit": "斤", "value": 2}],
                    },
                },
            },
            {
                "platform": "pdd", "product_id": "P2", "name": "苹果1kg", "activity_price": 5.0,
                "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=4),
                "format_status": "success",
                "format_info": {
                    "price": 5.0,
                    "pricing_basis": {
                        "base_unit": "kg", "total_value": 1,
                        "structure": [{"unit": "kg", "value": 1}],
                    },
                },
            },
            {
                "platform": "pdd", "product_id": "P3", "name": "苹果1斤", "activity_price": 10.0,
                "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=3),
                "format_status": "success",
                "format_info": {
                    "price": 10.0,
                    "pricing_basis": {
                        "base_unit": "斤", "total_value": 1,
                        "structure": [{"unit": "斤", "value": 1}],
                    },
                },
            },
            {
                "platform": "pdd", "product_id": "P4", "name": "抽纸10包", "activity_price": 20.0,
                "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=2),
                "format_status": "success",
                "format_info": {
                    "price": 20.0,
                    "pricing_basis": {
                        "base_unit": "包", "total_value": 10,
                        "structure": [{"unit": "包", "value": 10}],
                    },
                },
            },
            {
                "platform": "pdd", "product_id": "P5", "name": "抽纸30包", "activity_price": 30.0,
                "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=1),
                "format_status": "success",
                "format_info": {
                    "price": 30.0,
                    "pricing_basis": {
                        "base_unit": "包", "total_value": 30,
                        "structure": [{"unit": "箱", "value": 2}, {"unit": "包", "value": 15}],
                    },
                },
            },
        ]
        ranked = self.repo.rank_boom_products_by_cost_performance(platform="pdd")
        # “质量”组共 3 件达主流门槛 (P2 > P1 > P3)，“袋/包”组仅 2 件 (<3 属零星单位, P5 > P4)
        # 第 1 轮仅主流单位“质量”出冠军 P2；第 2 轮“质量”出剩余 P1, P3 后零星“袋/包”出 P5；第 3 轮出 P4
        self.assertEqual([item["product_id"] for item in ranked], ["P2", "P1", "P3", "P5", "P4"])
        for item in ranked:
            self.assertNotIn("format_info", item)
            self.assertNotIn("format_status", item)
            self.assertNotIn("cost_performance_score", item)

        # 验证单商品唯一归属 + 客观度优先（第 1 档“抽” > 第 2 档“袋/包”）且首轮各独立单位出第 1 名：
        # T1, T2 仅归属第 1 档“抽”(T1 > T2)，T3 归属第 2 档“袋/包”
        # 两组均不足 3 件触发全量主流兜底 -> 第 1 轮依次出抽冠军 T1、袋/包冠军 T3，第 2 轮出 T2
        self.col.docs = [
            {
                "platform": "pdd", "product_id": "T1", "name": "维达20包*100抽", "activity_price": 20.0,
                "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=3),
                "format_status": "success",
                "format_info": {
                    "price": 20.0,
                    "pricing_basis": {
                        "base_unit": "抽", "total_value": 2000,
                        "structure": [{"unit": "包", "value": 20}, {"unit": "抽", "value": 100}],
                    },
                },
            },
            {
                "platform": "pdd", "product_id": "T2", "name": "清风15包*100抽", "activity_price": 30.0,
                "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=2),
                "format_status": "success",
                "format_info": {
                    "price": 30.0,
                    "pricing_basis": {
                        "base_unit": "抽", "total_value": 1500,
                        "structure": [{"unit": "包", "value": 15}, {"unit": "抽", "value": 100}],
                    },
                },
            },
            {
                "platform": "pdd", "product_id": "T3", "name": "心相印18包", "activity_price": 20.0,
                "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=1),
                "format_status": "success",
                "format_info": {
                    "price": 20.0,
                    "pricing_basis": {
                        "base_unit": "包", "total_value": 18,
                        "structure": [{"unit": "包", "value": 18}],
                    },
                },
            },
        ]
        dedup_ranked = self.repo.rank_boom_products_by_cost_performance(platform="pdd")
        self.assertEqual([item["product_id"] for item in dedup_ranked], ["T1", "T3", "T2"])

    def test_cost_performance_multi_sku_selects_highest_score_valid_sku_and_places_unformatted_last(self):
        now = datetime.datetime(2026, 11, 8, 12, 0, 0)
        self.col.docs = [
            # 未完成 format_info 清洗的商品（新）
            {
                "platform": "pdd", "product_id": "UNFORMATTED_NEW", "name": "未清洗新商品",
                "activity_price": 9.9, "channel_type": 5, "updated_at": now,
            },
            # 未完成 format_info 清洗的商品（旧）
            {
                "platform": "pdd", "product_id": "UNFORMATTED_OLD", "name": "未清洗旧商品",
                "activity_price": 8.8, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=10),
                "format_status": "failed",
                "format_info": {
                    "price": 8.8,
                    "pricing_basis": {"base_unit": "g", "total_value": 500, "structure": [{"unit": "g", "value": 500}]},
                },
            },
            # 单 SKU 商品：500g @ 50元 -> 10 g/元
            {
                "platform": "pdd", "product_id": "SINGLE_SKU", "name": "单规格500g",
                "activity_price": 50.0, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=2),
                "format_status": "success",
                "format_info": {
                    "price": 50.0,
                    "pricing_basis": {"base_unit": "g", "total_value": 500, "structure": [{"unit": "g", "value": 500}]},
                },
            },
            # 嵌套结构的合法单规格商品：500g * 2袋 @ 20元 -> 50 g/元
            {
                "platform": "pdd", "product_id": "HIGH_RATIO", "name": "高性价比单规格商品",
                "activity_price": 20.0, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=5),
                "format_status": "success",
                "format_info": {
                    "HIGH_RATIO_0": {
                        "price": 20.0,
                        "pricing_basis": {
                            "base_unit": "g", "total_value": 1000,
                            "structure": [{"unit": "袋", "value": 2}, {"unit": "g", "value": 500}],
                        },
                    },
                },
            },
            # 价格与活动价不一致的脏规格（price=10 != activity_price=20）：必须过滤归入未清洗末尾
            {
                "platform": "pdd", "product_id": "DIRTY_PRICE_MISMATCH", "name": "引流脏价格商品",
                "activity_price": 20.0, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=15),
                "format_status": "success",
                "format_info": {
                    "DIRTY_PRICE_MISMATCH_0": {
                        "price": 10.0,
                        "pricing_basis": {"base_unit": "g", "total_value": 99999, "structure": [{"unit": "g", "value": 99999}]},
                    },
                },
            },
        ]
        ranked = self.repo.rank_boom_products_by_cost_performance(platform="pdd")
        # HIGH_RATIO (50 g/元) > SINGLE_SKU (10 g/元) > UNFORMATTED_NEW > UNFORMATTED_OLD > DIRTY_PRICE_MISMATCH
        self.assertEqual(
            [item["product_id"] for item in ranked],
            ["HIGH_RATIO", "SINGLE_SKU", "UNFORMATTED_NEW", "UNFORMATTED_OLD", "DIRTY_PRICE_MISMATCH"],
        )

    def test_service_get_boom_products_uses_cache_and_paginates_cost_performance(self):
        from cache import clear_all_caches, evict_product_from_caches
        from services.product_service import ProductService

        clear_all_caches()
        now = datetime.datetime(2026, 11, 8, 12, 0, 0)
        self.col.docs = [
            {
                "platform": "pdd", "product_id": f"P{i}", "name": f"商品{i}",
                "activity_price": 10.0, "channel_type": 5,
                "updated_at": now - datetime.timedelta(minutes=i),
                "format_status": "success",
                "format_info": {
                    "price": 10.0,
                    "pricing_basis": {"base_unit": "g", "total_value": 100 * i, "structure": [{"unit": "g", "value": 100 * i}]},
                },
            }
            for i in range(1, 4)
        ]
        service = ProductService(product_repo=self.repo)
        # 1. 无搜索关键词时：跨品类商品无可比性，即使传入 cost_performance 也使用最新上架 (latest) 排序
        no_kw_res = service.get_boom_products(platform="pdd", sort_by="cost_performance", page=1, page_size=3)
        self.assertEqual([item["product_id"] for item in no_kw_res["data"]], ["P1", "P2", "P3"])

        # 2. 有搜索关键词时：默认使用性价比最高 (cost_performance) 排序并写入 BOOM_SORT_CACHE
        queries_before = len(self.col.queries)
        page1 = service.get_boom_products(platform="pdd", keyword="商品", page=1, page_size=2)
        self.assertEqual([item["product_id"] for item in page1["data"]], ["P3", "P2"])
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["total_count"], 3)
        queries_after_p1 = len(self.col.queries)
        self.assertGreater(queries_after_p1, queries_before)

        # 第二页直接命中 BOOM_SORT_CACHE，不再查询数据库
        page2 = service.get_boom_products(platform="pdd", keyword="商品", page=2, page_size=2)
        self.assertEqual([item["product_id"] for item in page2["data"]], ["P1"])
        self.assertFalse(page2["has_more"])
        self.assertEqual(page2["total_count"], 3)
        self.assertEqual(len(self.col.queries), queries_after_p1)

        # 淘汰单个商品时同步从 BOOM_SORT_CACHE 中剔除该商品且不触发重新查库
        evict_product_from_caches("pdd", goods_id="P1")
        after_evict = service.get_boom_products(platform="pdd", keyword="商品", page=1, page_size=10)
        self.assertEqual([item["product_id"] for item in after_evict["data"]], ["P3", "P2"])
        self.assertEqual(len(self.col.queries), queries_after_p1)

    def test_deal_tip_normalization_and_boom_visibility(self):
        now = datetime.datetime(2026, 11, 12, 10, 0, 0)
        deal_doc = {
            "platform": "taobao",
            "product_id": "TB-DEAL-1",
            "goods_id": "TB-DEAL-1",
            "goods_sign": "SIGN-DEAL-1",
            "name": "立白大师香氛洗衣液8斤",
            "activity_price": 49.9,
            "price": 59.9,
            "category": "家清",
            "image_url": "https://img.test/main.jpg",
            "updated_at": now,
            "deal_info": {
                "is_deal_tip": True,
                "card_highlight": "3.11元/斤",
                "deal_price": 24.9,
                "price_logic": "领15元商品券+拍凑单品满200减30，主商品实付约24.9元",
                "publish_time": "2026-11-12T09:04:25Z",
                "coupon_links": [
                    {"link_id": "L1", "label": "先领：15元商品券", "url": "https://uland.taobao.com/coupon/1", "token": "1$AAA$://", "platform": "tb"},
                    {"link_id": "BAD", "label": "空链接", "url": "", "token": ""},
                ],
                "tutorial_steps": ["1. 先在上方【领券】处领取15元商品券", "2. 加购主商品并自行搭配凑单品满200减30合并结算"],
                "original_copywriting": "立白香氛8斤好价！留香超久～\n赶紧锁单！",
                "user_share_images": [
                    "https://wx4.sinaimg.cn/mw600/a.jpg",
                    "https://wx4.sinaimg.cn/mw600/a.jpg",
                    "ftp://invalid.test/x.jpg",
                ],
                "quality_score": 88,
                "source_site": "smzdm",
                "source_url": "https://internal.source/1",
                "my_promotion_link": "https://internal.promo/1",
            },
        }
        plain_doc = {
            "platform": "pdd",
            "product_id": "PDD-PLAIN-1",
            "name": "普通无爆料榜单商品",
            "activity_price": 12.8,
            "category": "食品",
            "channel_type": 5,
            "updated_at": now - datetime.timedelta(minutes=5),
        }
        non_bool_deal_doc = {
            "platform": "jd",
            "product_id": "JD-DIRTY-1",
            "name": "非法布尔值爆料",
            "activity_price": 19.9,
            "category": "数码",
            "deal_info": {"is_deal_tip": 1, "deal_price": 9.9},
        }
        self.col.docs = [deal_doc, plain_doc, non_bool_deal_doc]

        # 1. 严选好价列表同时接纳榜单商品与 deal_info.is_deal_tip == True 的线报商品，排除非布尔脏记录，
        #    可靠商品（无线报或来源/价格可靠）排在未验证/不可靠线报之前，且列表摘要不夹带重字段 deal_tip
        boom_res = self.repo.query_boom_products()
        self.assertEqual([item["product_id"] for item in boom_res["data"]], ["PDD-PLAIN-1", "TB-DEAL-1"])
        self.assertNotIn("deal_tip", boom_res["data"][0])
        self.assertNotIn("deal_tip", boom_res["data"][1])
        self.assertFalse(boom_res["data"][0]["is_deal_tip"])
        self.assertTrue(boom_res["data"][0]["is_reliable"])
        self.assertEqual(boom_res["data"][0]["deal_highlight"], "")
        self.assertEqual(boom_res["data"][0]["deal_publish_time"], "")
        self.assertTrue(boom_res["data"][1]["is_deal_tip"])
        self.assertFalse(boom_res["data"][1]["is_reliable"])
        self.assertEqual(boom_res["data"][1]["deal_highlight"], "3.11元/斤")
        self.assertEqual(boom_res["data"][1]["deal_publish_time"], "2026-11-12 17:04")

        # 2. 详情反查返回脱敏后的极简 deal_tip 白名单，UTC 时间转为北京时间展示，内部源字段与已废弃 unit_deal_price / filler_links 绝不外泄
        detail = self.repo.get_product_detail("TB-DEAL-1", platform="taobao")
        self.assertIsNotNone(detail["deal_tip"])
        tip = detail["deal_tip"]
        self.assertEqual(tip["publish_time"], "2026-11-12 17:04")
        self.assertNotIn("updated_at", tip)
        self.assertEqual(tip["card_highlight"], "3.11元/斤")
        self.assertEqual(tip["deal_price"], 24.9)
        self.assertNotIn("unit_deal_price", tip)
        self.assertEqual(len(tip["coupon_links"]), 1)
        self.assertEqual(tip["coupon_links"][0]["label"], "15元商品券")
        self.assertEqual(tip["coupon_links"][0]["platform"], "taobao")
        self.assertNotIn("filler_links", tip)
        self.assertEqual(tip["share_images"], ["https://wx4.sinaimg.cn/mw600/a.jpg"])
        for secret_key in ("quality_score", "source_site", "source_url", "my_promotion_link"):
            self.assertNotIn(secret_key, tip)

        # 3. 普通无爆料商品详情 deal_tip 为 None，且官方详情刷新写入不会破坏库中已有的 deal_info
        plain_detail = self.repo.get_product_detail("PDD-PLAIN-1", platform="pdd")
        self.assertIsNone(plain_detail["deal_tip"])

        self.assertTrue(self.repo.upsert_product_detail({
            "platform": "taobao", "goods_id": "TB-DEAL-1", "goods_sign": "SIGN-DEAL-1",
            "name": "立白大师香氛洗衣液8斤", "price": 49.9, "desc": "官方刷新详情",
        }))
        after_refresh = self.repo.get_product_detail("TB-DEAL-1", platform="taobao")
        self.assertEqual(after_refresh["desc"], "官方刷新详情")
        self.assertEqual(after_refresh["deal_tip"]["deal_price"], 24.9)

    def test_deal_tip_exposes_reliability_fields(self):
        self.col.docs = [
            {
                "platform": "jd",
                "product_id": "JD-REL-1",
                "goods_id": "JD-REL-1",
                "name": "测试高可靠来源线报商品",
                "activity_price": 29.9,
                "price": 39.9,
                "deal_info": {
                    "is_deal_tip": True,
                    "deal_price": 19.9,
                    "tutorial_steps": ["1. 下单立减"],
                    "reliability_score": 20,
                    "price_is_reliable": False,
                    "price_reliability_reason": "依赖88VIP专享折扣",
                },
            },
            {
                "platform": "pdd",
                "product_id": "PDD-NO-TIP",
                "goods_id": "PDD-NO-TIP",
                "name": "纯官方商品",
                "activity_price": 15.0,
                "price": 19.9,
                "channel_type": 5,
            },
        ]
        deal_detail = self.repo.get_product_detail("JD-REL-1", platform="jd")
        tip = deal_detail["deal_tip"]
        self.assertIsNotNone(tip)
        self.assertEqual(tip["reliability_score"], 20)
        self.assertIs(tip["price_is_reliable"], False)
        self.assertEqual(tip["price_reliability_reason"], "依赖88VIP专享折扣")

        plain_detail = self.repo.get_product_detail("PDD-NO-TIP", platform="pdd")
        self.assertIsNone(plain_detail["deal_tip"])

    def test_cost_performance_treats_stale_price_or_need_reformat_items_as_unformatted(self):
        now = datetime.datetime(2026, 11, 12, 12, 0, 0)
        self.col.docs = [
            # 1. 价格一致的已清洗商品：500g @ 25元 -> 20 g/元，应正常参与性价比排序并位列第一
            {
                "platform": "pdd", "product_id": "FRESH_VALID", "name": "立白洗衣液500g",
                "activity_price": 25.0, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=10),
                "format_status": "success", "need_reformat": False, "format_activity_price": 25.0,
                "format_info": {
                    "price": 25.0,
                    "pricing_basis": {"base_unit": "g", "total_value": 500, "structure": [{"unit": "g", "value": 500}]},
                },
            },
            # 2. 单规格商品降价未重洗：format_info.price(41.4) != activity_price(35.4) -> 视为未清洗排到末尾
            {
                "platform": "pdd", "product_id": "STALE_SINGLE_DROP", "name": "立白降价未重洗",
                "activity_price": 35.4, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=1),
                "format_status": "success",
                "format_info": {
                    "price": 41.4,
                    "pricing_basis": {"base_unit": "g", "total_value": 99999, "structure": [{"unit": "g", "value": 99999}]},
                },
            },
            # 3. 单规格商品涨价未重洗：format_info.price(10.0) != activity_price(12.0) -> 视为未清洗排到末尾
            {
                "platform": "pdd", "product_id": "STALE_SINGLE_HIKE", "name": "立白涨价未重洗",
                "activity_price": 12.0, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=2),
                "format_status": "success",
                "format_info": {
                    "price": 10.0,
                    "pricing_basis": {"base_unit": "g", "total_value": 99999, "structure": [{"unit": "g", "value": 99999}]},
                },
            },
            # 4. 兼容旧 _1 键单规格降价未重洗：format_info["..._1"].price(41.4) != activity_price(35.4)
            {
                "platform": "pdd", "product_id": "STALE_SPECLESS_SKU", "name": "立白无规格SKU降价未重洗",
                "activity_price": 35.4, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=3),
                "format_status": "success",
                "format_info": {
                    "STALE_SPECLESS_SKU_1": {
                        "price": 41.4,
                        "pricing_basis": {"base_unit": "g", "total_value": 99999, "structure": [{"unit": "g", "value": 99999}]},
                    },
                },
            },
            # 5. 已被爬虫标记 need_reformat=True 的商品 -> 视为未清洗排到末尾
            {
                "platform": "pdd", "product_id": "NEED_REFORMAT_FLAG", "name": "立白待重洗标记",
                "activity_price": 20.0, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=4),
                "format_status": "success", "need_reformat": True,
                "format_info": {
                    "price": 20.0,
                    "pricing_basis": {"base_unit": "g", "total_value": 99999, "structure": [{"unit": "g", "value": 99999}]},
                },
            },
            # 6. 快照价格已变 (format_activity_price=25.0 != activity_price=18.0) -> 失效归入未清洗末尾
            {
                "platform": "pdd", "product_id": "STALE_SNAPSHOT_PRICE", "name": "立白快照价格过期",
                "activity_price": 18.0, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=5),
                "format_status": "success",
                "format_activity_price": 25.0,
                "format_info": {
                    "STALE_SNAPSHOT_PRICE_0": {
                        "price": 25.0,
                        "pricing_basis": {"base_unit": "g", "total_value": 99999, "structure": [{"unit": "g", "value": 99999}]},
                    },
                },
            },
            # 7. 兼容旧 _1 键且价格与快照均一致的单规格商品：合法保留！(10 g/元 < FRESH_VALID 的 20 g/元，但排在全部未清洗商品之前)
            {
                "platform": "pdd", "product_id": "PDD_SINGLE_SPEC_LEGACY", "name": "立白蓝色2瓶装",
                "activity_price": 19.46, "channel_type": 5, "updated_at": now - datetime.timedelta(minutes=6),
                "format_status": "success",
                "format_activity_price": 19.46,
                "format_info": {
                    "PDD_SINGLE_SPEC_LEGACY_1": {
                        "price": 19.46,
                        "pricing_basis": {"base_unit": "g", "total_value": 194.6, "structure": [{"unit": "g", "value": 194.6}]},
                    },
                },
            },
        ]

        ranked = self.repo.rank_boom_products_by_cost_performance(platform="pdd", keyword="立白")
        self.assertEqual(
            [item["product_id"] for item in ranked],
            [
                "FRESH_VALID",
                "PDD_SINGLE_SPEC_LEGACY",
                "STALE_SINGLE_DROP",
                "STALE_SINGLE_HIKE",
                "STALE_SPECLESS_SKU",
                "NEED_REFORMAT_FLAG",
                "STALE_SNAPSHOT_PRICE",
            ],
        )
        # 返回的外层展示价格始终是最新 activity_price，且不丢失商品
        price_by_id = {item["product_id"]: item["price"] for item in ranked}
        self.assertEqual(price_by_id["STALE_SINGLE_DROP"], 35.4)
        self.assertEqual(price_by_id["STALE_SINGLE_HIKE"], 12.0)

    def test_protocol_relative_images_normalized_and_empty_carousel_preserves_existing(self):
        # ProductRepository 入库与读取均补全 // 协议头，且空 carousel_images 更新不会清空库内已有轮播图
        t1 = datetime.datetime(2026, 11, 12, 12, 0, 0, tzinfo=datetime.timezone.utc)
        t2 = datetime.datetime(2026, 11, 12, 12, 0, 5, tzinfo=datetime.timezone.utc)
        self.assertTrue(self.repo.upsert_product_detail({
            "platform": "jd",
            "goods_id": "JD-IMG-1",
            "goods_sign": "JD-IMG-1",
            "name": "京东测试商品",
            "price": 19.9,
            "image_url": "//img14.360buyimg.com/n1/main.jpg",
            "carousel_images": ["//img14.360buyimg.com/n1/c1.jpg", "//img14.360buyimg.com/n1/c2.jpg"],
            "detail_updated_at": t1,
        }))
        stored_first = self.repo.get_product_detail("JD-IMG-1", platform="jd")
        self.assertEqual(stored_first["image_url"], "https://img14.360buyimg.com/n1/main.jpg")
        self.assertEqual(stored_first["carousel_images"], [
            "https://img14.360buyimg.com/n1/c1.jpg",
            "https://img14.360buyimg.com/n1/c2.jpg",
        ])

        # 二次写入空 carousel_images=[] 不覆盖库内已有的真实轮播图
        self.assertTrue(self.repo.upsert_product_detail({
            "platform": "jd",
            "goods_id": "JD-IMG-1",
            "goods_sign": "JD-IMG-1",
            "name": "京东测试商品",
            "price": 17.9,
            "image_url": "//img14.360buyimg.com/n1/main.jpg",
            "carousel_images": [],
            "detail_updated_at": t2,
        }))
        stored_second = self.repo.get_product_detail("JD-IMG-1", platform="jd")
        self.assertEqual(stored_second["price"], 17.9)
        self.assertEqual(stored_second["carousel_images"], [
            "https://img14.360buyimg.com/n1/c1.jpg",
            "https://img14.360buyimg.com/n1/c2.jpg",
        ])

    def test_cost_performance_uses_cleaned_deal_info_within_12h_and_falls_back_when_expired_or_uncleaned(self):
        # 固定当前时间为 2026-11-12 22:00:00 (北京时间) = 2026-11-12 14:00:00 UTC
        fixed_now_utc = datetime.datetime(2026, 11, 12, 14, 0, 0, tzinfo=datetime.timezone.utc)
        fixed_now_ts = fixed_now_utc.timestamp()

        self.col.docs = [
            # 1. 2 小时内有效爆料 + 已完成线报清洗：按爆料 10000ml / 50元 = 200 ml/元 参与排序（优于外层 4000ml / 49.9元 = 80.16 ml/元）
            {
                "platform": "jd", "product_id": "DEAL_FRESH_COMBO", "name": "蓝月亮洗衣液组合爆料",
                "activity_price": 49.9, "channel_type": 1, "updated_at": fixed_now_utc - datetime.timedelta(minutes=10),
                "format_status": "success", "format_activity_price": 49.9,
                "format_info": {
                    "price": 49.9,
                    "pricing_basis": {"base_unit": "ml", "total_value": 4000, "structure": [{"unit": "ml", "value": 4000}]},
                },
                "deal_info": {
                    "is_deal_tip": True,
                    "price_is_reliable": True,
                    "publish_time": "2026-11-12 20:00:00",
                    "deal_price": 50.0,
                    "format_deal_price": 50.0,
                    "format_status": "success",
                    "need_reformat": False,
                    "format_info": {
                        "sku_id": "DEAL_FRESH_COMBO_deal",
                        "price": 50.0,
                        "pricing_basis": {"base_unit": "ml", "total_value": 10000, "structure": [{"unit": "ml", "value": 10000}]},
                    },
                },
            },
            # 2. 11小时50分内纯线报商品（ISO UTC 时间，无外层 format_info）：按爆料 4000ml / 25元 = 160 ml/元 参与排序
            {
                "platform": "jd", "product_id": "DEAL_FRESH_NO_OUTER_FMT", "name": "蓝月亮纯线报好价",
                "activity_price": 39.9, "updated_at": fixed_now_utc - datetime.timedelta(minutes=20),
                "deal_info": {
                    "is_deal_tip": True,
                    "price_is_reliable": True,
                    "publish_time": "2026-11-12T02:10:00Z",
                    "deal_price": 25.0,
                    "format_deal_price": 25.0,
                    "format_status": "success",
                    "need_reformat": False,
                    "format_info": {
                        "sku_id": "DEAL_FRESH_NO_OUTER_FMT_deal",
                        "price": 25.0,
                        "pricing_basis": {"base_unit": "ml", "total_value": 4000, "structure": [{"unit": "ml", "value": 4000}]},
                    },
                },
            },
            # 3. 普通官方商品（无线报）：4800ml / 40元 = 120 ml/元
            {
                "platform": "jd", "product_id": "OFFICIAL_BASELINE", "name": "蓝月亮官方常规装",
                "activity_price": 40.0, "channel_type": 1, "updated_at": fixed_now_utc - datetime.timedelta(minutes=30),
                "format_status": "success", "format_activity_price": 40.0,
                "format_info": {
                    "price": 40.0,
                    "pricing_basis": {"base_unit": "ml", "total_value": 4800, "structure": [{"unit": "ml", "value": 4800}]},
                },
            },
            # 4. 超过 12 小时的爆料（13 小时前发布，即便 updated_at 1 分钟前刚被详情刷新也不复活）：回退外层官方 4000ml / 50元 = 80 ml/元
            {
                "platform": "jd", "product_id": "DEAL_EXPIRED_13H_FALLBACK_OUTER", "name": "蓝月亮超时爆料有外层清洗",
                "activity_price": 50.0, "channel_type": 1, "updated_at": fixed_now_utc - datetime.timedelta(minutes=1),
                "format_status": "success", "format_activity_price": 50.0,
                "format_info": {
                    "price": 50.0,
                    "pricing_basis": {"base_unit": "ml", "total_value": 4000, "structure": [{"unit": "ml", "value": 4000}]},
                },
                "deal_info": {
                    "is_deal_tip": True,
                    "price_is_reliable": True,
                    "publish_time": "2026-11-12 09:00:00",
                    "deal_price": 50.0,
                    "format_deal_price": 50.0,
                    "format_status": "success",
                    "need_reformat": False,
                    "format_info": {
                        "sku_id": "DEAL_EXPIRED_13H_FALLBACK_OUTER_deal",
                        "price": 50.0,
                        "pricing_basis": {"base_unit": "ml", "total_value": 20000, "structure": [{"unit": "ml", "value": 20000}]},
                    },
                },
            },
            # 5. 12 小时内爆料但待重洗（need_reformat=True）：安全回退外层官方 3000ml / 50元 = 60 ml/元
            {
                "platform": "jd", "product_id": "DEAL_FRESH_UNCLEANED_FALLBACK_OUTER", "name": "蓝月亮新爆料未清洗",
                "activity_price": 50.0, "channel_type": 1, "updated_at": fixed_now_utc - datetime.timedelta(minutes=40),
                "format_status": "success", "format_activity_price": 50.0,
                "format_info": {
                    "price": 50.0,
                    "pricing_basis": {"base_unit": "ml", "total_value": 3000, "structure": [{"unit": "ml", "value": 3000}]},
                },
                "deal_info": {
                    "is_deal_tip": True,
                    "price_is_reliable": True,
                    "publish_time": "2026-11-12 21:00:00",
                    "deal_price": 19.9,
                    "format_deal_price": 19.9,
                    "format_status": "success",
                    "need_reformat": True,
                    "format_info": {
                        "sku_id": "DEAL_FRESH_UNCLEANED_FALLBACK_OUTER_deal",
                        "price": 19.9,
                        "pricing_basis": {"base_unit": "ml", "total_value": 10000, "structure": [{"unit": "ml", "value": 10000}]},
                    },
                },
            },
            # 6. 12 小时内爆料但爆料价已变更未重洗（deal_price=35.0 != format_deal_price=29.9）：回退外层官方 2500ml / 50元 = 50 ml/元
            {
                "platform": "jd", "product_id": "DEAL_FRESH_PRICE_DRIFT_FALLBACK_OUTER", "name": "蓝月亮爆料改价未重洗",
                "activity_price": 50.0, "channel_type": 1, "updated_at": fixed_now_utc - datetime.timedelta(minutes=50),
                "format_status": "success", "format_activity_price": 50.0,
                "format_info": {
                    "price": 50.0,
                    "pricing_basis": {"base_unit": "ml", "total_value": 2500, "structure": [{"unit": "ml", "value": 2500}]},
                },
                "deal_info": {
                    "is_deal_tip": True,
                    "price_is_reliable": True,
                    "publish_time": "2026-11-12 21:30:00",
                    "deal_price": 35.0,
                    "format_deal_price": 29.9,
                    "format_status": "success",
                    "need_reformat": False,
                    "format_info": {
                        "sku_id": "DEAL_FRESH_PRICE_DRIFT_FALLBACK_OUTER_deal",
                        "price": 29.9,
                        "pricing_basis": {"base_unit": "ml", "total_value": 10000, "structure": [{"unit": "ml", "value": 10000}]},
                    },
                },
            },
            # 7. 超过 12 小时纯线报商品且无外层 format_info：落入末尾未清洗组兜底
            {
                "platform": "jd", "product_id": "DEAL_EXPIRED_NO_OUTER_UNFORMATTED", "name": "蓝月亮超时纯线报",
                "activity_price": 29.9, "updated_at": fixed_now_utc - datetime.timedelta(minutes=5),
                "deal_info": {
                    "is_deal_tip": True,
                    "price_is_reliable": True,
                    "publish_time": "2026-11-12 07:00:00",
                    "deal_price": 19.9,
                    "format_deal_price": 19.9,
                    "format_status": "success",
                    "need_reformat": False,
                    "format_info": {
                        "sku_id": "DEAL_EXPIRED_NO_OUTER_UNFORMATTED_deal",
                        "price": 19.9,
                        "pricing_basis": {"base_unit": "ml", "total_value": 10000, "structure": [{"unit": "ml", "value": 10000}]},
                    },
                },
            },
        ]

        with patch("repositories.product_repo.time.time", return_value=fixed_now_ts):
            ranked = self.repo.rank_boom_products_by_cost_performance(platform="jd", keyword="蓝月亮")

        self.assertEqual(
            [item["product_id"] for item in ranked],
            [
                "DEAL_FRESH_COMBO",
                "DEAL_FRESH_NO_OUTER_FMT",
                "OFFICIAL_BASELINE",
                "DEAL_EXPIRED_13H_FALLBACK_OUTER",
                "DEAL_FRESH_UNCLEANED_FALLBACK_OUTER",
                "DEAL_FRESH_PRICE_DRIFT_FALLBACK_OUTER",
                "DEAL_EXPIRED_NO_OUTER_UNFORMATTED",
            ],
        )
        # 列表摘要卡片外层价格保持官方实时价不变，且不泄漏 deal_info 内部结构
        top_item = ranked[0]
        self.assertEqual(top_item["price"], 49.9)
        self.assertNotIn("deal_info", top_item)

    def test_query_boom_products_regex_escaped(self):
        self.col.docs = [
            {"platform": "pdd", "product_id": "LITERAL", "name": "维达 .*+?^${}()|[]\\ 抽纸", "price": 10.0, "channel_type": 5},
            {"platform": "pdd", "product_id": "OTHER", "name": "普通抽纸任何文本", "price": 10.0, "channel_type": 5},
        ]
        nasty = ".*+?^${}()|[]\\"
        res = self.repo.query_boom_products(platform="pdd", keyword=nasty, page=1, page_size=20)
        self.assertEqual([d["product_id"] for d in res["data"]], ["LITERAL"])
        self.assertEqual(self.col.queries[-1]["$and"][0]["name"]["$regex"], re.escape(nasty.strip()[:30]))

    def test_get_promotion_link_cache_rejects_legacy_promotion_url(self):
        self.col.docs = [{
            "platform": "pdd",
            "product_id": "88888",
            "promotion_url": "https://p.pinduoduo.com/old_link_123",
            "name": "历史商品",
        }]
        self.assertIsNone(self.repo.get_promotion_link_cache(platform="pdd", goods_id="88888"))

    def test_product_repo_uppercase_g_maps_to_mass_not_storage(self):
        from models.cost_performance import UNIT_TO_CATEGORY, UNIT_TO_MULTIPLIER

        self.assertEqual(UNIT_TO_CATEGORY["G"], "质量")
        self.assertEqual(UNIT_TO_MULTIPLIER["G"], 1000)
        self.assertEqual(UNIT_TO_CATEGORY["g"], "质量")
        self.assertEqual(UNIT_TO_MULTIPLIER["g"], 1000)
        self.assertEqual(UNIT_TO_CATEGORY["GB"], "数据存储")

    def test_evict_product_from_caches_clears_5tuple_product_ref_keys(self):
        import cache
        from models.product import ProductRef

        cache.DETAIL_CACHE.clear()
        target = ProductRef(platform="pdd", goods_id="998877", goods_sign="sign_998877")
        other = ProductRef(platform="pdd", goods_id="112233", goods_sign="sign_112233")
        for key in target.cache_keys(uid="user_1"):
            cache.DETAIL_CACHE.set(key, {"goods_id": "998877"})
        for key in other.cache_keys(uid="user_1"):
            cache.DETAIL_CACHE.set(key, {"goods_id": "112233"})

        cache.evict_product_from_caches("pdd", goods_id="998877", goods_sign="sign_998877")
        for key in target.cache_keys(uid="user_1"):
            self.assertNotIn(key, cache.DETAIL_CACHE)
        for key in other.cache_keys(uid="user_1"):
            self.assertIn(key, cache.DETAIL_CACHE)
        self.assertTrue(cache.is_product_off_promotion("pdd", goods_id="998877"))

    def test_get_deal_card_overlays_and_home_feed_overlay(self):
        from services.product_service import ProductService
        import cache

        cache.clear_all_caches()
        self.col.docs = [
            {
                "platform": "jd",
                "product_id": "JD-DEAL-88",
                "goods_id": "JD-DEAL-88",
                "goods_sign": "SIGN-88",
                "name": "好价水",
                "activity_price": 19.8,
                "updated_at": datetime.datetime(2026, 11, 21, 4, 0, 0),
                "deal_info": {
                    "is_deal_tip": True,
                    "card_highlight": "1.65元/瓶",
                    "deal_price": 19.8,
                    "format_status": "success",
                    "format_deal_price": 19.8,
                    "format_info": {"price": 19.8, "card_highlight": "2.0元/瓶", "pricing_basis": {"base_unit": "ml"}},
                    "publish_time": "2026-11-21T03:30:00Z",
                },
            },
            {
                "platform": "jd",
                "product_id": "JD-FMT-77",
                "goods_id": "JD-FMT-77",
                "goods_sign": "SIGN-77",
                "name": "线报空高光回退格式化奶",
                "activity_price": 21.9,
                "updated_at": datetime.datetime(2026, 11, 21, 4, 0, 0),
                "deal_info": {
                    "is_deal_tip": True,
                    "card_highlight": "",
                    "deal_price": 21.9,
                    "format_deal_price": 21.9,
                    "format_status": "success",
                    "need_reformat": False,
                    "format_info": {
                        "sku_id": "JD-FMT-77_deal",
                        "price": 21.9,
                        "card_highlight": "1.82元/瓶",
                        "pricing_basis": {"base_unit": "ml"},
                    },
                    "publish_ts": 1795231800.0,
                },
            },
            {
                "platform": "jd",
                "product_id": "JD-NO-LEAK-66",
                "goods_id": "JD-NO-LEAK-66",
                "goods_sign": "SIGN-66",
                "name": "线报未洗出高光绝不串用官方高价",
                "activity_price": 59.9,
                "updated_at": datetime.datetime(2026, 11, 21, 4, 0, 0),
                "format_status": "success",
                "format_activity_price": 59.9,
                "format_info": {
                    "JD-NO-LEAK-66_0": {"sku_id": "JD-NO-LEAK-66_0", "price": 59.9, "card_highlight": "5.0元/瓶"}
                },
                "deal_info": {
                    "is_deal_tip": True,
                    "card_highlight": "",
                    "deal_price": 29.9,
                    "publish_ts": 1795231800.0,
                },
            },
            {
                "platform": "jd",
                "product_id": "JD-PLAIN-FMT-55",
                "goods_id": "JD-PLAIN-FMT-55",
                "goods_sign": "SIGN-55",
                "name": "普通已格式化商品",
                "activity_price": 15.6,
                "channel_type": 1,
                "updated_at": datetime.datetime(2026, 11, 21, 4, 0, 0),
                "format_status": "success",
                "need_reformat": False,
                "format_activity_price": 15.6,
                "format_info": {
                    "JD-PLAIN-FMT-55_0": {"sku_id": "JD-PLAIN-FMT-55_0", "price": 15.6, "card_highlight": "1.3元/瓶"}
                },
            },
            {
                "platform": "jd",
                "product_id": "JD-STALE-FMT-44",
                "goods_id": "JD-STALE-FMT-44",
                "goods_sign": "SIGN-44",
                "name": "普通改价未重洗商品",
                "activity_price": 12.0,
                "channel_type": 1,
                "updated_at": datetime.datetime(2026, 11, 21, 4, 0, 0),
                "format_status": "success",
                "need_reformat": False,
                "format_activity_price": 15.6,
                "format_info": {
                    "JD-STALE-FMT-44_0": {"sku_id": "JD-STALE-FMT-44_0", "price": 15.6, "card_highlight": "1.3元/瓶"}
                },
            },
            {
                "platform": "jd",
                "product_id": "JD-EXPIRED-99",
                "goods_id": "JD-EXPIRED-99",
                "name": "过期旧线报",
                "activity_price": 9.9,
                "channel_type": 1,
                "deal_info": {
                    "is_deal_tip": False,
                    "card_highlight": "过期旧线报",
                    "publish_time": "2026-11-10T01:00:00Z",
                    "updated_at": "2026-11-21T04:00:00Z",
                },
            },
        ]
        overlays = self.repo.get_deal_card_overlays(
            "jd",
            ["JD-DEAL-88", "JD-FMT-77", "JD-NO-LEAK-66", "JD-PLAIN-FMT-55", "JD-STALE-FMT-44", "JD-EXPIRED-99", "JD-PLAIN-00"],
        )
        self.assertIn("JD-DEAL-88", overlays)
        self.assertIn("JD-FMT-77", overlays)
        self.assertIn("JD-NO-LEAK-66", overlays)
        self.assertIn("JD-PLAIN-FMT-55", overlays)
        self.assertNotIn("JD-STALE-FMT-44", overlays)
        self.assertNotIn("JD-EXPIRED-99", overlays)
        self.assertEqual(overlays["JD-DEAL-88"]["deal_highlight"], "2.0元/瓶")
        self.assertTrue(overlays["JD-DEAL-88"]["is_deal_tip"])
        self.assertEqual(overlays["JD-DEAL-88"]["deal_publish_time"], "2026-11-21 11:30")
        self.assertEqual(overlays["JD-FMT-77"]["deal_highlight"], "1.82元/瓶")
        self.assertTrue(overlays["JD-FMT-77"]["is_deal_tip"])
        self.assertEqual(overlays["JD-NO-LEAK-66"]["deal_highlight"], "")
        self.assertEqual(overlays["JD-PLAIN-FMT-55"]["deal_highlight"], "1.3元/瓶")
        self.assertFalse(overlays["JD-PLAIN-FMT-55"]["is_deal_tip"])
        self.assertEqual(overlays["JD-PLAIN-FMT-55"]["deal_publish_time"], "")

        # 验证外层严选列表同样遵循：线报优先 deal_info.format_info.card_highlight -> 缺失回退 deal_info.card_highlight -> 普通已洗品读取官方 format_info，改价/过期品不亮标
        boom_res = self.repo.query_boom_products(platform="jd")
        by_id = {d["product_id"]: d for d in boom_res["data"]}
        self.assertEqual(by_id["JD-DEAL-88"]["deal_highlight"], "2.0元/瓶")
        self.assertTrue(by_id["JD-DEAL-88"]["is_deal_tip"])
        self.assertEqual(by_id["JD-FMT-77"]["deal_highlight"], "1.82元/瓶")
        self.assertTrue(by_id["JD-FMT-77"]["is_deal_tip"])
        self.assertEqual(by_id["JD-NO-LEAK-66"]["deal_highlight"], "")
        self.assertEqual(by_id["JD-PLAIN-FMT-55"]["deal_highlight"], "1.3元/瓶")
        self.assertFalse(by_id["JD-PLAIN-FMT-55"]["is_deal_tip"])
        self.assertEqual(by_id["JD-STALE-FMT-44"]["deal_highlight"], "")
        self.assertEqual(by_id["JD-EXPIRED-99"]["deal_highlight"], "")

        # 验证详情视图也复用同一优先级：优先 deal_info.format_info.card_highlight，失效/缺失时回退 deal_info.card_highlight
        deal_tip_88 = self.repo._extract_deal_tip(self.col.docs[0])
        self.assertIsNotNone(deal_tip_88)
        self.assertEqual(deal_tip_88["card_highlight"], "2.0元/瓶")
        fmt_tip = self.repo._extract_deal_tip(self.col.docs[1])
        self.assertIsNotNone(fmt_tip)
        self.assertEqual(fmt_tip["card_highlight"], "1.82元/瓶")
        self.assertNotIn("unit_deal_price", fmt_tip)
        fallback_tip = self.repo._extract_deal_tip({
            "deal_info": {
                "is_deal_tip": True,
                "deal_price": 19.8,
                "card_highlight": "1.65元/瓶",
                "format_status": "failed",
                "format_deal_price": 19.8,
                "format_info": {"price": 19.8, "card_highlight": "2.0元/瓶"},
            }
        })
        self.assertIsNotNone(fallback_tip)
        self.assertEqual(fallback_tip["card_highlight"], "1.65元/瓶")
        no_pub_tip = self.repo._extract_deal_tip({
            "updated_at": datetime.datetime(2026, 11, 21, 4, 0, 0),
            "deal_info": {"is_deal_tip": True, "deal_price": 19.9, "updated_at": datetime.datetime(2026, 11, 21, 5, 0, 0)},
        })
        self.assertIsNotNone(no_pub_tip)
        self.assertEqual(no_pub_tip["publish_time"], "")
        self.assertNotIn("updated_at", no_pub_tip)

        svc = ProductService(product_repo=self.repo)
        svc.prefetcher = None
        svc.start_background_writes()
        items = [
            {"platform": "jd", "goods_id": "JD-DEAL-88", "goods_sign": "SIGN-88", "name": "好价水", "price": 19.8, "original_price": 29.8},
            {"platform": "jd", "goods_id": "JD-FMT-77", "goods_sign": "SIGN-77", "name": "线报空高光回退格式化奶", "price": 21.9, "original_price": 29.9},
            {"platform": "jd", "goods_id": "JD-PLAIN-FMT-55", "goods_sign": "SIGN-55", "name": "普通已格式化商品", "price": 15.6, "original_price": 19.6},
            {"platform": "jd", "goods_id": "JD-PLAIN-00", "goods_sign": "SIGN-00", "name": "普通品", "price": 10.0, "original_price": 10.0},
        ]
        enriched = svc._overlay_deal_card_info("jd", items)
        self.assertEqual(enriched[0]["deal_highlight"], "2.0元/瓶")
        self.assertTrue(enriched[0]["is_deal_tip"])
        self.assertEqual(enriched[0]["deal_publish_time"], "2026-11-21 11:30")
        self.assertEqual(enriched[1]["deal_highlight"], "1.82元/瓶")
        self.assertTrue(enriched[1]["is_deal_tip"])
        self.assertEqual(enriched[2]["deal_highlight"], "1.3元/瓶")
        self.assertFalse(bool(enriched[2].get("is_deal_tip")))
        self.assertEqual(enriched[2].get("deal_publish_time", ""), "")
        self.assertEqual(enriched[3].get("deal_highlight", ""), "")
        self.assertEqual(enriched[3].get("deal_publish_time", ""), "")
        cache.clear_all_caches()

    def test_upsert_home_products_preserves_existing_jd_coupon_overlay(self):
        self.col.docs = [{
            "platform": "jd",
            "product_id": "JD-HASH-1",
            "goods_id": "JD-HASH-1",
            "goods_sign": "ENC_JD_SIGN_001",
            "coupon_amount": 15.0,
            "coupon_url": "https://coupon.jd.com/real_15",
            "price": 34.9,
            "activity_price": 34.9,
            "original_price": 49.9,
        }]
        self.repo.upsert_home_products([{
            "platform": "jd",
            "goods_id": "JD-HASH-1",
            "goods_sign": "ENC_JD_SIGN_001",
            "name": "维达抽纸",
            "price": 49.9,
            "original_price": 49.9,
            "coupon_amount": 0.0,
            "coupon_url": "",
        }], channel_type=5)
        self.assertEqual(self.col.docs[0]["coupon_amount"], 15.0)
        self.assertEqual(self.col.docs[0]["coupon_url"], "https://coupon.jd.com/real_15")

    def test_query_boom_products_meili_enforces_only_active_boom_and_content_filter(self):
        self.col.docs = [
            {"platform": "pdd", "product_id": "BOOM-OK", "name": "抽纸爆款", "activity_price": 9.9, "channel_type": 5},
            {"platform": "pdd", "product_id": "STRAY-SEARCH", "name": "抽纸散查裸记录", "activity_price": 9.9},
        ]
        self.repo._force_meili_enabled = True
        seen_kwargs = []

        def fake_search(**kw):
            seen_kwargs.append(kw)
            return [{"platform": "pdd", "product_id": "BOOM-OK"}, {"platform": "pdd", "product_id": "STRAY-SEARCH"}]

        with patch("repositories.product_repo.search_products", side_effect=fake_search):
            res = self.repo.query_boom_products(platform="pdd", keyword="抽纸", page=1, page_size=20)
        self.assertEqual(seen_kwargs[0]["only_active_boom"], True)
        self.assertEqual([item["product_id"] for item in res["data"]], ["BOOM-OK"])

    def test_delete_product_by_goods_sign_only_soft_off_promotes(self):
        class SoftDeleteMemoryCollection(MemoryCollection):
            def update_many(self, query, update):
                matched = modified = 0
                for d in self.docs:
                    if self.matches(d, query):
                        matched += 1
                        d.update(deepcopy(update.get("$set", {})))
                        for k in update.get("$unset", {}):
                            d.pop(k, None)
                        modified += 1
                return SimpleNamespace(matched_count=matched, modified_count=modified)

        col = SoftDeleteMemoryCollection()
        repo = ProductRepository(db_instance=SimpleNamespace(get_collection=lambda _n: col))
        col.docs = [
            {
                "platform": "jd",
                "product_id": "IMG_KEY_1",
                "goods_id": "IMG_KEY_1",
                "goods_sign": "ENC_SIGN_99",
                "name": "测试下架",
                "default_promotion": {"final_link": "https://u.jd.com/stale"},
            },
        ]
        self.assertTrue(repo.delete_product("jd", goods_sign="ENC_SIGN_99"))
        self.assertTrue(col.docs[0]["is_off_promotion"])
        self.assertIsInstance(col.docs[0]["off_promotion_at"], datetime.datetime)
        self.assertNotIn("default_promotion", col.docs[0])
        self.assertEqual(len(col.queries), 0)

    def test_deal_datetime_and_timestamp_treat_naive_datetime_as_utc_and_naive_str_as_cn(self):
        from models.deal_constants import coerce_unix_timestamp

        naive_utc_dt = datetime.datetime(2026, 11, 21, 3, 30, 0)
        aware_utc_dt = datetime.datetime(2026, 11, 21, 3, 30, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(ProductRepository._format_deal_datetime(naive_utc_dt), "2026-11-21 11:30")
        self.assertEqual(coerce_unix_timestamp(naive_utc_dt), aware_utc_dt.timestamp())
        self.assertEqual(
            coerce_unix_timestamp("2026-11-21 11:30:00"),
            aware_utc_dt.timestamp(),
        )

    def test_numeric_publish_ts_drives_fresh_deal_cost_performance_and_local_display(self):
        """标准数值 publish_ts 直接驱动 12h 性价比排行，并在详情/榜单/时间线渲染为本地北京时间；旧脏相对字符串在读取期严格拒收。"""
        from models.cost_performance import rank_products_by_cost_performance

        now_ts = datetime.datetime(2026, 11, 21, 14, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        pub_ts = now_ts - 3600.0  # 1 小时前：2026-11-21 13:00Z = 北京时间 2026-11-21 21:00
        doc_better_fresh = {
            "platform": "pdd",
            "product_id": "COLA-5",
            "name": "可口可乐500ml*5瓶装",
            "activity_price": 10.79,
            "price": 10.79,
            "format_status": "success",
            "format_info": {
                "COLA-5_0": {
                    "price": 10.79,
                    "pricing_basis": {"structure": [{"value": 5, "unit": "瓶"}, {"value": 500, "unit": "ml"}], "total_value": 2500, "base_unit": "ml"},
                }
            },
            "deal_info": {
                "is_deal_tip": True,
                "publish_ts": pub_ts,
                "deal_price": 6.48,
                "format_deal_price": 6.48,
                "format_status": "success",
                "tutorial_steps": ["1. 下单6.48元"],
                "format_info": {
                    "pricing_basis": {"structure": [{"value": 5, "unit": "瓶"}, {"value": 500, "unit": "ml"}], "total_value": 2500, "base_unit": "ml"},
                },
            },
        }
        doc_18_bottles = {
            "platform": "pdd",
            "product_id": "COLA-18",
            "name": "可口可乐500ml*18瓶",
            "activity_price": 33.4,
            "price": 33.4,
            "deal_info": {
                "is_deal_tip": True,
                "publish_ts": pub_ts,
                "deal_price": 30.4,
                "format_deal_price": 30.4,
                "format_status": "success",
                "format_info": {
                    "pricing_basis": {"structure": [{"value": 18, "unit": "瓶"}, {"value": 500, "unit": "ml"}], "total_value": 9000, "base_unit": "ml"},
                },
            },
        }
        doc_unmigrated_dirty = {
            "platform": "pdd",
            "product_id": "COLA-DIRTY",
            "name": "可口可乐未迁移脏时间",
            "activity_price": 15.0,
            "price": 15.0,
            "format_status": "success",
            "format_info": {
                "COLA-DIRTY_0": {
                    "price": 15.0,
                    "pricing_basis": {"structure": [{"value": 2, "unit": "瓶"}, {"value": 500, "unit": "ml"}], "total_value": 1000, "base_unit": "ml"},
                }
            },
            "deal_info": {
                "is_deal_tip": True,
                "publish_time": "14分钟前",  # 读取期严禁猜相对文案
                "deal_price": 1.0,
                "format_status": "success",
                "format_info": {
                    "pricing_basis": {"structure": [{"value": 2, "unit": "瓶"}, {"value": 500, "unit": "ml"}], "total_value": 1000, "base_unit": "ml"},
                },
            },
        }

        ranked = rank_products_by_cost_performance(
            [doc_unmigrated_dirty, doc_18_bottles, doc_better_fresh],
            normalize_summary=self.repo._normalize_doc_summary,
            now_ts=now_ts,
        )
        self.assertEqual([d["product_id"] for d in ranked], ["COLA-5", "COLA-18", "COLA-DIRTY"])
        self.assertEqual(ranked[0]["deal_publish_time"], "2026-11-21 21:00")
        tip_view = self.repo._extract_deal_tip(doc_better_fresh)
        self.assertEqual(tip_view["publish_time"], "2026-11-21 21:00")

    def test_rank_boom_cost_performance_isolates_irrelevant_l3_and_keeps_unformatted(self):
        """即使廉价配件/狗粮单价极低，也不会在性价比排序中压过真本体商品；无清洗新品照常参与排序。"""
        now = datetime.datetime(2026, 11, 21, 12, 0, 0)
        self.col.docs = [
            # 5 条真 Apple 手机（单台 5000+，按“台/元”极低）
            *[
                {
                    "platform": "jd",
                    "product_id": f"IPHONE_{i}",
                    "name": f"Apple/苹果 iPhone 17 #{i}",
                    "brand": "Apple",
                    "activity_price": 5000.0 + i * 100,
                    "channel_type": 1,
                    "updated_at": now - datetime.timedelta(minutes=i),
                    "format_status": "success",
                    "format_activity_price": 5000.0 + i * 100,
                    "format_info": {
                        f"IPHONE_{i}_0": {
                            "price": 5000.0 + i * 100,
                            "core_entities": [{"name": "手机", "score": 10}],
                            "pricing_basis": {"base_unit": "台", "total_value": 1, "structure": [{"unit": "台", "value": 1}]},
                        }
                    },
                }
                for i in range(5)
            ],
            # 廉价配件：30条苹果手机数据线仅 9.9 元（3.03 根/元，若混入同池必定霸榜第1），本体是“数据线”
            {
                "platform": "pdd",
                "product_id": "CHEAP_CABLE",
                "name": "批发30个装苹果手机充电线",
                "activity_price": 9.9,
                "channel_type": 5,
                "updated_at": now,
                "format_status": "success",
                "format_activity_price": 9.9,
                "format_info": {
                    "CHEAP_CABLE_0": {
                        "price": 9.9,
                        "core_entities": [{"name": "数据线", "score": 10}],
                        "pricing_basis": {"base_unit": "根", "total_value": 30, "structure": [{"unit": "根", "value": 30}]},
                    }
                },
            },
            # 无清洗数据的鲜牛肉新品 + 有清洗生鲜牛肉 + 便宜狗粮
            {
                "platform": "pdd",
                "product_id": "UNFMT_BEEF",
                "name": "牧场直发鲜牛肉2斤新品",
                "activity_price": 68.0,
                "channel_type": 5,
                "updated_at": now,
            },
            *[
                {
                    "platform": "jd",
                    "product_id": f"FMT_BEEF_{i}",
                    "name": f"原切生鲜牛肉 #{i}",
                    "activity_price": 80.0 + i * 10,
                    "channel_type": 1,
                    "updated_at": now - datetime.timedelta(minutes=i + 1),
                    "format_status": "success",
                    "format_activity_price": 80.0 + i * 10,
                    "format_info": {
                        f"FMT_BEEF_{i}_0": {
                            "price": 80.0 + i * 10,
                            "core_entities": [{"name": "生鲜牛肉", "score": 10}],
                            "pricing_basis": {"base_unit": "g", "total_value": 1000, "structure": [{"unit": "g", "value": 1000}]},
                        }
                    },
                }
                for i in range(4)
            ],
            {
                "platform": "taobao",
                "product_id": "DOG_FOOD",
                "name": "鲜肉狗粮10kg牛肉味",
                "activity_price": 29.0,
                "channel_type": 1,
                "updated_at": now,
                "format_status": "success",
                "format_activity_price": 29.0,
                "format_info": {
                    "DOG_FOOD_0": {
                        "price": 29.0,
                        "core_entities": [{"name": "狗粮", "score": 10}],
                        "pricing_basis": {"base_unit": "g", "total_value": 10000, "structure": [{"unit": "g", "value": 10000}]},
                    }
                },
            },
        ]

        self.repo._force_meili_enabled = True
        try:
            phone_hits = [
                {"platform": "pdd", "product_id": "CHEAP_CABLE"},
                *[{"platform": "jd", "product_id": f"IPHONE_{i}"} for i in range(5)],
            ]
            with patch("repositories.product_repo.search_products", return_value=phone_hits):
                phone_ranked = self.repo.rank_boom_products_by_cost_performance(keyword="苹果手机")
            self.assertEqual([item["product_id"] for item in phone_ranked], [f"IPHONE_{i}" for i in range(5)])
            self.assertNotIn("CHEAP_CABLE", [item["product_id"] for item in phone_ranked])

            beef_hits = [
                {"platform": "taobao", "product_id": "DOG_FOOD"},
                {"platform": "pdd", "product_id": "UNFMT_BEEF"},
                *[{"platform": "jd", "product_id": f"FMT_BEEF_{i}"} for i in range(4)],
            ]
            with patch("repositories.product_repo.search_products", return_value=beef_hits):
                beef_ranked = self.repo.rank_boom_products_by_cost_performance(keyword="鲜牛肉")
            beef_ids = [item["product_id"] for item in beef_ranked]
            self.assertIn("UNFMT_BEEF", beef_ids)
            self.assertNotIn("DOG_FOOD", beef_ids)
            self.assertEqual(beef_ids[:4], [f"FMT_BEEF_{i}" for i in range(4)])
        finally:
            self.repo._force_meili_enabled = None

    def test_formal_upsert_and_identity_update_protect_official_jd_sign_and_clear_superseded(self):
        from repositories.product_repo import upsert_cleaned_products_to_formal_table

        official_sign = "G6QDzEKCKU5wE4ebWFK3wE4ebcI4vQ_3lzC2xxOIoDavPIXww"
        hdk_priv_sign = "VA02aBx1VAhDTydqHEVYFDkWYwJrd29XEl57X3x_FShUUD5OADxfbyFQA1RlZF5tC"

        # 1. _identity_update: 非官方 JD 密文仅放 $setOnInsert，官方加密串放 $set
        upd_hdk, ins_hdk = self.repo._identity_update("jd", "IMG_HASH_1", hdk_priv_sign)
        self.assertNotIn("goods_sign", upd_hdk)
        self.assertEqual(ins_hdk["goods_sign"], hdk_priv_sign)
        upd_off, _ = self.repo._identity_update("jd", "IMG_HASH_1", official_sign)
        self.assertEqual(upd_off["goods_sign"], official_sign)

        # 2. upsert_cleaned_products_to_formal_table: 保护既有官方 JD goods_sign 不被 HDK 覆盖，并复活清理旧失效字段
        self.col.docs = [{
            "platform": "jd",
            "product_id": "IMG_HASH_1",
            "goods_sign": official_sign,
            "is_off_promotion": True,
            "superseded_by": "WRONG_TARGET",
            "off_promotion_reason": "superseded",
            "off_promotion_at": datetime.datetime(2026, 11, 1),
        }]
        captured_ops = []

        def _fake_bulk(ops, ordered=False):
            captured_ops.extend(ops)
            for op in ops:
                self.col.update_one(op._filter, op._doc, upsert=op._upsert)
            return type("BulkRes", (), {"upserted_count": 0, "modified_count": 1, "matched_count": 1})()

        self.col.bulk_write = _fake_bulk
        with patch("infrastructure.search_meili.is_meili_available", return_value=False):
            upsert_cleaned_products_to_formal_table(self.col, [{
                "platform": "jd",
                "product_id": "IMG_HASH_1",
                "goods_sign": hdk_priv_sign,
                "name": "海天调料",
                "price": 18.9,
                "deal_info": {"is_deal_tip": True, "quality_score": 85, "deal_price": 18.9},
            }])
        self.assertEqual(self.col.docs[0]["goods_sign"], official_sign)
        self.assertIs(self.col.docs[0]["is_off_promotion"], False)
        self.assertEqual(
            set(captured_ops[0]._doc.get("$unset", {})),
            {"superseded_by", "off_promotion_reason", "off_promotion_at"},
        )

        # 3. upsert_product_detail 重写带有悬空 superseded_by 的记录时精确 $unset 之；正常写仍只含 $set
        self.col.docs = [{
            "platform": "jd",
            "product_id": "IMG_HASH_1",
            "goods_sign": official_sign,
            "is_off_promotion": True,
            "superseded_by": "IMG_HASH_1",
            "off_promotion_reason": "superseded",
        }]
        ok = self.repo.upsert_product_detail({
            "platform": "jd",
            "goods_id": "IMG_HASH_1",
            "goods_sign": official_sign,
            "name": "海天调料",
            "price": 18.9,
            "image_url": "https://img.jd.com/1.jpg",
        })
        self.assertTrue(ok)
        self.assertIs(self.col.docs[0]["is_off_promotion"], False)
        self.assertEqual(
            set(self.col.write_calls[-1][1].get("$unset", {})),
            {"superseded_by", "off_promotion_reason", "off_promotion_at"},
        )
        self.col.docs = [{"platform": "jd", "product_id": "IMG_HASH_2", "goods_sign": official_sign}]
        ok_clean = self.repo.upsert_product_detail({
            "platform": "jd",
            "goods_id": "IMG_HASH_2",
            "goods_sign": official_sign,
            "name": "纯净商品",
            "price": 9.9,
            "image_url": "https://img.jd.com/2.jpg",
        })
        self.assertTrue(ok_clean)
        self.assertEqual(set(self.col.write_calls[-1][1]), {"$set"})

    def test_upsert_home_products_skips_unchanged_silent_rotates_sign_and_preserves_deal_source(self):
        old_enc_sign = "2JQRZRHbk3IIkCiQD6m6IkSVn4BiaQ_3SD7sm6WTHRz0i9pLt"
        new_enc_sign = "9KXRZRHbk3IIkCiQAAAAAkBBBBBBBQ_3SD7sm6WTHRz0i9pLt"
        # 1. 首次写入含完整字段 + 线报商品（source="deal_pool"）
        first_count = self.repo.upsert_home_products([{
            "platform": "jd",
            "goods_id": "IMG_HOME_1",
            "goods_sign": old_enc_sign,
            "name": "测试推荐品",
            "price": 19.9,
            "original_price": 29.9,
            "coupon_amount": 10.0,
            "coupon_url": "https://coupon.m.jd.com/coupons/show.action?key=k1&roleId=r1",
            "image_url": "https://img14.360buyimg.com/pop/jfs/t1/1/2/3/a.jpg",
            "commission_rate": 5.0,
            "commission_amount": 1.0,
            "sales_tip": "100",
            "brand": "品牌A",
            "category": "食品",
            "mall_name": "自营店",
        }], channel_type=5)
        self.assertEqual(first_count, 1)
        self.assertEqual(self.col.docs[0]["source"], "jd_recommend_stream")
        ts_initial = self.col.docs[0]["updated_at"]

        # 2. 二次写入完全相同内容 -> 返回 0，不写库也不更新 updated_at
        writes_before = len(self.col.write_calls)
        second_count = self.repo.upsert_home_products([{
            "platform": "jd",
            "goods_id": "IMG_HOME_1",
            "goods_sign": old_enc_sign,
            "name": "测试推荐品",
            "price": 19.9,
            "original_price": 29.9,
            "coupon_amount": 10.0,
            "coupon_url": "https://coupon.m.jd.com/coupons/show.action?key=k1&roleId=r1",
            "image_url": "https://img14.360buyimg.com/pop/jfs/t1/1/2/3/a.jpg",
            "commission_rate": 5.0,
            "commission_amount": 1.0,
            "sales_tip": "100",
            "brand": "品牌A",
            "category": "食品",
            "mall_name": "自营店",
        }], channel_type=5)
        self.assertEqual(second_count, 0)
        self.assertEqual(len(self.col.write_calls), writes_before)
        self.assertEqual(self.col.docs[0]["updated_at"], ts_initial)

        # 3. 仅动态加盐 goods_sign 轮换 -> 静默刷新 goods_sign，但绝不推进 updated_at（防止触发云同步/Meilisearch风暴）
        import time as _time
        _time.sleep(0.01)
        self.repo.upsert_home_products([{
            "platform": "jd",
            "goods_id": "IMG_HOME_1",
            "goods_sign": new_enc_sign,
            "name": "测试推荐品",
            "price": 19.9,
            "original_price": 29.9,
            "coupon_amount": 10.0,
            "coupon_url": "https://coupon.m.jd.com/coupons/show.action?key=k1&roleId=r1",
            "image_url": "https://img14.360buyimg.com/pop/jfs/t1/1/2/3/a.jpg",
            "commission_rate": 5.0,
            "commission_amount": 1.0,
            "sales_tip": "100",
            "brand": "品牌A",
            "category": "食品",
            "mall_name": "自营店",
        }], channel_type=5)
        self.assertEqual(self.col.docs[0]["goods_sign"], new_enc_sign)
        self.assertEqual(self.col.docs[0]["updated_at"], ts_initial)
        self.assertEqual(set(self.col.write_calls[-1][1]["$set"].keys()), {"goods_sign"})

        # 4. 已存在 deal_pool 线报商品价格变动时 -> 正常更新价格与 updated_at，但绝不篡改 source="deal_pool"
        self.col.docs[0]["source"] = "deal_pool"
        _time.sleep(0.01)
        fourth_count = self.repo.upsert_home_products([{
            "platform": "jd",
            "goods_id": "IMG_HOME_1",
            "goods_sign": new_enc_sign,
            "name": "测试推荐品",
            "price": 15.9,
            "original_price": 29.9,
            "coupon_amount": 14.0,
            "coupon_url": "https://coupon.m.jd.com/coupons/show.action?key=k1&roleId=r1",
            "image_url": "https://img14.360buyimg.com/pop/jfs/t1/1/2/3/a.jpg",
            "commission_rate": 5.0,
            "commission_amount": 0.8,
            "sales_tip": "100",
            "brand": "品牌A",
            "category": "食品",
            "mall_name": "自营店",
        }], channel_type=5)
        self.assertEqual(fourth_count, 1)
        self.assertEqual(self.col.docs[0]["activity_price"], 15.9)
        self.assertEqual(self.col.docs[0]["source"], "deal_pool")
        self.assertGreater(self.col.docs[0]["updated_at"], ts_initial)

    def test_card_value_enrichment_strips_fluff_preserves_unit_and_guards_fake_orig(self):
        """验证卡片价值字段规则：保留上游高光（不再黑名单悄悄抹除）、防4倍虚标、无高光时落盘100法则及unbuyable叠加。"""
        import cache
        from services.product_service import ProductService

        cache.clear_all_caches()
        now = datetime.datetime(2026, 11, 29, 4, 0, 0)
        self.col.docs = [
            {
                # 1. 有直观单位单价 + 大券 -> 完整保留单价并轻量融合券额
                "platform": "pdd", "product_id": "CARD_UNIT_CPN", "name": "脆升升15袋",
                "activity_price": 13.0, "original_price": 18.0, "coupon_amount": 5.0,
                "sales_tip": "54.8万+", "channel_type": 5, "updated_at": now,
                "deal_info": {"is_deal_tip": True, "deal_price": 11.0, "card_highlight": "0.67元/包", "publish_ts": 1795800000.0},
            },
            {
                # 2. 原高光为 None（无高光）-> 走优惠券/折扣兜底展示 4.6 折与 50 元隐藏券
                "platform": "pdd", "product_id": "CARD_REPEAT_CPN", "name": "欧莱雅小蜜罐",
                "activity_price": 41.9, "original_price": 91.9, "coupon_amount": 50.0,
                "mall_name": "欧莱雅", "sales_tip": "2.4万+", "channel_type": 5, "updated_at": now,
                "format_status": "success", "format_activity_price": 41.9,
                "format_info": {"CARD_REPEAT_CPN_0": {"sku_id": "CARD_REPEAT_CPN_0", "price": 41.9, "card_highlight": None}},
            },
            {
                # 3. 高客单 >=100 大件且无高光 -> 100法则突出绝对直降金额
                "platform": "jd", "product_id": "CARD_BIG_TICKET", "name": "大疆相机",
                "activity_price": 1898.0, "original_price": 2198.0, "coupon_amount": 300.0,
                "mall_name": "DJI大疆智选官方旗舰店", "sales_tip": "20000", "channel_type": 5, "updated_at": now,
                "format_status": "success", "format_activity_price": 1898.0,
                "format_info": {"CARD_BIG_TICKET_0": {"sku_id": "CARD_BIG_TICKET_0", "price": 1898.0, "card_highlight": None}},
            },
            {
                # 4. 超4倍畸形原价（如 129.9 vs 29.9）有真实券 -> 安全回退至 price+coupon=56.9
                "platform": "taobao", "product_id": "CARD_BLOATED_WITH_CPN", "name": "安睡裤",
                "activity_price": 29.9, "original_price": 129.9, "coupon_amount": 27.0,
                "mall_name": "妇炎洁洗护旗舰店", "sales_tip": "3万+", "channel_type": 5, "updated_at": now,
            },
            {
                # 5. 超4倍畸形原价无券且无高光 -> 拦截虚标原价与弱优惠，输出空高光
                "platform": "taobao", "product_id": "CARD_CONTRADICT", "name": "浴巾",
                "activity_price": 13.5, "original_price": 99.0, "coupon_amount": 0.0,
                "sales_tip": "500", "channel_type": 5, "updated_at": now,
                "deal_info": {"is_deal_tip": True, "deal_price": 99.0, "card_highlight": "", "publish_ts": 1795800000.0},
            },
            {
                # 6. 取消黑名单后：上游如实输出 "0.04元/张" 时直接保留，不再被悄悄抹成空
                "platform": "jd", "product_id": "CARD_MICRO_TRIVIAL", "name": "手帕纸",
                "activity_price": 78.5, "original_price": 79.5, "coupon_amount": 1.0,
                "sales_tip": "200", "channel_type": 5, "updated_at": now,
                "format_status": "success", "format_activity_price": 78.5,
                "format_info": {"CARD_MICRO_TRIVIAL_0": {"sku_id": "CARD_MICRO_TRIVIAL_0", "price": 78.5, "card_highlight": "0.04元/张"}},
                "user_stats": {"unbuyable": 1},
            },
        ]
        res = self.repo.query_boom_products(page=1, page_size=10)
        by_id = {d["product_id"]: d for d in res["data"]}

        self.assertEqual(by_id["CARD_UNIT_CPN"]["deal_highlight"], "0.67元/包 · 券减¥5")
        self.assertEqual(by_id["CARD_UNIT_CPN"]["highlight_badge"], "内部漏")
        self.assertEqual(by_id["CARD_UNIT_CPN"]["compare_price"], 18.0)
        self.assertEqual(by_id["CARD_UNIT_CPN"]["price_label"], "券后")
        self.assertEqual(by_id["CARD_UNIT_CPN"]["trust_note"], "已售 54.8万+")

        self.assertEqual(by_id["CARD_REPEAT_CPN"]["deal_highlight"], "4.6折 · 领¥50券")
        self.assertEqual(by_id["CARD_REPEAT_CPN"]["highlight_badge"], "隐藏券")
        self.assertEqual(by_id["CARD_REPEAT_CPN"]["compare_price"], 91.9)
        self.assertEqual(by_id["CARD_REPEAT_CPN"]["trust_note"], "已售 2.4万+")

        self.assertEqual(by_id["CARD_BIG_TICKET"]["deal_highlight"], "领券直降 ¥300")
        self.assertEqual(by_id["CARD_BIG_TICKET"]["compare_price"], 2198.0)
        self.assertEqual(by_id["CARD_BIG_TICKET"]["trust_note"], "官方旗舰")

        self.assertEqual(by_id["CARD_BLOATED_WITH_CPN"]["compare_price"], 56.9)
        self.assertEqual(by_id["CARD_BLOATED_WITH_CPN"]["deal_highlight"], "5.3折 · 领¥27券")

        self.assertEqual(by_id["CARD_CONTRADICT"]["deal_highlight"], "")
        self.assertEqual(by_id["CARD_CONTRADICT"]["compare_price"], 0.0)
        self.assertEqual(by_id["CARD_CONTRADICT"]["price_label"], "特惠")
        self.assertEqual(by_id["CARD_CONTRADICT"]["trust_note"], "")

        self.assertEqual(by_id["CARD_MICRO_TRIVIAL"]["deal_highlight"], "0.04元/张")
        self.assertEqual(by_id["CARD_MICRO_TRIVIAL"]["compare_price"], 0.0)
        self.assertFalse(by_id["CARD_MICRO_TRIVIAL"]["is_reliable"])

        # 实时搜索叠加路径共用同一规则：无线报仅带 unbuyable 的纯官方品也会覆盖为 is_reliable=False
        svc = ProductService(product_repo=self.repo)
        overlaid = svc._overlay_deal_card_info("jd", [{
            "platform": "jd", "goods_id": "CARD_MICRO_TRIVIAL", "name": "手帕纸",
            "price": 78.5, "original_price": 79.5, "coupon_amount": 1.0,
        }])
        self.assertFalse(overlaid[0]["is_reliable"])
        self.assertEqual(overlaid[0]["compare_price"], 0.0)

    def test_reliable_snapshot_card_display_price_and_fail_closed_gates(self):
        """验证新快照可信低价在卡片 `display_price` 生效、`price` 保持官方价不动，且所有风险门禁严格 Fail-Closed。"""
        import cache
        from models.product import enrich_product_summary_value
        from services.product_service import ProductService

        cache.clear_all_caches()
        now = datetime.datetime(2026, 12, 9, 4, 0, 0)
        self.col.docs = [
            {
                # 1. 合格新快照 + 无预设高光：display_price=6.36，price=19.9 不动，price_label=攻略价，compare_price=24.9
                "platform": "taobao", "product_id": "SNAP_OK_NO_HL", "name": "鸭锁骨250g",
                "activity_price": 19.9, "original_price": 24.9, "coupon_amount": 0.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 6.36, "price_is_reliable": True,
                    "reliability_score": 10, "card_highlight": "",
                    "official_snapshot": {"official_price": 19.9},
                    "publish_ts": 1796000000.0,
                },
            },
            {
                # 2. 合格新快照 + 有单位高光 + 原价超4倍虚标(无券)：保留单位高光，compare_price 安全回退至官方在售价 19.9
                "platform": "pdd", "product_id": "SNAP_OK_UNIT_BLOATED", "name": "薯条10包",
                "activity_price": 19.9, "original_price": 199.0, "coupon_amount": 0.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 9.9, "price_is_reliable": True,
                    "reliability_score": 10, "card_highlight": "0.99元/包",
                    "official_snapshot": {"official_price": 19.9},
                    "publish_ts": 1796000000.0,
                },
            },
            {
                # 3. 高客单(>=100)无高光新快照：生成「按攻略约省 ¥...」亮点
                "platform": "jd", "product_id": "SNAP_OK_BIG", "name": "无线吸尘器",
                "activity_price": 199.0, "original_price": 229.0, "coupon_amount": 10.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 149.0, "price_is_reliable": True,
                    "reliability_score": 10, "card_highlight": "",
                    "official_snapshot": {"official_price": 199.0},
                    "publish_ts": 1796000000.0,
                },
            },
            {
                # 4. 历史老数据（无 official_snapshot）：即使 price_is_reliable=True 且更低，仍 Fail-Closed 走官方价
                "platform": "taobao", "product_id": "LEGACY_NO_SNAP", "name": "老数据保温杯",
                "activity_price": 225.9, "original_price": 225.9, "coupon_amount": 0.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 22.9, "price_is_reliable": True,
                    "reliability_score": 20, "card_highlight": "",
                    "publish_ts": 1795000000.0,
                },
            },
            {
                # 5. 价格不可信（即使来源分 >= 20）：必须走官方价
                "platform": "jd", "product_id": "UNREL_PRICE_SRC_OK", "name": "来源高分但价格不可信",
                "activity_price": 59.9, "original_price": 69.9, "coupon_amount": 10.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 29.9, "price_is_reliable": False,
                    "reliability_score": 20, "card_highlight": "",
                    "official_snapshot": {"official_price": 59.9},
                    "publish_ts": 1796000000.0,
                },
            },
            {
                # 6. price_is_reliable 为 None：必须走官方价
                "platform": "jd", "product_id": "NONE_PRICE_REL", "name": "未判定可信性",
                "activity_price": 49.9, "original_price": 49.9, "coupon_amount": 0.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 19.9, "price_is_reliable": None,
                    "reliability_score": 20, "card_highlight": "",
                    "official_snapshot": {"official_price": 49.9},
                    "publish_ts": 1796000000.0,
                },
            },
            {
                # 7. 已失效线报 (is_deal_tip=False)：必须走官方价
                "platform": "pdd", "product_id": "EXPIRED_TIP", "name": "已失效线报",
                "activity_price": 39.9, "original_price": 39.9, "coupon_amount": 0.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": False, "deal_price": 19.9, "price_is_reliable": True,
                    "official_snapshot": {"official_price": 39.9},
                    "publish_ts": 1796000000.0,
                },
            },
            {
                # 8. 收到买不到反馈 (user_stats.unbuyable > 0)：必须走官方价
                "platform": "jd", "product_id": "UNBUYABLE_DEAL", "name": "买不到线报",
                "activity_price": 29.9, "original_price": 29.9, "coupon_amount": 0.0,
                "channel_type": 5, "updated_at": now,
                "user_stats": {"unbuyable": 1},
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 9.9, "price_is_reliable": True,
                    "official_snapshot": {"official_price": 29.9},
                    "publish_ts": 1796000000.0,
                },
            },
            {
                # 9. 多件总价或同价 (deal_price >= official_price)：必须走官方价
                "platform": "jd", "product_id": "MULTIPACK_HIGHER", "name": "拍3件洗发水",
                "activity_price": 19.9, "original_price": 24.9, "coupon_amount": 5.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 39.9, "price_is_reliable": True,
                    "card_highlight": "13.3元/瓶",
                    "official_snapshot": {"official_price": 19.9},
                    "publish_ts": 1796000000.0,
                },
            },
            {
                # 10. 官价已较快照涨超 5%（尚未摘标前）：必须拒绝旧爆料价，走当前官价
                "platform": "jd", "product_id": "DRIFTED_OFFICIAL", "name": "已涨价未摘标",
                "activity_price": 25.0, "original_price": 25.0, "coupon_amount": 0.0,
                "channel_type": 5, "updated_at": now,
                "deal_info": {
                    "is_deal_tip": True, "deal_price": 15.0, "price_is_reliable": True,
                    "official_snapshot": {"official_price": 20.0},
                    "publish_ts": 1796000000.0,
                },
            },
        ]

        res = self.repo.query_boom_products(page=1, page_size=20)
        by_id = {d["product_id"]: d for d in res["data"]}

        # 合格新快照商品验证
        ok1 = by_id["SNAP_OK_NO_HL"]
        self.assertEqual(ok1["price"], 19.9)
        self.assertEqual(ok1["display_price"], 6.36)
        self.assertEqual(ok1["price_label"], "攻略价")
        self.assertEqual(ok1["compare_price"], 24.9)
        self.assertEqual(ok1["highlight_badge"], "内部漏")
        self.assertEqual(ok1["deal_highlight"], "2.6折 · 攻略省¥18.54")

        ok2 = by_id["SNAP_OK_UNIT_BLOATED"]
        self.assertEqual(ok2["price"], 19.9)
        self.assertEqual(ok2["display_price"], 9.9)
        self.assertEqual(ok2["price_label"], "攻略价")
        self.assertEqual(ok2["compare_price"], 19.9)
        self.assertEqual(ok2["deal_highlight"], "0.99元/包")
        self.assertEqual(ok2["highlight_badge"], "内部漏")

        ok3 = by_id["SNAP_OK_BIG"]
        self.assertEqual(ok3["price"], 199.0)
        self.assertEqual(ok3["display_price"], 149.0)
        self.assertEqual(ok3["price_label"], "攻略价")
        self.assertEqual(ok3["compare_price"], 229.0)
        self.assertEqual(ok3["deal_highlight"], "攻略约省¥80 · 领¥10券")

        # 幂等性校验：二次调用 enrich_product_summary_value 不重复拼接、不漂移
        self.assertEqual(enrich_product_summary_value(ok1), ok1)
        self.assertEqual(enrich_product_summary_value(ok2), ok2)

        # 所有 Fail-Closed 拦截门禁均回退官方价
        for pid, expected_label in (
            ("LEGACY_NO_SNAP", "特惠"),
            ("UNREL_PRICE_SRC_OK", "券后"),
            ("NONE_PRICE_REL", "特惠"),
            ("EXPIRED_TIP", "特惠"),
            ("UNBUYABLE_DEAL", "特惠"),
            ("MULTIPACK_HIGHER", "券后"),
            ("DRIFTED_OFFICIAL", "特惠"),
        ):
            card = by_id[pid]
            self.assertEqual(card["display_price"], card["price"], pid)
            self.assertEqual(card["price_label"], expected_label, pid)

        # 详情页规范化保持 price=官方价、display_price=攻略展示价、deal_tip.deal_price=爆料价
        detail_ok1 = self.repo.get_product_detail("SNAP_OK_NO_HL", platform="taobao")
        self.assertEqual(detail_ok1["price"], 19.9)
        self.assertEqual(detail_ok1["display_price"], 6.36)
        self.assertEqual(detail_ok1["deal_tip"]["deal_price"], 6.36)

        # 实时搜索/推荐叠加路径 (_overlay_deal_card_info)：随实时官方价动态校验且绝不外泄内部快照键
        svc = ProductService(product_repo=self.repo)
        overlaid = svc._overlay_deal_card_info("taobao", [
            # 实时官价仍在快照 5% 内且大于爆料价 -> 展示 display_price=6.36
            {"platform": "taobao", "goods_id": "SNAP_OK_NO_HL", "name": "鸭锁骨250g", "price": 20.5, "original_price": 24.9, "coupon_amount": 0.0},
            # 实时官价已涨超快照 5% -> Fail-Closed 回退实时官价 25.0
            {"platform": "taobao", "goods_id": "SNAP_OK_NO_HL", "name": "鸭锁骨250g", "price": 25.0, "original_price": 25.0, "coupon_amount": 0.0},
            # 实时官价已降到比爆料价还低 -> 回退实时官价 5.0
            {"platform": "taobao", "goods_id": "SNAP_OK_NO_HL", "name": "鸭锁骨250g", "price": 5.0, "original_price": 5.0, "coupon_amount": 0.0},
        ])
        self.assertEqual(overlaid[0]["display_price"], 6.36)
        self.assertEqual(overlaid[0]["price"], 20.5)
        self.assertEqual(overlaid[0]["price_label"], "攻略价")
        self.assertEqual(overlaid[1]["display_price"], 25.0)
        self.assertEqual(overlaid[1]["price_label"], "特惠")
        self.assertEqual(overlaid[2]["display_price"], 5.0)
        self.assertEqual(overlaid[2]["price_label"], "特惠")
        for ov_item in overlaid:
            self.assertNotIn("card_deal_price", ov_item)
            self.assertNotIn("snapshot_official_price", ov_item)


if __name__ == "__main__":
    unittest.main()
