# -*- coding: utf-8 -*-
"""
好价在架有效性单一裁判服务 (SSOT)。

职责边界（高内聚、低耦合、唯一真源）：
1. 统一事实裁决与持久化 (`arbitrate_and_expire_formal_deals` / `reconcile_product_deal_validity`)：
   读取正式表 `products` 中的最新官方商品状态，交由 `evaluate_deal_validity_against_snapshot`
   与入库瞬间快照 `deal_info.official_snapshot` 做纯客观对比：
   - 官方下架 / 取消推广 (`is_off_promotion=True`)
   - 外链优惠券经实测确认失效 / 领光
   - 官方券消失、面额缩水、超过有效期或库存领光 (`total > 0 and remain <= 0`)
   - 官方实价较入库基准涨幅严格超过 5%
   全仓无论是详情页实时刷新、列表预取批量刷新、外链复核还是后台本地定时扫库，
   一律复用同一套仲裁、落库、回写 `display_ended_at` 与清缓存闭环。
2. 统一外链优惠券 Fail-Closed 复核 (`check_external_coupon_links_dead` / `verify_and_reconcile_external_coupons`)：
   仅全部可测外链明确返回死券/过期/领光信号时判失效，网络抖动/限流/冷却一律放过；
   供详情页按需异步复核与首页门面巡检共用。
3. 首页门面极简巡检 (`DealValidityReferee`)：
   放弃全库冷门盲巡检，仅守首页首屏高曝光窗口 (`frontpage_window`，按真实首页曝光顺序索引截取)
   内久未刷新官网状态的活跃好价；并周期性执行零接口消耗的本地全库客观算账。
"""
from __future__ import annotations

import datetime
import logging
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from pymongo import UpdateOne

from cache import BOOM_SORT_CACHE, clear_cached_deal_tip
from infrastructure.api_governance import api_caller_context
from models.deal_constants import (
    DEAL_ACTIVE_REFRESH_INTERVAL_SECONDS,
    DEAL_ACTIVE_REFRESH_LIMIT_PER_PLATFORM,
    DEAL_FRONTPAGE_GUARD_WINDOW,
    DEAL_FRONTPAGE_STALE_REFRESH_HOURS,
    DEAL_PRICE_INCREASE_RATIO,
    DEFAULT_NORMAL_RELIABILITY_SCORE,
    DEFAULT_RAW_COLLECTION_NAME,
    evaluate_deal_validity_against_snapshot,
    resolve_reliability_score,
)
from models.product import ProductRef, normalize_platform

logger = logging.getLogger("deal_pool_scheduler")

DEAL_VALIDITY_PROJECTION: Dict[str, int] = {
    "_id": 1,
    "platform": 1,
    "product_id": 1,
    "activity_price": 1,
    "price": 1,
    "original_price": 1,
    "coupon_amount": 1,
    "saved_price": 1,
    "has_coupon": 1,
    "coupon_info": 1,
    "is_off_promotion": 1,
    "deal_info.is_deal_tip": 1,
    "deal_info.source_site": 1,
    "deal_info.source_item_id": 1,
    "deal_info.official_snapshot": 1,
    "deal_info.coupon_links": 1,
}

_TRANSIENT_COUPON_ERROR_CODES = frozenset({
    "NETWORK_ERROR",
    "TIMEOUT",
    "RATE_LIMIT",
    "SERVICE_UNAVAILABLE",
    "DEGRADED_PRODUCT",
    "CONFIG_ERROR",
    "INTERNAL_ERROR",
})
_CONFIRMED_DEAD_COUPON_CODES = frozenset({
    "PRODUCT_OFF_PROMOTION",
    "COUPON_UNAVAILABLE",
    "COUPON_EXPIRED",
})
_CONFIRMED_DEAD_COUPON_MARKERS = (
    "领完",
    "抢光",
    "已过期",
    "已失效",
    "优惠券无效",
    "优惠券不存在",
    "已下架",
    "取消推广",
    "不在推广",
)


