# -*- coding: utf-8 -*-
import datetime
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import config
import cache as cache_module
import services.product_service as product_service_module
import services.promote_service as promote_module
from models.product import ProductRef
from repositories.product_repo import ProductRepository
from services.product_cloud_sync import (
    build_local_merge_operation,
    build_product_merge_operation,
    extract_sync_fingerprint,
    needs_cloud_merge,
    needs_local_merge_from_cloud,
    sync_off_promotion_from_cloud,
)


def _make_utc_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


class _SimpleProductsCol:
    def __init__(self, initial_docs=None):
        self.docs = list(initial_docs or [])

    def create_index(self, *args, **kwargs):
        return None

    def _op_match(self, val, expr):
        if not isinstance(expr, dict):
            return val == expr
        for op, expected in expr.items():
            if op == "$exists":
                return False
            if op == "$ne" and val == expected:
                return False
            if op == "$eq" and val != expected:
                return False
            if op == "$in" and val not in expected:
                return False
            if op == "$nin" and val in expected:
                return False
            if op == "$gt":
                if val is None or not (val > expected):
                    return False
            if op == "$gte":
                if not isinstance(val, datetime.datetime):
                    return False
                v_cmp = val.replace(tzinfo=None) if val.tzinfo else val
                c_cmp = expected.replace(tzinfo=None) if expected.tzinfo else expected
                if v_cmp < c_cmp:
                    return False
            if op == "$not":
                if isinstance(expected, dict) and "$regex" in expected:
                    import re as _re
                    if isinstance(val, str) and _re.search(expected["$regex"], val):
                        return False
                elif self._op_match(val, expected):
                    return False
            if op == "$regex":
                import re as _re
                if not isinstance(val, str) or not _re.search(expected, val):
                    return False
        return True

    def _matches(self, doc, filt):
        for k, v in filt.items():
            if k == "$and":
                if not all(self._matches(doc, sub) for sub in v):
                    return False
                continue
            if k == "$or":
                if not any(self._matches(doc, sub) for sub in v):
                    return False
                continue
            val = doc.get(k)
            if isinstance(v, dict):
                if "$exists" in v:
                    if bool(v["$exists"]) != (k in doc):
                        return False
                    sub = {sk: sv for sk, sv in v.items() if sk != "$exists"}
                    if sub and not self._op_match(val, sub):
                        return False
                elif not self._op_match(val, v):
                    return False
            elif val != v:
                return False
        return True

    def find_one(self, filt, projection=None):
        for doc in self.find(filt, projection):
            return doc
        return None

    def find(self, filt, projection=None):
        rows = []
        for doc in self.docs:
            if self._matches(doc, filt):
                if projection and projection.get("_id") == 0:
                    rows.append({k: v for k, v in doc.items() if projection.get(k) == 1})
                elif projection:
                    out = {"_id": doc.get("_id")}
                    for k, flag in projection.items():
                        if k != "_id" and flag == 1 and k in doc:
                            out[k] = doc[k]
                    rows.append(out)
                else:
                    rows.append(dict(doc))
        return rows

    def update_one(self, filt, update, upsert=False):
        for doc in self.docs:
            if self._matches(doc, filt):
                for k, v in (update.get("$set") or {}).items():
                    doc[k] = v
                for k in (update.get("$unset") or {}):
                    doc.pop(k, None)
                return SimpleNamespace(acknowledged=True, matched_count=1, modified_count=1, upserted_id=None)
        if upsert:
            new_doc = {"_id": f"id_{len(self.docs) + 1}"}
            for k, v in (update.get("$setOnInsert") or {}).items():
                new_doc[k] = v
            for k, v in (update.get("$set") or {}).items():
                new_doc[k] = v
            self.docs.append(new_doc)
            return SimpleNamespace(acknowledged=True, matched_count=0, modified_count=0, upserted_id=new_doc["_id"])
        return SimpleNamespace(acknowledged=True, matched_count=0, modified_count=0, upserted_id=None)

    def update_many(self, filt, update):
        matched = 0
        for doc in self.docs:
            if self._matches(doc, filt):
                matched += 1
                for k, v in (update.get("$set") or {}).items():
                    doc[k] = v
                for k in (update.get("$unset") or {}):
                    doc.pop(k, None)
        return SimpleNamespace(acknowledged=True, matched_count=matched, modified_count=matched)


