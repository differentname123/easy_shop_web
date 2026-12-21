# -*- coding: utf-8 -*-
"""基于官方快照的好价有效性单一裁判机制、防复活与高优陈旧单主动巡检回归测试。"""
from __future__ import annotations

import datetime
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from models.deal_constants import (
    DEAL_STALE_REFRESH_HOURS,
    build_deal_official_snapshot,
    evaluate_deal_validity_against_snapshot,
    extract_current_official_state,
)
from models.product import ProductRef
from repositories.deal_raw_pool_repo import DealRawPoolRepository
from repositories.product_repo import ProductRepository
from services.deal_cleaning.cache_state import query_active_formal_products
from services.deal_submit_worker import DealSubmitWorker
from services.deal_validity_service import DealValidityReferee
from tests.test_user_deal_submit import _MemCollection


def _make_repo(initial_products=None, initial_raw=None):
    class _MemColWithUpdateOne(_MemCollection):
        def __init__(self, initial_docs=None, database=None):
            super().__init__(initial_docs=initial_docs, database=database)
            for idx, d in enumerate(self.docs, start=1):
                d.setdefault("_id", f"init_{idx}")

        @classmethod
        def _matches(cls, doc, flt):
            if flt:
                for k, v in list(flt.items()):
                    if isinstance(v, dict) and "$eq" in v:
                        exists, val = cls._get_nested(doc, k)
                        rest = {op: ov for op, ov in v.items() if op != "$eq"}
                        if not exists or val != v["$eq"]:
                            return False
                        if rest and not super()._matches(doc, {k: rest}):
                            return False
                        flt = {fk: fv for fk, fv in flt.items() if fk != k}
            return super()._matches(doc, flt)

        def update_one(self, flt, update, upsert=False):
            for d in self.docs:
                if self._matches(d, flt):
                    self._apply_update(d, update, is_insert=False)
                    return SimpleNamespace(acknowledged=True, matched_count=1, modified_count=1, upserted_id=None)
            return SimpleNamespace(acknowledged=True, matched_count=0, modified_count=0, upserted_id=None)

    products_col = _MemColWithUpdateOne(initial_products or [])
    raw_col = _MemColWithUpdateOne(initial_raw or [])
    db = SimpleNamespace(products=products_col, raw=raw_col)
    db.get_collection = lambda name: db.products if "product" in name else db.raw
    products_col.database = db
    raw_col.database = db
    repo = DealRawPoolRepository(db_instance=db)
    repo._indexes_ready = True
    return db, repo


