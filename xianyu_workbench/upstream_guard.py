# -*- coding: utf-8 -*-
"""
货源守门员（Upstream Guard · 模块 1）：
================================================================================
全工作台唯一关于「上游是否仍在推广、当前拿货真实底价多少、是否价格倒挂」的裁决中心。
职责边界：
- 只负责读取主站商品档案 + 调用上游官方只读接口 + 写回选品核价缓存；
- 绝不触碰闲鱼账号、绝不决定如何上架/下架/回复买家。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .bridge import ensure_mobile_web_on_path
from .repo import (
    WorkbenchRepository,
    _parse_utc_dt,
    clean_id,
    iso_utc,
    listing_sell_price,
    normalize_platform,
    parse_positive_price,
)

PRICE_CHANGE_EPSILON = 0.01

_OFF_PROMO_ERR_CODES = frozenset({
    "PRODUCT_OFF_PROMOTION",
    "GOODS_NOT_FOUND",
    "ITEM_NOT_FOUND",
    "ITEM_OFF_SHELF",
    "PRODUCT_NOT_FOUND",
})


def _parse_upstream_detail_result(res: Any) -> Dict[str, Any]:
    """统一归一化官方单品或批量详情响应，绝不在网络异常时误判下架。"""
    if not isinstance(res, dict):
        return {"ok": False, "off_promotion": False, "error_code": "INVALID_RESPONSE", "error_msg": "上游返回格式异常"}
    err_code = str(res.get("error_code") or "").strip().upper()
    is_off = err_code in _OFF_PROMO_ERR_CODES or (
        res.get("status") != "success" and "OFF_PROMOTION" in err_code
    )
    if is_off:
        return {
            "ok": False,
            "off_promotion": True,
            "error_code": err_code or "PRODUCT_OFF_PROMOTION",
            "error_msg": str(res.get("error_msg") or "上游商品已下架或取消推广"),
        }
    if res.get("status") != "success" or not isinstance(res.get("data"), dict):
        return {
            "ok": False,
            "off_promotion": False,
            "error_code": err_code or "UPSTREAM_UNVERIFIED",
            "error_msg": str(res.get("error_msg") or err_code or "上游实时核验未返回成功"),
        }
    data = res["data"]
    live_p = parse_positive_price(data.get("activity_price")) or parse_positive_price(data.get("price"))
    if live_p is None:
        return {"ok": False, "off_promotion": False, "error_code": "MISSING_LIVE_PRICE", "error_msg": "未获取到上游实时价格"}
    return {"ok": True, "live_price": live_p, "data": data}


def default_upstream_verifier(
    platform: str,
    product_id: str,
    goods_sign: str = "",
    *,
    caller_mode: str = "background",
) -> Dict[str, Any]:
    """只读调用主站底层适配器单品接口拿此刻实况（不动底层适配器）。"""
    plat = normalize_platform(platform)
    pid = clean_id(product_id)
    gs = str(goods_sign or "").strip()
    if not plat or not pid:
        return {"ok": False, "off_promotion": False, "error_code": "NO_UPSTREAM", "error_msg": "缺少上游商品标识"}
    try:
        ensure_mobile_web_on_path()
        from adapters import get_adapter
        from infrastructure.api_governance import api_caller_context

        adapter = get_adapter(plat)
        with api_caller_context(caller_mode):
            res = adapter.get_goods_detail(
                goods_id_or_sign=gs or pid,
                goods_id=pid,
                goods_sign=gs or None,
            )
    except Exception as exc:
        return {"ok": False, "off_promotion": False, "error_code": "UPSTREAM_CALL_ERROR", "error_msg": str(exc)}
    return _parse_upstream_detail_result(res)


def default_batch_upstream_verifier(
    entries: Sequence[Tuple[str, str, str]],
    *,
    caller_mode: str = "foreground",
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """按平台合并每批 <=20 条只读调用主站批量详情接口扫价（不动底层适配器）。"""
    results: Dict[Tuple[str, str], Dict[str, Any]] = {}
    grouped: Dict[str, List[Tuple[str, str]]] = {}
    for plat_raw, pid_raw, gs_raw in entries:
        plat = normalize_platform(plat_raw, default="")
        pid = clean_id(pid_raw)
        gs = str(gs_raw or "").strip()
        if not plat or not pid:
            continue
        bucket = grouped.setdefault(plat, [])
        if all(existing_pid != pid for existing_pid, _ in bucket):
            bucket.append((pid, gs))
    if not grouped:
        return results

    try:
        ensure_mobile_web_on_path()
        from adapters import get_adapter
        from adapters.base import ProductRef
        from infrastructure.api_governance import api_caller_context
    except Exception:
        return results

    for plat, pairs in grouped.items():
        try:
            adapter = get_adapter(plat)
        except Exception:
            continue
        batch_limit = max(1, int(getattr(adapter, "BATCH_MAX", 20) or 20))
        with api_caller_context(caller_mode):
            for idx in range(0, len(pairs), batch_limit):
                chunk = pairs[idx : idx + batch_limit]
                ref_entries = [
                    (pid, gs, ProductRef(plat, pid, gs or ""))
                    for pid, gs in chunk
                ]
                refs = [ref for _, _, ref in ref_entries]
                try:
                    raw = adapter.batch_get_goods_details(refs)
                except Exception as exc:
                    for pid, _ in chunk:
                        results[(plat, pid)] = {
                            "ok": False,
                            "off_promotion": False,
                            "error_code": "UPSTREAM_CALL_ERROR",
                            "error_msg": str(exc),
                        }
                    continue
                if isinstance(raw, dict):
                    for pid, gs, ref in ref_entries:
                        single_res = raw.get(ref.key)
                        if single_res is None and gs:
                            single_res = raw.get(gs)
                        if single_res is None and pid:
                            single_res = raw.get(pid)
                        if single_res is not None:
                            results[(plat, pid)] = _parse_upstream_detail_result(single_res)
    return results


def resolve_upstream_state(
    product_doc: Optional[Dict[str, Any]],
    *,
    cache_doc: Optional[Dict[str, Any]] = None,
    live_result: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    唯一真源（SSOT）：解析上游真实状态、有效拿货底价与有效未过期线报。
    若线报过期或官方价暗涨 > 0.01 元，自动作废线报价并回落为官方实时价。
    """
    pdoc = product_doc if isinstance(product_doc, dict) else None
    di = pdoc.get("deal_info") if (pdoc and isinstance(pdoc.get("deal_info"), dict)) else {}

    prod_dts = [
        dt
        for dt in (
            _parse_utc_dt(pdoc.get("updated_at")) if pdoc else None,
            _parse_utc_dt(di.get("updated_at")) if di else None,
        )
        if dt is not None
    ]
    newest_prod_dt = max(prod_dts) if prod_dts else None
    cache_dt = _parse_utc_dt((cache_doc or {}).get("checked_at")) if isinstance(cache_doc, dict) else None
    use_cache = bool(
        isinstance(cache_doc, dict)
        and cache_dt is not None
        and (newest_prod_dt is None or cache_dt >= newest_prod_dt)
    )

    if isinstance(live_result, dict) and live_result.get("off_promotion"):
        live_status = "off_promotion"
    elif isinstance(live_result, dict) and live_result.get("ok"):
        live_status = "online"
    elif use_cache and cache_doc.get("is_off_promotion") is True:
        live_status = "off_promotion"
    elif pdoc is None:
        live_status = "missing"
    elif pdoc.get("is_off_promotion") is True:
        live_status = "off_promotion"
    else:
        live_status = "online"

    api_official = (
        parse_positive_price(live_result.get("live_price"))
        if isinstance(live_result, dict) and live_result.get("ok")
        else None
    )
    cache_official = parse_positive_price(cache_doc.get("official_live_price")) if use_cache else None
    db_official = (
        parse_positive_price(pdoc.get("activity_price")) or parse_positive_price(pdoc.get("price"))
        if pdoc is not None
        else None
    )
    official_live = api_official or cache_official or db_official

    has_deal = bool(di.get("is_deal_tip") is True)
    is_expired = bool(di.get("expired_at"))
    exp_dt = _parse_utc_dt(di.get("expire_time"))
    if exp_dt is not None and exp_dt <= datetime.now(timezone.utc):
        is_expired = True
    deal_price = parse_positive_price(di.get("deal_price"))
    ref_official = parse_positive_price(di.get("official_price")) or (
        parse_positive_price(pdoc.get("activity_price")) if pdoc is not None else None
    )
    official_inflated = bool(
        official_live is not None and ref_official is not None and official_live > ref_official + PRICE_CHANGE_EPSILON
    )
    is_active_deal = bool(
        live_status == "online"
        and has_deal
        and not is_expired
        and not official_inflated
        and deal_price is not None
    )
    if live_status != "online":
        effective_price = None
    elif is_active_deal and deal_price is not None:
        effective_price = deal_price
    else:
        effective_price = official_live

    return {
        "live_status": live_status,
        "live_price": effective_price,
        "official_live_price": official_live,
        "is_active_deal": is_active_deal,
        "deal_price": deal_price if is_active_deal else None,
        "deal_info": di,
        "checked_at": iso_utc(cache_dt) if use_cache and cache_dt is not None else "",
    }


