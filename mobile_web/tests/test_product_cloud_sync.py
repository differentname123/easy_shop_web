# -*- coding: utf-8 -*-
"""
单元测试：本地商品库 -> 云端商品库 (`products`) 检查合并同步协议回归验证。
"""
from __future__ import annotations

import copy
import datetime
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import pytest

_MOBILE_WEB_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = _MOBILE_WEB_DIR.parent
for _p in (str(_REPO_ROOT), str(_MOBILE_WEB_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from services import product_cloud_sync as sync_mod
from tests.test_product_repository import MemoryCollection as ProductMemoryCollection


class _FakeBulkWriteResult:
    def __init__(self, matched: int, modified: int, upserted: int):
        self.acknowledged = True
        self.matched_count = matched
        self.modified_count = modified
        self.upserted_count = upserted


class _FakeSyncCollection:
    """支持真实 Mongo 过滤、投影与 UpdateOne(upsert=True) 的离线内存集合。"""

    def __init__(self, initial_docs: list[dict] | None = None):
        self.docs: list[dict] = [copy.deepcopy(d) for d in (initial_docs or [])]
        self.bulk_write_calls = 0

    def _project(self, doc: dict, projection: dict | None) -> dict:
        if not projection:
            return copy.deepcopy(doc)
        out: dict = {}
        for k, flag in projection.items():
            if k == "_id" and flag == 0:
                continue
            if k == "_fmt_count" and isinstance(flag, dict):
                fi = doc.get("format_info")
                out["_fmt_count"] = len(fi) if isinstance(fi, dict) else 0
                continue
            if not flag:
                continue
            if "." in k:
                parent, child = k.split(".", 1)
                if isinstance(doc.get(parent), dict) and child in doc[parent]:
                    out.setdefault(parent, {})[child] = copy.deepcopy(doc[parent][child])
            elif k in doc:
                out[k] = copy.deepcopy(doc[k])
        return out

    def find(self, query: dict | None = None, projection: dict | None = None):
        q = query or {}
        return [self._project(doc, projection) for doc in self.docs if ProductMemoryCollection.matches(doc, q)]

    def delete_many(self, filt: dict):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not ProductMemoryCollection.matches(d, filt)]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    def bulk_write(self, operations, ordered: bool = False):
        self.bulk_write_calls += 1
        matched = 0
        modified = 0
        upserted = 0
        for op in operations:
            filt = op._filter
            upd = op._doc
            allow_upsert = bool(getattr(op, "_upsert", True))
            target = next(
                (
                    d for d in self.docs
                    if d.get("platform") == filt["platform"] and d.get("product_id") == filt["product_id"]
                ),
                None,
            )
            if target is None:
                if not allow_upsert:
                    continue
                new_doc = {
                    "_id": f"cloud_oid_{len(self.docs) + 1}",
                    "platform": filt["platform"],
                    "product_id": filt["product_id"],
                }
                for k, v in upd.get("$setOnInsert", {}).items():
                    new_doc[k] = copy.deepcopy(v)
                for k, v in upd.get("$set", {}).items():
                    new_doc[k] = copy.deepcopy(v)
                self.docs.append(new_doc)
                upserted += 1
            else:
                matched += 1
                before = copy.deepcopy(target)
                for k, v in upd.get("$set", {}).items():
                    target[k] = copy.deepcopy(v)
                for k in upd.get("$unset", {}).keys():
                    target.pop(k, None)
                if target != before:
                    modified += 1
        return _FakeBulkWriteResult(matched=matched, modified=modified, upserted=upserted)


def test_uri_masking_and_self_sync_guard(tmp_path):
    raw_uri = "mongodb://localUser:localPassword123@124.220.169.204:27017/crawler_data?authSource=admin"
    masked = sync_mod.mask_mongo_uri(raw_uri)
    assert "localPassword123" not in masked
    assert "localUser:***@124.220.169.204:27017/crawler_data" in masked

    bad_cfg = tmp_path / "bad_config.json"
    bad_cfg.write_text(
        json.dumps({
            "local_mongo_host": "localhost",
            "local_mongo_port": 27017,
            "local_mongo_db_name": "crawler_data",
            "cloud_mongo_uri": "mongodb://u:p@127.0.0.1:27017/crawler_data?authSource=admin",
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="安全拦截"):
        sync_mod.resolve_cloud_mongo_target(config_file=bad_cfg)

    good_cfg = tmp_path / "good_config.json"
    good_cfg.write_text(
        json.dumps({
            "local_mongo_host": "localhost",
            "local_mongo_port": 27017,
            "local_mongo_db_name": "crawler_data",
            "cloud_mongo_uri": raw_uri,
        }),
        encoding="utf-8",
    )
    uri, db_name, host, port = sync_mod.resolve_cloud_mongo_target(config_file=good_cfg)
    assert uri == raw_uri
    assert db_name == "crawler_data"
    assert host == "124.220.169.204"
    assert port == 27017


def test_sync_round_insert_merge_protect_cloud_fields_and_idempotency():
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    t_old = now - datetime.timedelta(days=2)
    t_mid = now - datetime.timedelta(hours=2)
    t_recent = now - datetime.timedelta(minutes=5)
    t_ancient = now - datetime.timedelta(days=10)

    local_docs = [
        # 1. 全新线报商品（云端不存在）-> 应整条新增，但剥离本地 _id 与 default_promotion
        {
            "_id": "local_oid_1",
            "platform": "jd",
            "product_id": "6ae3f40fF84b3cfef_0083320320005d73",
            "goods_sign": "jd_enc_sign_fresh",
            "name": "维达抽纸24包整箱",
            "price": 39.9,
            "activity_price": 29.9,
            "created_at": t_mid,
            "updated_at": t_recent,
            "default_promotion": {"final_link": "https://u.jd.com/local_only"},
            "default_promotion_expires_at": now + datetime.timedelta(minutes=20),
            "deal_info": {
                "is_deal_tip": True,
                "quality_score": 88,
                "source_item_id": "tip_1001",
                "deal_price": 19.9,
                "clean_title": "维达抽纸24包 到手19.9元",
                "tutorial_text": "领券拍1件实付19.9元",
                "format_status": "success",
                "format_updated_at": t_recent,
            },
        },
        # 2. 本地比云端更新的同款商品，但本地无 channel_type、云端有 channel_type=5 和线上转链缓存 ->
        #    本地字段直接覆盖，但云端 channel_type=5、created_at、default_promotion 必须完整保留！
        {
            "_id": "local_oid_2",
            "platform": "pdd",
            "product_id": "8800112233",
            "goods_sign": "pdd_sign_newer_from_local",
            "name": "农夫山泉饮用天然水550ml*24瓶",
            "price": 28.8,
            "activity_price": 24.5,
            "updated_at": t_recent,
            "format_status": "failed",  # 失败态 format 字段不应污染云端
            "format_error": "timeout",
            "deal_info": {
                "is_deal_tip": True,
                "quality_score": 82,
                "source_item_id": "tip_1002",
                "deal_price": 18.8,
                "clean_title": "农夫山泉24瓶整箱",
            },
        },
        # 3. 本地基础快照较旧（2天前），但今天刚由 goods_info_format.py 补洗完 format_info；
        #    而云端 5 分钟前刚刷新了最新实时价格和最新 goods_sign ->
        #    保护云端新价格与新 goods_sign 不回退，仅把本地洗好的 format_info 合并上云！
        {
            "_id": "local_oid_3",
            "platform": "taobao",
            "product_id": "0v7DKOgI5JqnZd4Nhxd",
            "goods_sign": "stale_tb_prefix-0v7DKOgI5JqnZd4Nhxd",
            "name": "蓝月亮深层洁净洗衣液4kg*2",
            "price": 79.9,
            "activity_price": 69.9,
            "updated_at": t_old,
            "format_status": "success",
            "format_updated_at": t_recent,
            "format_info": {
                "0v7DKOgI5JqnZd4Nhxd_1": {
                    "price": 69.9,
                    "pricing_basis": {"base_unit": "g", "total_value": 8000},
                }
            },
        },
        # 4. 超过 3 天窗口的历史陈旧记录（10天前）-> 不在 3 天检查窗口内，跳过
        {
            "_id": "local_oid_4",
            "platform": "pdd",
            "product_id": "99999999",
            "name": "十天前的过期商品",
            "price": 9.9,
            "activity_price": 9.9,
            "updated_at": t_ancient,
        },
        # 5. 身份裸记录（无商品名/无价格）-> 自动过滤不同步
        {
            "_id": "local_oid_5",
            "platform": "pdd",
            "product_id": "77777777",
            "goods_sign": "bare_sign_only",
            "updated_at": t_recent,
        },
    ]

    cloud_initial_docs = [
        {
            "_id": "cloud_existing_2",
            "platform": "pdd",
            "product_id": "8800112233",
            "goods_sign": "pdd_sign_old_on_cloud",
            "name": "农夫山泉550ml*24瓶(旧标题)",
            "price": 29.9,
            "activity_price": 26.9,
            "channel_type": 5,
            "created_at": t_ancient,
            "updated_at": t_mid,
            "default_promotion": {"final_link": "https://p.pinduoduo.com/cloud_cached"},
            "format_status": "success",
            "format_updated_at": t_old,
            "format_info": {"8800112233_1": {"price": 26.9, "pricing_basis": {"base_unit": "ml", "total_value": 13200}}},
        },
        {
            "_id": "cloud_existing_3",
            "platform": "taobao",
            "product_id": "0v7DKOgI5JqnZd4Nhxd",
            "goods_sign": "fresh_cloud_prefix-0v7DKOgI5JqnZd4Nhxd",
            "name": "蓝月亮深层洁净洗衣液4kg*2",
            "price": 75.0,
            "activity_price": 58.0,  # 云端 5 分钟前刚刷出的最新低价
            "channel_type": 1,
            "created_at": t_old,
            "updated_at": t_recent,
        },
    ]

    local_col = _FakeSyncCollection(local_docs)
    cloud_col = _FakeSyncCollection(cloud_initial_docs)

    # 先测 dry_run：0 写入
    dry_summary = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0, dry_run=True)
    assert dry_summary["scanned_local_candidates"] == 3
    assert dry_summary["planned_sync_count"] == 3
    assert dry_summary["written_ops"] == 0
    assert cloud_col.bulk_write_calls == 0

    # 第 1 轮正式同步
    r1 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0, batch_size=2, dry_run=False)
    assert r1["scanned_local_candidates"] == 3
    assert r1["planned_sync_count"] == 3
    assert r1["cloud_upserted_new"] == 1
    assert r1["cloud_modified_existing"] == 2

    by_key = {(d["platform"], d["product_id"]): d for d in cloud_col.docs}
    assert ("pdd", "99999999") not in by_key
    assert ("pdd", "77777777") not in by_key

    # 验证商品 1：整条新增且剥离本地 _id 和 default_promotion
    doc1 = by_key[("jd", "6ae3f40fF84b3cfef_0083320320005d73")]
    assert doc1["_id"] != "local_oid_1"
    assert "default_promotion" not in doc1
    assert doc1["deal_info"]["deal_price"] == 19.9
    assert doc1["created_at"] == t_mid

    # 验证商品 2：本地更新鲜 -> 价格/签名/线报按本地直接覆盖，但云端 channel_type=5、created_at、default_promotion 保留，且本地失败的 format_status 未污染云端已有成功 format_info
    doc2 = by_key[("pdd", "8800112233")]
    assert doc2["_id"] == "cloud_existing_2"
    assert doc2["activity_price"] == 24.5
    assert doc2["goods_sign"] == "pdd_sign_newer_from_local"
    assert doc2["deal_info"]["deal_price"] == 18.8
    assert doc2["channel_type"] == 5
    assert doc2["created_at"] == t_ancient
    assert doc2["default_promotion"] == {"final_link": "https://p.pinduoduo.com/cloud_cached"}
    assert doc2["format_status"] == "success"

    # 验证商品 3：云端实时快照更新鲜 -> 云端 58.0 新价格与 fresh_cloud_prefix 签名保留，本地新洗出的 format_info 成功合并上云
    doc3 = by_key[("taobao", "0v7DKOgI5JqnZd4Nhxd")]
    assert doc3["activity_price"] == 58.0
    assert doc3["goods_sign"] == "fresh_cloud_prefix-0v7DKOgI5JqnZd4Nhxd"
    assert doc3["format_status"] == "success"
    assert doc3["format_info"]["0v7DKOgI5JqnZd4Nhxd_1"]["pricing_basis"]["total_value"] == 8000

    # 第 2 轮紧接着再跑：双库已完全对齐，应 100% 跳过、0 次写库！
    writes_before = cloud_col.bulk_write_calls
    r2 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0, dry_run=False)
    assert r2["scanned_local_candidates"] == 3
    assert r2["already_up_to_date"] == 3
    assert r2["planned_sync_count"] == 0
    assert r2["written_ops"] == 0
    assert cloud_col.bulk_write_calls == writes_before