def _to_naive_utc(dt_val: Optional[datetime.datetime] = None) -> datetime.datetime:
    if isinstance(dt_val, datetime.datetime):
        if dt_val.tzinfo is not None:
            return dt_val.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        return dt_val
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _is_confirmed_dead_coupon_response(res: Any) -> bool:
    """严格 Fail-Closed 判定外链券返回是否可确凿认定已死；网络波动/限流/冷却一律放过。"""
    if not isinstance(res, dict) or res.get("status") == "success":
        return False
    if res.get("detail_lookup_failed") or res.get("catalog_cooling"):
        return False
    code = str(res.get("error_code") or "").strip().upper()
    if code in _TRANSIENT_COUPON_ERROR_CODES:
        return False
    if code in _CONFIRMED_DEAD_COUPON_CODES:
        return True
    msg = str(res.get("error_msg") or "").strip()
    return any(marker in msg for marker in _CONFIRMED_DEAD_COUPON_MARKERS)


def _resolve_raw_collection(formal_col: Any, raw_col: Optional[Any] = None) -> Optional[Any]:
    """安全解析用于回写 `display_ended_at` 的初步表集合；测试桩无对应集合时返回 None。"""
    if raw_col is not None:
        return raw_col
    db = getattr(formal_col, "database", None)
    if db is None:
        return None
    getter = getattr(db, "get_collection", None)
    if not callable(getter):
        return None
    try:
        cand = getter(DEFAULT_RAW_COLLECTION_NAME)
        if cand is not None and cand is not formal_col and hasattr(cand, "bulk_write"):
            return cand
    except Exception:
        return None
    return None


def _invalidate_deal_caches(
    expired_keys: Iterable[Tuple[str, str]],
    *,
    on_formal_updated: Optional[Callable[[], None]] = None,
) -> None:
    keys = [(p, pid) for p, pid in expired_keys if p and pid]
    if 0 < len(keys) <= 20:
        for plat, pid in keys:
            clear_cached_deal_tip(plat, pid)
    else:
        clear_cached_deal_tip()
    BOOM_SORT_CACHE.clear()
    if callable(on_formal_updated):
        try:
            on_formal_updated()
        except Exception as exc:
            logger.warning("好价失效后唤醒回调异常: %s", exc)


