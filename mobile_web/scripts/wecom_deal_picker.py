# -*- coding: utf-8 -*-
"""
企微推品可靠选品榜脚本 (`wecom_deal_picker.py`)
================================================================================
严格基于经实证与统计学检验的可靠基础筛选每日企微候选好价，支持：
1. 只读输出排序榜单（默认模式，不修改任何数据库）；
2. 发前调用既有官方快照裁判 (`DealValidityReferee` + `evaluate_deal_validity_against_snapshot`) 验活；
3. 显式传入 `--phone <手机号> --replace-favorites` 时，安全覆盖指定测试账号的收藏夹，
   按榜单名次倒序写入 `created_at`，便于在「我的收藏」里直接按推荐顺序预览。

使用示例：
  python mobile_web/scripts/wecom_deal_picker.py
  python mobile_web/scripts/wecom_deal_picker.py --hours 24 --limit 30 --reliability reliable
  python mobile_web/scripts/wecom_deal_picker.py --hours 24 --limit 30 --phone 13348823174 --replace-favorites
"""
from __future__ import annotations

import argparse
import datetime
import math
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
APP_DIR = SCRIPT_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from adapters import get_adapter
from infrastructure.api_governance import api_caller_context
from infrastructure.logging_utils import configure_console_encoding
from infrastructure.mongo import gen_db_object
from models.deal_constants import (
    DEAL_PRICE_INCREASE_RATIO,
    evaluate_deal_validity_against_snapshot,
)
from models.product import clean_product_id, normalize_platform
from repositories.favorite_repo import MAX_FAVORITES_PER_USER
from repositories.product_repo import ProductRepository
from services.deal_validity_service import DealValidityReferee
from services.product_service import ProductService

# 8 个独立社区线报源（严格剔除招商通发与镜像源：xuandan / haodanku / kiees / niuza）
COMMUNITY_SITES: frozenset[str] = frozenset({
    "guangdiu",
    "zzzdm",
    "0818tuan",
    "telegram",
    "tehuicaicai",
    "baicaio",
    "zdzdm",
    "ithome_lapin",
})

STRICT_MALL_MARKERS: Tuple[str, ...] = ("自营", "天猫超市", "官方旗舰店")
MIN_STAPLE_POOL_SIZE = 15
MIN_STAPLE_PRICE = 3.0

# 仅纳入内部品质相对同质化的高频刚需品类，严格排除抽纸按“张”误算 4 倍的问题
HOMOGENEOUS_STAPLE_GROUPS: Dict[str, Dict[str, Any]] = {
    "纯牛奶": {
        "entities": ("纯牛奶",),
        "units": {"ml": 1.0, "mL": 1.0, "L": 1000.0, "g": 1.0, "kg": 1000.0},
        "divisor": 1000.0,
        "label": "元/L",
    },
    "抽纸": {
        "entities": ("抽纸",),
        "units": {"抽": 1.0},
        "divisor": 100.0,
        "label": "元/100抽",
    },
    "洗衣液": {
        "entities": ("洗衣液",),
        "units": {"g": 1.0, "kg": 1000.0, "斤": 500.0, "ml": 1.0, "mL": 1.0, "L": 1000.0},
        "divisor": 500.0,
        "label": "元/斤",
    },
    "酸奶": {
        "entities": ("酸奶",),
        "units": {"g": 1.0, "kg": 1000.0, "ml": 1.0, "mL": 1.0, "L": 1000.0},
        "divisor": 500.0,
        "label": "元/斤",
    },
    "啤酒": {
        "entities": ("啤酒",),
        "units": {"ml": 1.0, "mL": 1.0, "L": 1000.0},
        "divisor": 500.0,
        "label": "元/500ml",
    },
    "饮用水": {
        "entities": ("矿泉水", "纯净水"),
        "units": {"ml": 1.0, "mL": 1.0, "L": 1000.0},
        "divisor": 500.0,
        "label": "元/500ml",
    },
    "卷纸": {
        "entities": ("卷纸",),
        "units": {"g": 1.0, "kg": 1000.0, "斤": 500.0},
        "divisor": 500.0,
        "label": "元/斤",
    },
    "大米": {
        "entities": ("大米",),
        "units": {"g": 1.0, "kg": 1000.0, "斤": 500.0},
        "divisor": 500.0,
        "label": "元/斤",
    },
    "湿巾": {
        "entities": ("湿巾",),
        "units": {"抽": 1.0, "片": 1.0, "张": 1.0},
        "divisor": 80.0,
        "label": "元/80抽",
    },
    "湿厕纸": {
        "entities": ("湿厕纸",),
        "units": {"抽": 1.0, "片": 1.0, "张": 1.0},
        "divisor": 80.0,
        "label": "元/80片",
    },
    "碳酸饮料": {
        "entities": ("碳酸饮料", "可乐"),
        "units": {"ml": 1.0, "mL": 1.0, "L": 1000.0},
        "divisor": 500.0,
        "label": "元/500ml",
    },
    "洗洁精": {
        "entities": ("洗洁精",),
        "units": {"g": 1.0, "kg": 1000.0, "斤": 500.0, "ml": 1.0, "mL": 1.0, "L": 1000.0},
        "divisor": 500.0,
        "label": "元/斤",
    },
}

