# -*- coding: utf-8 -*-
"""企微推品可靠选品榜脚本 (`scripts/wecom_deal_picker.py`) 单元测试。"""
from __future__ import annotations

from copy import deepcopy
import datetime
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

_SCRIPTS_DIR = str(Path(__file__).resolve().parents[1] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from repositories.favorite_repo import FavoriteRepository
from wecom_deal_picker import (
    COMMUNITY_SITES,
    extract_staple_unit_price,
    is_strict_mall,
    replace_user_favorites,
    select_and_rank_candidates,
)


class _MemCursor:
    def __init__(self, docs):
        self._docs = list(docs)
        self._skip = 0
        self._limit = None

    def sort(self, spec):
        for key, direction in reversed(spec):
            self._docs.sort(
                key=lambda d: d.get(key) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc),
                reverse=direction < 0,
            )
        return self

    def skip(self, count):
        self._skip = int(count)
        return self

    def limit(self, count):
        self._limit = int(count)
        return self

    def __iter__(self):
        end = None if self._limit is None else self._skip + self._limit
        return iter(self._docs[self._skip:end])


class _LocalMemCollection:
    """最小自包含内存集合，仅支持本脚本测试所需查询与写操作。"""

    def __init__(self, docs=None):
        self.docs = [deepcopy(d) for d in (docs or [])]

    @staticmethod
    def _get(doc, path):
        cur = doc
        for part in path.split("."):
            if isinstance(cur, list):
                if part.isdigit() and int(part) < len(cur):
                    cur = cur[int(part)]
                    continue
                return False, None
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return False, None
        return True, cur

    @classmethod
    def _matches(cls, doc, query):
        if not query:
            return True
        for k, v in query.items():
            if k == "$or":
                if not any(cls._matches(doc, sub) for sub in v):
                    return False
                continue
            if k == "$and":
                if not all(cls._matches(doc, sub) for sub in v):
                    return False
                continue
            exists, val = cls._get(doc, k)
            if isinstance(v, dict):
                if "$in" in v and val not in v["$in"]:
                    return False
                if "$ne" in v and val == v["$ne"]:
                    return False
                if "$gte" in v:
                    if not exists or val is None or val < v["$gte"]:
                        return False
                if "$gt" in v:
                    if not exists or val is None or val <= v["$gt"]:
                        return False
                if "$exists" in v and bool(exists) != bool(v["$exists"]):
                    return False
                if "$not" in v and cls._matches(doc, {k: v["$not"]}):
                    return False
            else:
                if not exists or val != v:
                    return False
        return True

    @staticmethod
    def _project(doc, projection):
        if not projection:
            return deepcopy(doc)
        if projection == {"_id": 0}:
            out = deepcopy(doc)
            out.pop("_id", None)
            return out
        return deepcopy(doc)

    def create_index(self, *_args, **_kwargs):
        return None

    def find_one(self, query, projection=None):
        for d in self.docs:
            if self._matches(d, query):
                return self._project(d, projection)
        return None

    def find(self, query=None, projection=None):
        matched = [self._project(d, projection) for d in self.docs if self._matches(d, query or {})]
        return _MemCursor(matched)

    def count_documents(self, query=None):
        return sum(1 for d in self.docs if self._matches(d, query or {}))

    def delete_many(self, query):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not self._matches(d, query)]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    def insert_many(self, docs, ordered=True):
        for d in docs:
            self.docs.append(deepcopy(d))
        return SimpleNamespace(inserted_ids=list(range(len(docs))))


def _make_db(products=None, raw_tips=None, users=None, favorites=None):
    cols = {
        "products": _LocalMemCollection(products),
        "deal_raw_tips": _LocalMemCollection(raw_tips),
        "users": _LocalMemCollection(users),
        "favorites": _LocalMemCollection(favorites),
    }
    return SimpleNamespace(get_collection=lambda name: cols[name], cols=cols)


def _fmt_doc(entity: str, total_value: float, base_unit: str):
    return {
        "core_entities": [{"name": entity, "score": 10}],
        "pricing_basis": {
            "is_inferred": False,
            "structure": [{"value": total_value, "unit": base_unit}],
            "total_value": total_value,
            "base_unit": base_unit,
            "equivalent_description": None,
        },
    }


def test_is_strict_mall():
    assert is_strict_mall("京东自营旗舰店") is True
    assert is_strict_mall("天猫超市") is True
    assert is_strict_mall("清风官方旗舰店") is True
    assert is_strict_mall("清风旗舰店") is False
    assert is_strict_mall("天天特卖工厂") is False
    assert is_strict_mall("") is False