def test_sync_detects_deal_info_updated_at_and_never_propagates_sku_info():
    now = datetime.datetime(2026, 11, 13, 3, 0, 0, tzinfo=datetime.timezone.utc)
    base_doc = {
        "platform": "jd",
        "product_id": "jd_deal_1",
        "name": "清风抽纸24包",
        "price": 39.9,
        "activity_price": 29.9,
        "updated_at": now - datetime.timedelta(hours=2),
        "sku_info": [{"价格": "￥29.9"}],
        "format_sku_prices": {"jd_deal_1_1": "￥29.9"},
        "deal_info": {
            "is_deal_tip": True,
            "source_item_id": "xb_1",
            "quality_score": 85,
            "deal_price": 19.9,
            "updated_at": now - datetime.timedelta(hours=2),
            "format_status": "success",
            "format_updated_at": now - datetime.timedelta(hours=2),
        },
    }
    cloud_fp = sync_mod.extract_sync_fingerprint(base_doc)
    refreshed_local = copy.deepcopy(base_doc)
    refreshed_local["deal_info"]["updated_at"] = now
    local_fp = sync_mod.extract_sync_fingerprint(refreshed_local)

    should_merge, reason = sync_mod.needs_cloud_merge(local_fp, cloud_fp)
    assert should_merge is True
    assert reason == "deal_info_changed"

    op = sync_mod.build_product_merge_operation(refreshed_local, cloud_fp)
    assert "sku_info" not in op._doc["$set"]
    assert "format_sku_prices" not in op._doc["$set"]