def test_snapshot_validity_keeps_past_72h_and_enforces_exact_fact_rules():
    now_ts = time.time()
    # 1. 官方实价 58.9 (原价 125.9，67 元官方券)：入库快照与后续 _build_product_update 写回完全对齐
    snap = build_deal_official_snapshot(
        official_price=125.9,
        activity_price=58.9,
        original_price=125.9,
        coupon_amount=67.0,
        has_coupon=True,
        coupon_info={"coupon_end_time": int(now_ts + 86400 * 5)},
        has_coupon_links=False,
        captured_at=now_ts - 86400 * 10,
    )
    assert snap["official_price"] == 58.9
    assert snap["original_price"] == 125.9
    assert snap["coupon_amount"] == 67.0
    assert snap["has_coupon"] is True

    doc_tb = {
        "platform": "taobao",
        "product_id": "TB_OIL_1",
        "price": 125.9,
        "original_price": 125.9,
        "activity_price": 58.9,
        "coupon_amount": 67.0,
        "has_coupon": True,
        "is_off_promotion": False,
        "deal_info": {
            "is_deal_tip": True,
            "official_snapshot": snap,
            "updated_at": datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(days=10),
        },
    }
    curr = extract_current_official_state(doc_tb)
    assert curr["official_price"] == 58.9
    assert evaluate_deal_validity_against_snapshot(doc_tb, now_ts=now_ts) == (True, "valid")

    # 2. 官方降价 -> 仍有效
    doc_drop = {**doc_tb, "activity_price": 50.0}
    assert evaluate_deal_validity_against_snapshot(doc_drop, now_ts=now_ts) == (True, "valid")

    # 3. 涨价 <= 5% (58.9 * 1.05 = 61.845 -> 61.84) 仍有效；严格超 5% (62.0) 失效
    doc_small_up = {**doc_tb, "activity_price": 61.84}
    assert evaluate_deal_validity_against_snapshot(doc_small_up, now_ts=now_ts) == (True, "valid")

    doc_big_up = {**doc_tb, "activity_price": 62.0}
    assert evaluate_deal_validity_against_snapshot(doc_big_up, now_ts=now_ts) == (False, "price_increased")

    # 4. 优惠券缩水 / 消失 / 过期 / 领完
    # 4a. 若商家改为直接降价或小券后“最新官方净实价持平或更低”，绝不误杀！
    assert evaluate_deal_validity_against_snapshot({**doc_tb, "coupon_amount": 50.0, "activity_price": 58.9}, now_ts=now_ts) == (True, "valid")
    assert evaluate_deal_validity_against_snapshot({**doc_tb, "coupon_amount": 0.0, "has_coupon": False, "activity_price": 52.7}, now_ts=now_ts) == (True, "valid")
    # 4b. 券缩水/消失且导致净实价确实上涨（哪怕仅微涨 <=5%），立即判失效
    doc_shrunk = {**doc_tb, "coupon_amount": 50.0, "activity_price": 60.5}
    assert evaluate_deal_validity_against_snapshot(doc_shrunk, now_ts=now_ts) == (False, "coupon_shrunk")

    doc_no_cpn = {**doc_tb, "coupon_amount": 0.0, "has_coupon": False, "activity_price": 60.5}
    assert evaluate_deal_validity_against_snapshot(doc_no_cpn, now_ts=now_ts) == (False, "coupon_disappeared")

    # 4c. 官方券明确过截止时间 / 库存领光不受净实价豁免，依然立即判失效
    doc_cpn_exp = {**doc_tb, "coupon_info": {"coupon_end_time": int(now_ts - 60)}}
    assert evaluate_deal_validity_against_snapshot(doc_cpn_exp, now_ts=now_ts) == (False, "coupon_expired")

    doc_exhausted = {**doc_tb, "coupon_info": {"coupon_total_quantity": 500, "coupon_remain_quantity": 0}}
    assert evaluate_deal_validity_against_snapshot(doc_exhausted, now_ts=now_ts) == (False, "coupon_exhausted")

    # 5. 拼多多无官方券商品 (coupon_amount=0, total=0, remain=0, end_time=0) 绝不能误判失效
    pdd_snap = build_deal_official_snapshot(
        official_price=19.9,
        activity_price=19.9,
        original_price=29.9,
        coupon_amount=0.0,
        has_coupon=False,
        coupon_info={"coupon_remain_quantity": 0, "coupon_total_quantity": 0, "coupon_end_time": 0},
    )
    doc_pdd = {
        "platform": "pdd",
        "product_id": "PDD_ZERO_CPN",
        "price": 29.9,
        "activity_price": 19.9,
        "coupon_amount": 0.0,
        "has_coupon": False,
        "coupon_info": {"coupon_remain_quantity": 0, "coupon_total_quantity": 0, "coupon_start_time": 0, "coupon_end_time": 0},
        "deal_info": {"is_deal_tip": True, "official_snapshot": pdd_snap},
    }
    assert evaluate_deal_validity_against_snapshot(doc_pdd, now_ts=now_ts) == (True, "valid")

    # 6. 下架必失效；无官方快照历史旧单不做兼容补丁推导，仅查明确下架/外链死券
    doc_legacy = {
        "platform": "jd",
        "product_id": "LEGACY_NO_SNAP",
        "price": 99.0,
        "activity_price": 99.0,
        "is_off_promotion": False,
        "deal_info": {"is_deal_tip": True},
    }
    assert evaluate_deal_validity_against_snapshot(doc_legacy, now_ts=now_ts) == (True, "no_snapshot")
    assert evaluate_deal_validity_against_snapshot({**doc_legacy, "is_off_promotion": True}, now_ts=now_ts) == (
        False,
        "off_promotion",
    )


def test_repo_expiry_closure_and_anti_resurrection():
    old_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(days=7)
    snap_ok = build_deal_official_snapshot(official_price=50.0, activity_price=50.0, coupon_amount=10.0)
    snap_up = build_deal_official_snapshot(official_price=50.0, activity_price=50.0, coupon_amount=0.0)

    db, repo = _make_repo(
        initial_products=[
            {
                "platform": "jd",
                "product_id": "KEEP_1",
                "activity_price": 50.0,
                "price": 60.0,
                "coupon_amount": 10.0,
                "has_coupon": True,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_keep",
                    "updated_at": old_utc,
                    "last_seen_at": old_utc,
                    "official_snapshot": snap_ok,
                },
            },
            {
                "platform": "jd",
                "product_id": "EXP_1",
                "activity_price": 55.0,  # +10%
                "price": 55.0,
                "coupon_amount": 0.0,
                "has_coupon": False,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_exp",
                    "updated_at": old_utc,
                    "official_snapshot": snap_up,
                },
            },
        ],
        initial_raw=[
            {"source_site": "guangdiu", "source_item_id": "gd_keep", "clean_status": "cleaned_success", "display_started_at": old_utc},
            {"source_site": "guangdiu", "source_item_id": "gd_exp", "clean_status": "cleaned_success", "display_started_at": old_utc},
        ],
    )

    # query_active_formal_products 无 72h 限制，KEEP_1 / EXP_1 都视为活跃直到裁判裁决
    active = query_active_formal_products(db.products)
    assert ("jd", "KEEP_1") in active and ("jd", "EXP_1") in active

    modified = repo.expire_stale_formal_deals()
    assert modified == 1

    keep_doc = db.products.find_one({"product_id": "KEEP_1"})
    exp_doc = db.products.find_one({"product_id": "EXP_1"})
    assert keep_doc["deal_info"]["is_deal_tip"] is True
    assert exp_doc["deal_info"]["is_deal_tip"] is False
    assert exp_doc["deal_info"]["expire_reason"] == "price_increased"
    assert exp_doc["deal_info"]["expired_at"] is not None
    assert db.raw.find_one({"source_item_id": "gd_exp"}).get("display_ended_at") is not None

    # 验证 touch_seen 绝不将已摘标好价死灰复燃
    repo.touch_seen("guangdiu", ["gd_keep", "gd_exp"], refresh_publish_time=True)
    assert db.products.find_one({"product_id": "EXP_1"})["deal_info"]["is_deal_tip"] is False
    assert db.products.find_one({"product_id": "KEEP_1"})["deal_info"]["is_deal_tip"] is True


