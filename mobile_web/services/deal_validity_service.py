# -*- coding: utf-8 -*-
"""
好价在架有效性单一裁判服务 (`DealValidityReferee`)。

职责边界（严格解耦）：
1. 定时基于事实哨兵校验：读取正式表 `products` 中的最新官方商品状态，
   与好价入库瞬间记录的 `deal_info.official_snapshot` 做纯客观对比：
   - 官方下架 / 取消推广 (`is_off_promotion=True`)
   - 外链优惠券经实测确认失效 / 领光
   - 官方券消失、面额缩水、超过有效期或库存领光 (`total > 0 and remain <= 0`)
   - 官方实价较入库基准涨幅严格超过 5%
   仅以上条件触发时摘除实时好价标 (`deal_info.is_deal_tip = False`)；不再按固定 72h 盲删。
2. 高优陈旧单主动巡检：定期从正式表中挑选“排序靠前但官网数据长时间未更新”的
   在架好价（且已具备 `official_snapshot`），按每批 <= 20 调用
   `ProductService.prefetch_product_details_batch` 刷新官网状态，并对附带外链券的候选
   做 Fail-Closed 安全复核后，交回统一事实裁判逻辑裁决。
3. 历史无 `official_snapshot` 的存量旧单不做兼容重构与兜底推导（仅检查明确下架与死券）。
"""
from __future__ import annotations

import datetime
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from cache import BOOM_SORT_CACHE, clear_cached_deal_tip
from infrastructure.api_governance import api_caller_context
from models.deal_constants import (
    DEAL_ACTIVE_REFRESH_INTERVAL_SECONDS,
    DEAL_ACTIVE_REFRESH_LIMIT_PER_PLATFORM,
    DEAL_PRICE_INCREASE_RATIO,
    DEAL_STALE_REFRESH_HOURS,
    DEFAULT_NORMAL_RELIABILITY_SCORE,
    resolve_reliability_score,
)
from models.product import ProductRef, normalize_platform

logger = logging.getLogger("deal_pool_scheduler")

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


class DealValidityReferee:
    """好价有效性事实裁判 + 高优陈旧活跃好价主动巡检协调器。"""

    def __init__(
        self,
        repo: Any,
        *,
        formal_col: Optional[Any] = None,
        product_service: Optional[Any] = None,
        product_service_factory: Optional[Callable[[], Any]] = None,
        adapter_getter: Optional[Callable[[str], Any]] = None,
        stale_refresh_hours: float = DEAL_STALE_REFRESH_HOURS,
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
        """按平台挑选排序靠前（高可靠分、高互动热度、较新发布）但官网数据久未更新的活跃有快照好价。"""
        col = self.formal_col
        if col is None:
            return []
        ref_now = _to_naive_utc(now_utc)
        stale_cutoff = ref_now - datetime.timedelta(hours=self.stale_refresh_hours)
        flt: Dict[str, Any] = {
            "deal_info.is_deal_tip": True,
            "deal_info.official_snapshot": {"$exists": True, "$ne": None},
            "$or": [
                {"detail_updated_at": {"$lt": stale_cutoff}},
                {"detail_updated_at": {"$exists": False}, "updated_at": {"$lt": stale_cutoff}},
            ],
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
            for doc in col.find(flt, proj):
                if not isinstance(doc, dict):
                    continue
                di = doc.get("deal_info")
                if not isinstance(di, dict) or not isinstance(di.get("official_snapshot"), dict):
                    continue
                plat = str(doc.get("platform") or "").strip().lower()
                pid = str(doc.get("product_id") or "").strip()
                if not plat or not pid:
                    continue
                by_plat.setdefault(plat, []).append(doc)
        except Exception as exc:
            logger.warning("筛选陈旧高优好价候选异常: %s", exc)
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
        """批量刷新候选商品的官方客观数据（每平台最多 20 条/批），只写商品库，不直接裁决好价。"""
        if not candidates:
            return 0
        ps = self._resolve_product_service()
        if ps is None or not hasattr(ps, "prefetch_product_details_batch"):
            return 0

        refs_by_plat: Dict[str, List[ProductRef]] = {}
        for doc in candidates:
            plat = str(doc.get("platform") or "").strip().lower()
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
                    logger.warning("批量刷新陈旧高优好价官网状态异常 | 平台[%s]: %s", plat, exc)
        return refreshed

    def verify_external_coupon_links(
        self,
        candidates: List[Dict[str, Any]],
        *,
        stop_event: Optional[threading.Event] = None,
    ) -> Set[Tuple[str, str]]:
        """对附带外链优惠券的高优陈旧候选执行 Fail-Closed 复核，仅全部外链明确死券时才判失效。"""
        dead_keys: Set[Tuple[str, str]] = set()
        if not candidates or not callable(self._adapter_getter):
            return dead_keys

        for doc in candidates:
            if stop_event is not None and stop_event.is_set():
                break
            plat = str(doc.get("platform") or "").strip().lower()
            pid = str(doc.get("product_id") or "").strip()
            di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
            links = [
                entry
                for entry in (di.get("coupon_links") or [])
                if isinstance(entry, dict) and str(entry.get("url") or "").strip().lower().startswith(("http://", "https://"))
            ]
            if not plat or not pid or not links:
                continue

            checked = 0
            alive = 0
            dead = 0
            for entry in links:
                url = str(entry.get("url") or "").strip()
                link_plat = normalize_platform(entry.get("platform") or plat, default=plat)
                try:
                    adapter = self._adapter_getter(link_plat)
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

            if checked > 0 and alive == 0 and dead == checked:
                dead_keys.add((plat, pid))
        return dead_keys

    def run_once(
        self,
        *,
        now_utc: Optional[datetime.datetime] = None,
        force_active_refresh: bool = False,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """执行一次完整裁判周期：必要时刷新陈旧高优官网状态 -> 统一客观事实裁决 -> 失效清缓存。"""
        ref_now = _to_naive_utc(now_utc)
        refreshed_count = 0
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
                    dead_keys = self.verify_external_coupon_links(candidates, stop_event=stop_event)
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

        expired_count = int(self.repo.expire_stale_formal_deals(**expire_kwargs) or 0)
        if expired_count > 0:
            clear_cached_deal_tip()
            BOOM_SORT_CACHE.clear()
            if callable(self.on_formal_updated):
                try:
                    self.on_formal_updated()
                except Exception as exc:
                    logger.warning("好价失效后唤醒回调异常: %s", exc)

        return {
            "candidates_checked": len(candidates),
            "refreshed_count": refreshed_count,
            "dead_coupon_count": len(dead_keys),
            "expired_count": expired_count,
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