def test_cloud_sync_off_promotion_superseded_deal_expiry_and_cloud_only_pullback():
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    t_old = now - datetime.timedelta(hours=80)

    # 1) 本地已超 72h 摘除好价标 (is_deal_tip=False + expired_at)，云端仍为 is_deal_tip=True -> 自动同步摘标
    local_expired_deal = {
        "platform": "jd",
        "product_id": "jd_stale_deal_1",
        "name": "过期好价纸巾",
        "price": 29.9,
        "activity_price": 29.9,
        "updated_at": t_old,
        "deal_info": {
            "is_deal_tip": False,
            "expired_at": now,
            "updated_at": now,
            "deal_price": 9.9,
        },
    }
    cloud_active_deal = {
        "platform": "jd",
        "product_id": "jd_stale_deal_1",
        "name": "过期好价纸巾",
        "price": 29.9,
        "activity_price": 29.9,
        "updated_at": t_old,
        "deal_info": {
            "is_deal_tip": True,
            "updated_at": t_old,
            "deal_price": 9.9,
        },
    }
    l_fp = sync_mod.extract_sync_fingerprint(local_expired_deal)
    c_fp = sync_mod.extract_sync_fingerprint(cloud_active_deal)
    should_sync, reason = sync_mod.needs_cloud_merge(l_fp, c_fp)
    assert should_sync is True and reason == "deal_info_expired"
    op = sync_mod.build_product_merge_operation(local_expired_deal, c_fp)
    assert op._doc["$set"]["deal_info"]["is_deal_tip"] is False

    # 2) 本地软下架与 superseded 商品直接向云端同步 is_off_promotion=True（且同轮不会被 candidate 查询复活重插）+ 云端独有未清洗回拉
    local_col = _FakeSyncCollection(
        [
            {
                "_id": "l_dead",
                "platform": "pdd",
                "product_id": "dead_off_promo_1",
                "name": "已下架死链商品",
                "price": 19.9,
                "activity_price": 19.9,
                "updated_at": now,
                "is_off_promotion": True,
                "off_promotion_at": now,
            },
            {
                "_id": "l_super",
                "platform": "jd",
                "product_id": "superseded_old_1",
                "name": "被迁移替代旧商品",
                "price": 29.9,
                "activity_price": 29.9,
                "updated_at": now,
                "is_off_promotion": True,
                "off_promotion_reason": "superseded",
                "superseded_by": "jd_new_target_1",
                "off_promotion_at": now,
            },
        ]
    )
    cloud_col = _FakeSyncCollection(
        [
            {
                "_id": "c_dead",
                "platform": "pdd",
                "product_id": "dead_off_promo_1",
                "name": "已下架死链商品",
                "price": 19.9,
                "activity_price": 19.9,
                "updated_at": now,
                "default_promotion": {"final_link": "https://p.pinduoduo.com/stale"},
            },
            {
                "_id": "c_super",
                "platform": "jd",
                "product_id": "superseded_old_1",
                "name": "被迁移替代旧商品",
                "price": 29.9,
                "activity_price": 29.9,
                "updated_at": now,
            },
            {
                "_id": "c_stream_unfmt",
                "platform": "pdd",
                "product_id": "cloud_stream_new_1",
                "goods_sign": "E9_STREAM_1",
                "name": "云端推荐流新商品待规格清洗",
                "price": 15.8,
                "activity_price": 15.8,
                "image_url": "https://img.pddpic.com/s1.jpg",
                "updated_at": now,
                "default_promotion": {"final_link": "https://p.pinduoduo.com/cloud_only"},
            },
            {
                "_id": "c_already_fmt",
                "platform": "pdd",
                "product_id": "cloud_already_formatted",
                "name": "云端已清洗商品不应被回拉",
                "price": 25.0,
                "activity_price": 25.0,
                "updated_at": now,
                "format_status": "success",
            },
        ]
    )

    rep = sync_mod.run_sync_round(
        local_col,
        cloud_col,
        window_days=3.0,
        pull_cloud_unformatted=True,
    )
    assert rep["cloud_off_promotion_synced"] == 2
    assert rep["planned_sync_count"] == 0
    assert rep["local_pulled_cloud_unformatted"] == 1

    cloud_by_key = {(d["platform"], d["product_id"]): d for d in cloud_col.docs}
    assert cloud_by_key[("pdd", "dead_off_promo_1")]["is_off_promotion"] is True
    assert "default_promotion" not in cloud_by_key[("pdd", "dead_off_promo_1")]
    assert cloud_by_key[("jd", "superseded_old_1")]["is_off_promotion"] is True
    assert cloud_by_key[("jd", "superseded_old_1")]["superseded_by"] == "jd_new_target_1"

    assert any(d["product_id"] == "cloud_stream_new_1" and "default_promotion" not in d for d in local_col.docs)

    # 第 2 轮紧接着重跑：云端已是最新软下架状态，写库数为 0，绝不再发生“删后重插”循环
    writes_before = cloud_col.bulk_write_calls
    rep2 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0, pull_cloud_unformatted=False)
    assert rep2["cloud_off_promotion_synced"] == 0
    assert rep2["planned_sync_count"] == 0
    assert rep2["written_ops"] == 0
    assert cloud_col.bulk_write_calls == writes_before