def test_referee_priority_refresh_coupon_verification_and_decoupled_writes():
    from cache import BOOM_SORT_CACHE, cache_deal_tip, clear_cached_deal_tip, get_cached_deal_tip

    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    stale_time = now_utc - datetime.timedelta(hours=DEAL_STALE_REFRESH_HOURS + 5)

    snap_price = build_deal_official_snapshot(official_price=100.0, activity_price=100.0, coupon_amount=0.0)
    snap_ext_dead = build_deal_official_snapshot(official_price=50.0, activity_price=50.0, coupon_amount=0.0, has_coupon_links=True)
    snap_ext_flaky = build_deal_official_snapshot(official_price=50.0, activity_price=50.0, coupon_amount=0.0, has_coupon_links=True)

    db, repo = _make_repo(
        initial_products=[
            {
                "platform": "jd",
                "product_id": "PRIO_HI",
                "goods_id": "PRIO_HI",
                "goods_sign": "SIGN_HI",
                "activity_price": 50.0,
                "price": 50.0,
                "updated_at": stale_time,
                "detail_updated_at": stale_time,
                "user_stats_score": 90.0,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "tehuicaicai",
                    "source_item_id": "th_hi",
                    "reliability_score": 20,
                    "publish_ts": now_utc.timestamp() - 100,
                    "official_snapshot": snap_ext_dead,
                    "coupon_links": [{"label": "外链好券", "url": "https://u.jd.com/dead123", "platform": "jd"}],
                },
            },
            {
                "platform": "jd",
                "product_id": "PRIO_PRICE",
                "goods_id": "PRIO_PRICE",
                "goods_sign": "SIGN_PRICE",
                "activity_price": 100.0,
                "price": 100.0,
                "updated_at": stale_time,
                "detail_updated_at": stale_time,
                "user_stats_score": 60.0,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_price",
                    "reliability_score": 15,
                    "publish_ts": now_utc.timestamp() - 150,
                    "official_snapshot": snap_price,
                },
            },
            {
                "platform": "jd",
                "product_id": "PRIO_FLAKY",
                "goods_id": "PRIO_FLAKY",
                "goods_sign": "SIGN_FLAKY",
                "activity_price": 50.0,
                "price": 50.0,
                "updated_at": stale_time,
                "detail_updated_at": stale_time,
                "user_stats_score": 40.0,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_flaky",
                    "reliability_score": 10,
                    "publish_ts": now_utc.timestamp() - 200,
                    "official_snapshot": snap_ext_flaky,
                    "coupon_links": [{"label": "波动券", "url": "https://u.jd.com/flaky999", "platform": "jd"}],
                },
            },
            {
                "platform": "jd",
                "product_id": "PRIO_FRESH",
                "goods_id": "PRIO_FRESH",
                "activity_price": 50.0,
                "price": 50.0,
                "updated_at": now_utc,
                "detail_updated_at": now_utc,
                "deal_info": {"is_deal_tip": True, "official_snapshot": snap_ext_dead},
            },
            {
                "platform": "jd",
                "product_id": "PRIO_DECOUPLED",
                "goods_id": "PRIO_DECOUPLED",
                "goods_sign": "SIGN_DEC",
                "activity_price": 100.0,
                "price": 100.0,
                "updated_at": now_utc - datetime.timedelta(seconds=10),
                "detail_updated_at": now_utc - datetime.timedelta(seconds=10),
                "deal_info": {"is_deal_tip": True, "official_snapshot": snap_price},
            },
        ]
    )

    # 先验证普通商品详情写回严格解耦：upsert_product_detail 仅改商品价，绝不擅自越权改 deal_info.is_deal_tip
    prod_repo = ProductRepository(db_instance=db)
    prod_repo._indexes_ready = True
    assert prod_repo.upsert_product_detail({
        "platform": "jd",
        "goods_id": "PRIO_DECOUPLED",
        "goods_sign": "SIGN_DEC",
        "name": "解耦测试商品",
        "price": 150.0,
        "activity_price": 150.0,
        "coupon_amount": 0.0,
    }) is True
    assert db.products.find_one({"product_id": "PRIO_DECOUPLED"})["deal_info"]["is_deal_tip"] is True

    def _fake_prefetch_batch(refs, **kwargs):
        assert [r.goods_id for r in refs] == ["PRIO_HI", "PRIO_PRICE", "PRIO_FLAKY"]
        assert prod_repo.upsert_product_detail({
            "platform": "jd",
            "goods_id": "PRIO_PRICE",
            "goods_sign": "SIGN_PRICE",
            "name": "涨价测试商品",
            "price": 120.0,
            "activity_price": 120.0,  # 官网已涨价 20%
            "coupon_amount": 0.0,
        }) is True
        return {r.key: SimpleNamespace(status="ready") for r in refs}

    mock_ps = SimpleNamespace(prefetch_product_details_batch=_fake_prefetch_batch)

    def _fake_adapter_getter(plat):
        def _resolve(url):
            if "dead123" in url:
                return {"status": "error", "error_code": "COUPON_EXPIRED", "error_msg": "该优惠券已过期"}
            return {"status": "error", "error_code": "RATE_LIMIT", "detail_lookup_failed": True, "error_msg": "限流"}

        return SimpleNamespace(active=True, resolve_and_convert_universal=_resolve)

    woke = []
    clear_cached_deal_tip()
    BOOM_SORT_CACHE.clear()
    try:
        cache_deal_tip("jd", "PRIO_HI", "ok", {"is_deal_tip": True})
        BOOM_SORT_CACHE.set(("all", "desc"), [{"product_id": "PRIO_HI"}])

        referee = DealValidityReferee(
            repo,
            product_service=mock_ps,
            adapter_getter=_fake_adapter_getter,
            stale_refresh_hours=DEAL_STALE_REFRESH_HOURS,
            refresh_limit_per_platform=10,
            on_formal_updated=lambda: woke.append(1),
        )
        res = referee.run_once(now_utc=now_utc)
        assert res["candidates_checked"] == 3
        assert res["refreshed_count"] == 3
        assert res["dead_coupon_count"] == 1
        assert res["expired_count"] == 3

        assert db.products.find_one({"product_id": "PRIO_HI"})["deal_info"]["is_deal_tip"] is False
        assert db.products.find_one({"product_id": "PRIO_HI"})["deal_info"]["expire_reason"] == "external_coupon_dead"
        assert db.products.find_one({"product_id": "PRIO_PRICE"})["deal_info"]["is_deal_tip"] is False
        assert db.products.find_one({"product_id": "PRIO_PRICE"})["deal_info"]["expire_reason"] == "price_increased"
        assert db.products.find_one({"product_id": "PRIO_DECOUPLED"})["deal_info"]["is_deal_tip"] is False
        # 仅因限流未确认外链的 PRIO_FLAKY 保持 Fail-Closed 有效
        assert db.products.find_one({"product_id": "PRIO_FLAKY"})["deal_info"]["is_deal_tip"] is True
        assert db.products.find_one({"product_id": "PRIO_FRESH"})["deal_info"]["is_deal_tip"] is True
        assert get_cached_deal_tip("jd", "PRIO_HI") is None
        assert BOOM_SORT_CACHE.get(("all", "desc")) is None
        assert len(woke) == 1
    finally:
        clear_cached_deal_tip()
        BOOM_SORT_CACHE.clear()