def test_taobao_promotion_ttl_clamping_and_clear_cache_keeps_product_alive():
    assert config.promotion_link_ttl_for_platform("taobao") == config.TB_PROMOTION_LINK_TTL == 6 * 3600
    assert config.promotion_link_ttl_for_platform("pdd") == config.PROMOTION_LINK_TTL == 3 * 86400
    assert config.promotion_link_ttl_for_platform("jd") == config.PROMOTION_LINK_TTL == 3 * 86400

    col = _SimpleProductsCol([
        {
            "_id": "tb1",
            "platform": "taobao",
            "product_id": "nJWzxejUxpbXDPX9UBP",
            "goods_sign": "sign_tb_1",
            "is_off_promotion": False,
        }
    ])
    repo = ProductRepository(SimpleNamespace(get_collection=lambda _n: col))

    assert repo.save_promotion_link_cache(
        "taobao",
        {"final_link": "https://s.click.taobao.com/new"},
        goods_id="nJWzxejUxpbXDPX9UBP",
        goods_sign="sign_tb_1",
        only_if_exists=True,
    )
    saved_exp = col.docs[0]["default_promotion_expires_at"].timestamp()
    assert time.time() + config.TB_PROMOTION_LINK_TTL - 10 < saved_exp <= time.time() + config.TB_PROMOTION_LINK_TTL + 1

    # 旧的 3 天剩余缓存（> 6 小时）读取时自动失效
    col.docs[0]["default_promotion_expires_at"] = datetime.datetime.fromtimestamp(
        time.time() + 2 * 86400, datetime.timezone.utc
    )
    assert repo.get_promotion_link_cache("taobao", goods_id="nJWzxejUxpbXDPX9UBP") is None

    # clear_promotion_link_cache 只清理 default_promotion*，不把商品标为下架
    assert repo.clear_promotion_link_cache("taobao", goods_id="nJWzxejUxpbXDPX9UBP", goods_sign="sign_tb_1") is True
    assert "default_promotion" not in col.docs[0]
    assert "default_promotion_expires_at" not in col.docs[0]
    assert col.docs[0]["is_off_promotion"] is False