def test_sync_detects_and_merges_reliability_field_changes():
    """验证 deal_info 中的 reliability_score / price_is_reliable / price_reliability_reason 变更可触发增量上云。"""
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    base_deal = {
        "is_deal_tip": True,
        "source_item_id": "tip_rel_sync_1",
        "deal_price": 19.9,
        "clean_title": "测试可靠性同步商品",
        "updated_at": now,
        "format_status": "success",
        "format_updated_at": now,
        "reliability_score": 10,
        "price_is_reliable": True,
        "price_reliability_reason": "公开券下单无特殊门槛",
    }
    local_doc = {
        "_id": "l_rel_1",
        "platform": "jd",
        "product_id": "REL_SYNC_1",
        "name": "测试可靠性同步商品",
        "price": 29.9,
        "activity_price": 24.9,
        "updated_at": now,
        "deal_info": dict(base_deal),
    }
    cloud_doc = copy.deepcopy(local_doc)

    # 1. 云端可靠分与价格可靠性变更时，即使 updated_at 完全相同也必须触发 deal_info_changed
    local_doc["deal_info"]["reliability_score"] = 20
    local_doc["deal_info"]["price_is_reliable"] = False
    local_doc["deal_info"]["price_reliability_reason"] = "需跨品凑单退凑"

    local_col = _FakeSyncCollection([local_doc])
    cloud_col = _FakeSyncCollection([cloud_doc])
    r1 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0)
    assert r1["planned_sync_count"] == 1
    assert r1["reason_breakdown"] == {"deal_info_changed": 1}

    synced_di = cloud_col.docs[0]["deal_info"]
    assert synced_di["reliability_score"] == 20
    assert synced_di["price_is_reliable"] is False
    assert synced_di["price_reliability_reason"] == "需跨品凑单退凑"

    # 2. 二次同步幂等，不再触发写库
    r2 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0)
    assert r2["planned_sync_count"] == 0
    assert r2["written_ops"] == 0


