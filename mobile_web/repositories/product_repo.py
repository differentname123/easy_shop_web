# -*- coding: utf-8 -*-
"""
商品数据仓储模块 (MongoDB: products 集合)
负责商品数据的高效读写、索引保障与爆品库检索。
"""
from collections import defaultdict
import datetime
import math
import re
import time
from copy import deepcopy
from typing import Dict, Any, List, Optional, Sequence, Tuple
from pymongo import UpdateOne
from pymongo.errors import DuplicateKeyError
from bson.decimal128 import Decimal128
from repositories.base_repo import BaseRepository
from infrastructure.logging_utils import format_exc_summary
from models.deal_constants import (
    DEFAULT_NORMAL_RELIABILITY_SCORE,
    RELIABILITY_TIER_GAP,
    USER_SUBMIT_SITE,
    evaluate_deal_replacement,
    evaluate_deal_validity_against_snapshot,
    first_positive_price,
    format_timestamp_cn,
    get_deal_publish_ts,
    resolve_reliability_score,
)
from models.product import (
    clean_product_id,
    compute_user_stats_score,
    enrich_product_summary_value,
    extract_reliable_deal_price_basis,
    get_source_site_name,
    is_jd_image_key,
    is_product_reliable,
    normalize_detail_tags,
    normalize_jd_material_url,
    normalize_platform,
    resolve_item_identity,
    resolve_pdd_super_rp_flag,
    resolve_reliable_card_deal_price,
    utc_millis,
    validate_card_deal_price,
)
from config import PROMOTION_LINK_TTL, logger, promotion_link_ttl_for_platform
from infrastructure.jd_client import is_encrypted_jd_item_id
from infrastructure.search_meili import (
    is_meili_available,
    search_products,
)
from services.boom_search import (
    rank_boom_cost_performance,
    query_boom_products_page,
)


def _to_naive_utc(dt: Any) -> Optional[datetime.datetime]:
    """统一将任意 datetime 转换为无时区偏移 (naive) UTC 时间。"""
    if not isinstance(dt, datetime.datetime):
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return dt


def upsert_cleaned_products_to_formal_table(
    formal_col,
    product_docs: List[Dict[str, Any]],
) -> Dict[str, int]:
    """
    【Stage 5：清洗通过的好价商品晋升入正式表 `products`（统一可靠分与 6 小时/72 小时替换仲裁）】
    - 严格以唯一索引 `{"platform": plat, "product_id": pid}` 作为过滤条件；
    - 顶层商品属性 (`name`, `price`, `original_price`, `activity_price` 等) 始终保持官方最新数据；
    - 替换保护法则委托唯一真源 `evaluate_deal_replacement`：
      1) 同批次多条线报命中同一商品时，按最高 `reliability_score`、其次有效最低 `deal_price` 胜出；
      2) 若已有有效好价且本次被拦截保护：当现有好价为 `user_submit` 或被更低可靠分（跨级）拦截时，绝不刷新 `deal_info.last_seen_at`。
    """
    if not product_docs:
        return {"upserted": 0, "modified": 0, "matched": 0, "protected_high_score": 0, "total_ops": 0}

    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

    grouped_by_pid: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for doc in product_docs:
        grouped_by_pid[(doc["platform"], doc["product_id"])].append(doc)

    existing_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    try:
        or_queries = [{"platform": p, "product_id": pid} for (p, pid) in grouped_by_pid.keys()]
        if or_queries:
            for ex_doc in formal_col.find(
                {"$or": or_queries},
                {
                    "_id": 0,
                    "platform": 1,
                    "product_id": 1,
                    "goods_sign": 1,
                    "deal_info.is_deal_tip": 1,
                    "deal_info.source_site": 1,
                    "deal_info.source_item_id": 1,
                    "deal_info.reliability_score": 1,
                    "deal_info.deal_price": 1,
                    "deal_info.official_snapshot": 1,
                    "deal_info.updated_at": 1,
                    "user_stats": 1,
                    "user_stats_score": 1,
                },
            ):
                k = (str(ex_doc.get("platform") or ""), str(ex_doc.get("product_id") or ""))
                existing_map[k] = ex_doc
    except Exception as e:
        logger.warning("查询正式表已有商品状态异常: %s", e)

    ops = []
    protected_high_score = 0
    started_deals: List[Dict[str, Any]] = []
    replaced_deals: List[Dict[str, Any]] = []

    def _batch_rank_key(d: Dict[str, Any]) -> Tuple[int, int, float]:
        di = d.get("deal_info") or {}
        r_score = resolve_reliability_score(di.get("reliability_score"), default=DEFAULT_NORMAL_RELIABILITY_SCORE)
        raw_dp = di.get("deal_price")
        has_dp = isinstance(raw_dp, (int, float)) and not isinstance(raw_dp, bool) and float(raw_dp) > 0
        return (r_score, 1 if has_dp else 0, -float(raw_dp) if has_dp else 0.0)

    for (plat, pid), docs_for_item in grouped_by_pid.items():
        docs_sorted = sorted(docs_for_item, key=_batch_rank_key)
        best_doc = deepcopy(docs_sorted[-1])
        verified_replace_ex_id = str(best_doc.pop("_verified_replace_source_item_id", "") or "").strip()
        deal_info = deepcopy(best_doc.pop("deal_info", {}) or {})
        new_score = resolve_reliability_score(
            deal_info.get("reliability_score"),
            default=DEFAULT_NORMAL_RELIABILITY_SCORE,
        )
        deal_info["reliability_score"] = new_score

        total_seen_inc = 0
        all_sites: List[str] = []
        all_channels: List[str] = []
        for d in docs_for_item:
            di = d.get("deal_info") or {}
            total_seen_inc += max(1, int(di.get("seen_count") or 1))
            s_site = str(di.get("source_site") or "").strip()
            if s_site and s_site not in all_sites:
                all_sites.append(s_site)
            for ch in di.get("seen_channels") or []:
                ch_s = str(ch or "").strip()
                if ch_s and ch_s not in all_channels:
                    all_channels.append(ch_s)

        deal_info.pop("seen_count", None)
        deal_info.pop("seen_channels", None)

        set_fields: Dict[str, Any] = {
            **best_doc,
            "updated_at": now,
            "last_clean_source": "deal_pool",
            "is_off_promotion": False,
        }
        if not str(set_fields.get("coupon_url") or "").strip():
            set_fields.pop("coupon_url", None)
        if len(best_doc.get("carousel_images") or []) > 1 and float(best_doc.get("commission_amount") or 0.0) > 0:
            set_fields["detail_updated_at"] = now

        ex_record = existing_map.get((plat, pid))
        new_sign = str(set_fields.get("goods_sign") or "").strip()
        if not new_sign:
            set_fields.pop("goods_sign", None)
        elif plat == "jd":
            ex_sign = str((ex_record or {}).get("goods_sign") or "").strip()
            if is_jd_image_key(new_sign) or new_sign.isdigit() or (
                ex_sign and is_encrypted_jd_item_id(ex_sign) and not is_encrypted_jd_item_id(new_sign)
            ):
                set_fields.pop("goods_sign", None)
        elif plat == "pdd" and new_sign.isdigit():
            set_fields.pop("goods_sign", None)

        ex_di = (ex_record or {}).get("deal_info") if isinstance((ex_record or {}).get("deal_info"), dict) else {}
        ex_score = resolve_reliability_score(
            ex_di.get("reliability_score"),
            default=DEFAULT_NORMAL_RELIABILITY_SCORE,
        )
        ex_deal_updated = _to_naive_utc(ex_di.get("updated_at"))
        ex_age_hours = (now - ex_deal_updated).total_seconds() / 3600.0 if ex_deal_updated is not None else None
        ex_is_active = bool(ex_di.get("is_deal_tip") is True)
        if ex_is_active:
            ex_snap = ex_di.get("official_snapshot")
            if isinstance(ex_snap, dict) and ex_snap and first_positive_price(
                set_fields.get("activity_price"), set_fields.get("price")
            ) is not None:
                is_ex_valid, _ = evaluate_deal_validity_against_snapshot(
                    {**set_fields, "deal_info": {"official_snapshot": ex_snap}}
                )
                if not is_ex_valid:
                    ex_is_active = False

        new_dp = (
            float(deal_info["deal_price"])
            if isinstance(deal_info.get("deal_price"), (int, float))
            and not isinstance(deal_info.get("deal_price"), bool)
            and float(deal_info["deal_price"]) > 0
            else None
        )
        ex_dp = (
            float(ex_di["deal_price"])
            if isinstance(ex_di.get("deal_price"), (int, float))
            and not isinstance(ex_di.get("deal_price"), bool)
            and float(ex_di["deal_price"]) > 0
            else None
        )

        ex_item_id = str(ex_di.get("source_item_id") or "").strip()
        verified_replace_hit = bool(verified_replace_ex_id and ex_item_id and ex_item_id == verified_replace_ex_id)
        if verified_replace_hit:
            should_replace = True
        else:
            should_replace, _ = evaluate_deal_replacement(
                existing_active=ex_is_active,
                existing_reliability_score=ex_score,
                new_reliability_score=new_score,
                existing_price=ex_dp,
                new_price=new_dp,
                existing_age_hours=ex_age_hours,
                allow_higher_price_replace=False,
            )
        should_protect = not should_replace

        unset_fields: Dict[str, Any] = {
            "superseded_by": "",
            "off_promotion_reason": "",
            "off_promotion_at": "",
        }
        if should_protect:
            protected_high_score += 1
            ex_site_protect = str(ex_di.get("source_site") or "").strip()
            if ex_site_protect != USER_SUBMIT_SITE and (new_score - ex_score) > -RELIABILITY_TIER_GAP:
                set_fields["deal_info.last_seen_at"] = now
        else:
            has_numeric_dp = (
                isinstance(deal_info.get("deal_price"), (int, float))
                and not isinstance(deal_info.get("deal_price"), bool)
                and float(deal_info["deal_price"]) > 0
            )
            deal_info["updated_at"] = now
            deal_info["last_seen_at"] = now
            deal_info["expired_at"] = None
            deal_info["need_reformat"] = has_numeric_dp
            deal_info["format_status"] = "pending" if has_numeric_dp else "skipped"
            deal_info["format_info"] = None
            deal_info["format_deal_price"] = None
            deal_info["format_retry_count"] = 0
            deal_info["format_error"] = ""
            for dk, dv in deal_info.items():
                set_fields[f"deal_info.{dk}"] = dv

            new_site = str(deal_info.get("source_site") or "").strip()
            new_item_id = str(deal_info.get("source_item_id") or "").strip()
            ex_site = str(ex_di.get("source_site") or "").strip()
            ex_is_active = bool(ex_di.get("is_deal_tip") is True)
            is_new_deal_takeover = bool(
                new_site and new_item_id and (not ex_is_active or (ex_site, ex_item_id) != (new_site, new_item_id))
            )
            if is_new_deal_takeover:
                started_entry: Dict[str, Any] = {
                    "source_site": new_site,
                    "source_item_id": new_item_id,
                    "started_at": now,
                }
                if ex_is_active and ex_site and ex_item_id:
                    started_entry["replaces_site"] = ex_site
                    started_entry["replaces_item_id"] = ex_item_id
                    if ex_dp is not None:
                        started_entry["replaces_price"] = ex_dp
                    replaced_deals.append({
                        "old_site": ex_site,
                        "old_item_id": ex_item_id,
                        "new_site": new_site,
                        "new_item_id": new_item_id,
                        "ended_at": now,
                    })
                started_deals.append(started_entry)
                ex_stats = (ex_record or {}).get("user_stats")
                if isinstance(ex_stats, dict) and ("buyable" in ex_stats or "unbuyable" in ex_stats):
                    set_fields["user_stats.buyable"] = 0
                    set_fields["user_stats.unbuyable"] = 0
                    new_stats_score = compute_user_stats_score({**ex_stats, "buyable": 0, "unbuyable": 0})
                    if new_stats_score > 0:
                        set_fields["user_stats_score"] = new_stats_score
                    elif "user_stats_score" in (ex_record or {}):
                        unset_fields["user_stats_score"] = ""

        update_spec: Dict[str, Any] = {
            "$set": set_fields,
            "$unset": unset_fields,
            "$setOnInsert": {
                "created_at": now,
                "source": "deal_pool",
            },
            "$inc": {
                "deal_info.total_seen_count": total_seen_inc,
                "deal_info.tip_hit_count": len(docs_for_item),
            },
        }
        add_to_set: Dict[str, Any] = {}
        if all_sites:
            add_to_set["deal_info.resonance_sites"] = {"$each": all_sites}
        if all_channels:
            add_to_set["deal_info.resonance_channels"] = {"$each": all_channels}
        if add_to_set:
            update_spec["$addToSet"] = add_to_set

        ops.append(UpdateOne({"platform": plat, "product_id": pid}, update_spec, upsert=True))

    res = formal_col.bulk_write(ops, ordered=False)

    return {
        "upserted": res.upserted_count,
        "modified": res.modified_count,
        "matched": res.matched_count,
        "protected_high_score": protected_high_score,
        "total_ops": len(ops),
        "started_deals": started_deals,
        "replaced_deals": replaced_deals,
    }