def test_extract_staple_unit_price_guards():
    # 1. 纯牛奶 200ml*24 = 4800ml = 4.8L, 22.31元 -> 4.6479 元/L
    milk = {
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 22.31,
            "format_status": "success",
            "format_info": _fmt_doc("纯牛奶", 4800, "ml"),
        }
    }
    res_milk = extract_staple_unit_price(milk)
    assert res_milk is not None
    assert res_milk[0] == "纯牛奶"
    assert abs(res_milk[1] - 4.6479) < 1e-3
    assert res_milk[2] == "元/L"

    # 2. 抽纸严禁按“张”计价（防 4 层张 vs 抽 4 倍虚低错觉）
    tissue_zhang = {
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 10.0,
            "format_status": "success",
            "format_info": _fmt_doc("抽纸", 1200, "张"),
        }
    }
    assert extract_staple_unit_price(tissue_zhang) is None

    # 3. 抽纸按“抽”正常计算 (2400抽 = 24个100抽, 18.0元 -> 0.75元/100抽)
    tissue_chou = {
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 18.0,
            "format_status": "success",
            "format_info": _fmt_doc("抽纸", 2400, "抽"),
        }
    }
    res_tissue = extract_staple_unit_price(tissue_chou)
    assert res_tissue == ("抽纸", 0.75, "元/100抽")

    # 4. < 3 元首单礼金极值强制拦截
    gift_trap = {
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 0.01,
            "format_status": "success",
            "format_info": _fmt_doc("抽纸", 300, "抽"),
        }
    }
    assert extract_staple_unit_price(gift_trap) is None

    # 5. 非同质化品类（如猫粮）不进算术白名单
    cat_food = {
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 108.0,
            "format_status": "success",
            "format_info": _fmt_doc("猫粮", 10, "kg"),
        }
    }
    assert extract_staple_unit_price(cat_food) is None


def test_select_and_rank_candidates_channels_and_veto():
    now = datetime.datetime.now(datetime.timezone.utc)
    # 构造 16 条纯牛奶以达到 MIN_STAPLE_POOL_SIZE=15 的基线池要求
    products = []
    for i in range(15):
        products.append({
            "platform": "taobao",
            "product_id": f"milk_base_{i}",
            "name": f"普通牛奶 {i}",
            "mall_name": "天猫超市",
            "activity_price": 40.0 + i * 2.0,
            "format_status": "success",
            "format_info": _fmt_doc("纯牛奶", 4800, "ml"),
            "deal_info": {
                "is_deal_tip": True,
                "deal_price": 40.0 + i * 2.0,
                "price_is_reliable": True,
                "updated_at": now - datetime.timedelta(hours=30),  # 不在 24h 活跃窗内
            },
        })

    # A1 用户实证（即使非权威店也可入选）
    products.append({
        "platform": "pdd",
        "product_id": "a1_proven",
        "name": "可口可乐 18瓶",
        "mall_name": "拼多多百亿店",
        "activity_price": 29.4,
        "commission_rate": 7.6,
        "user_stats": {"valid_orders": 2, "unbuyable": 0},
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 29.4,
            "price_is_reliable": True,
            "updated_at": now - datetime.timedelta(hours=48),
        },
    })

    # A1 + unbuyable > 0 必须一票否决
    products.append({
        "platform": "jd",
        "product_id": "vetoed_unbuyable",
        "name": "不可买牛奶",
        "mall_name": "京东自营旗舰店",
        "activity_price": 10.0,
        "user_stats": {"valid_orders": 5, "unbuyable": 1},
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 10.0,
            "price_is_reliable": True,
            "updated_at": now - datetime.timedelta(hours=1),
        },
    })

    # 招商通发伪共振（仅命中 xuandan + haodanku + kiees + niuza，无任何 COMMUNITY_SITES）-> 必须落选
    products.append({
        "platform": "taobao",
        "product_id": "merchant_spam",
        "name": "招商通发商品",
        "mall_name": "天猫超市",
        "activity_price": 50.0,
        "commission_rate": 15.0,
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 49.0,
            "price_is_reliable": True,
            "resonance_sites": ["xuandan", "haodanku", "kiees", "niuza"],
            "updated_at": now - datetime.timedelta(hours=1),
        },
    })

    # B4 社区共振 >= 2（reliable=False）vs（reliable=True）排序对比
    products.append({
        "platform": "jd",
        "product_id": "b4_high_thresh",
        "name": "高门槛神价牛奶",
        "mall_name": "伊利京东自营旗舰店",
        "activity_price": 60.0,
        "commission_rate": 0.9,
        "format_status": "success",
        "format_info": _fmt_doc("纯牛奶", 4800, "ml"),
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 20.0,  # 4.17元/L <= P15 -> A3 + B4 双通道 T4!
            "format_status": "success",
            "format_info": _fmt_doc("纯牛奶", 4800, "ml"),
            "price_is_reliable": False,
            "price_reliability_reason": "需猫超卡+凑单",
            "updated_at": now - datetime.timedelta(hours=2),
        },
    })
    products.append({
        "platform": "jd",
        "product_id": "b4_easy_buy",
        "name": "直接可买好价纸",
        "mall_name": "维达官方旗舰店",
        "activity_price": 25.0,
        "commission_rate": 1.5,
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 20.0,
            "price_is_reliable": True,
            "updated_at": now - datetime.timedelta(hours=2),
        },
    })

    raw_tips = [
        {"resolved_platform": "taobao", "resolved_product_id": "merchant_spam", "source_site": "xuandan", "clean_status": "cleaned_success", "first_seen_at": now - datetime.timedelta(hours=1)},
        {"resolved_platform": "taobao", "resolved_product_id": "merchant_spam", "source_site": "haodanku", "clean_status": "cleaned_success", "first_seen_at": now - datetime.timedelta(hours=1)},
        {"resolved_platform": "jd", "resolved_product_id": "b4_high_thresh", "source_site": "guangdiu", "clean_status": "cleaned_success", "first_seen_at": now - datetime.timedelta(hours=2)},
        {"resolved_platform": "jd", "resolved_product_id": "b4_high_thresh", "source_site": "telegram", "clean_status": "cleaned_success", "first_seen_at": now - datetime.timedelta(hours=1)},
        {"resolved_platform": "jd", "resolved_product_id": "b4_easy_buy", "source_site": "guangdiu", "clean_status": "cleaned_success", "first_seen_at": now - datetime.timedelta(hours=2)},
        {"resolved_platform": "jd", "resolved_product_id": "b4_easy_buy", "source_site": "0818tuan", "clean_status": "cleaned_success", "first_seen_at": now - datetime.timedelta(hours=1)},
    ]

    db = _make_db(products=products, raw_tips=raw_tips)
    assert all(s in COMMUNITY_SITES for s in ("guangdiu", "telegram", "0818tuan"))

    all_cands, meta = select_and_rank_candidates(db, hours=24.0, now_utc=now)
    ids = [c["product_id"] for c in all_cands]
    assert "vetoed_unbuyable" not in ids
    assert "merchant_spam" not in ids
    assert set(ids) == {"a1_proven", "b4_high_thresh", "b4_easy_buy"}
    # T4 (A1 rel=True) 在 T4 (A3+B4 rel=False) 前，二者均在 T3 (B4+低佣) 前
    assert ids == ["a1_proven", "b4_high_thresh", "b4_easy_buy"]
    assert meta["A1_用户实证"] == 1
    assert meta["A3_算术P15"] == 1
    assert meta["B4_社区共振"] == 2

    rel_only, _ = select_and_rank_candidates(db, hours=24.0, reliability="reliable", now_utc=now)
    assert [c["product_id"] for c in rel_only] == ["a1_proven", "b4_easy_buy"]

    high_only, _ = select_and_rank_candidates(db, hours=24.0, reliability="high", now_utc=now)
    assert [c["product_id"] for c in high_only] == ["b4_high_thresh"]