def test_sync_protects_cloud_newer_or_reliable_deal_info_while_merging_format():
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    t_old = now - datetime.timedelta(hours=10)

    # 1) 云端有更新的 user_submit 好价，本地为较旧不同线报但有新清洗规格 format_info -> 只合并 format_info，保留云端 deal_info
    local_old_deal = {
        "_id": "l_p1",
        "platform": "jd",
        "product_id": "PROTECT_CLOUD_DEAL_1",
        "name": "维达纸巾",
        "price": 39.9,
        "activity_price": 39.9,
        "updated_at": t_old,
        "format_status": "success",
        "format_updated_at": now,
        "format_info": {"spec": {"unit": "包"}},
        "deal_info": {
            "is_deal_tip": True,
            "source_site": "guangdiu",
            "source_item_id": "gd_old_1",
            "reliability_score": 20,
            "deal_price": 29.9,
            "updated_at": t_old,
        },
    }
    cloud_newer_deal = {
        "_id": "c_p1",
        "platform": "jd",
        "product_id": "PROTECT_CLOUD_DEAL_1",
        "name": "维达纸巾",
        "price": 39.9,
        "activity_price": 39.9,
        "updated_at": now,
        "deal_info": {
            "is_deal_tip": True,
            "source_site": "user_submit",
            "source_item_id": "us_cloud_new_1",
            "reliability_score": 20,
            "deal_price": 22.9,
            "updated_at": now,
        },
    }
    local_col = _FakeSyncCollection([local_old_deal])
    cloud_col = _FakeSyncCollection([cloud_newer_deal])
    rep = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0)
    assert rep["reason_breakdown"] == {"format_info_changed": 1}
    assert cloud_col.docs[0]["format_status"] == "success"
    assert cloud_col.docs[0]["deal_info"]["source_item_id"] == "us_cloud_new_1"
    assert cloud_col.docs[0]["deal_info"]["deal_price"] == 22.9

    # 2) 本地对旧线报 gd_old_1 过期摘标时，不得把云端刚收录的新线报 us_cloud_new_1 误覆盖成过期
    local_old_deal["deal_info"]["is_deal_tip"] = False
    local_old_deal["deal_info"]["expired_at"] = now
    local_old_deal["deal_info"]["updated_at"] = now
    l_fp = sync_mod.extract_sync_fingerprint(local_old_deal)
    c_fp = sync_mod.extract_sync_fingerprint(cloud_col.docs[0])
    assert sync_mod.needs_cloud_merge(l_fp, c_fp) == (False, "up_to_date")

    # 3) 云端为高可靠分(20/30)时，本地低可靠分(10/20)哪怕时间戳更晚也不能覆盖云端
    local_unreliable = copy.deepcopy(local_old_deal)
    local_unreliable["deal_info"] = {
        "is_deal_tip": True,
        "source_site": "other",
        "source_item_id": "low_rel_1",
        "reliability_score": 10,
        "deal_price": 19.9,
        "updated_at": now + datetime.timedelta(minutes=5),
    }
    assert sync_mod.needs_cloud_merge(sync_mod.extract_sync_fingerprint(local_unreliable), c_fp) == (False, "up_to_date")

    cloud_20 = copy.deepcopy(cloud_newer_deal)
    cloud_20["deal_info"]["source_site"] = "tehuicaicai"
    cloud_20["deal_info"]["reliability_score"] = 20
    local_10 = copy.deepcopy(local_unreliable)
    local_10.pop("format_status", None)
    local_10.pop("format_info", None)
    local_10.pop("format_updated_at", None)
    assert sync_mod.needs_cloud_merge(
        sync_mod.extract_sync_fingerprint(local_10),
        sync_mod.extract_sync_fingerprint(cloud_20),
    ) == (False, "up_to_date")