def evaluate_comparison_freshness(
    eval_doc: Optional[Dict[str, Any]],
    product_doc: Optional[Dict[str, Any]],
    *,
    upstream_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """唯一真源（SSOT）：校验比价结论对应的上游拿货价是否仍有效且未涨价。"""
    st = upstream_state if isinstance(upstream_state, dict) else resolve_upstream_state(product_doc)
    ev = eval_doc if isinstance(eval_doc, dict) else {}
    cand = ev.get("candidate_product") if isinstance(ev.get("candidate_product"), dict) else {}

    raw_src = str(
        ev.get("evaluated_price_source") or ev.get("source_type") or cand.get("source_type") or "official"
    ).strip().lower()
    eval_price_source = raw_src if raw_src in ("deal_tip", "official") else "official"
    eval_price = (
        parse_positive_price(ev.get("evaluated_price"))
        or parse_positive_price(ev.get("activity_price"))
        or parse_positive_price(cand.get("activity_price"))
    )
    eval_official_price = (
        parse_positive_price(ev.get("evaluated_official_price"))
        or parse_positive_price(cand.get("verified_official_price"))
        or (eval_price if eval_price_source == "official" else None)
    )

    live_status = str(st.get("live_status") or "missing")
    live_price = st.get("live_price")
    official_live = st.get("official_live_price")

    if live_status == "off_promotion":
        invalid_reason = "off_promotion"
    elif live_status != "online":
        invalid_reason = "product_missing"
    elif live_price is None:
        invalid_reason = "price_unavailable"
    elif eval_price is None:
        invalid_reason = "evaluated_price_missing"
    elif live_price > eval_price + PRICE_CHANGE_EPSILON:
        invalid_reason = "price_risen"
    elif (
        eval_price_source == "deal_tip"
        and eval_official_price is not None
        and official_live is not None
        and official_live > eval_official_price + PRICE_CHANGE_EPSILON
    ):
        invalid_reason = "official_price_risen"
    else:
        invalid_reason = ""

    price_delta = round(live_price - eval_price, 2) if (live_price is not None and eval_price is not None) else None
    price_dropped = bool(price_delta is not None and price_delta < -PRICE_CHANGE_EPSILON)
    return {
        **st,
        "is_valid": not invalid_reason,
        "invalid_reason": invalid_reason,
        "evaluated_price": eval_price,
        "evaluated_price_source": eval_price_source,
        "evaluated_official_price": eval_official_price,
        "price_delta": price_delta,
        "price_dropped": price_dropped,
    }


def evaluate_upstream_health(
    listing_doc: Optional[Dict[str, Any]],
    product_doc: Optional[Dict[str, Any]],
    *,
    live_result: Optional[Dict[str, Any]] = None,
    require_live_ok: bool = False,
) -> Dict[str, Any]:
    """统一裁决选品的活动状态与是否价格倒挂。"""
    lst = listing_doc if isinstance(listing_doc, dict) else {}
    plat = normalize_platform(lst.get("platform"), default="")
    pid = clean_id(lst.get("product_id"))
    sell_price = listing_sell_price(lst)
    cache_doc = lst.get("upstream_cache") if isinstance(lst.get("upstream_cache"), dict) else None
    state = resolve_upstream_state(product_doc, cache_doc=cache_doc, live_result=live_result)

    live_status = state["live_status"]
    live_p = state["live_price"]
    official_p = state["official_live_price"]
    off_alert = live_status == "off_promotion"
    inverted_alert = bool(not off_alert and live_p is not None and sell_price > 0 and live_p > sell_price)
    upstream_alert = bool(off_alert or inverted_alert)

    if off_alert:
        alert_type = "off_promotion"
        alert_reason = "上游活动已失效"
    elif inverted_alert and live_p is not None:
        alert_type = "price_inverted"
        if state["is_active_deal"] and official_p is not None:
            alert_reason = f"上游最新线报价(官价¥{official_p:.2f}) ¥{live_p:.2f} > 售价 ¥{sell_price:.2f}"
        else:
            alert_reason = f"上游涨价（现价¥{live_p:.2f} > 售价¥{sell_price:.2f}）"
    else:
        alert_type = ""
        alert_reason = ""

    base = {
        **state,
        "sell_price": sell_price,
        "off_promotion_alert": off_alert,
        "price_inverted_alert": inverted_alert,
        "upstream_alert": upstream_alert,
        "alert_type": alert_type,
        "alert_reason": alert_reason,
    }
    if not require_live_ok:
        return {
            **base,
            "ok": not upstream_alert,
            "status": "ok" if not upstream_alert else alert_type,
            "reason": alert_reason,
        }

    if not (plat and pid):
        return {**base, "ok": False, "status": "blocked_no_upstream", "reason": "未绑定上游电商商品，无法核验价格"}
    if off_alert:
        err_msg = str((live_result or {}).get("error_msg") or "").strip()
        return {
            **base,
            "ok": False,
            "status": "blocked_off_promotion",
            "reason": f"上游活动已失效或下架（{err_msg}）" if err_msg else "上游商品已失效或下架，禁止上架",
        }
    if not isinstance(live_result, dict) or not live_result.get("ok"):
        err_msg = str((live_result or {}).get("error_msg") or "上游实时状态未确认")
        return {
            **base,
            "ok": False,
            "status": "blocked_upstream_unverified",
            "reason": f"上游实时核验未通过（{err_msg}），保守中止上架",
        }
    if live_p is None or live_p <= 0:
        return {**base, "ok": False, "status": "blocked_upstream_unverified", "reason": "未取得有效上游实时价格，中止上架"}
    if sell_price <= 0:
        return {**base, "ok": False, "status": "blocked_invalid_listing", "reason": "商品售价必须大于 0"}
    if inverted_alert:
        price_desc = (
            f"上游最新线报价(官价¥{official_p:.2f})"
            if state["is_active_deal"] and official_p is not None
            else "上游实时价"
        )
        return {
            **base,
            "ok": False,
            "status": "blocked_price_inverted",
            "reason": f"{price_desc} ¥{live_p:.2f} 高于闲鱼售价 ¥{sell_price:.2f}，已拦截防亏损",
        }
    return {**base, "ok": True, "status": "ok", "reason": "", "official_live_price": official_p or live_p}


class UpstreamGuard:
    """货源守门员：提供「读缓存快检」和「实时联网严检」双模式。"""

    def __init__(
        self,
        repo: WorkbenchRepository,
        *,
        single_verifier: Optional[Callable[..., Dict[str, Any]]] = None,
        batch_verifier: Optional[Callable[..., Dict[Tuple[str, str], Dict[str, Any]]]] = None,
    ) -> None:
        self.repo = repo
        self._single_verifier = single_verifier or default_upstream_verifier
        self._batch_verifier = batch_verifier or default_batch_upstream_verifier

    def check_cached(
        self,
        listing_doc: Optional[Dict[str, Any]],
        product_doc: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """快速模式：零外网请求，结合最新核价缓存与商品档案判健康度（用于列表、看板、AI 门禁）。"""
        lst = listing_doc if isinstance(listing_doc, dict) else {}
        if product_doc is None and lst.get("platform") and lst.get("product_id"):
            product_doc = self.repo.get_product_one(lst["platform"], lst["product_id"])
        return evaluate_upstream_health(lst, product_doc, require_live_ok=False)

    def check_live(
        self,
        owner: str,
        listing_doc: Dict[str, Any],
        *,
        caller_mode: str = "foreground",
    ) -> Dict[str, Any]:
        """严格模式：上架前强制实时联网核验上游价格与推广状态，Fail-Closed 拦截并写回缓存。"""
        plat = normalize_platform(listing_doc.get("platform"), default="")
        pid = clean_id(listing_doc.get("product_id"))
        lid = str(listing_doc.get("listing_id") or "").strip()
        prod = self.repo.get_product_one(plat, pid) if (plat and pid) else None
        gs = str((prod or {}).get("goods_sign") or listing_doc.get("goods_sign") or "").strip()
        live_res = self._single_verifier(plat, pid, gs, caller_mode=caller_mode) if (plat and pid) else None
        verdict = evaluate_upstream_health(listing_doc, prod, live_result=live_res, require_live_ok=True)
        if lid and isinstance(live_res, dict) and (live_res.get("ok") or live_res.get("off_promotion")):
            now = datetime.now(timezone.utc)
            cache_doc = {
                "checked_at": now,
                "is_off_promotion": bool(verdict["live_status"] == "off_promotion"),
                "official_live_price": verdict.get("official_live_price"),
                "effective_live_price": verdict.get("live_price"),
            }
            self.repo.batch_update_listing_upstream_caches(owner, {lid: cache_doc})
        return verdict

    def batch_refresh(
        self,
        owner: str,
        listing_docs: Sequence[Dict[str, Any]],
        *,
        caller_mode: str = "foreground",
    ) -> Dict[str, Dict[str, Any]]:
        """批量联网刷新上游状态并落盘核价缓存，返回 `{listing_id: health}`。"""
        docs = [d for d in listing_docs if isinstance(d, dict) and d.get("listing_id")]
        if not docs:
            return {}
        keys = [(d.get("platform"), d.get("product_id")) for d in docs]
        prod_map = self.repo.batch_get_products(keys)
        entries: List[Tuple[str, str, str]] = []
        for d in docs:
            plat = normalize_platform(d.get("platform"), default="")
            pid = clean_id(d.get("product_id"))
            if not (plat and pid):
                continue
            prod = prod_map.get((plat, pid)) or {}
            gs = str(prod.get("goods_sign") or d.get("goods_sign") or "").strip()
            entries.append((plat, pid, gs))

        live_map = self._batch_verifier(entries, caller_mode=caller_mode) if entries else {}
        now = datetime.now(timezone.utc)
        cache_updates: Dict[str, Dict[str, Any]] = {}
        out: Dict[str, Dict[str, Any]] = {}
        for d in docs:
            lid = str(d.get("listing_id") or "").strip()
            plat = normalize_platform(d.get("platform"), default="")
            pid = clean_id(d.get("product_id"))
            prod = prod_map.get((plat, pid))
            live_res = live_map.get((plat, pid))
            health = evaluate_upstream_health(d, prod, live_result=live_res, require_live_ok=False)
            out[lid] = health
            if isinstance(live_res, dict) and (live_res.get("ok") or live_res.get("off_promotion")):
                cache_updates[lid] = {
                    "checked_at": now,
                    "is_off_promotion": bool(health["live_status"] == "off_promotion"),
                    "official_live_price": health.get("official_live_price"),
                    "effective_live_price": health.get("live_price"),
                }
        if cache_updates:
            self.repo.batch_update_listing_upstream_caches(owner, cache_updates)
        return out