def arbitrate_and_expire_formal_deals(
    formal_col: Any,
    *,
    raw_col: Optional[Any] = None,
    query_filter: Optional[Dict[str, Any]] = None,
    now_utc: Optional[datetime.datetime] = None,
    dead_coupon_keys: Optional[Set[Tuple[str, str]]] = None,
    price_increase_ratio: float = DEAL_PRICE_INCREASE_RATIO,
    invalidate_caches: bool = False,
    on_formal_updated: Optional[Callable[[], None]] = None,
) -> Dict[Tuple[str, str], str]:
    """
    全仓唯一的好价客观有效性仲裁与失效持久化入口（SSOT）。

    可同时服务于：
    - 全库零接口消耗定时扫库 (`query_filter={"deal_info.is_deal_tip": True}`)
    - 单品实时刷新/预取/下架/外链死券后的即时闭环摘标 (带 `(platform, product_id)` 过滤)
    返回本次实际摘标成功的 `{(platform, product_id): expire_reason}` 映射。
    """
    if formal_col is None or not hasattr(formal_col, "find"):
        return {}

    ref_now = _to_naive_utc(now_utc)
    ref_now_ts = ref_now.replace(tzinfo=datetime.timezone.utc).timestamp()

    dead_set = {
        (normalize_platform(p, default=""), str(pid or "").strip())
        for p, pid in (dead_coupon_keys or set())
        if p and pid
    }
    flt: Dict[str, Any] = dict(query_filter) if isinstance(query_filter, dict) else {}
    flt.setdefault("deal_info.is_deal_tip", True)

    try:
        expiring_raw_keys: List[Tuple[str, str]] = []
        seen_raw_keys: Set[Tuple[str, str]] = set()
        exp_ops: List[UpdateOne] = []
        expired_reasons: Dict[Tuple[str, str], str] = {}

        for exp_doc in formal_col.find(flt, DEAL_VALIDITY_PROJECTION):
            if not isinstance(exp_doc, dict):
                continue
            plat = normalize_platform(exp_doc.get("platform"), default="")
            pid = str(exp_doc.get("product_id") or "").strip()
            is_valid, reason = evaluate_deal_validity_against_snapshot(
                exp_doc,
                now_ts=ref_now_ts,
                dead_coupon=((plat, pid) in dead_set) if plat and pid else False,
                price_increase_ratio=price_increase_ratio,
            )
            if is_valid:
                continue

            if "_id" in exp_doc and exp_doc["_id"] is not None:
                target_flt: Dict[str, Any] = {"_id": exp_doc["_id"], "deal_info.is_deal_tip": True}
            elif plat and pid:
                target_flt = {"platform": plat, "product_id": pid, "deal_info.is_deal_tip": True}
            else:
                continue

            exp_ops.append(
                UpdateOne(
                    target_flt,
                    {
                        "$set": {
                            "deal_info.is_deal_tip": False,
                            "deal_info.expired_at": ref_now,
                            "deal_info.expire_reason": reason,
                            "deal_info.updated_at": ref_now,
                        }
                    },
                    upsert=False,
                )
            )
            if plat and pid:
                expired_reasons[(plat, pid)] = reason
            di = exp_doc.get("deal_info") if isinstance(exp_doc.get("deal_info"), dict) else None
            if isinstance(di, dict):
                s_site = str(di.get("source_site") or "").strip()
                s_id = str(di.get("source_item_id") or "").strip()
                if s_site and s_id and (s_site, s_id) not in seen_raw_keys:
                    seen_raw_keys.add((s_site, s_id))
                    expiring_raw_keys.append((s_site, s_id))

        if not exp_ops:
            return {}

        if hasattr(formal_col, "bulk_write"):
            res = formal_col.bulk_write(exp_ops, ordered=False)
            modified = int(getattr(res, "modified_count", 0) or 0)
        elif hasattr(formal_col, "update_one"):
            modified = 0
            for op in exp_ops:
                u_res = formal_col.update_one(op._filter, op._doc, upsert=False)
                modified += int(getattr(u_res, "modified_count", 0) or 0)
        else:
            return {}

        if modified <= 0:
            return {}

        resolved_raw = _resolve_raw_collection(formal_col, raw_col)
        if expiring_raw_keys and resolved_raw is not None:
            try:
                end_ops = [
                    UpdateOne(
                        {
                            "source_site": s_site,
                            "source_item_id": s_id,
                            "display_started_at": {"$exists": True},
                            "display_ended_at": {"$exists": False},
                        },
                        {"$set": {"display_ended_at": ref_now}},
                        upsert=False,
                    )
                    for s_site, s_id in expiring_raw_keys
                ]
                if end_ops:
                    resolved_raw.bulk_write(end_ops, ordered=False)
            except Exception as exc_raw:
                logger.warning("回写失效好价结束展示时间 (`display_ended_at`) 异常: %s", exc_raw)

        if invalidate_caches:
            _invalidate_deal_caches(expired_reasons.keys(), on_formal_updated=on_formal_updated)
        return expired_reasons
    except Exception as exc:
        logger.warning("清理失效好价标识 (`deal_info.is_deal_tip`) 异常: %s", exc)
        return {}


def reconcile_product_deal_validity(
    formal_col: Any,
    platform: str,
    product_id: str = "",
    *,
    goods_sign: str = "",
    raw_col: Optional[Any] = None,
    dead_coupon: bool = False,
    now_utc: Optional[datetime.datetime] = None,
    price_increase_ratio: float = DEAL_PRICE_INCREASE_RATIO,
    invalidate_caches: bool = True,
) -> Optional[str]:
    """单品官方状态更新或外链死券确认后的即时客观裁决闭环（命中主键索引 O(1)）。"""
    plat = normalize_platform(platform, default="")
    pid = str(product_id or "").strip()
    sign = str(goods_sign or "").strip()
    if not plat or (not pid and not sign) or formal_col is None or not hasattr(formal_col, "find"):
        return None

    flt: Dict[str, Any] = {"platform": plat, "deal_info.is_deal_tip": True}
    if pid:
        flt["product_id"] = pid
    else:
        flt["goods_sign"] = sign

    dead_keys: Optional[Set[Tuple[str, str]]] = None
    if dead_coupon:
        if pid:
            dead_keys = {(plat, pid)}
        else:
            # 仅有 goods_sign 时先查出真实 product_id 供 dead_coupon_keys 精确对齐
            found = formal_col.find_one(flt, {"product_id": 1}) if hasattr(formal_col, "find_one") else None
            found_pid = str((found or {}).get("product_id") or "").strip()
            if found_pid:
                flt["product_id"] = found_pid
                flt.pop("goods_sign", None)
                dead_keys = {(plat, found_pid)}

    expired = arbitrate_and_expire_formal_deals(
        formal_col,
        raw_col=raw_col,
        query_filter=flt,
        now_utc=now_utc,
        dead_coupon_keys=dead_keys,
        price_increase_ratio=price_increase_ratio,
        invalidate_caches=invalidate_caches,
    )
    if not expired:
        return None
    if pid and (plat, pid) in expired:
        return expired[(plat, pid)]
    return next(iter(expired.values()))