def test_cloud_sync_five_block_whitelist_user_submit_isolation_and_bidirectional_convergence():
    """验证五区块白名单同步：本地 user_submit 严格隔离不上云，云端真实爆料/赞踩/下架双向收敛且未知字段互不误覆。"""
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    t_old = now - datetime.timedelta(hours=6)

    local_docs = [
        # 1. 本地测试生成的 user_submit 独有记录（无官方规格/频道）-> 绝不推往云端
        {
            "_id": "l_us_only",
            "platform": "pdd",
            "product_id": "9000001",
            "name": "本地测试用户爆料新品",
            "price": 19.9,
            "activity_price": 9.9,
            "updated_at": now,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_local_test_1",
                "source_is_reliable": True,
                "deal_price": 9.9,
                "user_share_images": ["/api/deals/image/dsi_11111111111111111111"],
                "updated_at": now,
            },
        },
        # 2. 本地已有频道热销品，但本地人工测试挂了一条 user_submit + 本地测试 user_stats + 自定义扩展字段 ->
        #    只能同步合法频道，绝不把本地 user_submit 或本地 test user_stats 推上云
        {
            "_id": "l_us_on_existing",
            "platform": "jd",
            "product_id": "9000002",
            "name": "维达抽纸",
            "price": 29.9,
            "activity_price": 24.9,
            "channel_type": 5,
            "updated_at": t_old,
            "future_local_only": "keep_local_future",
            "user_stats": {"buyable": 99, "unbuyable": 88, "updated_at": now},
            "user_stats_score": 999.0,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_local_test_2",
                "source_is_reliable": True,
                "deal_price": 14.9,
                "updated_at": now,
            },
        },
        # 3. 本地正常爬虫品，但云端将在下面标记为官方已下架 -> 本地不应复活它，反而应收敛成已下架
        {
            "_id": "l_cloud_dead",
            "platform": "taobao",
            "product_id": "9000003",
            "name": "云端刚下架的商品",
            "price": 39.9,
            "activity_price": 39.9,
            "updated_at": now,
        },
    ]

    cloud_docs = [
        # 云端真实存在 9000002，且带有真实用户爆料 + 真实赞踩统计 + 未来新云端字段
        {
            "_id": "c_us_real",
            "platform": "jd",
            "product_id": "9000002",
            "name": "维达抽纸",
            "price": 29.9,
            "activity_price": 24.9,
            "updated_at": t_old,
            "future_cloud_field": "must_never_be_overwritten",
            "user_stats": {"buyable": 12, "unbuyable": 1, "valid_orders": 5, "updated_at": now},
            "user_stats_score": 42.5,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_prod_real_2",
                "source_is_reliable": True,
                "deal_price": 16.9,
                "user_share_images": ["/api/deals/image/dsi_aaaaaaaaaaaaaaaaaaaa"],
                "updated_at": now,
            },
        },
        # 云端已下架 9000003
        {
            "_id": "c_cloud_dead",
            "platform": "taobao",
            "product_id": "9000003",
            "name": "云端刚下架的商品",
            "price": 39.9,
            "activity_price": 39.9,
            "updated_at": t_old,
            "is_off_promotion": True,
            "off_promotion_at": now,
            "off_promotion_reason": "official_off",
        },
        # 云端独有新品带真实用户爆料与赞踩 -> 完整回流本地
        {
            "_id": "c_new_real",
            "platform": "pdd",
            "product_id": "9000004",
            "name": "云端新品真实用户爆料",
            "price": 49.9,
            "activity_price": 39.9,
            "updated_at": now,
            "user_stats": {"buyable": 3, "unbuyable": 0, "updated_at": now},
            "user_stats_score": 10.0,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_prod_real_4",
                "source_is_reliable": True,
                "deal_price": 29.9,
                "updated_at": now,
            },
        },
    ]

    local_col = _FakeSyncCollection(local_docs)
    cloud_col = _FakeSyncCollection(cloud_docs)

    rep1 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0)
    assert rep1["local_off_promotion_synced"] == 1
    assert rep1["local_synced_from_cloud_new"] == 1

    cloud_by_key = {(d["platform"], d["product_id"]): d for d in cloud_col.docs}
    local_by_key = {(d["platform"], d["product_id"]): d for d in local_col.docs}

    # 1) 本地测试 user_submit 绝不上云
    assert ("pdd", "9000001") not in cloud_by_key

    # 2) 云端 9000002 的真实 user_submit、user_stats 与未来字段完好无损，仅收下本地补的 channel_type=5；
    #    同时云端真实 user_submit 与真实 user_stats 已反向收敛回本地（本地 future_local_only 也完好无损）
    c2 = cloud_by_key[("jd", "9000002")]
    l2 = local_by_key[("jd", "9000002")]
    assert c2["channel_type"] == 5
    assert c2["deal_info"]["source_item_id"] == "us_prod_real_2"
    assert c2["user_stats"]["buyable"] == 12
    assert c2["future_cloud_field"] == "must_never_be_overwritten"
    assert l2["deal_info"]["source_item_id"] == "us_prod_real_2"
    assert l2["user_stats"]["buyable"] == 12
    assert l2["user_stats_score"] == 42.5
    assert l2["future_local_only"] == "keep_local_future"

    # 3) 云端已下架 9000003 收敛回本地且不被复活
    assert cloud_by_key[("taobao", "9000003")]["is_off_promotion"] is True
    assert local_by_key[("taobao", "9000003")]["is_off_promotion"] is True

    # 4) 云端独有新品 9000004 回流本地
    l4 = local_by_key[("pdd", "9000004")]
    assert l4["deal_info"]["source_item_id"] == "us_prod_real_4"
    assert l4["user_stats"]["buyable"] == 3

    # 5) 二次运行完全幂等（0 写入）
    c_writes = cloud_col.bulk_write_calls
    l_writes = local_col.bulk_write_calls
    rep2 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0)
    assert rep2["written_ops"] == 0
    assert rep2["local_synced_from_cloud_planned"] == 0
    assert rep2["local_off_promotion_synced"] == 0
    assert cloud_col.bulk_write_calls == c_writes
    assert local_col.bulk_write_calls == l_writes