def test_tmall_supermarket_ztk_check_blocks_dead_promo_without_false_off_shelf(monkeypatch):
    promote_module.PROMOTION_CACHE.clear()
    col = _SimpleProductsCol([
        {
            "_id": "tm1",
            "platform": "taobao",
            "product_id": "nJWzxejUxpbXDPX9UBP",
            "goods_id": "nJWzxejUxpbXDPX9UBP",
            "goods_sign": "sign_tm_dead",
            "name": "金龙鱼东北大米",
            "price": 33.9,
            "mall_name": "天猫超市",
            "is_off_promotion": False,
            # 旧缓存：2 天后才到期（> 6h），应触发实时校验
            "default_promotion": {"final_link": "https://s.click.taobao.com/dead_old", "promotion_token": "￥OLD￥"},
            "default_promotion_expires_at": datetime.datetime.fromtimestamp(time.time() + 2 * 86400, datetime.timezone.utc),
        }
    ])
    repo = ProductRepository(SimpleNamespace(get_collection=lambda _n: col))
    adapter = SimpleNamespace(
        active=True,
        platform_code="taobao",
        platform_name="淘宝",
        requires_authorized_promotion=True,
        requires_numeric_promoter_id=False,
        requires_material_url=False,
        supports_coupon_enrichment=False,
        resolve_product_ref=lambda key="", goods_id=None, goods_sign=None: ProductRef("taobao", goods_id or key, goods_sign or key),
        convert_promotion_url=MagicMock(return_value={
            "status": "success",
            "final_link": "https://uland.taobao.com/coupon/edetail?e=test",
            "url": "https://uland.taobao.com/coupon/edetail?e=test",
            "promotion_token": "￥NEW_TOP￥",
            "link_type": "淘宝官方淘口令",
            "cacheable": True,
        }),
        resolve_and_convert_universal=MagicMock(return_value={
            "status": "error",
            "error_code": "UPSTREAM_ERROR",
            "error_msg": "折淘客渠道转链失败: 很抱歉！该商品已下架！",
        }),
        build_command_text=lambda t, l, p, c: f"{t} {l}",
    )
    monkeypatch.setattr(promote_module, "get_adapter", lambda _p: adapter)
    service = promote_module.PromoteService(repo)

    # 1) 天猫超市：ZTK 判“该商品已下架” -> 返回 PROMO_UNAVAILABLE、清掉旧缓存，但不把商品标成 is_off_promotion
    res = service.convert_link("taobao", goods_id="nJWzxejUxpbXDPX9UBP", goods_sign="sign_tm_dead", uid=None)
    assert res["status"] == "error"
    assert res["error_code"] == "PROMO_UNAVAILABLE"
    assert "暂不可领券或活动已结束" in res["error_msg"]
    assert "default_promotion" not in col.docs[0]
    assert col.docs[0]["is_off_promotion"] is False
    assert adapter.resolve_and_convert_universal.call_count == 1

    # 2) 天猫超市遇到 ZTK 限流等瞬态报错 -> Fail-Open 正常返回官方口令，不误伤
    adapter.resolve_and_convert_universal = MagicMock(return_value={
        "status": "error", "error_code": "RATE_LIMIT", "error_msg": "限流",
    })
    res_ok = service.convert_link("taobao", goods_id="nJWzxejUxpbXDPX9UBP", goods_sign="sign_tm_dead", uid=None)
    assert res_ok["status"] == "success"
    assert res_ok["promotion_token"] == "￥NEW_TOP￥"
    promote_module.PROMOTION_CACHE.clear()


def test_personal_convert_off_promo_does_not_fallback_to_public(monkeypatch):
    promote_module.PROMOTION_CACHE.clear()
    col = _SimpleProductsCol([
        {
            "_id": "tb_p",
            "platform": "taobao",
            "product_id": "item_p_1",
            "goods_sign": "sign_p_1",
            "mall_name": "天猫超市",
            "is_off_promotion": False,
            "default_promotion": {"final_link": "https://s.click.taobao.com/stale", "promotion_token": "￥STALE￥"},
            "default_promotion_expires_at": datetime.datetime.fromtimestamp(time.time() + 1800, datetime.timezone.utc),
        }
    ])
    repo = ProductRepository(SimpleNamespace(get_collection=lambda _n: col))
    adapter = SimpleNamespace(
        active=True,
        platform_code="taobao",
        platform_name="淘宝",
        requires_authorized_promotion=True,
        requires_numeric_promoter_id=False,
        requires_material_url=False,
        supports_coupon_enrichment=False,
        resolve_product_ref=lambda key="", goods_id=None, goods_sign=None: ProductRef("taobao", goods_id or key, goods_sign or key),
        convert_promotion_url=MagicMock(return_value={
            "status": "error",
            "error_code": "UPSTREAM_ERROR",
            "error_msg": "折淘客渠道转链失败: 很抱歉！该商品已下架！",
        }),
        build_command_text=lambda t, l, p, c: f"{t} {l}",
    )
    user_service = SimpleNamespace(
        get_verified_promotion_identity=lambda _u, _p, auto_recheck=False: (
            {"status": "authorized", "external_id": "u_test1234", "relation_id": "123456"},
            {"external_id": "u_test1234", "relation_id": "123456"},
        )
    )
    monkeypatch.setattr(promote_module, "get_adapter", lambda _p: adapter)
    service = promote_module.PromoteService(repo, user_service=user_service)

    res = service.convert_link("taobao", goods_id="item_p_1", goods_sign="sign_p_1", uid="u_test1234")
    assert res["status"] == "error"
    assert res["error_code"] == "PROMO_UNAVAILABLE"
    # 严禁回落到公共转链再调一次 adapter
    assert adapter.convert_promotion_url.call_count == 1
    assert "default_promotion" not in col.docs[0]
    promote_module.PROMOTION_CACHE.clear()