def has_verifiable_coupon_links(coupon_links: Any) -> bool:
    """判断优惠券列表是否包含可发往上游实测的 HTTP(S) 外链。"""
    if not isinstance(coupon_links, list):
        return False
    return any(
        isinstance(entry, dict)
        and str(entry.get("url") or "").strip().lower().startswith(("http://", "https://"))
        for entry in coupon_links
    )


def check_external_coupon_links_dead(
    platform: str,
    coupon_links: Any,
    adapter_getter: Callable[[str], Any],
    *,
    stop_event: Optional[threading.Event] = None,
) -> bool:
    """
    对单条商品的外链优惠券列表执行 Fail-Closed 实测复核（SSOT）：
    仅当所有可测 HTTP(S) 外链均明确返回死券/过期/领光信号时返回 True；
    只要任一外链存活，或遇到网络抖动/超时/限流/冷却，一律返回 False 绝不错杀。
    """
    plat = normalize_platform(platform, default="")
    if not plat or not callable(adapter_getter) or not isinstance(coupon_links, list):
        return False
    links = [
        entry
        for entry in coupon_links
        if isinstance(entry, dict)
        and str(entry.get("url") or "").strip().lower().startswith(("http://", "https://"))
    ]
    if not links:
        return False

    checked = 0
    alive = 0
    dead = 0
    for entry in links:
        if stop_event is not None and stop_event.is_set():
            return False
        url = str(entry.get("url") or "").strip()
        link_plat = normalize_platform(entry.get("platform") or plat, default=plat)
        try:
            adapter = adapter_getter(link_plat)
        except Exception:
            adapter = None
        resolve_fn = getattr(adapter, "resolve_and_convert_universal", None) if adapter is not None else None
        if not callable(resolve_fn) or getattr(adapter, "active", True) is False:
            continue
        checked += 1
        try:
            with api_caller_context("background"):
                res = resolve_fn(url)
        except Exception:
            continue
        if isinstance(res, dict) and res.get("status") == "success":
            alive += 1
            break
        if _is_confirmed_dead_coupon_response(res):
            dead += 1

    return checked > 0 and alive == 0 and dead == checked


def verify_and_reconcile_external_coupons(
    formal_col: Any,
    platform: str,
    product_id: str,
    adapter_getter: Callable[[str], Any],
    *,
    raw_col: Optional[Any] = None,
    stop_event: Optional[threading.Event] = None,
) -> Optional[str]:
    """按需单品外链券异步复核 + 死券即时摘标闭环（供详情页预取队列直接复用）。"""
    plat = normalize_platform(platform, default="")
    pid = str(product_id or "").strip()
    if (
        not plat
        or not pid
        or formal_col is None
        or not hasattr(formal_col, "find_one")
        or not callable(adapter_getter)
    ):
        return None

    try:
        doc = formal_col.find_one(
            {"platform": plat, "product_id": pid, "deal_info.is_deal_tip": True},
            {"_id": 0, "deal_info.coupon_links": 1},
        )
    except Exception as exc:
        logger.warning("读取待复核外链券失败 | 平台[%s] 商品[%s]: %s", plat, pid, exc)
        return None
    if not isinstance(doc, dict):
        return None
    di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
    links = di.get("coupon_links")
    if not has_verifiable_coupon_links(links):
        return None
    if not check_external_coupon_links_dead(plat, links, adapter_getter, stop_event=stop_event):
        return None
    return reconcile_product_deal_validity(
        formal_col,
        plat,
        pid,
        raw_col=raw_col,
        dead_coupon=True,
        invalidate_caches=True,
    )