def test_cloud_expired_or_older_user_submit_never_clobbers_newer_local_deals():
    """回归验证：云端旧爆料的过期摘标或更早期的在架用户爆料，绝不能覆盖本地刚上线的新好价；同 ID 过期与更新鲜云端爆料仍正常收敛。"""
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    t_old = now - datetime.timedelta(hours=2)
    t_expired = now - datetime.timedelta(minutes=15)
    t_newer = now + datetime.timedelta(minutes=2)

    local_docs = [
        # 1) 核心线上事故场景：本地刚过审上线新 user_submit (now)，云端仍停留在旧 user_submit 的过期态 (t_expired)
        #    即便本地 updated_at 推上了云端让该商品进入云端增量窗口，云端旧单过期绝不能把本地新爆料覆盖成已过期！
        {
            "_id": "l_new_us",
            "platform": "pdd",
            "product_id": "938607731218",
            "name": "脆升升薯条",
            "price": 18.0,
            "activity_price": 13.0,
            "updated_at": now,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_new_active_1",
                "reliability_score": 20,
                "deal_price": 11.0,
                "user_share_images": ["/api/deals/image/dsi_aaaaaaaaaaaaaaaaaaaa"],
                "updated_at": now,
            },
        },
        # 2) 本地有更新鲜的爬虫好价 (now)，云端停留旧 user_submit 过期态 (t_expired) -> 云端旧过期也不能误杀本地新爬虫单
        {
            "_id": "l_new_crawler",
            "platform": "jd",
            "product_id": "2000001",
            "name": "维达抽纸",
            "price": 29.9,
            "activity_price": 19.9,
            "updated_at": now,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "guangdiu",
                "source_item_id": "gd_new_active_2",
                "reliability_score": 20,
                "deal_price": 16.9,
                "updated_at": now,
            },
        },
        # 3) 本地有更新的 user_submit (now)，云端有更早期的在架 user_submit (t_old) -> 不能用云端旧单回滚本地新单
        {
            "_id": "l_newer_than_cloud_us",
            "platform": "pdd",
            "product_id": "1025805682302",
            "name": "可口可乐",
            "price": 10.9,
            "activity_price": 10.9,
            "updated_at": now,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_local_newer_3",
                "reliability_score": 20,
                "deal_price": 6.0,
                "updated_at": now,
            },
        },
        # 4) 本地镜像云端同一条 user_submit，且云端已将其过期 (same source_item_id, now) -> 应正常同步过期摘标到本地
        {
            "_id": "l_same_exp",
            "platform": "pdd",
            "product_id": "2000002",
            "name": "同单过期验证品",
            "price": 19.9,
            "activity_price": 19.9,
            "updated_at": t_old,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_same_4",
                "reliability_score": 20,
                "deal_price": 12.0,
                "updated_at": t_old,
            },
        },
        # 5) 本地有旧 user_submit (t_old)，云端收到更新鲜的真实 user_submit (t_newer) -> 应正常同步更新到本地
        {
            "_id": "l_cloud_wins_newer",
            "platform": "pdd",
            "product_id": "2000003",
            "name": "云端更新鲜爆料品",
            "price": 29.9,
            "activity_price": 29.9,
            "updated_at": t_old,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_local_old_5",
                "reliability_score": 20,
                "deal_price": 19.9,
                "updated_at": t_old,
            },
        },
        # 6) 普通爬虫单：云端旧单在 72h 定时回收时钟 (t_newer > now) 才被标为过期，但本地当前在架的是另一条新单 -> 绝不能误杀
        {
            "_id": "l_diff_crawler_exp",
            "platform": "jd",
            "product_id": "2000004",
            "name": "不同ID爬虫过期隔离",
            "price": 59.9,
            "activity_price": 49.9,
            "updated_at": now,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "tehuicaicai",
                "source_item_id": "tc_new_6",
                "reliability_score": 20,
                "deal_price": 39.9,
                "updated_at": now,
            },
        },
    ]

    cloud_docs = [
        {
            "_id": "c_old_exp_us",
            "platform": "pdd",
            "product_id": "938607731218",
            "name": "脆升升薯条",
            "price": 18.0,
            "activity_price": 13.0,
            "updated_at": t_old,
            "deal_info": {
                "is_deal_tip": False,
                "expired_at": t_expired,
                "source_site": "user_submit",
                "source_item_id": "us_old_expired_1",
                "reliability_score": 20,
                "deal_price": 11.0,
                "user_share_images": [],
                "updated_at": t_expired,
            },
        },
        {
            "_id": "c_old_exp_us_2",
            "platform": "jd",
            "product_id": "2000001",
            "name": "维达抽纸",
            "price": 29.9,
            "activity_price": 19.9,
            "updated_at": t_old,
            "deal_info": {
                "is_deal_tip": False,
                "expired_at": t_expired,
                "source_site": "user_submit",
                "source_item_id": "us_old_expired_2",
                "reliability_score": 20,
                "deal_price": 18.9,
                "updated_at": t_expired,
            },
        },
        {
            "_id": "c_older_active_us",
            "platform": "pdd",
            "product_id": "1025805682302",
            "name": "可口可乐",
            "price": 10.9,
            "activity_price": 10.9,
            "updated_at": t_old,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_cloud_older_3",
                "reliability_score": 20,
                "deal_price": 8.9,
                "updated_at": t_old,
            },
        },
        {
            "_id": "c_same_exp",
            "platform": "pdd",
            "product_id": "2000002",
            "name": "同单过期验证品",
            "price": 19.9,
            "activity_price": 19.9,
            "updated_at": now,
            "deal_info": {
                "is_deal_tip": False,
                "expired_at": now,
                "source_site": "user_submit",
                "source_item_id": "us_same_4",
                "reliability_score": 20,
                "deal_price": 12.0,
                "updated_at": now,
            },
        },
        {
            "_id": "c_newer_us",
            "platform": "pdd",
            "product_id": "2000003",
            "name": "云端更新鲜爆料品",
            "price": 29.9,
            "activity_price": 29.9,
            "updated_at": t_newer,
            "deal_info": {
                "is_deal_tip": True,
                "source_site": "user_submit",
                "source_item_id": "us_cloud_newer_5",
                "reliability_score": 20,
                "deal_price": 15.9,
                "updated_at": t_newer,
            },
        },
        {
            "_id": "c_diff_crawler_exp",
            "platform": "jd",
            "product_id": "2000004",
            "name": "不同ID爬虫过期隔离",
            "price": 59.9,
            "activity_price": 49.9,
            "updated_at": t_old,
            "deal_info": {
                "is_deal_tip": False,
                "expired_at": t_newer,
                "source_site": "guangdiu",
                "source_item_id": "gd_ancient_6",
                "reliability_score": 20,
                "deal_price": 45.0,
                "updated_at": t_newer,
            },
        },
    ]

    local_col = _FakeSyncCollection(local_docs)
    cloud_col = _FakeSyncCollection(cloud_docs)

    rep1 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0)
    assert rep1["local_synced_from_cloud_updated"] == 2  # 仅同单过期(2000002)与云端更新鲜爆料(2000003)回流

    local_by_key = {(d["platform"], d["product_id"]): d for d in local_col.docs}
    assert local_by_key[("pdd", "938607731218")]["deal_info"]["is_deal_tip"] is True
    assert local_by_key[("pdd", "938607731218")]["deal_info"]["source_item_id"] == "us_new_active_1"
    assert local_by_key[("jd", "2000001")]["deal_info"]["is_deal_tip"] is True
    assert local_by_key[("jd", "2000001")]["deal_info"]["source_item_id"] == "gd_new_active_2"
    assert local_by_key[("pdd", "1025805682302")]["deal_info"]["source_item_id"] == "us_local_newer_3"
    assert local_by_key[("pdd", "2000002")]["deal_info"]["is_deal_tip"] is False
    assert local_by_key[("pdd", "2000003")]["deal_info"]["source_item_id"] == "us_cloud_newer_5"
    assert local_by_key[("jd", "2000004")]["deal_info"]["is_deal_tip"] is True
    assert local_by_key[("jd", "2000004")]["deal_info"]["source_item_id"] == "tc_new_6"

    # 幂等二次同步：不再产生额外回流写库
    l_writes = local_col.bulk_write_calls
    rep2 = sync_mod.run_sync_round(local_col, cloud_col, window_days=3.0)
    assert rep2["local_synced_from_cloud_planned"] == 0
    assert local_col.bulk_write_calls == l_writes