def test_user_submit_outcome_records_official_snapshot():
    outcome = DealSubmitWorker._build_user_submit_outcome({
        "source_site": "user_submit",
        "source_item_id": "us_snap_1",
        "title": "用户实测爆料",
        "resolved_platform": "taobao",
        "resolved_product_id": "TB_12345",
        "resolved_goods_sign": "SIGN_TB",
        "ai_stage1_result": {"deal_price": 39.9},
        "user_audit_result": {
            "clean_title": "实测好物",
            "card_highlight": "到手39.9",
            "price_logic": "百亿补贴+10元券",
            "tutorial_steps": ["1. 领券拍"],
            "original_copywriting": "实测39.9",
        },
        "converted_links": [{
            "platform": "taobao",
            "goods_id": "TB_12345",
            "goods_sign": "SIGN_TB",
            "my_promo_link": "https://s.click.taobao.com/demo",
            "official_product": {
                "price": 69.9,
                "original_price": 69.9,
                "activity_price": 59.9,
                "coupon_amount": 10.0,
                "coupon_info": {"coupon_end_time": 1899999999},
            },
        }],
    })
    snap = outcome["product_doc"]["deal_info"]["official_snapshot"]
    assert snap["official_price"] == 59.9
    assert snap["original_price"] == 69.9
    assert snap["coupon_amount"] == 10.0
    assert snap["has_coupon"] is True
    assert snap["coupon_end_ts"] == 1899999999


def test_threshold_storewide_coupon_and_scheduler_product_service_builder():
    from services.deal_validity_service import build_scheduler_product_service

    now_ts = time.time()
    # 复现真实案例 taobao:0v7DKOgI5MYXqWvrtG：折淘客记录 100 元店铺满减券 (> 原价 13 元)，
    # TOP 详情接口返回单件直降实价 9.9 元 + 单件券 0.0 元时，不应误杀；真单件券或实价上涨 >5% 才应失效
    thresh_snap = build_deal_official_snapshot(
        official_price=9.9,
        activity_price=9.9,
        original_price=13.0,
        coupon_amount=100.0,
        has_coupon=True,
        captured_at=now_ts,
    )
    doc_refreshed = {
        "platform": "taobao",
        "product_id": "TB_THRESH_1",
        "price": 13.0,
        "original_price": 13.0,
        "activity_price": 9.9,
        "coupon_amount": 0.0,
        "has_coupon": False,
        "deal_info": {"is_deal_tip": True, "official_snapshot": thresh_snap},
    }
    assert evaluate_deal_validity_against_snapshot(doc_refreshed, now_ts=now_ts) == (True, "valid")
    assert evaluate_deal_validity_against_snapshot({**doc_refreshed, "activity_price": 11.0}, now_ts=now_ts) == (
        False,
        "price_increased",
    )

    single_snap = build_deal_official_snapshot(
        official_price=9.9,
        activity_price=9.9,
        original_price=13.0,
        coupon_amount=3.1,
        has_coupon=True,
        captured_at=now_ts,
    )
    # 商家改直降后净实价仍为 9.9 -> 保持有效不误杀；券消失且净实价涨到 10.2 (+3%) -> 立刻判券消失失效
    assert evaluate_deal_validity_against_snapshot(
        {**doc_refreshed, "deal_info": {"is_deal_tip": True, "official_snapshot": single_snap}},
        now_ts=now_ts,
    ) == (True, "valid")
    assert evaluate_deal_validity_against_snapshot(
        {**doc_refreshed, "activity_price": 10.2, "deal_info": {"is_deal_tip": True, "official_snapshot": single_snap}},
        now_ts=now_ts,
    ) == (False, "coupon_disappeared")

    db, repo = _make_repo()
    ps_default = build_scheduler_product_service(repo, "products")
    ps_custom = build_scheduler_product_service(repo, "products_staging")
    assert ps_default.repo._db is db and ps_default.repo.COLLECTION_NAME == "products"
    assert ps_custom.repo._db is db and ps_custom.repo.COLLECTION_NAME == "products_staging"