class DealValidityReferee:
    """好价有效性事实裁判 + 首页门面高曝光陈旧好价轻量巡检协调器。"""

    def __init__(
        self,
        repo: Any,
        *,
        formal_col: Optional[Any] = None,
        product_service: Optional[Any] = None,
        product_service_factory: Optional[Callable[[], Any]] = None,
        adapter_getter: Optional[Callable[[str], Any]] = None,
        stale_refresh_hours: float = DEAL_FRONTPAGE_STALE_REFRESH_HOURS,
        frontpage_window: int = DEAL_FRONTPAGE_GUARD_WINDOW,
        refresh_limit_per_platform: int = DEAL_ACTIVE_REFRESH_LIMIT_PER_PLATFORM,
        active_refresh_interval_seconds: float = DEAL_ACTIVE_REFRESH_INTERVAL_SECONDS,
        price_increase_ratio: float = DEAL_PRICE_INCREASE_RATIO,
        source_site: Optional[str] = None,
        on_formal_updated: Optional[Callable[[], None]] = None,
    ):
        self.repo = repo
        self._formal_col = formal_col
        self._product_service = product_service
        self._product_service_factory = product_service_factory
        self._adapter_getter = adapter_getter
        self.stale_refresh_hours = max(1.0, float(stale_refresh_hours))
        self.frontpage_window = max(1, int(frontpage_window))
        self.refresh_limit_per_platform = max(1, min(20, int(refresh_limit_per_platform)))
        self.active_refresh_interval_seconds = max(0.0, float(active_refresh_interval_seconds))
        self.price_increase_ratio = max(0.0, float(price_increase_ratio))
        self.source_site = str(source_site or "").strip() or None
        self.on_formal_updated = on_formal_updated
        self._refresh_lock = threading.Lock()
        self._has_refreshed_once = False
        self._last_refresh_mono = 0.0

    @property
    def formal_col(self):
        return self._formal_col if self._formal_col is not None else getattr(self.repo, "formal_col", None)

    def _resolve_product_service(self):
        if self._product_service is not None:
            return self._product_service
        if callable(self._product_service_factory):
            try:
                self._product_service = self._product_service_factory()
            except Exception as exc:
                logger.warning("初始化裁判刷新用 ProductService 失败: %s", exc)
                return None
        return self._product_service

    def _has_active_refresh_capability(self) -> bool:
        return self._product_service is not None or callable(self._product_service_factory)

    def select_stale_priority_deals(
        self,
        *,
        now_utc: Optional[datetime.datetime] = None,
    ) -> List[Dict[str, Any]]:
        """
        仅从首页首屏高曝光窗口 (`frontpage_window`，按真实首页曝光顺序索引截取) 中，
        筛选官网数据已超过 `stale_refresh_hours` 未刷新的有快照活跃好价；
        绝不扫描冷门沉底库，门面全部新鲜时零接口消耗。
        """
        col = self.formal_col
        if col is None:
            return []
        ref_now = _to_naive_utc(now_utc)
        stale_cutoff = ref_now - datetime.timedelta(hours=self.stale_refresh_hours)
        flt: Dict[str, Any] = {
            "deal_info.is_deal_tip": True,
            "is_off_promotion": {"$ne": True},
            "deal_info.official_snapshot": {"$exists": True, "$ne": None},
        }
        if self.source_site:
            flt["deal_info.source_site"] = self.source_site

        proj = {
            "_id": 0,
            "platform": 1,
            "product_id": 1,
            "goods_id": 1,
            "goods_sign": 1,
            "user_stats_score": 1,
            "updated_at": 1,
            "detail_updated_at": 1,
            "deal_info.reliability_score": 1,
            "deal_info.publish_ts": 1,
            "deal_info.coupon_links": 1,
            "deal_info.official_snapshot": 1,
        }
        by_plat: Dict[str, List[Dict[str, Any]]] = {}
        try:
            cursor = col.find(flt, proj)
            if hasattr(cursor, "sort"):
                cursor = cursor.sort([("user_stats_score", -1), ("updated_at", -1)])
            if hasattr(cursor, "limit"):
                cursor = cursor.limit(self.frontpage_window)
            for doc in cursor:
                if not isinstance(doc, dict):
                    continue
                di = doc.get("deal_info")
                if not isinstance(di, dict) or not isinstance(di.get("official_snapshot"), dict):
                    continue
                fresh_dt = doc.get("detail_updated_at")
                if not isinstance(fresh_dt, datetime.datetime):
                    fresh_dt = doc.get("updated_at")
                if isinstance(fresh_dt, datetime.datetime) and _to_naive_utc(fresh_dt) >= stale_cutoff:
                    continue
                plat = normalize_platform(doc.get("platform"), default="")
                pid = str(doc.get("product_id") or "").strip()
                if not plat or not pid:
                    continue
                by_plat.setdefault(plat, []).append(doc)
        except Exception as exc:
            logger.warning("筛选首页门面陈旧好价候选异常: %s", exc)
            return []

        selected: List[Dict[str, Any]] = []
        for plat, docs in by_plat.items():
            docs.sort(
                key=lambda d: (
                    resolve_reliability_score(
                        (d.get("deal_info") or {}).get("reliability_score"),
                        default=DEFAULT_NORMAL_RELIABILITY_SCORE,
                    ),
                    float(d.get("user_stats_score") or 0.0),
                    float((d.get("deal_info") or {}).get("publish_ts") or 0.0),
                ),
                reverse=True,
            )
            selected.extend(docs[: self.refresh_limit_per_platform])
        return selected

    def refresh_official_states(
        self,
        candidates: List[Dict[str, Any]],
        *,
        stop_event: Optional[threading.Event] = None,
    ) -> int:
        """批量刷新候选商品的官方客观数据（每平台最多 20 条/批）。"""
        if not candidates:
            return 0
        ps = self._resolve_product_service()
        if ps is None or not hasattr(ps, "prefetch_product_details_batch"):
            return 0

        refs_by_plat: Dict[str, List[ProductRef]] = {}
        for doc in candidates:
            plat = normalize_platform(doc.get("platform"), default="")
            pid = str(doc.get("product_id") or "").strip()
            gid = str(doc.get("goods_id") or pid).strip()
            sign = str(doc.get("goods_sign") or "").strip()
            if not plat or (not gid and not sign):
                continue
            refs_by_plat.setdefault(plat, []).append(ProductRef(plat, gid or sign, sign or None))

        refreshed = 0
        batch_cap = self.refresh_limit_per_platform
        for plat, refs in refs_by_plat.items():
            if stop_event is not None and stop_event.is_set():
                break
            for idx in range(0, len(refs), batch_cap):
                if stop_event is not None and stop_event.is_set():
                    break
                chunk = refs[idx : idx + batch_cap]
                try:
                    outcomes = ps.prefetch_product_details_batch(
                        chunk,
                        stop_event=stop_event,
                        refresh_ahead_seconds=0.0,
                    )
                    if isinstance(outcomes, dict):
                        refreshed += sum(
                            1
                            for out in outcomes.values()
                            if str(getattr(out, "status", "") or "").lower() != "error"
                        )
                except Exception as exc:
                    logger.warning("批量刷新首页门面好价官网状态异常 | 平台[%s]: %s", plat, exc)
        return refreshed

    def verify_external_coupon_links(
        self,
        candidates: List[Dict[str, Any]],
        *,
        stop_event: Optional[threading.Event] = None,
    ) -> Set[Tuple[str, str]]:
        """复用统一外链券 Fail-Closed 复核函数校验候选外链，仅全部外链明确死券时判失效。"""
        dead_keys: Set[Tuple[str, str]] = set()
        if not candidates or not callable(self._adapter_getter):
            return dead_keys

        for doc in candidates:
            if stop_event is not None and stop_event.is_set():
                break
            plat = normalize_platform(doc.get("platform"), default="")
            pid = str(doc.get("product_id") or "").strip()
            di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
            if not plat or not pid or not has_verifiable_coupon_links(di.get("coupon_links")):
                continue
            if check_external_coupon_links_dead(
                plat,
                di.get("coupon_links"),
                self._adapter_getter,
                stop_event=stop_event,
            ):
                dead_keys.add((plat, pid))
        return dead_keys

    def _split_remaining_active_candidates(
        self,
        candidates: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], int]:
        """统计刷新过程中已被即时闭环摘标的候选数，并仅对仍在架的候选继续测外链券。"""
        col = self.formal_col
        if not candidates or col is None or not hasattr(col, "find"):
            return candidates, 0
        key_pairs = [
            (normalize_platform(d.get("platform"), default=""), str(d.get("product_id") or "").strip())
            for d in candidates
        ]
        valid_pairs = [(p, pid) for p, pid in key_pairs if p and pid]
        if not valid_pairs:
            return candidates, 0
        try:
            still_active: Set[Tuple[str, str]] = set()
            cursor = col.find(
                {
                    "$or": [{"platform": p, "product_id": pid} for p, pid in valid_pairs],
                    "deal_info.is_deal_tip": True,
                },
                {"_id": 0, "platform": 1, "product_id": 1},
            )
            for row in cursor:
                if isinstance(row, dict):
                    still_active.add(
                        (normalize_platform(row.get("platform"), default=""), str(row.get("product_id") or "").strip())
                    )
        except Exception:
            return candidates, 0

        remaining: List[Dict[str, Any]] = []
        already_expired = 0
        for doc, pair in zip(candidates, key_pairs):
            if pair[0] and pair[1] and pair not in still_active:
                already_expired += 1
            else:
                remaining.append(doc)
        return remaining, already_expired

    def run_once(
        self,
        *,
        now_utc: Optional[datetime.datetime] = None,
        force_active_refresh: bool = False,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """执行一次完整裁判周期：必要时刷新首页门面官网状态 -> 复核仍在架外链券 -> 零接口全库本地客观算账。"""
        ref_now = _to_naive_utc(now_utc)
        refreshed_count = 0
        expired_during_refresh = 0
        candidates: List[Dict[str, Any]] = []
        dead_keys: Set[Tuple[str, str]] = set()

        with self._refresh_lock:
            now_mono = time.monotonic()
            should_refresh = force_active_refresh or (
                self._has_active_refresh_capability()
                and (
                    not self._has_refreshed_once
                    or (now_mono - self._last_refresh_mono) >= self.active_refresh_interval_seconds
                )
            )
            if should_refresh and self._resolve_product_service() is not None:
                candidates = self.select_stale_priority_deals(now_utc=ref_now)
                if candidates:
                    refreshed_count = self.refresh_official_states(candidates, stop_event=stop_event)
                    remaining_active, expired_during_refresh = self._split_remaining_active_candidates(candidates)
                    dead_keys = self.verify_external_coupon_links(remaining_active, stop_event=stop_event)
                self._has_refreshed_once = True
                self._last_refresh_mono = now_mono

        expire_kwargs: Dict[str, Any] = {
            "now_utc": ref_now,
            "price_increase_ratio": self.price_increase_ratio,
        }
        if self.source_site:
            expire_kwargs["source_site"] = self.source_site
        if dead_keys:
            expire_kwargs["dead_coupon_keys"] = dead_keys

        sweep_expired = int(self.repo.expire_stale_formal_deals(**expire_kwargs) or 0)
        total_expired = expired_during_refresh + sweep_expired
        if total_expired > 0:
            _invalidate_deal_caches((), on_formal_updated=self.on_formal_updated)

        return {
            "candidates_checked": len(candidates),
            "refreshed_count": refreshed_count,
            "dead_coupon_count": len(dead_keys),
            "expired_count": total_expired,
        }


def build_scheduler_product_service(repo: Any, formal_collection_name: str):
    """为好价有效性裁判构建复用仓储数据库连接与正式表名的 ProductService。"""
    from repositories.product_repo import ProductRepository
    from services.product_service import ProductService

    target_col = str(formal_collection_name or ProductRepository.COLLECTION_NAME).strip()
    if target_col == ProductRepository.COLLECTION_NAME:
        prod_repo = ProductRepository(db_instance=repo.db)
    else:
        class _CustomFormalProductRepository(ProductRepository):
            COLLECTION_NAME = target_col

        prod_repo = _CustomFormalProductRepository(db_instance=repo.db)
    return ProductService(product_repo=prod_repo)