class ProductRepository(BaseRepository):
    COLLECTION_NAME = "products"
    _MAX_COST_PERFORMANCE_CANDIDATES = 2000

    def _init_indexes(self):
        try:
            self.col.create_index([("platform", 1), ("product_id", 1)], unique=True, background=True)
            self.col.create_index("goods_sign", background=True)
            self.col.create_index([("updated_at", -1)], background=True)
            self.col.create_index([("platform", 1), ("updated_at", -1)], background=True)
            # 价格正/反序共用同一索引；全站与单平台查询分别保留排序前缀。
            self.col.create_index([("activity_price", 1)], background=True)
            self.col.create_index([("platform", 1), ("activity_price", 1)], background=True)
            self.col.create_index([("saved_price", -1), ("updated_at", -1)], background=True)
            self.col.create_index([("platform", 1), ("saved_price", -1), ("updated_at", -1)], background=True)
            self.col.create_index([("user_stats_score", -1), ("updated_at", -1)], background=True)
            self.col.create_index([("platform", 1), ("user_stats_score", -1), ("updated_at", -1)], background=True)
            return True
        except Exception as e:
            logger.warning(
                "❌ 【数据库索引告警】创建商品集合索引时发生异常 | 集合[products] 异常<%s> 排查方向<请检查MongoDB连接状态或products集合(platform+product_id)唯一索引冲突>",
                format_exc_summary(e),
            )
            return False

    _platform = staticmethod(normalize_platform)
    _SUMMARY_PROJECTION = {
        "_id": 0,
        **dict.fromkeys((
            "platform", "product_id", "goods_id", "goods_sign", "name", "brand",
            "category", "activity_price", "price", "original_price", "saved_price",
            "coupon_amount", "has_coupon", "commission_rate", "commission_amount",
            "sales_tip", "image_url", "mall_name", "updated_at", "product_url", "coupon_url",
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
    }
    _COST_PERFORMANCE_PROJECTION = {
        **_SUMMARY_PROJECTION,
        "deal_info.raw_tip_title": 1,
        "deal_info.clean_title": 1,
    }

    @staticmethod
    def _displayable_content_filter() -> Dict[str, Any]:
        """在 Mongo 分页前排除身份裸记录；数值字符串等旧金额仍可展示，真 0 有效。"""
        return {
            "name": {"$regex": r"\S"},
            "$expr": {
                "$let": {
                    "vars": {
                        "display_price": {
                            "$convert": {
                                "input": {"$ifNull": ["$activity_price", "$price"]},
                                "to": "double", "onError": None, "onNull": None,
                            },
                        },
                    },
                    "in": {"$and": [
                        # 查询级 $type 会匹配字符串数组，表达式级类型才保证 name 是标量。
                        {"$eq": [{"$type": "$name"}, "string"]},
                        {"$in": [
                            {"$type": {"$ifNull": ["$activity_price", "$price"]}},
                            ["double", "int", "long", "decimal", "string"],
                        ]},
                        {"$gte": ["$$display_price", 0]},
                        {"$lt": ["$$display_price", float("inf")]},
                    ]},
                },
            },
        }

    @classmethod
    def _boom_content_filter(cls) -> Dict[str, Any]:
        """爆单推广与类目聚合仅读取已入库的榜单商品或已清洗线报商品，排除搜索/详情散查裸记录与已软下架商品。"""
        content_filter = deepcopy(cls._displayable_content_filter())
        content_filter["is_off_promotion"] = {"$ne": True}
        content_filter["superseded_by"] = {"$exists": False}
        content_filter["$or"] = [
            {"channel_type": {"$exists": True, "$ne": None}},
            {"deal_info.is_deal_tip": True},
            {"is_user_collected": True},
        ]
        content_filter["$expr"]["$let"]["in"]["$and"].append({
            "$or": [
                {"$in": [{"$type": "$channel_type"}, ["int", "long"]]},
                {"$eq": ["$deal_info.is_deal_tip", True]},
                {"$eq": ["$is_user_collected", True]},
            ]
        })
        return content_filter

    @staticmethod
    def _first_present(data: Dict[str, Any], *keys, default=None):
        """缺失/None 才回退；0、False、空集合是已知值。"""
        for key in keys:
            if key in data and data[key] is not None:
                return data[key]
        return default

    _real_goods_id = staticmethod(clean_product_id)

    @classmethod
    def _identity(cls, item: Dict[str, Any]) -> Tuple[str, str, str]:
        return resolve_item_identity(item)

    @staticmethod
    def _identity_filter(platform: str, goods_id: str, goods_sign: str) -> Dict[str, Any]:
        if goods_id and goods_sign and goods_id != goods_sign:
            return {"platform": platform, "$or": [{"product_id": goods_id}, {"goods_sign": goods_sign}]}
        target = goods_id or goods_sign
        return {"platform": platform, "$or": [{"product_id": target}, {"goods_sign": target}]}

    @classmethod
    def _identity_update(cls, platform: str, goods_id: str, goods_sign: str):
        update_set = {"platform": platform}
        insert_set = {}
        if goods_id:
            update_set["product_id"] = goods_id
        elif goods_sign:
            insert_set["product_id"] = goods_sign

        if goods_sign:
            if platform == "jd" and (is_jd_image_key(goods_sign) or not is_encrypted_jd_item_id(goods_sign)):
                insert_set["goods_sign"] = goods_sign
            else:
                update_set["goods_sign"] = goods_sign
        elif platform != "pdd" and goods_id:
            insert_set["goods_sign"] = goods_id

        return update_set, insert_set

    def _is_meili_searchable(self) -> bool:
        """仅在具备真实持久化集合且 Meilisearch 处于健康状态时启用全文检索；单元测试内存集合默认保留本地管道断言。"""
        if getattr(self, "_force_meili_enabled", None) is True:
            return True
        if getattr(self, "_force_meili_enabled", None) is False:
            return False
        col = getattr(self, "col", None)
        if col is None or type(col).__name__ != "Collection":
            return False
        return is_meili_available()

    @staticmethod
    def _amount_float(value: Any) -> float:
        """兼容既有数值、数值字符串及 BSON Decimal128 金额。"""
        return float(value.to_decimal() if isinstance(value, Decimal128) else value)

    @classmethod
    def _calc_commission(cls, activity_price: float, raw_commission: Any) -> Tuple[float, float]:
        """只计算已知佣金，不为缺失值或真实 0 佣金虚构补贴。"""
        act_price = cls._amount_float(activity_price if activity_price is not None else 0.0)
        commission_amount = round(cls._amount_float(raw_commission if raw_commission is not None else 0.0), 2)
        commission_rate = round((commission_amount / act_price) * 100, 1) if act_price > 0 else 0.0
        return commission_rate, commission_amount

    def _build_product_update(self, item: Dict[str, Any], *, detail: bool, channel_type=None):
        """摘要与详情共用金额/身份映射；只更新本次实际提供的字段。"""
        platform, goods_id, goods_sign = self._identity(item)
        if not goods_id and not goods_sign:
            return None
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        update_set, insert_set = self._identity_update(platform, goods_id, goods_sign)
        insert_set["created_at"] = now

        # 标准 DTO 与原始清洗字典共用同一存储布局，金额单位仍为元。
        price = self._first_present(item, "activity_price", "price", "min_group_price_yuan")
        original_price = self._first_present(item, "original_price")
        if price is not None:
            update_set["activity_price"] = float(price)
            if original_price is None:
                insert_set["price"] = float(price)
                insert_set["original_price"] = float(price)
        if original_price is not None:
            update_set["price"] = float(original_price)
            update_set["original_price"] = float(original_price)

        coupon = self._first_present(item, "coupon_amount", "saved_price", "coupon_discount_yuan")
        if coupon is not None:
            update_set["saved_price"] = float(coupon)
            update_set["coupon_amount"] = float(coupon)
            update_set["has_coupon"] = bool(item["has_coupon"]) if item.get("has_coupon") is not None else float(coupon) > 0
        elif item.get("has_coupon") is not None:
            update_set["has_coupon"] = bool(item["has_coupon"])

        commission = self._first_present(item, "commission_amount", "estimated_commission_yuan")
        raw_rate = item.get("commission_rate")
        effective_price = update_set.get("activity_price")
        if effective_price is None and "price" in update_set:
            effective_price = update_set.get("price")

        comm_amt = float(commission) if commission is not None else None
        comm_rate = float(raw_rate) if raw_rate is not None else None

        if comm_amt is not None and comm_amt > 0:
            update_set["commission_amount"] = comm_amt
            if comm_rate is not None:
                update_set["commission_rate"] = comm_rate
            elif effective_price and effective_price > 0:
                update_set["commission_rate"] = round(comm_amt / effective_price * 100.0, 2)
        elif comm_rate is not None and comm_rate > 0:
            update_set["commission_rate"] = comm_rate
            if effective_price and effective_price > 0:
                update_set["commission_amount"] = round(effective_price * comm_rate / 100.0, 2)
        else:
            if comm_amt is not None:
                update_set["commission_amount"] = comm_amt
            if comm_rate is not None:
                update_set["commission_rate"] = comm_rate

        text_fields = {
            "name": ("name", "goods_name"),
            "sales_tip": ("sales_tip",),
            "image_url": ("image_url", "goods_image_url", "goods_thumbnail_url"),
            "brand": ("brand_name", "brand"),
            "category": ("category_name", "category"),
            "mall_name": ("mall_name",),
        }
        for target, aliases in text_fields.items():
            value = next((item[key] for key in aliases if key in item and item[key] is not None and str(item[key]).strip()), None)
            if value is not None:
                text_val = str(value).strip() if target == "image_url" else str(value)
                if target == "image_url" and text_val.startswith("//"):
                    text_val = "https:" + text_val
                update_set[target] = text_val

        # 供应商摘要也可带可信物料链接，但不是完整详情，不推进详情来源时钟。
        # 对于京东加密 ID，统一规范化为 https://jingfen.jd.com/detail/{encrypted_id}.html；榜单摘要仅在首次插入时写入，避免覆盖详情页已解析出的长物料链接。
        product_url = item.get("product_url")
        if isinstance(product_url, str) and product_url.strip():
            clean_url = product_url.strip()
            target_id = goods_sign or goods_id
            if platform == "jd":
                clean_url = normalize_jd_material_url(clean_url, target_id) or clean_url
                if (
                    not detail
                    and target_id
                    and not target_id.isdigit()
                    and not is_jd_image_key(target_id)
                    and clean_url == f"https://jingfen.jd.com/detail/{target_id}.html"
                ):
                    insert_set["product_url"] = clean_url
                else:
                    update_set["product_url"] = clean_url
            else:
                update_set["product_url"] = clean_url

        coupon_url = item.get("coupon_url")
        if isinstance(coupon_url, str) and coupon_url.strip():
            update_set["coupon_url"] = coupon_url.strip()

        update_set["updated_at"] = now
        update_set["is_off_promotion"] = False
        if item.get("source") is not None:
            update_set["source"] = item["source"]
        elif not detail:
            insert_set["source"] = f"{platform}_recommend_stream"
        if not detail and isinstance(channel_type, int) and not isinstance(channel_type, bool):
            update_set["channel_type"] = channel_type

        if detail:
            detail_updated_at = item.get("detail_updated_at")
            if not isinstance(detail_updated_at, datetime.datetime):
                detail_updated_at = datetime.datetime.now(datetime.timezone.utc)
            elif detail_updated_at.tzinfo is None:
                # 与 Mongo 默认解码一致：该字段的 naive datetime 契约是 UTC。
                detail_updated_at = detail_updated_at.replace(tzinfo=datetime.timezone.utc)
            update_set["detail_updated_at"] = detail_updated_at.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            for key in (
                "desc", "carousel_images", "specs", "detail_tags",
                "unified_tags", "service_guarantees", "shop_ratings", "coupon_info", "search_id",
            ):
                if key in item and item[key] is not None:
                    if key == "carousel_images" and isinstance(item[key], list):
                        cleaned_carousel = []
                        for img_item in item[key]:
                            if not isinstance(img_item, str) or not img_item.strip():
                                continue
                            u = img_item.strip()
                            if u.startswith("//"):
                                u = "https:" + u
                            if u not in cleaned_carousel:
                                cleaned_carousel.append(u)
                        if cleaned_carousel:
                            update_set["carousel_images"] = cleaned_carousel
                        else:
                            insert_set["carousel_images"] = []
                    else:
                        update_set[key] = deepcopy(item[key])
        return self._identity_filter(platform, goods_id, goods_sign), {"$set": update_set, "$setOnInsert": insert_set}

    def rank_boom_products_by_cost_performance(
        self,
        platform: str = "all",
        category: Optional[str] = None,
        keyword: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        查询爆单库候选商品并委托 `services.boom_search` 执行可靠优先与性价比分组排序。
        """
        return rank_boom_cost_performance(
            self.col,
            platform=platform,
            category=category,
            keyword=keyword,
            projection=self._COST_PERFORMANCE_PROJECTION,
            boom_filter=self._boom_content_filter(),
            max_candidates=self._MAX_COST_PERFORMANCE_CANDIDATES,
            normalize_summary=self._normalize_doc_summary,
            search_fn=search_products,
            meili_enabled=self._is_meili_searchable(),
            now_ts=time.time(),
            logger=logger,
        )

    def query_boom_products(
        self,
        platform: str = "all",
        category: Optional[str] = None,
        keyword: Optional[str] = None,
        sort_by: str = "score",
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """
        分页查询爆单库商品（统一委托 `services.boom_search` 执行可靠优先分级、性价比排序与默认游标分页）。
        """
        page = max(1, min(50, int(page or 1)))
        page_size = max(1, min(50, int(page_size or 20)))
        try:
            return query_boom_products_page(
                self.col,
                platform=platform,
                category=category,
                keyword=keyword,
                sort_by=sort_by,
                page=page,
                page_size=page_size,
                summary_projection=self._SUMMARY_PROJECTION,
                cost_perf_projection=self._COST_PERFORMANCE_PROJECTION,
                boom_filter=self._boom_content_filter(),
                max_cost_perf_candidates=self._MAX_COST_PERFORMANCE_CANDIDATES,
                normalize_summary=self._normalize_doc_summary,
                search_fn=search_products,
                meili_enabled=self._is_meili_searchable(),
                now_ts=time.time(),
                logger=logger,
            )
        except Exception as e:
            logger.error(
                "❌ 【爆品库查询失败】分页查询本地爆单商品列表时发生数据库异常 | 平台[%s] 分类[%s] 关键词[%s] 排序[%s] 页码[%d] 异常<%s> 排查方向<请检查MongoDB连接状态、查询超时(2000ms)或正则表达式性能>",
                self._platform(platform) if platform else "all",
                category or "全部",
                keyword or "-",
                sort_by,
                page,
                format_exc_summary(e),
            )
            return {
                "status": "error",
                "error_msg": str(e),
                "total_count": 0,
                "page": page,
                "page_size": page_size,
                "has_more": False,
                "data": [],
            }

    def _normalize_doc_summary(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        """列表与详情共用的公共字段视图，保留金额 0 和字符串身份别名。"""
        from adapters import platform_name

        platform, goods_id, goods_sign = self._identity(doc)
        deal_info = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
        deal_source = str(doc.get("deal_source") or deal_info.get("source_site") or "").strip()
        deal_source_name = str(
            doc.get("deal_source_name")
            or deal_info.get("source_site_name")
            or get_source_site_name(deal_source)
        ).strip()
        activity_price = self._amount_float(self._first_present(doc, "activity_price", "price", default=0.0))
        original_price = self._amount_float(self._first_present(doc, "original_price", default=activity_price))
        saved_price = self._amount_float(self._first_present(doc, "saved_price", "coupon_amount", default=max(0.0, round(original_price - activity_price, 2))))
        coupon_amount = max(0.0, self._amount_float(self._first_present(doc, "coupon_amount", "saved_price", default=0.0)))
        if coupon_amount > 0 and original_price <= activity_price:
            original_price = round(activity_price + coupon_amount, 2)
        elif original_price < activity_price:
            original_price = activity_price
        commission_rate, commission_amount = self._calc_commission(activity_price, doc.get("commission_amount"))
        if doc.get("commission_rate") is not None:
            commission_rate = self._amount_float(doc["commission_rate"])
        updated_at_dt = doc.get("updated_at")
        updated_at_str = updated_at_dt.strftime("%Y-%m-%d %H:%M") if hasattr(updated_at_dt, "strftime") else str(updated_at_dt or "")
        raw_doc_img = doc.get("image_url")
        clean_doc_img = str(raw_doc_img).strip() if isinstance(raw_doc_img, str) else ""
        if clean_doc_img.startswith("//"):
            clean_doc_img = "https:" + clean_doc_img
        is_active_deal = bool(deal_info.get("is_deal_tip") is True)
        deal_highlight = self._resolve_card_highlight(
            doc,
            is_active_deal=is_active_deal,
            activity_price=activity_price if activity_price > 0 else None,
        )
        deal_publish_time = self._format_deal_datetime(get_deal_publish_ts(deal_info)) if is_active_deal else ""
        raw_stats_score = doc.get("user_stats_score")
        stats_score = (
            round(float(raw_stats_score), 4)
            if isinstance(raw_stats_score, (int, float))
            and not isinstance(raw_stats_score, bool)
            and math.isfinite(float(raw_stats_score))
            and float(raw_stats_score) > 0
            else 0.0
        )
        summary_payload: Dict[str, Any] = {
            "platform": platform,
            "platform_name": platform_name(platform),
            "product_id": goods_id or goods_sign,
            "goods_id": goods_id,
            "goods_sign": goods_sign,
            "deal_source": deal_source,
            "deal_source_name": deal_source_name,
            "is_deal_tip": is_active_deal,
            "is_reliable": is_product_reliable(doc),
            "deal_highlight": deal_highlight,
            "deal_publish_time": deal_publish_time,
            "name": doc.get("name", "未命名商品"),
            "brand": doc.get("brand") or "",
            "category": doc.get("category") or "",
            "price": round(activity_price, 2),
            "original_price": round(original_price, 2),
            "saved_price": round(saved_price, 2),
            "coupon_amount": round(coupon_amount, 2),
            "has_coupon": coupon_amount > 0,
            "commission_rate": commission_rate,
            "commission_amount": commission_amount,
            "sales_tip": str(self._first_present(doc, "sales_tip", default="0")),
            "image_url": clean_doc_img,
            "product_url": doc.get("product_url") or "",
            "coupon_url": str(doc.get("coupon_url") or "").strip(),
            "mall_name": doc.get("mall_name") or "",
            "updated_at": updated_at_str,
            "user_stats_score": stats_score,
        }
        if platform == "pdd":
            resolved_super_rp = (
                doc["has_super_rp"]
                if isinstance(doc.get("has_super_rp"), bool)
                else resolve_pdd_super_rp_flag(doc.get("default_promotion"))
            )
            if resolved_super_rp is not None:
                summary_payload["has_super_rp"] = resolved_super_rp
        card_deal_price = resolve_reliable_card_deal_price(
            doc,
            official_price=activity_price if activity_price > 0 else None,
        )
        if card_deal_price is not None:
            summary_payload["display_price"] = card_deal_price
        return enrich_product_summary_value(summary_payload)

    @classmethod
    def _positive_finite_float(cls, raw_val: Any) -> Optional[float]:
        if raw_val is None or isinstance(raw_val, bool):
            return None
        try:
            val = cls._amount_float(raw_val)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(val) or val <= 0:
            return None
        return float(val)

    @classmethod
    def _extract_format_info_highlight(
        cls,
        fmt_obj: Any,
        *,
        format_status: Any = None,
        need_reformat: bool = False,
        current_price: Any = None,
        format_price: Any = None,
        current_name: Any = None,
        format_name: Any = None,
    ) -> str:
        """从结构化清洗结果（单对象或 SKU 映射）中提取未过期的 card_highlight。"""
        if need_reformat is True:
            return ""
        if format_status is not None and format_status != "success":
            return ""
        if (
            isinstance(format_name, str)
            and format_name.strip()
            and isinstance(current_name, str)
            and current_name.strip()
            and current_name.strip() != format_name.strip()
        ):
            return ""
        cur_p = cls._positive_finite_float(current_price)
        fmt_p = cls._positive_finite_float(format_price)
        if cur_p is not None and fmt_p is not None and abs(cur_p - fmt_p) > 0.01:
            return ""
        if not isinstance(fmt_obj, dict) or not fmt_obj:
            return ""

        if "card_highlight" in fmt_obj or "pricing_basis" in fmt_obj:
            sku_p = cls._positive_finite_float(fmt_obj.get("price"))
            if cur_p is not None and sku_p is not None and abs(cur_p - sku_p) > 0.01:
                return ""
            return cls._clean_highlight_text(fmt_obj.get("card_highlight"))

        first_fallback = ""
        for sku_dict in fmt_obj.values():
            if not isinstance(sku_dict, dict):
                continue
            hl = cls._clean_highlight_text(sku_dict.get("card_highlight"))
            if not hl:
                continue
            sku_p = cls._positive_finite_float(sku_dict.get("price"))
            if cur_p is not None and sku_p is not None:
                if abs(cur_p - sku_p) <= 0.01:
                    return hl
            elif not first_fallback:
                first_fallback = hl
        return first_fallback

    @staticmethod
    def _clean_highlight_text(raw_val: Any) -> str:
        return raw_val.strip() if isinstance(raw_val, str) else ""

    @classmethod
    def _resolve_deal_highlight(cls, deal_info: Any) -> str:
        """提取线报高光：优先采用线报规范清洗 `deal_info.format_info.card_highlight`，缺失/空或过期时回退至线报初审 `deal_info.card_highlight`。"""
        if not isinstance(deal_info, dict):
            return ""
        fmt_hl = cls._extract_format_info_highlight(
            deal_info.get("format_info"),
            format_status=deal_info.get("format_status"),
            need_reformat=(deal_info.get("need_reformat") is True),
            current_price=deal_info.get("deal_price"),
            format_price=deal_info.get("format_deal_price"),
        )
        if fmt_hl:
            return fmt_hl
        return cls._clean_highlight_text(deal_info.get("card_highlight"))

    @classmethod
    def _resolve_card_highlight(
        cls,
        doc: Dict[str, Any],
        *,
        is_active_deal: bool,
        activity_price: Optional[float] = None,
    ) -> str:
        """统一卡片亮点优先级：活跃线报优先 `deal_info.format_info.card_highlight` -> `deal_info.card_highlight`，否则读取官方 `format_info` 亮点。"""
        if is_active_deal:
            deal_info = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
            deal_hl = cls._resolve_deal_highlight(deal_info)
            if deal_hl:
                return deal_hl
            if cls._positive_finite_float(deal_info.get("deal_price")) is not None:
                return ""
        return cls._extract_format_info_highlight(
            doc.get("format_info"),
            format_status=doc.get("format_status"),
            need_reformat=(doc.get("need_reformat") is True),
            current_price=activity_price,
            format_price=doc.get("format_activity_price"),
            current_name=doc.get("name"),
            format_name=doc.get("format_name"),
        )

    @staticmethod
    def _format_deal_datetime(raw_val: Any) -> str:
        """统一将线报时间字段格式化为北京时间 `YYYY-MM-DD HH:MM`，无效值返回空串。"""
        return format_timestamp_cn(raw_val)

    @classmethod
    def _extract_deal_tip(cls, doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """提取公开可展示的线报详情视图，严格过滤内部评分与爬虫源字段；非线报商品返回 None。

        秉持以用户体验为中心与信息可见原则：只要该商品记录中存在实质性的线报详情
        （如购买教程、线报话术、券口令/链接、实付到手价等），无论是否已超 72 小时从严选榜单摘标，
        在商品详情页均完整透出供用户参考，并通过 is_deal_tip 与 publish_time（源自 publish_ts）明确区分时效状态。
        """
        deal_info = doc.get("deal_info")
        if not isinstance(deal_info, dict):
            return None

        publish_time = cls._format_deal_datetime(get_deal_publish_ts(deal_info))

        deal_price: Optional[float] = None
        raw_dp = deal_info.get("deal_price")
        if raw_dp is not None and not isinstance(raw_dp, bool):
            try:
                dp_val = cls._amount_float(raw_dp)
                if math.isfinite(dp_val) and dp_val > 0:
                    deal_price = round(dp_val, 2)
            except (TypeError, ValueError, OverflowError):
                deal_price = None

        price_logic = str(deal_info.get("price_logic") or "").strip()

        coupon_links: List[Dict[str, Any]] = []
        raw_coupons = deal_info.get("coupon_links")
        if isinstance(raw_coupons, list):
            for entry in raw_coupons:
                if not isinstance(entry, dict):
                    continue
                url = str(entry.get("url") or "").strip()
                if url and not url.startswith(("http://", "https://")):
                    url = ""
                token = str(entry.get("token") or "").strip()
                if not url and not token:
                    continue
                raw_lbl = str(entry.get("label") or "").strip()
                raw_lbl = re.sub(r"^(?:先领|点击领取|领取|领券|优惠券)\s*[:：]\s*", "", raw_lbl).strip()
                raw_lbl = re.sub(r"^(?:先领|点击领取)(?=.{2,})", "", raw_lbl).strip()
                lbl = "优惠券" if (not raw_lbl or raw_lbl in ("领券", "领", "券")) else raw_lbl
                coupon_links.append({
                    "label": lbl,
                    "url": url,
                    "token": token,
                    "platform": cls._platform(entry.get("platform")) if entry.get("platform") else "",
                })

        tutorial_steps: List[str] = []
        raw_steps = deal_info.get("tutorial_steps")
        if isinstance(raw_steps, list):
            for step in raw_steps:
                text = str(step or "").strip()
                if text:
                    tutorial_steps.append(text)
        if not tutorial_steps and isinstance(deal_info.get("tutorial_text"), str):
            for line in deal_info["tutorial_text"].splitlines():
                text = line.strip()
                if text:
                    tutorial_steps.append(text)

        original_copywriting = str(deal_info.get("original_copywriting") or "").strip()

        share_images: List[str] = []
        raw_imgs = deal_info.get("user_share_images")
        if isinstance(raw_imgs, list):
            for img in raw_imgs:
                u = str(img or "").strip()
                if u.startswith("//"):
                    u = "https:" + u
                if u.startswith(("http://", "https://", "/api/deals/image/")) and u not in share_images:
                    share_images.append(u)

        card_highlight = cls._resolve_deal_highlight(deal_info)
        if not (
            deal_price is not None
            or price_logic
            or card_highlight
            or coupon_links
            or tutorial_steps
            or original_copywriting
            or share_images
        ):
            return None

        raw_price_rel = deal_info.get("price_is_reliable")
        price_is_reliable = raw_price_rel if isinstance(raw_price_rel, bool) else None
        price_reliability_reason = (
            str(deal_info.get("price_reliability_reason") or "").strip()
            if price_is_reliable is not None
            else ""
        )

        return {
            "is_deal_tip": bool(deal_info.get("is_deal_tip")),
            "publish_time": publish_time,
            "deal_price": deal_price,
            "price_logic": price_logic,
            "card_highlight": card_highlight,
            "coupon_links": coupon_links,
            "tutorial_steps": tutorial_steps,
            "original_copywriting": original_copywriting,
            "share_images": share_images,
            "reliability_score": resolve_reliability_score(
                deal_info.get("reliability_score"),
                default=DEFAULT_NORMAL_RELIABILITY_SCORE,
            ),
            "price_is_reliable": price_is_reliable,
            "price_reliability_reason": price_reliability_reason,
        }

    def _normalize_doc(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        """返回存储的真实详情；未知商业字段保持空，不捏造优惠券/承诺/评分。"""
        result = self._normalize_doc_summary(doc)
        gallery = doc.get("carousel_images")
        clean_gallery: List[str] = []
        if isinstance(gallery, list):
            for raw_u in gallery:
                if not isinstance(raw_u, str):
                    continue
                u = raw_u.strip()
                if u.startswith("//"):
                    u = "https:" + u
                if u.startswith(("http://", "https://")):
                    clean_gallery.append(u)
        main_img = result["image_url"]
        if not clean_gallery and isinstance(main_img, str) and main_img.startswith(("http://", "https://")):
            clean_gallery = [main_img]
        clean_tags = normalize_detail_tags(doc.get("detail_tags") or [])
        result.update({
            "desc": doc.get("desc") or "",
            "brand_name": result["brand"],
            "category_name": result["category"],
            "carousel_images": list(dict.fromkeys(clean_gallery)),
            "product_url": doc.get("product_url") or "",
            "detail_tags": clean_tags,
            "unified_tags": deepcopy(doc.get("unified_tags") or []),
            "service_guarantees": deepcopy(doc.get("service_guarantees") or []),
            "shop_ratings": deepcopy(doc.get("shop_ratings") or {}),
            "specs": deepcopy(doc.get("specs") or []),
            "coupon_info": deepcopy(doc.get("coupon_info") or {}),
            "search_id": doc.get("search_id") or "",
            "deal_tip": self._extract_deal_tip(doc),
            # 不把摘要 updated_at 冒充详情抓取时间；服务层负责过期决策。
            "detail_updated_at": doc.get("detail_updated_at"),
            "is_off_promotion": doc.get("is_off_promotion", False),
            "off_promotion_at": doc.get("off_promotion_at"),
            "superseded_by": doc.get("superseded_by"),
            "off_promotion_reason": doc.get("off_promotion_reason"),
        })
        return result

    def get_product_detail(
        self, goods_id_or_sign: str, platform: str = "pdd", key_type: Optional[str] = None,
        *, strict: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """按平台隔离查询；strict=True 传播数据库故障，避免后台误判缺失后请求平台。"""
        key = str(goods_id_or_sign).strip() if goods_id_or_sign is not None else ""
        if not key:
            return None
        query: Dict[str, Any] = {"platform": self._platform(platform)}
        if key_type in ("goods_id", "product_id", "id"):
            real_id = self._real_goods_id(key)
            if not real_id:
                return None
            query["product_id"] = real_id
        elif key_type in ("goods_sign", "sign"):
            query["goods_sign"] = key
        elif key_type is None:
            conds = [{"goods_sign": key}]
            if self._real_goods_id(key):
                conds.insert(0, {"product_id": key})
            query["$or"] = conds
        else:
            raise ValueError(f"不支持的商品查询键类型: {key_type}")
        try:
            doc = self.col.find_one({"$and": [query, self._displayable_content_filter()]})
            if doc:
                return self._normalize_doc(doc)
        except Exception as e:
            logger.warning(
                "❌ 【商品缓存读取异常】从本地数据库反查商品详情时发生异常 | 平台[%s] 商品[%s] 键类型[%s] 严格模式[%s] 异常<%s> 排查方向<请检查MongoDB连接状态或products集合索引>",
                self._platform(platform), key, key_type or "auto", strict, format_exc_summary(e),
            )
            if strict:
                raise
        return None

    def get_product_identity(self, goods_sign: str, platform: str = "pdd") -> Optional[Dict[str, Any]]:
        """按同平台 Sign 反查可信身份，不要求该记录已有可展示商品内容。"""
        sign = str(goods_sign or "").strip()
        if not sign:
            return None
        try:
            return self.col.find_one(
                {
                    "platform": self._platform(platform),
                    "goods_sign": sign,
                    "superseded_by": {"$exists": False},
                },
                {"_id": 0, "platform": 1, "product_id": 1, "goods_id": 1, "goods_sign": 1},
            )
        except Exception as e:
            logger.warning(
                "❌ 【商品身份反查异常】从本地数据库按Sign反查商品ID时发生异常 | 平台[%s] Sign[%s] 异常<%s> 排查方向<请检查MongoDB连接状态或goods_sign索引>",
                self._platform(platform), sign, format_exc_summary(e),
            )
            return None

    def get_deal_tip_view(self, product_id: str, platform: str = "pdd") -> Tuple[str, Optional[Dict[str, Any]]]:
        """按正式表主键只读线报视图，供详情接口返回前做权威覆盖。

        只投影 deal_info，不读整条详情，也不做任何写入。
        返回 (state, deal_tip)：
          - state="ok"      文档存在，deal_tip 为当前权威视图（可能为 None，表示该商品暂无线报）；
          - state="missing" 正式表没有该主键（例如仅存在于上游的临时商品），调用方不得改写 payload；
          - state="error"   查询异常，调用方保持原 payload 不变，避免把可用线报误删。
        """
        key = self._real_goods_id(str(product_id or "").strip())
        if not key:
            return "missing", None
        try:
            # 必须保留 _id：商品没有 deal_info 时投影结果会是空字典，不能用真值判断文档是否存在
            doc = self.col.find_one(
                {"platform": self._platform(platform), "product_id": key},
                {"deal_info": 1},
            )
        except Exception as e:
            logger.warning(
                "❌ 【线报视图读取异常】按商品主键读取线报视图失败，本次详情保持原样 | 平台[%s] 商品[%s] 异常<%s> 排查方向<请检查MongoDB连接状态或products集合索引>",
                self._platform(platform), key, format_exc_summary(e),
            )
            return "error", None
        if doc is None:
            return "missing", None
        return "ok", self._extract_deal_tip(doc)

    def get_known_coupon_overlays(self, platform: str, keys: List[Any]) -> Dict[str, Dict[str, Any]]:
        """批量读取本地库中已探明的优惠券与券后价快照，防止无券榜单轮询把已知优惠券抹零。"""
        plat = self._platform(platform)
        clean_keys = list(dict.fromkeys(
            str(k).strip() for k in (keys or ())
            if k is not None and str(k).strip() and str(k).strip() not in ("0", "None")
        ))
        if not clean_keys:
            return {}
        try:
            cursor = self.col.find(
                {
                    "platform": plat,
                    "$or": [
                        {"product_id": {"$in": clean_keys}},
                        {"goods_sign": {"$in": clean_keys}},
                    ],
                },
                {
                    "_id": 0,
                    "product_id": 1,
                    "goods_id": 1,
                    "goods_sign": 1,
                    "activity_price": 1,
                    "price": 1,
                    "original_price": 1,
                    "coupon_amount": 1,
                    "saved_price": 1,
                    "coupon_url": 1,
                },
            )
            overlays: Dict[str, Dict[str, Any]] = {}
            for doc in cursor:
                if not isinstance(doc, dict):
                    continue
                c_url = str(doc.get("coupon_url") or "").strip()
                c_amt = max(0.0, self._amount_float(self._first_present(doc, "coupon_amount", "saved_price", default=0.0)))
                if not c_url and c_amt <= 0:
                    continue
                act_p = max(0.0, self._amount_float(self._first_present(doc, "activity_price", "price", default=0.0)))
                orig_p = max(act_p, self._amount_float(self._first_present(doc, "original_price", default=act_p)))
                if c_amt > 0 and orig_p <= act_p:
                    orig_p = round(act_p + c_amt, 2)
                entry = {
                    "activity_price": round(act_p, 2),
                    "original_price": round(orig_p, 2),
                    "coupon_amount": round(c_amt, 2),
                    "coupon_url": c_url,
                }
                for alias in (doc.get("product_id"), doc.get("goods_id"), doc.get("goods_sign")):
                    ak = str(alias or "").strip()
                    if ak:
                        overlays[ak] = entry
            return overlays
        except Exception as e:
            logger.warning(
                "❌ 【优惠券快照读取降级】批量读取已知优惠券覆盖层失败，将继续常规写入 | 平台[%s] 异常<%s>",
                plat, format_exc_summary(e),
            )
            return {}

    @classmethod
    def apply_coupon_overlay(cls, item: Dict[str, Any], overlays: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """将已知优惠券与券后价无损叠加到无券榜单摘要字典上（不覆盖入参已有优惠券）。"""
        if not isinstance(item, dict) or not overlays:
            return item
        _, gid, gsign = cls._identity(item)
        ov = overlays.get(gid) or overlays.get(gsign) or overlays.get(str(item.get("product_id") or "").strip())
        if not ov:
            return item
        out = dict(item)
        if ov.get("coupon_url") and not str(out.get("coupon_url") or "").strip():
            out["coupon_url"] = ov["coupon_url"]
        try:
            cur_coupon = float(cls._first_present(out, "coupon_amount", "saved_price", "coupon_discount_yuan", default=0.0) or 0.0)
        except (TypeError, ValueError):
            cur_coupon = 0.0
        if cur_coupon <= 0 and ov.get("coupon_amount", 0.0) > 0:
            c_amt = ov["coupon_amount"]
            out["coupon_amount"] = c_amt
            if "saved_price" in out:
                out["saved_price"] = c_amt
            out["has_coupon"] = True
            if ov.get("activity_price", 0.0) > 0:
                orig_val = max(ov.get("original_price", 0.0), round(ov["activity_price"] + c_amt, 2))
                if "activity_price" in out:
                    out["activity_price"] = ov["activity_price"]
                    out["price"] = orig_val
                else:
                    out["price"] = ov["activity_price"]
                out["original_price"] = orig_val
        return out

    def get_deal_card_overlays(self, platform: str, keys: List[Any]) -> Dict[str, Dict[str, Any]]:
        """批量读取正式表活跃线报或已结构化商品的超短亮点与发布时间快照，供首页推荐流/搜索卡片叠加展示。"""
        plat = self._platform(platform)
        clean_keys = list(dict.fromkeys(
            str(k).strip() for k in (keys or ())
            if k is not None and str(k).strip() and str(k).strip() not in ("0", "None")
        ))
        if not clean_keys:
            return {}
        try:
            cursor = self.col.find(
                {
                    "platform": plat,
                    "$or": [
                        {"product_id": {"$in": clean_keys}},
                        {"goods_sign": {"$in": clean_keys}},
                    ],
                },
                {
                    "_id": 0,
                    "product_id": 1,
                    "goods_id": 1,
                    "goods_sign": 1,
                    "name": 1,
                    "activity_price": 1,
                    "price": 1,
                    "format_status": 1,
                    "need_reformat": 1,
                    "format_activity_price": 1,
                    "format_name": 1,
                    "format_info": 1,
                    "deal_info.is_deal_tip": 1,
                    "deal_info.card_highlight": 1,
                    "deal_info.deal_price": 1,
                    "deal_info.format_deal_price": 1,
                    "deal_info.format_status": 1,
                    "deal_info.need_reformat": 1,
                    "deal_info.format_info": 1,
                    "deal_info.publish_ts": 1,
                    "deal_info.publish_time": 1,
                    "deal_info.reliability_score": 1,
                    "deal_info.price_is_reliable": 1,
                    "deal_info.official_snapshot.official_price": 1,
                    "user_stats.unbuyable": 1,
                },
            )
            overlays: Dict[str, Dict[str, Any]] = {}
            for doc in cursor:
                if not isinstance(doc, dict):
                    continue
                di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
                is_active_deal = bool(di.get("is_deal_tip") is True)
                act_p = self._amount_float(self._first_present(doc, "activity_price", "price", default=0.0))
                highlight = self._resolve_card_highlight(
                    doc,
                    is_active_deal=is_active_deal,
                    activity_price=act_p if act_p > 0 else None,
                )
                pub_time = self._format_deal_datetime(get_deal_publish_ts(di)) if is_active_deal else ""
                is_rel = is_product_reliable(doc)
                card_dp, snap_off = extract_reliable_deal_price_basis(doc)
                if not highlight and not pub_time and not is_active_deal and is_rel and card_dp is None:
                    continue
                entry = {
                    "is_deal_tip": is_active_deal,
                    "is_reliable": is_rel,
                    "deal_highlight": highlight,
                    "deal_publish_time": pub_time,
                }
                if card_dp is not None and snap_off is not None:
                    entry["card_deal_price"] = card_dp
                    entry["snapshot_official_price"] = snap_off
                for alias in (doc.get("product_id"), doc.get("goods_id"), doc.get("goods_sign")):
                    ak = str(alias or "").strip()
                    if ak:
                        overlays[ak] = entry
            return overlays
        except Exception as e:
            logger.warning(
                "⚠️ 【线报卡片快照降级】批量读取线报摘要亮点失败 | 平台[%s] 异常<%s>",
                plat, format_exc_summary(e),
            )
            return {}

    @classmethod
    def apply_deal_card_overlay(cls, item: Dict[str, Any], overlays: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """将线报/性价比超短亮点与发布时间无损叠加到商品摘要字典（不覆盖已有非空值）。"""
        if not isinstance(item, dict) or not overlays:
            return item
        _, gid, gsign = cls._identity(item)
        ov = overlays.get(gid) or overlays.get(gsign) or overlays.get(str(item.get("product_id") or "").strip())
        if not ov:
            return item
        out = dict(item)
        if ov.get("is_deal_tip") is True:
            out["is_deal_tip"] = True
        if "is_reliable" in ov:
            out["is_reliable"] = bool(ov.get("is_reliable"))
        elif out.get("is_deal_tip") is not True and "is_reliable" not in out:
            out["is_reliable"] = True
        if ov.get("deal_highlight") and not str(out.get("deal_highlight") or "").strip():
            out["deal_highlight"] = ov["deal_highlight"]
        if ov.get("deal_publish_time") and not str(out.get("deal_publish_time") or "").strip():
            out["deal_publish_time"] = ov["deal_publish_time"]
        live_price = cls._positive_finite_float(out.get("price"))
        valid_dp = validate_card_deal_price(
            ov.get("card_deal_price"),
            live_price,
            ov.get("snapshot_official_price"),
        )
        if valid_dp is not None:
            out["display_price"] = valid_dp
        return out

    @staticmethod
    def _home_values_equal(old_val: Any, new_val: Any) -> bool:
        """宽松精确比对首页摘要字段（处理 Mongo float/int/Decimal128 类型等价）。"""
        if isinstance(old_val, bool) or isinstance(new_val, bool):
            return type(old_val) is type(new_val) and old_val == new_val
        if isinstance(old_val, (int, float, Decimal128)) and isinstance(new_val, (int, float, Decimal128)):
            try:
                old_f = float(old_val.to_decimal() if isinstance(old_val, Decimal128) else old_val)
                new_f = float(new_val.to_decimal() if isinstance(new_val, Decimal128) else new_val)
                return math.isfinite(old_f) and math.isfinite(new_f) and abs(old_f - new_f) <= 1e-4
            except (TypeError, ValueError, OverflowError):
                return False
        return old_val == new_val

    @classmethod
    def _classify_home_product_update(
        cls,
        existing_doc: Optional[Dict[str, Any]],
        filter_spec: Dict[str, Any],
        update: Dict[str, Any],
        goods_id: str,
    ) -> Optional[UpdateOne]:
        """
        区分“商用字段/状态真变更”与“纯动态 goods_sign 轮换”，消除 5 分钟推荐流无效 updated_at 写风暴：
        - 新商品、身份升级、任意商用/状态字段变化、或首次补齐 goods_sign -> 完整更新（推进 updated_at）；
        - 仅动态盐 goods_sign 轮换 -> 本地静默刷新 goods_sign，不写 updated_at（0 云同步 / 0 Meili 重建）；
        - 商用字段与 goods_sign 均未变化 -> 完全跳过。
        """
        if existing_doc is None or (goods_id and str(existing_doc.get("product_id") or "").strip() != goods_id):
            return UpdateOne(filter_spec, update, upsert=True)

        update_set = update.get("$set") or {}
        for field, new_val in update_set.items():
            if field in ("updated_at", "goods_sign"):
                continue
            if field not in existing_doc or not cls._home_values_equal(existing_doc.get(field), new_val):
                return UpdateOne(filter_spec, update, upsert=True)

        new_sign = update_set.get("goods_sign")
        old_sign = existing_doc.get("goods_sign")
        filling_missing_sign = bool(new_sign and not str(old_sign or "").strip())
        if filling_missing_sign:
            return UpdateOne(filter_spec, update, upsert=True)

        if "goods_sign" in update_set and new_sign != old_sign:
            return UpdateOne(filter_spec, {"$set": {"goods_sign": new_sign}}, upsert=False)

        return None

    def upsert_home_products(
        self,
        goods_list: List[Dict[str, Any]],
        channel_type: Optional[int] = None
    ) -> int:
        """
        批量更新/插入榜单与推荐商品到 MongoDB products 集合
        保留未格式化状态，由 goods_formatter 统一抽取单价规格并纳入好价对比池
        """
        if not goods_list or not isinstance(goods_list, list):
            return 0

        effective_list = goods_list
        if channel_type is not None:
            jd_zero_keys = []
            for item in goods_list:
                if not isinstance(item, dict):
                    continue
                plat, gid, gsign = self._identity(item)
                if plat != "jd":
                    continue
                c_val = self._first_present(item, "coupon_amount", "saved_price", "coupon_discount_yuan", default=0.0)
                try:
                    has_c = float(c_val or 0.0) > 0 and bool(str(item.get("coupon_url") or "").strip())
                except (TypeError, ValueError):
                    has_c = False
                if not has_c:
                    if gid:
                        jd_zero_keys.append(gid)
                    if gsign and gsign != gid:
                        jd_zero_keys.append(gsign)
            if jd_zero_keys:
                overlays = self.get_known_coupon_overlays("jd", jd_zero_keys)
                if overlays:
                    effective_list = [
                        self.apply_coupon_overlay(it, overlays) if isinstance(it, dict) and self._identity(it)[0] == "jd" else it
                        for it in goods_list
                    ]

        pending_by_key: Dict[Tuple[str, str], Tuple[Dict[str, Any], Dict[str, Any], str, str, str]] = {}
        for item in effective_list:
            if not isinstance(item, dict):
                continue
            mapped = self._build_product_update(item, detail=False, channel_type=channel_type)
            if mapped is not None:
                filter_spec, update = mapped
                platform, goods_id, goods_sign = self._identity(item)
                if goods_id:
                    filter_spec = {"platform": platform, "product_id": goods_id}
                dedup_key = (platform, goods_id or goods_sign)
                pending_by_key[dedup_key] = (filter_spec, update, platform, goods_id, goods_sign)
        if not pending_by_key:
            return 0

        existing_by_plat_pid: Dict[Tuple[str, str], Dict[str, Any]] = {}
        existing_by_plat_sign: Dict[Tuple[str, str], Dict[str, Any]] = {}
        prequery_failed = False
        try:
            keys_by_plat: Dict[str, Dict[str, List[str]]] = {}
            proj_fields: Dict[str, int] = {"_id": 0, "platform": 1, "product_id": 1, "goods_sign": 1, "is_off_promotion": 1}
            for _filter_spec, update, plat, gid, gsign in pending_by_key.values():
                bucket = keys_by_plat.setdefault(plat, {"pids": [], "signs": []})
                if gid:
                    bucket["pids"].append(gid)
                elif gsign:
                    bucket["pids"].append(gsign)
                    bucket["signs"].append(gsign)
                for field in (update.get("$set") or {}):
                    if field != "updated_at":
                        proj_fields[field] = 1
            for plat, id_bucket in keys_by_plat.items():
                or_clauses = []
                if id_bucket["pids"]:
                    or_clauses.append({"product_id": {"$in": list(dict.fromkeys(id_bucket["pids"]))}})
                if id_bucket["signs"]:
                    or_clauses.append({"goods_sign": {"$in": list(dict.fromkeys(id_bucket["signs"]))}})
                if not or_clauses:
                    continue
                query = {"platform": plat, "$or": or_clauses} if len(or_clauses) > 1 else {"platform": plat, **or_clauses[0]}
                for doc in self.col.find(query, proj_fields):
                    if not isinstance(doc, dict):
                        continue
                    doc_plat = str(doc.get("platform") or plat)
                    doc_pid = str(doc.get("product_id") or "").strip()
                    doc_sign = str(doc.get("goods_sign") or "").strip()
                    if doc_pid:
                        existing_by_plat_pid[(doc_plat, doc_pid)] = doc
                    if doc_sign:
                        existing_by_plat_sign[(doc_plat, doc_sign)] = doc
        except Exception as e:
            prequery_failed = True
            logger.debug("【商品摘要比对预查降级】跳过无变更过滤，直写批量更新: %s", format_exc_summary(e))

        operations: List[UpdateOne] = []
        for filter_spec, update, plat, gid, gsign in pending_by_key.values():
            if prequery_failed:
                operations.append(UpdateOne(filter_spec, update, upsert=True))
                continue
            existing_doc = (
                existing_by_plat_pid.get((plat, gid))
                if gid
                else (existing_by_plat_pid.get((plat, gsign)) or existing_by_plat_sign.get((plat, gsign)))
            )
            op = self._classify_home_product_update(existing_doc, filter_spec, update, gid)
            if op is not None:
                operations.append(op)

        if not operations:
            return 0

        try:
            result = self.col.bulk_write(operations, ordered=False)
            upserted_count = result.upserted_count + result.modified_count
            logger.debug(
                "【商品摘要入库】批量写入首页推荐商品完成 | 频道[%s] 变更数量[%d条] 提交总数[%d条]",
                channel_type if channel_type is not None else "-", upserted_count, len(operations),
            )
            return upserted_count
        except Exception as e:
            logger.warning(
                "❌ 【商品摘要入库异常】批量写入首页推荐流商品到本地数据库失败 | 频道[%s] 待写数量[%d条] 异常<%s> 排查方向<请检查MongoDB写入连接、磁盘空间或唯一索引冲突>",
                channel_type if channel_type is not None else "-", len(operations), format_exc_summary(e),
            )
            return 0

    _DETAIL_CAS_ATTEMPTS = 4

    @staticmethod
    def _detail_source_time(value: Any) -> Optional[datetime.datetime]:
        """BSON 毫秒精度的 naive UTC；naive 来源时间与 Mongo 默认解码一样表示 UTC。"""
        try:
            return utc_millis(value).replace(tzinfo=None)
        except (ValueError, OverflowError, TypeError):
            return None

    def upsert_product_detail(self, detail: Dict[str, Any]) -> bool:
        """按来源时间有限 CAS；仅确认本快照入库返回 True，旧/同毫秒版本返回 False。"""
        if not detail or not isinstance(detail, dict):
            return False
        now = self._detail_source_time(datetime.datetime.now(datetime.timezone.utc))
        # 兼容旧调用未给时间；明确给了非法/未来时间则拒绝，不能在落库时续期。
        source_time = self._detail_source_time(detail.get("detail_updated_at", now))
        if source_time is None or source_time > now:
            return False
        try:
            platform, goods_id, goods_sign = self._identity(detail)
            mapped = self._build_product_update(detail, detail=True)
            if mapped is None:
                return False
            filter_spec, update = mapped
            update["$set"]["detail_updated_at"] = source_time
            if goods_id and goods_sign and goods_id != goods_sign:
                find_filter = {
                    "platform": platform,
                    "$or": [
                        {"product_id": goods_id},
                        {
                            "goods_sign": goods_sign,
                            "superseded_by": {"$exists": False},
                            "$or": [
                                {"product_id": goods_sign},
                                {"product_id": {"$exists": False}},
                                {"product_id": ""},
                            ],
                        },
                    ],
                }
                insert_filter = {"platform": platform, "product_id": goods_id}
            elif not goods_id and goods_sign:
                find_filter = {"platform": platform, "goods_sign": goods_sign, "superseded_by": {"$exists": False}}
                insert_filter = {"platform": platform, "goods_sign": goods_sign, "superseded_by": {"$exists": False}}
            else:
                find_filter = {
                    "platform": platform,
                    "$or": [
                        {"product_id": goods_id},
                        {
                            "goods_sign": goods_id,
                            "superseded_by": {"$exists": False},
                            "$or": [
                                {"product_id": {"$exists": False}},
                                {"product_id": ""},
                            ],
                        },
                    ],
                }
                insert_filter = {"platform": platform, "product_id": goods_id}
            # 身份读取不走详情可展示条件，单次查询匹配自身主键或未迁走的裸Sign占位记录。
            collection = self.col
            inserted_id = None
            for _ in range(self._DETAIL_CAS_ATTEMPTS):
                doc = collection.find_one(
                    find_filter,
                    {"_id": 1, "detail_updated_at": 1, "superseded_by": 1, "is_off_promotion": 1},
                )
                if doc is None:
                    insert_doc = {**update["$setOnInsert"], **update["$set"]}
                    try:
                        result = collection.update_one(
                            insert_filter, {"$setOnInsert": insert_doc}, upsert=True,
                        )
                    except DuplicateKeyError:
                        # 另一线程可能已创建/补齐可信 ID；下轮按身份重读，预算有限。
                        continue
                    if getattr(result, "acknowledged", False) is not True:
                        return False
                    inserted_id = result.upserted_id
                    # 即使已插入，也重读确认；matched-only 的 setOnInsert 不算本快照成功。
                    continue

                stored_time = self._detail_source_time(doc.get("detail_updated_at"))
                # 不能用本次调用开始时的 now 判定未来：阻塞期间写入的新前台来源同样合法。
                read_now = self._detail_source_time(datetime.datetime.now(datetime.timezone.utc))
                if stored_time is not None and stored_time <= read_now and stored_time >= source_time:
                    return bool(inserted_id is not None and doc["_id"] == inserted_id
                                and stored_time == source_time)

                # 用所读原值（而非归一化后的值）做条件；null 与缺字段也必须区分。
                old_time = ({"$eq": doc["detail_updated_at"], "$exists": True}
                            if "detail_updated_at" in doc else {"$exists": False})
                update_doc: Dict[str, Any] = {"$set": update["$set"]}
                unset_fields: Dict[str, str] = {}
                if doc.get("superseded_by"):
                    unset_fields["superseded_by"] = ""
                if doc.get("superseded_by") or doc.get("is_off_promotion") is True:
                    unset_fields["off_promotion_reason"] = ""
                    unset_fields["off_promotion_at"] = ""
                if unset_fields:
                    update_doc["$unset"] = unset_fields
                try:
                    result = collection.update_one(
                        {"_id": doc["_id"], "detail_updated_at": old_time},
                        update_doc, upsert=False,
                    )
                except DuplicateKeyError:
                    continue
                if getattr(result, "acknowledged", False) is not True:
                    return False
                if result.matched_count == 1:
                    if result.modified_count == 1:
                        return True
                    return False
                # 条件失败说明读后有新详情写入，重新判断胜出来源时间，不无条件重试覆盖。
            return False
        except Exception as e:
            logger.warning(
                "❌ 【商品详情入库异常】写入商品完整详情到本地数据库时发生异常 | 平台[%s] 商品[%s] 异常<%s> 排查方向<请检查MongoDB连接状态或文档CAS并发冲突>",
                detail.get("platform") or "-",
                detail.get("goods_id") or detail.get("goods_sign") or "-",
                format_exc_summary(e),
            )
            return False

    @classmethod
    def _promotion_identity(
        cls, goods_id: Optional[str], goods_sign: Optional[str], goods_key: Optional[str],
    ) -> Tuple[str, str]:
        """显式身份不猜类型；仅没有显式身份时兼容旧 goods_key。"""
        raw_id = str(goods_id).strip() if goods_id is not None else ""
        sign = str(goods_sign).strip() if goods_sign is not None else ""
        gid = cls._real_goods_id(raw_id)
        if not raw_id and not sign:
            legacy_key = str(goods_key).strip() if goods_key is not None else ""
            if legacy_key.isdigit():
                gid = cls._real_goods_id(legacy_key)
            else:
                sign = legacy_key
        return gid, sign

    def get_promotion_link_cache(
        self,
        platform: str,
        goods_id: Optional[str] = None,
        goods_sign: Optional[str] = None,
        goods_key: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """从 products 集合中读取站长官方推广链接缓存"""
        platform = self._platform(platform)
        gid, gsign = self._promotion_identity(goods_id, goods_sign, goods_key)

        filter_spec = {"platform": platform}
        if gid:
            filter_spec["product_id"] = gid
        elif gsign:
            filter_spec["goods_sign"] = gsign
        else:
            return None

        try:
            doc = self.col.find_one(filter_spec, {
                "_id": 0,
                "default_promotion": 1,
                "default_promotion_expires_at": 1,
                "is_off_promotion": 1,
                "superseded_by": 1,
            })
            if not doc or doc.get("is_off_promotion") is True or doc.get("superseded_by"):
                return None
            promo_data = doc.get("default_promotion")
            expiry = doc.get("default_promotion_expires_at")
            if not isinstance(promo_data, dict) or not promo_data.get("final_link"):
                return None
            if not isinstance(expiry, datetime.datetime):
                return None
            # 新字段只按 UTC 解码；不从旧的本地 updated_at 推测生命周期。
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=datetime.timezone.utc)
            expires_at = expiry.timestamp()
            platform_ttl = promotion_link_ttl_for_platform(platform)
            now = time.time()
            if not math.isfinite(expires_at) or not now < expires_at <= now + platform_ttl:
                return None
            result = deepcopy(promo_data)
            result["from_cache"] = True
            result["_expires_at"] = expires_at
            return result
        except Exception as e:
            logger.warning(
                "❌ 【转链缓存读取异常】从products集合读取通用推广链接缓存失败，将回退实时转链 | 平台[%s] 商品[%s] 异常<%s> 排查方向<请检查MongoDB连接状态>",
                platform, gid or gsign, format_exc_summary(e),
            )
        return None

    def save_promotion_link_cache(
        self,
        platform: str,
        data: Dict[str, Any],
        goods_id: Optional[str] = None,
        goods_sign: Optional[str] = None,
        goods_key: Optional[str] = None,
        expires_at: Optional[float] = None,
        *,
        only_if_exists: bool = False,
    ) -> bool:
        """保存官方转链；expires_at 为 UTC Unix 秒时间戳，省略时采用统一 TTL。only_if_exists=True 时禁止向 products 硬插空记录。"""
        if not data or not isinstance(data, dict):
            return False

        platform = self._platform(platform)
        platform_ttl = promotion_link_ttl_for_platform(platform)
        now_ts = time.time()
        if expires_at is None:
            expires_at = now_ts + platform_ttl
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            return False
        if not math.isfinite(expires_at) or not now_ts < expires_at <= now_ts + PROMOTION_LINK_TTL:
            return False
        expires_at = min(float(expires_at), now_ts + platform_ttl)
        now = datetime.datetime.fromtimestamp(now_ts, datetime.timezone.utc)
        # BSON datetime 仅有毫秒精度，向下取整，避免内存/持久缓存意外延长寿命。
        expiry = datetime.datetime.fromtimestamp(math.floor(expires_at * 1000) / 1000, datetime.timezone.utc)
        cache_data = {
            key: deepcopy(value) for key, value in data.items()
            if key not in ("command_text", "from_cache") and not str(key).startswith("_")
        }

        gid, gsign = self._promotion_identity(goods_id, goods_sign, goods_key)

        if gid:
            filter_spec = {"platform": platform, "product_id": gid}
        elif gsign:
            filter_spec = {"platform": platform, "goods_sign": gsign}
        else:
            return False

        update_set, insert_set = self._identity_update(platform, gid, gsign)
        update_set.update({
            "default_promotion": cache_data,
            "default_promotion_updated_at": now,
            "default_promotion_expires_at": expiry,
        })
        if platform == "pdd":
            super_rp = resolve_pdd_super_rp_flag(cache_data)
            if super_rp is not None:
                update_set["has_super_rp"] = super_rp
        insert_set["created_at"] = now

        try:
            if only_if_exists:
                existing_filter = self._promotion_match_filter(platform, gid, gsign, active_only=True)
                if not existing_filter:
                    return False
                self.col.update_one(existing_filter, {"$set": update_set}, upsert=False)
            else:
                self.col.update_one(
                    filter_spec,
                    {"$set": update_set, "$setOnInsert": insert_set},
                    upsert=True,
                )
            return True
        except Exception as e:
            logger.warning(
                "❌ 【转链缓存写入异常】保存通用推广链接缓存到products集合失败 | 平台[%s] 商品[%s] 异常<%s> 排查方向<请检查MongoDB写入状态或唯一索引冲突>",
                platform, gid or gsign, format_exc_summary(e),
            )
            return False

    def set_pdd_super_rp_flag(
        self,
        *,
        goods_id: Optional[str] = None,
        goods_sign: Optional[str] = None,
        goods_key: Optional[str] = None,
        has_super_rp: bool,
    ) -> bool:
        """仅更新已有拼多多在推商品的 has_super_rp 标记（不写入个人推广链，不修改 updated_at）。"""
        gid, gsign = self._promotion_identity(goods_id, goods_sign, goods_key)
        existing_filter = self._promotion_match_filter("pdd", gid, gsign, active_only=True)
        if not existing_filter:
            return False
        try:
            self.col.update_one(
                existing_filter,
                {"$set": {"has_super_rp": bool(has_super_rp)}},
                upsert=False,
            )
            return True
        except Exception as exc:
            logger.debug(
                "更新拼多多超级红包状态标记失败 | 商品[%s] 异常<%s>",
                gid or gsign, format_exc_summary(exc),
            )
            return False

    @staticmethod
    def _promotion_match_filter(
        platform: str,
        gid: str,
        gsign: str,
        *,
        active_only: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """构造匹配已有商品记录（含旧 sign 占位）的查询过滤条件。"""
        if gid and gsign and gid != gsign:
            filter_spec: Dict[str, Any] = {
                "platform": platform,
                "$or": [
                    {"product_id": gid},
                    {"goods_sign": gsign, "product_id": gsign},
                    {"goods_sign": gsign, "product_id": {"$exists": False}},
                ],
            }
        elif gid:
            filter_spec = {"platform": platform, "product_id": gid}
        elif gsign:
            filter_spec = {"platform": platform, "goods_sign": gsign}
        else:
            return None
        if active_only:
            filter_spec["superseded_by"] = {"$exists": False}
            filter_spec["is_off_promotion"] = {"$ne": True}
        return filter_spec

    def clear_promotion_link_cache(
        self,
        platform: str,
        goods_id: Optional[str] = None,
        goods_sign: Optional[str] = None,
        goods_key: Optional[str] = None,
    ) -> bool:
        """仅清理商品的 default_promotion 缓存字段，保留商品基础与详情记录本身。"""
        platform = self._platform(platform)
        gid, gsign = self._promotion_identity(goods_id, goods_sign, goods_key)
        filter_spec = self._promotion_match_filter(platform, gid, gsign, active_only=False)
        if not filter_spec:
            return False
        try:
            result = self.col.update_many(
                filter_spec,
                {"$unset": {
                    "default_promotion": "",
                    "default_promotion_updated_at": "",
                    "default_promotion_expires_at": "",
                }},
            )
            return bool(getattr(result, "acknowledged", True))
        except Exception as e:
            logger.warning(
                "❌ 【清理转链缓存异常】清理商品 default_promotion 失败 | 平台[%s] 商品[%s] 异常<%s>",
                platform, gid or gsign, format_exc_summary(e),
            )
            return False

    def delete_product(
        self,
        platform: str,
        goods_id: Optional[str] = None,
        goods_sign: Optional[str] = None,
    ) -> bool:
        """软下架已确认取消推广或下架的商品记录，避免首页/爆单库或详情降级继续展示失效商品。"""
        plat = self._platform(platform)
        gid = self._real_goods_id(goods_id)
        gsign = str(goods_sign or "").strip()
        if not gid and not gsign:
            return False
        filter_spec = self._identity_filter(plat, gid, gsign)
        try:
            now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            res = self.col.update_many(
                filter_spec,
                {
                    "$set": {"is_off_promotion": True, "off_promotion_at": now_utc},
                    "$unset": {"default_promotion": "", "default_promotion_expires_at": ""},
                },
            )
            raw_mod = getattr(res, "modified_count", 0)
            modified = int(raw_mod) if isinstance(raw_mod, (int, float)) else 0
            raw_matched = getattr(res, "matched_count", 0)
            matched = int(raw_matched) if isinstance(raw_matched, (int, float)) else 0
            if modified > 0:
                logger.info(
                    "【失效商品软下架】已将取消推广/下架商品标记软隔离 | 平台[%s] 商品[%s] 影响条数[%d]",
                    plat, gid or gsign, modified,
                )
            return modified > 0 or matched > 0
        except Exception as e:
            logger.warning(
                "❌ 【失效商品清理异常】从products集合软下架商品失败 | 平台[%s] 商品[%s] 异常<%s>",
                plat, gid or gsign, format_exc_summary(e),
            )
            return False

    def mark_product_superseded(
        self,
        platform: str,
        old_goods_id: str,
        new_goods_id: str,
        old_goods_sign: Optional[str] = None,
    ) -> bool:
        """
        将因主图变更、加盐签名或规格迁移被新主键替代的旧商品软隔离（置为无效），
        记录替代关系 (superseded_by)，同时保留旧记录供排查审计，避免首页/榜单/搜索继续展示老旧价格。
        """
        plat = self._platform(platform)
        old_id = self._real_goods_id(old_goods_id)
        new_id = self._real_goods_id(new_goods_id)
        old_sign = str(old_goods_sign or "").strip()
        if not new_id or (not old_id and not old_sign):
            return False
        if old_id == new_id:
            return False

        filter_spec = {"platform": plat}
        if old_id and old_sign and old_id != old_sign:
            filter_spec["$or"] = [{"product_id": old_id}, {"goods_sign": old_sign}]
        else:
            target = old_id or old_sign
            filter_spec["$or"] = [{"product_id": target}, {"goods_sign": target}]

        # 确保不误伤新商品自身
        filter_spec["product_id"] = {"$ne": new_id}

        try:
            now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            res = self.col.update_many(
                filter_spec,
                {
                    "$set": {
                        "is_off_promotion": True,
                        "off_promotion_reason": "superseded",
                        "superseded_by": new_id,
                        "off_promotion_at": now_utc,
                    },
                    "$unset": {"goods_sign": "", "default_promotion": "", "default_promotion_expires_at": ""},
                },
            )
            raw_mod = getattr(res, "modified_count", 0)
            modified = int(raw_mod) if isinstance(raw_mod, (int, float)) else 0
            if modified > 0:
                logger.info(
                    "【商品身份迁移软下架】旧商品已被新商品主键替代，已置为无效并记录映射 | 平台[%s] 旧商品[%s] 新商品[%s] 影响条数[%d]",
                    plat, old_id or old_sign, new_id, modified,
                )
            return modified > 0
        except Exception as e:
            logger.warning(
                "❌ 【商品身份迁移异常】软下架旧商品记录失败 | 平台[%s] 旧商品[%s] 新商品[%s] 异常<%s>",
                plat, old_id or old_sign, new_id, format_exc_summary(e),
            )
            return False

    def _refresh_user_stats_scores(self, filters: Sequence[Dict[str, Any]]) -> int:
        """根据最新 user_stats 重算受影响商品的 user_stats_score；得分为 0 时清理该字段。"""
        if not filters:
            return 0
        filter_list = [f for f in filters if isinstance(f, dict) and f]
        if not filter_list:
            return 0
        score_ops: List[UpdateOne] = []
        seen_keys = set()
        proj = {"_id": 0, "platform": 1, "product_id": 1, "user_stats": 1, "user_stats_score": 1}
        for idx in range(0, len(filter_list), 200):
            chunk = filter_list[idx : idx + 200]
            query = chunk[0] if len(chunk) == 1 else {"$or": chunk}
            for doc in self.col.find(query, proj):
                if not isinstance(doc, dict):
                    continue
                plat = self._platform(doc.get("platform") or "")
                pid = str(doc.get("product_id") or "").strip()
                if not plat or not pid or (plat, pid) in seen_keys:
                    continue
                seen_keys.add((plat, pid))
                score = compute_user_stats_score(doc.get("user_stats"))
                cur_raw = doc.get("user_stats_score")
                has_cur = "user_stats_score" in doc and cur_raw is not None
                if score > 0:
                    if (
                        has_cur
                        and isinstance(cur_raw, (int, float))
                        and not isinstance(cur_raw, bool)
                        and abs(float(cur_raw) - score) < 1e-9
                    ):
                        continue
                    upd: Dict[str, Any] = {"$set": {"user_stats_score": score}}
                else:
                    if not has_cur:
                        continue
                    upd = {"$unset": {"user_stats_score": ""}}
                score_ops.append(UpdateOne({"platform": plat, "product_id": pid}, upd, upsert=False))
        if not score_ops:
            return 0
        modified_total = 0
        for idx in range(0, len(score_ops), 500):
            res = self.col.bulk_write(score_ops[idx : idx + 500], ordered=False)
            modified_total += int(getattr(res, "modified_count", 0) or 0)
        return modified_total

    def bulk_inc_user_stats(self, batch: Dict[Tuple[str, str], Dict[str, int]]) -> int:
        """批量原子累加商品互动计数并即时重算 user_stats_score；绝不新建裸文档或修改 updated_at。"""
        if not batch:
            return 0
        from services.product_stats_service import ALLOWED_PRODUCT_ACTIONS

        now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        ops: List[UpdateOne] = []
        touched_filters: List[Dict[str, Any]] = []
        for (raw_plat, raw_pid), counts in batch.items():
            plat = self._platform(raw_plat)
            pid = str(raw_pid or "").strip()
            if not plat or not pid or not isinstance(counts, dict):
                continue
            inc_doc: Dict[str, int] = {}
            for act, cnt in counts.items():
                if act in ALLOWED_PRODUCT_ACTIONS and isinstance(cnt, int) and not isinstance(cnt, bool) and cnt > 0:
                    inc_doc[f"user_stats.{act}"] = cnt
            if not inc_doc:
                continue
            flt = {"platform": plat, "product_id": pid}
            touched_filters.append(flt)
            ops.append(
                UpdateOne(
                    flt,
                    {"$inc": inc_doc, "$set": {"user_stats.updated_at": now_utc}},
                    upsert=False,
                )
            )
        if not ops:
            return 0
        res = self.col.bulk_write(ops, ordered=False)
        self._refresh_user_stats_scores(touched_filters)
        return int(getattr(res, "modified_count", 0) or 0)

    def bulk_set_valid_orders(self, platform: str, counts_by_goods_id: Dict[str, int]) -> int:
        """由订单同步精确覆写商品有效下单数并重算 user_stats_score；绝不新建裸文档或改 updated_at。"""
        if not counts_by_goods_id:
            return 0
        plat = self._platform(platform)
        now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        ops: List[UpdateOne] = []
        touched_filters: List[Dict[str, Any]] = []
        for raw_gid, raw_cnt in counts_by_goods_id.items():
            gid = str(raw_gid or "").strip()
            if not gid:
                continue
            cnt = max(0, int(raw_cnt or 0))
            if plat == "jd":
                flt: Dict[str, Any] = {
                    "platform": "jd",
                    "$or": [
                        {"product_id": gid},
                        {"product_url": f"https://item.jd.com/{gid}.html"},
                    ],
                }
            else:
                flt = {"platform": plat, "product_id": gid}
            touched_filters.append(flt)
            ops.append(
                UpdateOne(
                    flt,
                    {"$set": {"user_stats.valid_orders": cnt, "user_stats.updated_at": now_utc}},
                    upsert=False,
                )
            )
        if not ops:
            return 0
        res = self.col.bulk_write(ops, ordered=False)
        self._refresh_user_stats_scores(touched_filters)
        return int(getattr(res, "modified_count", 0) or 0)

    def upsert_universal_collected_product(self, product_detail: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """将万能转链验证通过的完整单品卡安全入库并标记 is_user_collected=True，绝不覆盖原有榜单/线报属性。"""
        if not isinstance(product_detail, dict) or product_detail.get("is_off_promotion") is True:
            return None
        platform, goods_id, goods_sign = self._identity(product_detail)
        pid = goods_id or goods_sign
        if not platform or not pid:
            return None

        name = product_detail.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        raw_img = str(product_detail.get("image_url") or "").strip()
        if not raw_img:
            return None
        raw_price = self._first_present(product_detail, "activity_price", "price")
        try:
            price_val = self._amount_float(raw_price) if raw_price is not None else None
        except (TypeError, ValueError, OverflowError):
            price_val = None
        if price_val is None or not math.isfinite(price_val) or price_val < 0:
            return None

        detail_payload = dict(product_detail)
        detail_payload.setdefault("detail_updated_at", datetime.datetime.now(datetime.timezone.utc))
        self.upsert_product_detail(detail_payload)

        now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        res = self.col.update_one(
            {"platform": platform, "product_id": pid},
            {"$set": {"is_user_collected": True, "updated_at": now_utc}},
            upsert=False,
        )
        if getattr(res, "matched_count", 0) == 0:
            return None
        self.col.update_one(
            {
                "platform": platform,
                "product_id": pid,
                "$or": [{"source": {"$exists": False}}, {"source": ""}, {"source": None}],
            },
            {"$set": {"source": "universal_collect"}},
            upsert=False,
        )
        saved = self.col.find_one({"platform": platform, "product_id": pid})
        if isinstance(saved, dict):
            saved = dict(saved)
            saved.pop("_id", None)
            return saved
        return {
            **detail_payload,
            "platform": platform,
            "product_id": pid,
            "goods_id": goods_id,
            "goods_sign": goods_sign,
            "is_user_collected": True,
            "updated_at": now_utc,
        }