def test_off_promotion_12h_cooldown_resurrection_and_fail_closed(monkeypatch):
    cache_module.DETAIL_CACHE.clear()
    cache_module.OFF_PROMOTION_CACHE.clear()
    now_utc = _make_utc_now()
    old_detail_dt = now_utc - datetime.timedelta(days=3)
    recent_off_dt = now_utc - datetime.timedelta(hours=2)
    stale_off_dt = now_utc - datetime.timedelta(hours=13)

    col = _SimpleProductsCol([
        {
            "_id": "p_res",
            "platform": "taobao",
            "product_id": "tb_res_1",
            "goods_id": "tb_res_1",
            "goods_sign": "sign_res_1",
            "name": "老商品名",
            "price": 29.9,
            "original_price": 39.9,
            "image_url": "https://img.alicdn.com/a.jpg",
            "carousel_images": ["https://img.alicdn.com/a.jpg"],
            "detail_updated_at": old_detail_dt,
            "is_off_promotion": True,
            "off_promotion_at": recent_off_dt,
            "off_promotion_reason": "off_shelf",
        }
    ])
    repo = ProductRepository(SimpleNamespace(get_collection=lambda _n: col))
    adapter = SimpleNamespace(
        active=True,
        platform_code="taobao",
        platform_name="淘宝",
        capabilities={"detail": True},
        resolve_product_ref=lambda key="", goods_id=None, goods_sign=None: ProductRef("taobao", goods_id or key, goods_sign or key),
        get_goods_detail=MagicMock(),
    )
    monkeypatch.setattr(product_service_module, "get_adapter", lambda _p: adapter)
    svc = product_service_module.ProductService(repo)

    # 1) 冷却期内 (<12h) 不请求上游，直接返回下架
    r1 = svc.get_goods_detail("taobao", goods_id="tb_res_1", goods_sign="sign_res_1")
    assert r1["error_code"] == "PRODUCT_OFF_PROMOTION"
    assert adapter.get_goods_detail.call_count == 0

    # 2) 超过 12h 后遇到瞬态限流 -> Fail-Closed，绝不走 database_fallback，且不延后 off_promotion_at
    cache_module.OFF_PROMOTION_CACHE.clear()
    col.docs[0]["off_promotion_at"] = stale_off_dt
    adapter.get_goods_detail.return_value = {"status": "error", "error_code": "RATE_LIMIT", "error_msg": "限流"}
    r2 = svc.get_goods_detail("taobao", goods_id="tb_res_1", goods_sign="sign_res_1")
    assert r2["error_code"] == "PRODUCT_OFF_PROMOTION"
    assert adapter.get_goods_detail.call_count == 1
    assert col.docs[0]["off_promotion_at"] == stale_off_dt

    # 3) 超过 12h 后上游恢复有商品 -> 自动复活，is_off_promotion 置回 False 且清掉 off_promotion_at
    cache_module.OFF_PROMOTION_CACHE.clear()
    adapter.get_goods_detail.return_value = {
        "status": "success",
        "data": {
            "platform": "taobao",
            "goods_id": "tb_res_1",
            "goods_sign": "sign_res_1",
            "name": "复活新商品名",
            "price": 19.9,
            "original_price": 39.9,
            "image_url": "https://img.alicdn.com/b.jpg",
            "carousel_images": ["https://img.alicdn.com/b.jpg"],
        },
    }
    r3 = svc.get_goods_detail("taobao", goods_id="tb_res_1", goods_sign="sign_res_1")
    assert r3["status"] == "success"
    assert r3["data"]["name"] == "复活新商品名"
    assert col.docs[0]["is_off_promotion"] is False
    assert "off_promotion_at" not in col.docs[0]
    assert "off_promotion_reason" not in col.docs[0]

    # 4) 超过 12h 后确认仍下架 -> evict 刷新 off_promotion_at
    cache_module.DETAIL_CACHE.clear()
    cache_module.OFF_PROMOTION_CACHE.clear()
    col.docs[0]["is_off_promotion"] = True
    col.docs[0]["off_promotion_at"] = stale_off_dt
    adapter.get_goods_detail.return_value = {"status": "error", "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "已下架"}
    r4 = svc.get_goods_detail("taobao", goods_id="tb_res_1", goods_sign="sign_res_1")
    assert r4["error_code"] == "PRODUCT_OFF_PROMOTION"
    assert col.docs[0]["off_promotion_at"] > stale_off_dt
    cache_module.DETAIL_CACHE.clear()
    cache_module.OFF_PROMOTION_CACHE.clear()


def test_cloud_sync_resurrection_timestamp_guard():
    t_off = datetime.datetime(2026, 11, 28, 10, 0, 0)
    t_resurrect = datetime.datetime(2026, 11, 28, 23, 0, 0)

    local_doc = {
        "platform": "taobao",
        "product_id": "tb_sync_1",
        "goods_id": "tb_sync_1",
        "name": "复活品",
        "price": 39.0,
        "updated_at": t_resurrect,
        "detail_updated_at": t_resurrect,
        "is_off_promotion": False,
    }
    cloud_doc = {
        "platform": "taobao",
        "product_id": "tb_sync_1",
        "goods_id": "tb_sync_1",
        "name": "旧名字",
        "price": 49.0,
        "updated_at": t_off,
        "detail_updated_at": t_off,
        "is_off_promotion": True,
        "off_promotion_at": t_off,
        "off_promotion_reason": "off_shelf",
    }

    local_col = _SimpleProductsCol([dict(local_doc)])
    cloud_col = _SimpleProductsCol([dict(cloud_doc)])

    # 云端旧 off_promotion_at 不得覆盖本地更新后的 detail_updated_at，也不得留在排除列表
    synced, off_keys = sync_off_promotion_from_cloud(local_col, cloud_col, since_utc=t_off - datetime.timedelta(hours=1))
    assert synced == 0
    assert ("taobao", "tb_sync_1") not in off_keys
    assert local_col.docs[0]["is_off_promotion"] is False

    # 本地复活推回云端并清除云端 off_promotion 标记
    l_fp = extract_sync_fingerprint(local_doc)
    c_fp = extract_sync_fingerprint(cloud_doc)
    should_push, reason = needs_cloud_merge(l_fp, c_fp)
    assert should_push is True
    assert reason == "local_resurrected"
    push_op = build_product_merge_operation(local_doc, c_fp)
    assert push_op is not None
    assert push_op._doc["$set"]["is_off_promotion"] is False
    assert set(push_op._doc["$unset"]) == {"off_promotion_at", "off_promotion_reason"}

    # 对称场景：云端更新复活回流本地
    l_off_doc = dict(cloud_doc, name="本地旧名字")
    c_live_doc = dict(local_doc, name="云端复活名")
    should_pull, pull_reason = needs_local_merge_from_cloud(
        extract_sync_fingerprint(c_live_doc),
        extract_sync_fingerprint(l_off_doc),
    )
    assert should_pull is True
    assert pull_reason == "cloud_resurrected"
    pull_op = build_local_merge_operation(c_live_doc, extract_sync_fingerprint(l_off_doc))
    assert pull_op is not None
    assert pull_op._doc["$set"]["is_off_promotion"] is False
    assert set(pull_op._doc["$unset"]) == {"off_promotion_at", "off_promotion_reason"}