def test_replace_user_favorites_guards_isolation_and_order():
    now = datetime.datetime.now(datetime.timezone.utc)
    users = [
        {"uid": "u_target", "phone": "13348823174", "nickname": "推手_3174"},
        {"uid": "u_other", "phone": "13800000001", "nickname": "其他账号"},
    ]
    existing_favs = [
        {"uid": "u_target", "platform": "pdd", "product_id": "old_1", "created_at": now - datetime.timedelta(days=1)},
        {"uid": "u_other", "platform": "pdd", "product_id": "keep_me", "created_at": now - datetime.timedelta(days=1)},
    ]
    db = _make_db(users=users, favorites=existing_favs)

    # 1. 空候选必须 Fail-Closed，不能删光原收藏
    with pytest.raises(ValueError, match="为空"):
        replace_user_favorites(db, "13348823174", [], now_utc=now)
    assert db.cols["favorites"].count_documents({"uid": "u_target"}) == 1

    # 2. 不存在的手机号必须 Fail-Closed
    cands = [
        {"platform": "jd", "product_id": "rank_1", "doc": {"platform": "jd", "product_id": "rank_1", "name": "第一名", "image_url": "https://a.jpg", "goods_sign": "s1", "deal_info": {"is_deal_tip": True, "deal_price": 12.5}}},
        {"platform": "taobao", "product_id": "rank_2", "doc": {"platform": "taobao", "product_id": "rank_2", "name": "第二名", "image_url": "https://b.jpg", "goods_sign": "s2", "activity_price": 25.0}},
    ]
    with pytest.raises(ValueError, match="未在 users"):
        replace_user_favorites(db, "19900000000", cands, now_utc=now)

    # 3. 正常覆盖：只替换 u_target，绝不碰 u_other，且 list_by_uid 按 rank_1 -> rank_2 返回
    summary = replace_user_favorites(db, "13348823174", cands, now_utc=now)
    assert summary["uid"] == "u_target"
    assert summary["old_count"] == 1
    assert summary["new_count"] == 2
    assert db.cols["favorites"].count_documents({"uid": "u_other"}) == 1

    fav_repo = FavoriteRepository(db_instance=db)
    fav_repo._indexes_ready = True
    listed, total = fav_repo.list_by_uid("u_target", page=1, page_size=20)
    assert total == 2
    assert [x["product_id"] for x in listed] == ["rank_1", "rank_2"]
    assert listed[0]["collected_price"] == 12.5
    assert listed[1]["collected_price"] == 25.0