_ENTITY_TO_STAPLE_GROUP: Dict[str, str] = {}
for _gname, _gcfg in HOMOGENEOUS_STAPLE_GROUPS.items():
    for _ent in _gcfg["entities"]:
        _ENTITY_TO_STAPLE_GROUP[_ent] = _gname


def _to_utc(val: Any) -> Optional[datetime.datetime]:
    if not isinstance(val, datetime.datetime):
        return None
    if val.tzinfo is None:
        return val.replace(tzinfo=datetime.timezone.utc)
    return val.astimezone(datetime.timezone.utc)


def _positive_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val.to_decimal() if hasattr(val, "to_decimal") else val)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) and num > 0 else None


def _nonneg_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        num = int(val)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, num)


def is_strict_mall(mall_name: Any) -> bool:
    """权威店铺门禁：京东自营 / 天猫超市 / 品牌官方旗舰店。"""
    text = str(mall_name or "").strip()
    return bool(text and any(marker in text for marker in STRICT_MALL_MARKERS))


def _resolve_pricing_format(doc: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[float]]:
    """优先使用线报清洗规格与线报到手价，否则回退官方 format_info 与在售价。"""
    di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
    deal_price = _positive_float(di.get("deal_price")) if di.get("is_deal_tip") is True else None
    if (
        deal_price is not None
        and di.get("format_status") == "success"
        and isinstance(di.get("format_info"), dict)
    ):
        fi = di["format_info"]
        price = deal_price
    elif doc.get("format_status") == "success" and isinstance(doc.get("format_info"), dict):
        fi = doc["format_info"]
        price = deal_price or _positive_float(doc.get("activity_price")) or _positive_float(doc.get("price"))
    else:
        return None, None

    if "pricing_basis" not in fi:
        fi = next(
            (v for v in fi.values() if isinstance(v, dict) and isinstance(v.get("pricing_basis"), dict)),
            None,
        )
    if not isinstance(fi, dict):
        return None, None
    return fi, price


def extract_staple_unit_price(doc: Dict[str, Any]) -> Optional[Tuple[str, float, str]]:
    """
    提取同质化刚需品类的单位单价 `(group_name, unit_price, unit_label)`。
    前置硬防护：`price >= MIN_STAPLE_PRICE`（防 0.01 元礼金极值），且度量单位必须在白名单内。
    """
    fi, price = _resolve_pricing_format(doc)
    if fi is None or price is None or price < MIN_STAPLE_PRICE:
        return None

    core_entities = fi.get("core_entities") or []
    first_entity = core_entities[0].get("name") if (core_entities and isinstance(core_entities[0], dict)) else ""
    group_name = _ENTITY_TO_STAPLE_GROUP.get(str(first_entity or "").strip())
    if not group_name:
        return None

    cfg = HOMOGENEOUS_STAPLE_GROUPS[group_name]
    pb = fi.get("pricing_basis") if isinstance(fi.get("pricing_basis"), dict) else {}
    total_val = _positive_float(pb.get("total_value"))
    base_unit = str(pb.get("base_unit") or "").strip()
    mul = cfg["units"].get(base_unit)
    if total_val is None or mul is None:
        return None

    qty = (total_val * mul) / float(cfg["divisor"])
    if qty <= 0:
        return None
    return group_name, round(price / qty, 4), str(cfg["label"])