def test_on_demand_detail_and_prefetch_immediately_reconcile_deal_validity(monkeypatch):
    from cache import (
        BOOM_SORT_CACHE,
        DETAIL_CACHE,
        clear_cached_deal_tip,
        clear_product_off_promotion,
        get_cached_deal_tip,
    )
    from services.product_service import ProductService

    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    old_utc = now_utc - datetime.timedelta(hours=2)
    snap_50 = build_deal_official_snapshot(official_price=50.0, activity_price=50.0, coupon_amount=10.0, has_coupon=True)

    db, _deal_repo = _make_repo(
        initial_products=[
            {
                "platform": "taobao",
                "product_id": "TB_LIVE_UP",
                "goods_id": "TB_LIVE_UP",
                "goods_sign": "SIGN_LIVE_UP",
                "name": "测试涨价商品",
                "price": 60.0,
                "activity_price": 50.0,
                "coupon_amount": 10.0,
                "has_coupon": True,
                "image_url": "https://img.example.com/1.jpg",
                "carousel_images": ["https://img.example.com/1.jpg"],
                "detail_updated_at": old_utc,
                "updated_at": old_utc,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_live_up",
                    "deal_price": 39.9,
                    "official_snapshot": snap_50,
                    "updated_at": old_utc,
                },
            },
            {
                "platform": "taobao",
                "product_id": "TB_BATCH_OK",
                "goods_id": "TB_BATCH_OK",
                "goods_sign": "SIGN_BATCH_OK",
                "name": "测试稳定商品",
                "price": 60.0,
                "activity_price": 50.0,
                "coupon_amount": 10.0,
                "has_coupon": True,
                "image_url": "https://img.example.com/2.jpg",
                "carousel_images": ["https://img.example.com/2.jpg"],
                "detail_updated_at": old_utc,
                "updated_at": old_utc,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_batch_ok",
                    "deal_price": 39.9,
                    "official_snapshot": snap_50,
                    "updated_at": old_utc,
                },
            },
            {
                "platform": "taobao",
                "product_id": "TB_BATCH_OFF",
                "goods_id": "TB_BATCH_OFF",
                "goods_sign": "SIGN_BATCH_OFF",
                "name": "测试下架商品",
                "price": 60.0,
                "activity_price": 50.0,
                "coupon_amount": 10.0,
                "has_coupon": True,
                "image_url": "https://img.example.com/3.jpg",
                "carousel_images": ["https://img.example.com/3.jpg"],
                "detail_updated_at": old_utc,
                "updated_at": old_utc,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_batch_off",
                    "deal_price": 39.9,
                    "official_snapshot": snap_50,
                    "updated_at": old_utc,
                },
            },
        ],
        initial_raw=[
            {"source_site": "guangdiu", "source_item_id": "gd_live_up", "display_started_at": old_utc},
            {"source_site": "guangdiu", "source_item_id": "gd_batch_off", "display_started_at": old_utc},
        ],
    )
    prod_repo = ProductRepository(db_instance=db)
    prod_repo._indexes_ready = True
    ps = ProductService(product_repo=prod_repo)

    def _get_detail(goods_id_or_sign="", goods_id=None, goods_sign=None, uid=None, **kwargs):
        gid = goods_id or goods_id_or_sign
        if gid == "TB_LIVE_UP":
            return {
                "status": "success",
                "data": {
                    "platform": "taobao",
                    "goods_id": "TB_LIVE_UP",
                    "goods_sign": "SIGN_LIVE_UP",
                    "name": "测试涨价商品",
                    "price": 60.0,  # 适配器标准 DTO: price 为券后实价 (+20% 触发客观涨价摘标)
                    "original_price": 70.0,
                    "coupon_amount": 10.0,
                    "has_coupon": True,
                    "image_url": "https://img.example.com/1.jpg",
                    "carousel_images": ["https://img.example.com/1.jpg"],
                },
            }
        return {"status": "error", "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "已下架"}

    def _batch_details(refs, **kwargs):
        out = {}
        for ref in refs:
            if ref.goods_id == "TB_BATCH_OK":
                out[ref.key] = {
                    "status": "success",
                    "data": {
                        "platform": "taobao",
                        "goods_id": "TB_BATCH_OK",
                        "goods_sign": "SIGN_BATCH_OK",
                        "name": "测试稳定商品",
                        "price": 52.0,  # 适配器标准 DTO: price 为券后实价 (+4% <= 5% 不得误杀)
                        "original_price": 62.0,
                        "coupon_amount": 10.0,
                        "has_coupon": True,
                        "image_url": "https://img.example.com/2.jpg",
                        "carousel_images": ["https://img.example.com/2.jpg"],
                    },
                }
            elif ref.goods_id == "TB_BATCH_OFF":
                out[ref.key] = {
                    "status": "error",
                    "error_code": "PRODUCT_OFF_PROMOTION",
                    "error_msg": "商品已取消推广",
                }
        return out

    fake_adapter = SimpleNamespace(
        active=True,
        platform_name="淘宝",
        capabilities={"detail": True},
        batch_detail_includes_gallery=True,
        resolve_product_ref=lambda key, gid=None, gsign=None: ProductRef("taobao", gid or key, gsign),
        get_goods_detail=_get_detail,
        batch_get_goods_details=_batch_details,
    )
    monkeypatch.setattr("services.product_service.get_adapter", lambda _plat: fake_adapter)

    DETAIL_CACHE.clear()
    BOOM_SORT_CACHE.clear()
    clear_cached_deal_tip()
    clear_product_off_promotion("taobao", "TB_BATCH_OFF", "SIGN_BATCH_OFF")
    try:
        BOOM_SORT_CACHE.set(("all", "kw"), [{"product_id": "TB_LIVE_UP"}])

        # 1. 详情页实时刷新：同一请求返回的 deal_tip 当场已变 False，无需等待后台轮询
        det = ps.get_goods_detail(platform="taobao", goods_id="TB_LIVE_UP")
        assert det["status"] == "success"
        assert det["data"]["deal_tip"]["is_deal_tip"] is False
        doc_up = db.products.find_one({"product_id": "TB_LIVE_UP"})
        assert doc_up["deal_info"]["is_deal_tip"] is False
        assert doc_up["deal_info"]["expire_reason"] == "price_increased"
        assert db.raw.find_one({"source_item_id": "gd_live_up"}).get("display_ended_at") is not None
        assert BOOM_SORT_CACHE.get(("all", "kw")) is None

        # 2. 列表/搜索批量预取：<=5% 稳定品保留有效，下架品当场软下架并摘除好价标
        outcomes = ps.prefetch_product_details_batch(
            [
                ProductRef("taobao", "TB_BATCH_OK", "SIGN_BATCH_OK"),
                ProductRef("taobao", "TB_BATCH_OFF", "SIGN_BATCH_OFF"),
            ],
            refresh_ahead_seconds=0.0,
        )
        assert outcomes["SIGN_BATCH_OK"].status == "ready"
        assert db.products.find_one({"product_id": "TB_BATCH_OK"})["deal_info"]["is_deal_tip"] is True

        off_doc = db.products.find_one({"product_id": "TB_BATCH_OFF"})
        assert off_doc["is_off_promotion"] is True
        assert off_doc["deal_info"]["is_deal_tip"] is False
        assert off_doc["deal_info"]["expire_reason"] == "off_promotion"
        assert db.raw.find_one({"source_item_id": "gd_batch_off"}).get("display_ended_at") is not None
        assert get_cached_deal_tip("taobao", "TB_BATCH_OFF") is None
    finally:
        DETAIL_CACHE.clear()
        BOOM_SORT_CACHE.clear()
        clear_cached_deal_tip()
        clear_product_off_promotion("taobao", "TB_BATCH_OFF", "SIGN_BATCH_OFF")


def test_async_on_demand_external_coupon_check_with_cooldown_and_fail_closed(monkeypatch):
    from cache import BOOM_SORT_CACHE, DETAIL_CACHE, clear_cached_deal_tip
    from services.detail_prefetch import DetailPrefetcher
    from services.product_service import ProductService

    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    snap = build_deal_official_snapshot(official_price=30.0, activity_price=30.0, coupon_amount=0.0, has_coupon_links=True)

    db, _deal_repo = _make_repo(
        initial_products=[
            {
                "platform": "jd",
                "product_id": "JD_EXT_DEAD",
                "goods_id": "JD_EXT_DEAD",
                "goods_sign": "SIGN_EXT_DEAD",
                "name": "外链死券测试",
                "price": 30.0,
                "activity_price": 30.0,
                "image_url": "https://img.example.com/jd1.jpg",
                "carousel_images": ["https://img.example.com/jd1.jpg"],
                "detail_updated_at": now_utc,
                "updated_at": now_utc,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_ext_dead",
                    "official_snapshot": snap,
                    "coupon_links": [{"label": "满30减15券", "url": "https://u.jd.com/dead_coupon", "platform": "jd"}],
                },
            },
            {
                "platform": "jd",
                "product_id": "JD_EXT_FLAKY",
                "goods_id": "JD_EXT_FLAKY",
                "goods_sign": "SIGN_EXT_FLAKY",
                "name": "外链限流波动测试",
                "price": 30.0,
                "activity_price": 30.0,
                "image_url": "https://img.example.com/jd2.jpg",
                "carousel_images": ["https://img.example.com/jd2.jpg"],
                "detail_updated_at": now_utc,
                "updated_at": now_utc,
                "deal_info": {
                    "is_deal_tip": True,
                    "source_site": "guangdiu",
                    "source_item_id": "gd_ext_flaky",
                    "official_snapshot": snap,
                    "coupon_links": [{"label": "限流券", "url": "https://u.jd.com/flaky_coupon", "platform": "jd"}],
                },
            },
            {
                "platform": "jd",
                "product_id": "JD_NO_LINK",
                "goods_id": "JD_NO_LINK",
                "goods_sign": "SIGN_NO_LINK",
                "name": "无外链测试",
                "price": 30.0,
                "activity_price": 30.0,
                "image_url": "https://img.example.com/jd3.jpg",
                "carousel_images": ["https://img.example.com/jd3.jpg"],
                "detail_updated_at": now_utc,
                "updated_at": now_utc,
                "deal_info": {
                    "is_deal_tip": True,
                    "official_snapshot": snap,
                    "coupon_links": [],
                },
            },
        ],
        initial_raw=[
            {"source_site": "guangdiu", "source_item_id": "gd_ext_dead", "display_started_at": now_utc},
        ],
    )
    prod_repo = ProductRepository(db_instance=db)
    prod_repo._indexes_ready = True
    ps = ProductService(product_repo=prod_repo)

    probed_urls = []

    def _resolve(url):
        probed_urls.append(url)
        if "dead_coupon" in url:
            return {"status": "error", "error_code": "COUPON_EXPIRED", "error_msg": "优惠券已过期"}
        return {"status": "error", "error_code": "RATE_LIMIT", "detail_lookup_failed": True, "error_msg": "上游限流"}

    fake_adapter = SimpleNamespace(
        active=True,
        platform_name="京东",
        capabilities={"detail": True},
        resolve_product_ref=lambda key, gid=None, gsign=None: ProductRef("jd", gid or key, gsign),
        resolve_and_convert_universal=_resolve,
    )
    monkeypatch.setattr("services.product_service.get_adapter", lambda _plat: fake_adapter)

    clock_now = [1000.0]
    prefetcher = DetailPrefetcher(
        ps,
        seed_enabled=False,
        wall_clock=lambda: clock_now[0],
        adapter_provider=lambda _plat: fake_adapter,
        coupon_check_cooldown_seconds=3600.0,
    )
    ps.prefetcher = prefetcher

    DETAIL_CACHE.clear()
    BOOM_SORT_CACHE.clear()
    clear_cached_deal_tip()
    prefetcher.start()
    try:
        # 1. 打开无外链商品详情页 -> 不投递任何外链复核
        r_nolink = ps.get_goods_detail(platform="jd", goods_id="JD_NO_LINK")
        assert r_nolink["status"] == "success"
        assert probed_urls == []

        # 2. 打开死外链商品详情页 -> 非阻塞投递复核，后台确认死券后自动摘标
        BOOM_SORT_CACHE.set(("all", "jd"), [{"product_id": "JD_EXT_DEAD"}])
        r_dead = ps.get_goods_detail(platform="jd", goods_id="JD_EXT_DEAD")
        assert r_dead["status"] == "success"

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and prefetcher.stats()["completed"]["coupon_ready"] < 1:
            time.sleep(0.02)
        assert prefetcher.stats()["completed"]["coupon_ready"] == 1
        dead_doc = db.products.find_one({"product_id": "JD_EXT_DEAD"})
        assert dead_doc["deal_info"]["is_deal_tip"] is False
        assert dead_doc["deal_info"]["expire_reason"] == "external_coupon_dead"
        assert db.raw.find_one({"source_item_id": "gd_ext_dead"}).get("display_ended_at") is not None
        assert BOOM_SORT_CACHE.get(("all", "jd")) is None

        # 3. 冷却期内重复触发同一商品 -> 直接跳过，零额外上游调用
        assert prefetcher.offer_coupon_check("jd", "JD_EXT_DEAD") == 0
        assert len(probed_urls) == 1

        # 4. 打开限流波动外链商品 -> Fail-Closed 绝不误杀，且同样进入冷却防空转
        r_flaky = ps.get_goods_detail(platform="jd", goods_id="JD_EXT_FLAKY")
        assert r_flaky["status"] == "success"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and prefetcher.stats()["completed"]["coupon_ready"] < 2:
            time.sleep(0.02)
        assert db.products.find_one({"product_id": "JD_EXT_FLAKY"})["deal_info"]["is_deal_tip"] is True
        assert prefetcher.offer_coupon_check("jd", "JD_EXT_FLAKY") == 0
        assert len(probed_urls) == 2
    finally:
        prefetcher.stop()
        DETAIL_CACHE.clear()
        BOOM_SORT_CACHE.clear()
        clear_cached_deal_tip()