def compute_staple_benchmarks(db: Any, percentile: float = 0.15) -> Dict[str, Dict[str, Any]]:
    """基于全库权威店铺非不可购商品，统计各同质化刚需品类的 P15/P50 单价基线。"""
    prod_col = db.get_collection("products")
    entity_names = sorted(_ENTITY_TO_STAPLE_GROUP.keys())
    query = {
        "user_stats.unbuyable": {"$not": {"$gt": 0}},
        "$or": [
            {"format_status": "success", "format_info.core_entities.0.name": {"$in": entity_names}},
            {"deal_info.format_status": "success", "deal_info.format_info.core_entities.0.name": {"$in": entity_names}},
        ],
    }
    projection = {
        "_id": 0,
        "mall_name": 1,
        "activity_price": 1,
        "price": 1,
        "format_status": 1,
        "format_info": 1,
        "deal_info.is_deal_tip": 1,
        "deal_info.deal_price": 1,
        "deal_info.format_status": 1,
        "deal_info.format_info": 1,
    }
    prices_by_group: Dict[str, List[float]] = {g: [] for g in HOMOGENEOUS_STAPLE_GROUPS}
    for doc in prod_col.find(query, projection):
        if not isinstance(doc, dict) or not is_strict_mall(doc.get("mall_name")):
            continue
        parsed = extract_staple_unit_price(doc)
        if parsed is None:
            continue
        group_name, unit_price, _ = parsed
        prices_by_group[group_name].append(unit_price)

    safe_pct = max(0.01, min(0.5, float(percentile)))
    benchmarks: Dict[str, Dict[str, Any]] = {}
    for group_name, vals in prices_by_group.items():
        if len(vals) < MIN_STAPLE_POOL_SIZE:
            continue
        vals.sort()
        n = len(vals)
        p_idx = min(n - 1, max(0, int(n * safe_pct)))
        benchmarks[group_name] = {
            "p_cutoff": vals[p_idx],
            "p50": vals[n // 2],
            "pool_n": n,
            "unit_label": HOMOGENEOUS_STAPLE_GROUPS[group_name]["label"],
        }
    return benchmarks


def load_same_wave_community_sites(
    raw_col: Any,
    wave_cutoff_utc: datetime.datetime,
) -> Dict[Tuple[str, str], Set[str]]:
    """从 `deal_raw_tips` 重建同波段窗口内的独立社区站共振集合，避免跨周陈旧累积。"""
    if raw_col is None:
        return {}
    query = {
        "clean_status": "cleaned_success",
        "source_site": {"$in": sorted(COMMUNITY_SITES)},
        "first_seen_at": {"$gte": wave_cutoff_utc},
        "resolved_product_id": {"$exists": True, "$ne": ""},
    }
    projection = {
        "_id": 0,
        "resolved_platform": 1,
        "resolved_product_id": 1,
        "source_site": 1,
    }
    site_map: Dict[Tuple[str, str], Set[str]] = {}
    for doc in raw_col.find(query, projection):
        if not isinstance(doc, dict):
            continue
        plat = normalize_platform(doc.get("resolved_platform") or "")
        pid = clean_product_id(doc.get("resolved_product_id")) or str(doc.get("resolved_product_id") or "").strip()
        site = str(doc.get("source_site") or "").strip().lower()
        if plat and pid and site in COMMUNITY_SITES:
            site_map.setdefault((plat, pid), set()).add(site)
    return site_map


def _effective_deal_price(doc: Dict[str, Any]) -> Optional[float]:
    di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
    dp = _positive_float(di.get("deal_price")) if di.get("is_deal_tip") is True else None
    if dp is not None:
        return dp
    return _positive_float(doc.get("activity_price")) or _positive_float(doc.get("price"))


def _tier_and_sort_key(cand: Dict[str, Any], prefer_high_threshold: bool) -> Tuple[Any, ...]:
    channels: Set[str] = cand["channels"]
    valid_orders = cand["valid_orders"]
    buyable = cand["buyable"]
    comm_site_cnt = len(cand["wave_community_sites"])
    comm_rate = cand["commission_rate"]
    is_ultra_low_comm = 1 if (comm_rate is not None and comm_rate <= 1.0) else 0
    is_low_comm = 1 if (comm_rate is not None and comm_rate <= 2.0) else 0

    if "A1_用户实证" in channels or ("A3_算术P15" in channels and "B4_社区共振" in channels):
        tier = 4
    elif comm_site_cnt >= 3 or ("B4_社区共振" in channels and is_low_comm):
        tier = 3
    elif "A3_算术P15" in channels:
        tier = 2
    else:
        tier = 1

    rel_flag = bool(cand["price_is_reliable"])
    rel_pref = (0 if rel_flag else 1) if prefer_high_threshold else (1 if rel_flag else 0)
    return (
        tier,
        rel_pref,
        valid_orders,
        buyable,
        comm_site_cnt,
        is_ultra_low_comm,
        is_low_comm,
        cand["staple_discount_ratio"],
        cand["deal_updated_ts"],
    )


def select_and_rank_candidates(
    db: Any,
    *,
    hours: float = 24.0,
    user_proven_hours: float = 168.0,
    min_community_sites: int = 2,
    staple_percentile: float = 0.15,
    reliability: str = "all",
    now_utc: Optional[datetime.datetime] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    基于 7 条可靠基石筛选并排序企微候选商品：
    - 强制硬门禁：`is_deal_tip=True`、`is_off_promotion!=True`、`unbuyable==0`
    - 通道 A1：真实用户已成交 (`valid_orders>=1`) 或实测可买 (`buyable>=1`)
    - 通道 A3：权威店铺 + 同质化刚需品类单位单价 `<= P15`（且实付 >= 3 元）
    - 通道 B4：权威店铺 + 同波段独立社区站共振 `>= min_community_sites`
    - 助推 B2：极低佣金 `<= 2%` 提升排序优先级
    """
    ref_now = _to_utc(now_utc) or datetime.datetime.now(datetime.timezone.utc)
    cutoff_utc = ref_now - datetime.timedelta(hours=max(1.0, float(hours)))
    proven_cutoff_utc = ref_now - datetime.timedelta(hours=max(float(hours), float(user_proven_hours)))
    wave_cutoff_utc = ref_now - datetime.timedelta(hours=max(float(hours), 72.0))

    benchmarks = compute_staple_benchmarks(db, percentile=staple_percentile)
    raw_col = db.get_collection("deal_raw_tips")
    wave_sites_map = load_same_wave_community_sites(raw_col, wave_cutoff_utc)

    prod_col = db.get_collection("products")
    query = {
        "deal_info.is_deal_tip": True,
        "is_off_promotion": {"$ne": True},
        "superseded_by": {"$exists": False},
        "user_stats.unbuyable": {"$not": {"$gt": 0}},
        "$or": [
            {"deal_info.updated_at": {"$gte": cutoff_utc}},
            {
                "deal_info.updated_at": {"$gte": proven_cutoff_utc},
                "$or": [
                    {"user_stats.valid_orders": {"$gte": 1}},
                    {"user_stats.buyable": {"$gte": 1}},
                ],
            },
        ],
    }

    candidates: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[str, str]] = set()
    channel_counts = {"A1_用户实证": 0, "A3_算术P15": 0, "B4_社区共振": 0, "scanned": 0}

    for doc in prod_col.find(query):
        if not isinstance(doc, dict):
            continue
        channel_counts["scanned"] += 1
        plat = normalize_platform(doc.get("platform") or "")
        pid = clean_product_id(doc.get("product_id")) or str(doc.get("product_id") or "").strip()
        if not plat or not pid or (plat, pid) in seen_keys:
            continue

        user_stats = doc.get("user_stats") if isinstance(doc.get("user_stats"), dict) else {}
        if _nonneg_int(user_stats.get("unbuyable")) > 0:
            continue

        di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
        if di.get("is_deal_tip") is not True or doc.get("is_off_promotion") is True:
            continue

        price_is_reliable = di.get("price_is_reliable") is True
        if reliability == "reliable" and not price_is_reliable:
            continue
        if reliability == "high" and price_is_reliable:
            continue

        valid_orders = _nonneg_int(user_stats.get("valid_orders"))
        buyable = _nonneg_int(user_stats.get("buyable"))
        strict_mall = is_strict_mall(doc.get("mall_name"))

        # 同波段社区共振集合（若原始流水未命中且无记录，回退文档自身的 community resonance_sites）
        if (plat, pid) in wave_sites_map:
            comm_sites = set(wave_sites_map[(plat, pid)])
        else:
            comm_sites = {
                str(s or "").strip().lower()
                for s in (di.get("resonance_sites") or [])
                if str(s or "").strip().lower() in COMMUNITY_SITES
            }

        channels: Set[str] = set()
        if valid_orders >= 1 or buyable >= 1:
            channels.add("A1_用户实证")

        staple_info = None
        staple_discount_ratio = 0.0
        if strict_mall:
            parsed_staple = extract_staple_unit_price(doc)
            if parsed_staple is not None:
                gname, unit_price, ulabel = parsed_staple
                bench = benchmarks.get(gname)
                if bench is not None and unit_price <= bench["p_cutoff"]:
                    channels.add("A3_算术P15")
                    staple_info = {
                        "group": gname,
                        "unit_price": unit_price,
                        "unit_label": ulabel,
                        "p_cutoff": bench["p_cutoff"],
                        "p50": bench["p50"],
                    }
                    if bench["p50"] > 0:
                        staple_discount_ratio = max(0.0, (bench["p50"] - unit_price) / bench["p50"])

            if len(comm_sites) >= max(1, int(min_community_sites)):
                channels.add("B4_社区共振")

        if not channels:
            continue

        seen_keys.add((plat, pid))
        for ch in channels:
            channel_counts[ch] += 1

        raw_comm_rate = doc.get("commission_rate")
        comm_rate: Optional[float] = None
        if raw_comm_rate is not None and not isinstance(raw_comm_rate, bool):
            try:
                cr = float(raw_comm_rate)
                if math.isfinite(cr) and cr >= 0:
                    comm_rate = cr
            except (TypeError, ValueError):
                comm_rate = None

        upd_dt = _to_utc(di.get("updated_at")) or _to_utc(doc.get("updated_at"))
        cand = {
            "doc": doc,
            "platform": plat,
            "product_id": pid,
            "channels": channels,
            "valid_orders": valid_orders,
            "buyable": buyable,
            "strict_mall": strict_mall,
            "wave_community_sites": sorted(comm_sites),
            "staple_info": staple_info,
            "staple_discount_ratio": staple_discount_ratio,
            "commission_rate": comm_rate,
            "price_is_reliable": price_is_reliable,
            "price_reliability_reason": str(di.get("price_reliability_reason") or "").strip(),
            "effective_price": _effective_deal_price(doc),
            "official_price": _positive_float(doc.get("activity_price")) or _positive_float(doc.get("price")),
            "deal_updated_ts": upd_dt.timestamp() if upd_dt else 0.0,
        }
        cand["sort_key"] = _tier_and_sort_key(cand, prefer_high_threshold=(reliability == "high"))
        cand["tier"] = cand["sort_key"][0]
        candidates.append(cand)

    candidates.sort(key=lambda c: c["sort_key"], reverse=True)
    meta = {
        "benchmarks_count": len(benchmarks),
        "benchmarks": benchmarks,
        **channel_counts,
        "selected_pre_verify": len(candidates),
    }
    return candidates, meta


def verify_candidates_live(
    db: Any,
    candidates: Sequence[Dict[str, Any]],
    *,
    verify_cap: int = 40,
    check_external_coupons: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Tuple[Dict[str, Any], str]]]:
    """
    发前确定性验活闸门（基石 A2）：
    复用 `ProductService` + `DealValidityReferee` 刷新官价状态，并按 `official_snapshot` 仲裁是否已涨价/失效/下架。
    """
    head = list(candidates[: max(1, int(verify_cap))])
    if not head:
        return [], []

    prod_col = db.get_collection("products")
    prod_repo = ProductRepository(db_instance=db)
    ps = ProductService(product_repo=prod_repo)
    referee = DealValidityReferee(
        repo=None,
        formal_col=prod_col,
        product_service=ps,
        adapter_getter=get_adapter if check_external_coupons else None,
        refresh_limit_per_platform=20,
    )

    docs = [c["doc"] for c in head]
    dead_keys: Set[Tuple[str, str]] = set()
    try:
        with api_caller_context("background"):
            referee.refresh_official_states(docs)
            if check_external_coupons:
                dead_keys = referee.verify_external_coupon_links(docs)
    finally:
        ps.wait_for_background_writes()

    # 回表重读刷新后的最新文档做客观快照裁决
    or_clauses = [{"platform": c["platform"], "product_id": c["product_id"]} for c in head]
    latest_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for start in range(0, len(or_clauses), 200):
        chunk = or_clauses[start : start + 200]
        for fresh in prod_col.find({"$or": chunk}):
            if isinstance(fresh, dict):
                latest_map[(normalize_platform(fresh.get("platform") or ""), str(fresh.get("product_id") or "").strip())] = fresh

    kept: List[Dict[str, Any]] = []
    dropped: List[Tuple[Dict[str, Any], str]] = []
    for cand in head:
        key = (cand["platform"], cand["product_id"])
        fresh_doc = latest_map.get(key)
        if fresh_doc is None:
            dropped.append((cand, "off_promotion_or_deleted"))
            continue
        if fresh_doc.get("is_off_promotion") is True:
            dropped.append((cand, "off_promotion"))
            continue
        di = fresh_doc.get("deal_info") if isinstance(fresh_doc.get("deal_info"), dict) else {}
        if di.get("is_deal_tip") is not True:
            dropped.append((cand, "deal_tip_removed"))
            continue
        is_valid, reason = evaluate_deal_validity_against_snapshot(
            fresh_doc,
            dead_coupon=(key in dead_keys),
            price_increase_ratio=DEAL_PRICE_INCREASE_RATIO,
        )
        if not is_valid:
            dropped.append((cand, reason))
            continue

        updated_cand = dict(cand)
        updated_cand["doc"] = fresh_doc
        updated_cand["effective_price"] = _effective_deal_price(fresh_doc)
        updated_cand["official_price"] = _positive_float(fresh_doc.get("activity_price")) or _positive_float(fresh_doc.get("price"))
        kept.append(updated_cand)

    return kept, dropped


def replace_user_favorites(
    db: Any,
    phone: str,
    candidates: Sequence[Dict[str, Any]],
    *,
    now_utc: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """
    安全覆盖指定手机号用户的收藏夹（Fail-Closed）：
    - 用户不存在或候选为空时直接拒绝，绝不清空既有收藏夹；
    - 严格按候选排序赋递减 `created_at`，确保前端「我的收藏」按名次从高到低展示。
    """
    clean_phone = str(phone or "").strip()
    if not clean_phone:
        raise ValueError("必须提供有效的手机号")
    if not candidates:
        raise ValueError("候选榜单为空，为保护既有收藏夹已中止覆盖")

    users_col = db.get_collection("users")
    user_doc = users_col.find_one({"phone": clean_phone}, {"_id": 0, "uid": 1, "phone": 1, "nickname": 1})
    if not isinstance(user_doc, dict) or not str(user_doc.get("uid") or "").strip():
        raise ValueError(f"未在 users 集合中找到手机号为 {clean_phone} 的账号")
    uid = str(user_doc["uid"]).strip()

    base_now = _to_utc(now_utc) or datetime.datetime.now(datetime.timezone.utc)
    fav_docs: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    for cand in candidates:
        doc = cand["doc"]
        plat = normalize_platform(doc.get("platform") or cand.get("platform") or "")
        pid = clean_product_id(doc.get("product_id")) or str(cand.get("product_id") or "").strip()
        if not plat or not pid or (plat, pid) in seen:
            continue
        seen.add((plat, pid))

        collected_price = _effective_deal_price(doc)
        if collected_price is not None:
            collected_price = round(collected_price, 2)

        fav_docs.append({
            "uid": uid,
            "platform": plat,
            "product_id": pid,
            "collected_price": collected_price,
            "snapshot": {
                "name": str(doc.get("name") or "").strip(),
                "image_url": str(doc.get("image_url") or "").strip(),
                "goods_sign": str(doc.get("goods_sign") or "").strip(),
            },
            "created_at": base_now - datetime.timedelta(seconds=len(fav_docs)),
        })
        if len(fav_docs) >= MAX_FAVORITES_PER_USER:
            break

    if not fav_docs:
        raise ValueError("有效候选商品为 0，已中止覆盖收藏夹")

    fav_col = db.get_collection("favorites")
    old_count = int(fav_col.count_documents({"uid": uid}))
    fav_col.delete_many({"uid": uid})
    fav_col.insert_many(fav_docs, ordered=True)
    return {
        "uid": uid,
        "phone": clean_phone,
        "nickname": str(user_doc.get("nickname") or "").strip(),
        "old_count": old_count,
        "new_count": len(fav_docs),
    }


def _format_candidate_tags(cand: Dict[str, Any]) -> str:
    parts: List[str] = [f"T{cand['tier']}"]
    chs = cand["channels"]
    if "A1_用户实证" in chs:
        parts.append(f"实证(单{cand['valid_orders']}/可买{cand['buyable']})")
    if "A3_算术P15" in chs:
        si = cand["staple_info"]
        parts.append(f"单价{si['unit_price']:.2f}{si['unit_label']}(P50={si['p50']:.2f})")
    if "B4_社区共振" in chs:
        parts.append(f"社区{len(cand['wave_community_sites'])}站[{','.join(cand['wave_community_sites'])}]")
    cr = cand["commission_rate"]
    if cr is not None and cr <= 2.0:
        parts.append(f"极低佣{cr:.1f}%")
    return " | ".join(parts)


def print_report(
    final_list: Sequence[Dict[str, Any]],
    *,
    meta: Dict[str, Any],
    dropped: Sequence[Tuple[Dict[str, Any], str]],
    live_verified: bool,
    replace_summary: Optional[Dict[str, Any]] = None,
) -> None:
    print("=" * 92)
    print("📋 企微推品可靠选品榜（仅基于 7 条实证/统计可靠基石）")
    print("=" * 92)
    print(
        f"扫描活跃线报: {meta.get('scanned', 0)} 条 | "
        f"通道命中 -> A1用户实证:{meta.get('A1_用户实证', 0)} / "
        f"A3算术P15:{meta.get('A3_算术P15', 0)} / "
        f"B4社区共振:{meta.get('B4_社区共振', 0)} | "
        f"去重入选:{meta.get('selected_pre_verify', 0)} 条"
    )
    if live_verified:
        drop_info = ", ".join(f"{c['product_id'][:10]}:{r}" for c, r in dropped[:8])
        print(f"发前官方验活(A2): 淘汰 {len(dropped)} 条" + (f" ({drop_info})" if drop_info else ""))
    else:
        print("发前官方验活(A2): 已跳过 (--skip-live-verify)")

    print("-" * 92)
    if not final_list:
        print("⚠️ 当前筛选条件下暂无符合条件的候选商品。")
    for idx, cand in enumerate(final_list, start=1):
        doc = cand["doc"]
        di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
        title = str(di.get("clean_title") or doc.get("name") or "").strip()
        mall = str(doc.get("mall_name") or "未知店铺").strip()
        rel_tag = "直接可买" if cand["price_is_reliable"] else "高门槛"
        dp = cand["effective_price"]
        ap = cand["official_price"]
        price_str = f"¥{dp:.2f}" if dp is not None else "¥?"
        if ap is not None and dp is not None and abs(ap - dp) >= 0.5:
            price_str += f"(官¥{ap:.2f})"
        comm_str = f"{cand['commission_rate']:.1f}%" if cand["commission_rate"] is not None else "-"
        hl = str(di.get("card_highlight") or "").strip()
        hl_part = f" [{hl}]" if hl else ""
        print(
            f"{idx:02d}. [{rel_tag}] {cand['platform'].upper():6s} | {price_str:18s} | "
            f"佣{comm_str:5s} | {mall[:14]:14s} | {title[:46]}{hl_part}"
        )
        print(f"    依据: {_format_candidate_tags(cand)}")
        if not cand["price_is_reliable"] and cand["price_reliability_reason"]:
            print(f"    门槛提示: {cand['price_reliability_reason']}")

    print("-" * 92)
    if replace_summary is not None:
        print(
            f"✅ 已覆盖本地账号收藏夹: 手机号 {replace_summary['phone']} "
            f"(uid={replace_summary['uid']}, 昵称={replace_summary['nickname'] or '-'}) | "
            f"原 {replace_summary['old_count']} 条 -> 现 {replace_summary['new_count']} 条"
        )
        print("👉 请直接用该手机号登录前端，在「我的收藏」中按推荐顺序逐条查看商品详情与购买教程。")
    else:
        print("ℹ️ 本次为只读预览模式；如需覆盖测试账号收藏夹，请追加: --phone 13348823174 --replace-favorites")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="基于可靠基石生成企微推品榜单，并可选覆盖本地测试账号收藏夹")
    parser.add_argument("--hours", type=float, default=24.0, help="线报回溯时间窗口（小时，默认 24）")
    parser.add_argument("--user-proven-hours", type=float, default=168.0, help="A1 用户实证商品回溯窗口（小时，默认 168）")
    parser.add_argument("--limit", type=int, default=30, help="最终输出/写入数量（默认 30，上限 500）")
    parser.add_argument("--min-community-sites", type=int, default=2, help="B4 独立社区共振最低站点数（默认 2）")
    parser.add_argument("--staple-percentile", type=float, default=0.15, help="A3 同质化刚需单价分位阈值（默认 0.15 即 P15）")
    parser.add_argument(
        "--reliability",
        choices=("all", "reliable", "high"),
        default="all",
        help="门槛过滤: all=全部, reliable=仅人人直接可买, high=仅高门槛神价",
    )
    parser.add_argument("--skip-live-verify", action="store_true", help="跳过发前实时官方验活，仅离线筛选")
    parser.add_argument("--verify-external-coupons", action="store_true", help="验活时同时调用适配器核验外链优惠券")
    parser.add_argument("--phone", type=str, default="", help="目标测试账号手机号（例如 13348823174）")
    parser.add_argument("--replace-favorites", action="store_true", help="显式覆盖 --phone 对应账号的收藏夹")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_console_encoding()
    args = build_arg_parser().parse_args(argv)
    limit = max(1, min(MAX_FAVORITES_PER_USER, int(args.limit or 30)))

    if args.replace_favorites and not str(args.phone or "").strip():
        print("❌ 使用 --replace-favorites 时必须同时指定 --phone <手机号>")
        return 2

    db = gen_db_object()
    try:
        candidates, meta = select_and_rank_candidates(
            db,
            hours=args.hours,
            user_proven_hours=args.user_proven_hours,
            min_community_sites=args.min_community_sites,
            staple_percentile=args.staple_percentile,
            reliability=args.reliability,
        )

        dropped: List[Tuple[Dict[str, Any], str]] = []
        if not args.skip_live_verify and candidates:
            verify_cap = max(limit * 2, 40)
            candidates, dropped = verify_candidates_live(
                db,
                candidates,
                verify_cap=verify_cap,
                check_external_coupons=args.verify_external_coupons,
            )

        final_list = candidates[:limit]
        replace_summary = None
        if args.replace_favorites:
            replace_summary = replace_user_favorites(db, args.phone, final_list)

        print_report(
            final_list,
            meta=meta,
            dropped=dropped,
            live_verified=not args.skip_live_verify,
            replace_summary=replace_summary,
        )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