def test_referee_frontpage_guard_ignores_cold_inventory_and_skips_dead_coupon_after_price_expire(monkeypatch):
    from services.product_service import ProductService

    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    fresh_time = now_utc - datetime.timedelta(hours=1)
    stale_front_time = now_utc - datetime.timedelta(hours=20)
    stale_cold_time = now_utc - datetime.timedelta(days=10)
    snap_50 = build_deal_official_snapshot(official_price=50.0, activity_price=50.0, coupon_amount=0.0, has_coupon_links=True)

    db, repo = _make_repo(
        initial_products=[
            {
                "platform": "jd",
                "product_id": "FRONT_FRESH",
                "goods_id": "FRONT_FRESH",
                "goods_sign": "SIGN_FF",
                "name": "首页新鲜商品",
                "price": 50.0,
                "activity_price": 50.0,
                "user_stats_score": 100.0,
                "updated_at": fresh_time,
                "detail_updated_at": fresh_time,
                "deal_info": {"is_deal_tip": True, "official_snapshot": snap_50},
            },
            {
                "platform": "jd",
                "product_id": "FRONT_STALE_UP",
                "goods_id": "FRONT_STALE_UP",
                "goods_sign": "SIGN_FSU",
                "name": "首页陈旧涨价商品",
                "price": 50.0,
                "activity_price": 50.0,
                "user_stats_score": 90.0,
                "updated_at": stale_front_time,
                "detail_updated_at": stale_front_time,
                "deal_info": {
                    "is_deal_tip": True,
                    "official_snapshot": snap_50,
                    "coupon_links": [{"label": "外链券", "url": "https://u.jd.com/should_skip", "platform": "jd"}],
                },
            },
            {
                "platform": "jd",
                "product_id": "COLD_1",
                "goods_id": "COLD_1",
                "goods_sign": "SIGN_C1",
                "name": "冷门陈旧品1",
                "price": 50.0,
                "activity_price": 50.0,
                "user_stats_score": 5.0,
                "updated_at": stale_cold_time,
                "detail_updated_at": stale_cold_time,
                "deal_info": {"is_deal_tip": True, "official_snapshot": snap_50},
            },
            {
                "platform": "jd",
                "product_id": "COLD_2",
                "goods_id": "COLD_2",
                "goods_sign": "SIGN_C2",
                "name": "冷门陈旧品2",
                "price": 50.0,
                "activity_price": 50.0,
                "user_stats_score": 0.0,
                "updated_at": stale_cold_time,
                "detail_updated_at": stale_cold_time,
                "deal_info": {"is_deal_tip": True, "official_snapshot": snap_50},
            },
        ]
    )

    prod_repo = ProductRepository(db_instance=db)
    prod_repo._indexes_ready = True
    ps = ProductService(product_repo=prod_repo)

    coupon_probes = []
    fake_adapter = SimpleNamespace(
        active=True,
        platform_name="京东",
        capabilities={"detail": True},
        batch_detail_includes_gallery=True,
        resolve_product_ref=lambda key, gid=None, gsign=None: ProductRef("jd", gid or key, gsign),
        batch_get_goods_details=lambda refs, **kw: {
            ref.key: {
                "status": "success",
                "data": {
                    "platform": "jd",
                    "goods_id": ref.goods_id,
                    "goods_sign": ref.goods_sign,
                    "name": "首页陈旧涨价商品",
                    "price": 65.0,
                    "activity_price": 65.0,  # +30% 涨价
                    "original_price": 65.0,
                    "coupon_amount": 0.0,
                    "image_url": "https://img.example.com/fsu.jpg",
                    "carousel_images": ["https://img.example.com/fsu.jpg"],
                },
            }
            for ref in refs
        },
        resolve_and_convert_universal=lambda url: coupon_probes.append(url) or {"status": "success"},
    )
    monkeypatch.setattr("services.product_service.get_adapter", lambda _plat: fake_adapter)

    woke = []
    referee = DealValidityReferee(
        repo,
        product_service=ps,
        adapter_getter=lambda _plat: fake_adapter,
        frontpage_window=2,
        stale_refresh_hours=12.0,
        on_formal_updated=lambda: woke.append(1),
    )

    # 1. 仅选中首页窗口 (前 2 条) 内的陈旧品 FRONT_STALE_UP；冷门品 COLD_1 / COLD_2 完全不碰
    selected = referee.select_stale_priority_deals(now_utc=now_utc)
    assert [d["product_id"] for d in selected] == ["FRONT_STALE_UP"]

    # 2. 完整运行一轮：刷新官价即刻由统一闭环摘标，不再浪费外链券查询，且 run_once 准确计数并触发回调
    res = referee.run_once(now_utc=now_utc)
    assert res["candidates_checked"] == 1
    assert res["refreshed_count"] == 1
    assert res["expired_count"] == 1
    assert coupon_probes == []  # 涨价已摘标，跳过无意义的外链券查询
    assert db.products.find_one({"product_id": "FRONT_STALE_UP"})["deal_info"]["is_deal_tip"] is False
    assert db.products.find_one({"product_id": "FRONT_STALE_UP"})["deal_info"]["expire_reason"] == "price_increased"
    assert db.products.find_one({"product_id": "COLD_1"})["deal_info"]["is_deal_tip"] is True
    assert len(woke) == 1

    # 3. 当首页门面窗口内全员新鲜时，绝不越界扫描冷门库（0 候选、0 接口调用）
    db.products.update_one({"product_id": "COLD_1"}, {"$set": {"updated_at": fresh_time, "detail_updated_at": fresh_time}})
    assert referee.select_stale_priority_deals(now_utc=now_utc) == []
