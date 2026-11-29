# -*- coding: utf-8 -*-
"""可插拔渠道账号绑定、真实在售同步、手动上下架、发布追踪与声明式选品库对齐服务。"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException

from .bridge import ensure_mobile_web_on_path
from .channels import ChannelRegistry
from .channels.base import SellingChannel
from .client.im_ws import sanitize_peer_nick
from .copy_templates import (
    DEFAULT_TEMPLATE_ID,
    compose_full_description,
    normalize_template_id,
    resolve_listing_template_ids,
    strip_platform_names,
)
from .repo import (
    WorkbenchRepository,
    clean_id,
    evaluate_listing_upstream_health,
    iso_utc,
    listing_sell_price,
    normalize_platform,
    parse_positive_price,
)

_NORM_TITLE_RE = re.compile(r"[\W_]+", re.UNICODE)


def _norm_title(text: Any) -> str:
    return _NORM_TITLE_RE.sub("", str(text or "").lower())


def _normalize_listing_status(raw: Any) -> str:
    s = str(raw or "draft").strip().lower()
    if s in ("online", "offline"):
        return "ready"
    if s == "rejected":
        return "dismissed"
    return s


def build_listing_lookup(
    listings: Sequence[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], List[Tuple[str, Dict[str, Any]]]]:
    """构建选品库 ID 与规范化标题查找索引（SSOT，供在售列表与自动回复共用）。"""
    by_id: Dict[str, Dict[str, Any]] = {}
    by_norm_title: Dict[str, Dict[str, Any]] = {}
    listing_norms: List[Tuple[str, Dict[str, Any]]] = []
    for lst in listings:
        lid = str(lst.get("listing_id") or "").strip()
        if lid:
            by_id[lid] = lst
        nt = _norm_title(lst.get("title"))
        if nt:
            by_norm_title.setdefault(nt, lst)
            listing_norms.append((nt, lst))
    return by_id, by_norm_title, listing_norms


def match_channel_item_listing(
    entry: Dict[str, Any],
    *,
    by_id: Dict[str, Dict[str, Any]],
    by_norm_title: Dict[str, Dict[str, Any]],
    listing_norms: Sequence[Tuple[str, Dict[str, Any]]],
    hist_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """解析渠道商品关联的选品文档、关联方式与 listing_id。"""
    explicit_lid = str(entry.get("listing_id") or "").strip()
    if explicit_lid:
        if explicit_lid in by_id:
            return by_id[explicit_lid], "manual", explicit_lid
        # 曾由工作台发布或关联，现已移出选品库（dismissed）或记录已清理，仍保留溯源以便同步精准下架
        linked_lst = (hist_by_id or {}).get(explicit_lid)
        return linked_lst, "removed", explicit_lid

    ext_norm = _norm_title(entry.get("title"))
    if ext_norm:
        linked_lst: Optional[Dict[str, Any]] = None
        if ext_norm in by_norm_title:
            linked_lst = by_norm_title[ext_norm]
        elif len(ext_norm) >= 10:
            for lnorm, lst in listing_norms:
                if len(lnorm) >= 10 and (ext_norm in lnorm or lnorm in ext_norm):
                    linked_lst = lst
                    break
        if linked_lst is not None:
            resolved_lid = str(linked_lst.get("listing_id") or "").strip()
            if resolved_lid:
                return linked_lst, "auto_title", resolved_lid
    return None, "unlinked", ""


def resolve_channel_item_context(
    repo: WorkbenchRepository,
    owner: str,
    item_doc: Dict[str, Any],
) -> Dict[str, Any]:
    """解析单件渠道商品关联的在售选品与上游商品实时状态。"""
    explicit_lid = str(item_doc.get("listing_id") or "").strip()
    active_listings = (
        [x for x in [repo.get_listing_by_id(owner, explicit_lid)] if x and _normalize_listing_status(x.get("status")) != "dismissed"]
        if explicit_lid
        else repo.list_all_active_listings(owner)
    )
    by_id, by_norm_title, listing_norms = build_listing_lookup(active_listings)
    hist_by_id = repo.batch_get_listings_by_ids(owner, [explicit_lid]) if explicit_lid and explicit_lid not in by_id else {}
    linked_lst, link_mode, resolved_lid = match_channel_item_listing(
        item_doc,
        by_id=by_id,
        by_norm_title=by_norm_title,
        listing_norms=listing_norms,
        hist_by_id=hist_by_id,
    )
    if linked_lst is None or link_mode == "removed":
        return {
            "listing": None,
            "listing_id": resolved_lid,
            "link_mode": link_mode,
            "product": None,
            "upstream_status": "removed" if link_mode == "removed" else "unlinked",
            "upstream_live_price": None,
        }
    plat = normalize_platform(linked_lst.get("platform"))
    pid = clean_id(linked_lst.get("product_id"))
    prod = repo.get_product_one(plat, pid) if (plat and pid) else None
    health = evaluate_listing_upstream_health(linked_lst, prod)
    return {
        "listing": linked_lst,
        "listing_id": resolved_lid,
        "link_mode": link_mode,
        "product": prod,
        "upstream_status": health["live_status"],
        "upstream_live_price": health["live_price"],
        "upstream_official_price": health["official_live_price"],
        "off_promotion_alert": health["off_promotion_alert"],
        "price_inverted_alert": health["price_inverted_alert"],
        "upstream_alert": health["upstream_alert"],
        "upstream_alert_reason": health["alert_reason"],
    }


LOGGER = logging.getLogger("xianyu_workbench.channel_service")

_OFF_PROMO_ERR_CODES = frozenset({
    "PRODUCT_OFF_PROMOTION",
    "GOODS_NOT_FOUND",
    "ITEM_NOT_FOUND",
    "ITEM_OFF_SHELF",
    "PRODUCT_NOT_FOUND",
})


def _parse_upstream_detail_result(res: Any) -> Dict[str, Any]:
    """统一归一化官方单品或批量详情响应，绝不在异常时误判下架。"""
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


def _default_upstream_verifier(
    platform: str,
    product_id: str,
    goods_sign: str = "",
    *,
    caller_mode: str = "background",
) -> Dict[str, Any]:
    """只读调用官方商品详情接口，实证核验上游活动仍在推且拿到当前实时价（不动底层适配器）。"""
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


def _default_batch_upstream_verifier(
    entries: Sequence[Tuple[str, str, str]],
    *,
    caller_mode: str = "foreground",
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """按平台合并每批 <=20 条只读调用官方 batch_get_goods_details 扫价（不动底层适配器）。"""
    results: Dict[Tuple[str, str], Dict[str, Any]] = {}
    grouped: Dict[str, List[Tuple[str, str]]] = {}
    for plat_raw, pid_raw, gs_raw in entries:
        plat = normalize_platform(plat_raw)
        pid = clean_id(pid_raw)
        gs = str(gs_raw or "").strip()
        if not (plat and pid):
            continue
        key = (plat, pid)
        if key not in results:
            results[key] = {"ok": False, "off_promotion": False, "error_code": "PENDING", "error_msg": "尚未核验"}
            grouped.setdefault(plat, []).append((pid, gs))

    if not grouped:
        return {}

    try:
        ensure_mobile_web_on_path()
        from adapters import ProductRef, get_adapter
        from infrastructure.api_governance import api_caller_context
    except Exception as exc:
        for key in list(results.keys()):
            results[key] = {"ok": False, "off_promotion": False, "error_code": "UPSTREAM_IMPORT_ERROR", "error_msg": str(exc)}
        return results

    for plat, pairs in grouped.items():
        try:
            adapter = get_adapter(plat)
        except Exception as exc:
            for pid, _gs in pairs:
                results[(plat, pid)] = {"ok": False, "off_promotion": False, "error_code": "ADAPTER_ERROR", "error_msg": str(exc)}
            continue

        batch_fn = getattr(adapter, "batch_get_goods_details", None)
        if not callable(batch_fn):
            for pid, gs in pairs:
                results[(plat, pid)] = _default_upstream_verifier(plat, pid, gs, caller_mode=caller_mode)
            continue

        for idx in range(0, len(pairs), 20):
            chunk = pairs[idx:idx + 20]
            refs = [ProductRef(plat, pid, gs or None) for pid, gs in chunk]
            try:
                with api_caller_context(caller_mode):
                    batch_map = batch_fn(refs) or {}
            except Exception as exc:
                for pid, _gs in chunk:
                    results[(plat, pid)] = {"ok": False, "off_promotion": False, "error_code": "UPSTREAM_BATCH_ERROR", "error_msg": str(exc)}
                continue

            for (pid, _gs), ref in zip(chunk, refs):
                raw_res = batch_map.get(ref.key) or batch_map.get(pid)
                results[(plat, pid)] = _parse_upstream_detail_result(raw_res)

    return results


_MSG_SHIPPED_TOKENS = (
    "你已发货",
    "卖家已发货",
    "等待买家确认收货",
    "买家已确认收货",
    "交易成功",
    "我完成了评价",
    "快给ta一个评价",
    "已确认收货",
    "快递已完成取件",
)
_MSG_CLOSED_TOKENS = (
    "交易关闭",
    "已取消订单",
    "退款成功",
    "已退款",
    "退款关闭",
)
_MSG_ACTIVE_ORDER_TOKENS = (
    "已付款",
    "我已付款",
    "等待卖家发货",
    "待付款",
    "我已拍下",
)


def _parse_utc_dt(val: Any) -> Optional[datetime]:
    if isinstance(val, datetime):
        return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
    raw = str(val or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _detect_conv_msg_trade_stage(conv: Dict[str, Any]) -> Tuple[str, Optional[datetime]]:
    """按时间逆序识别会话中最新的系统/卡片交易里程碑，返回 (stage, created_at_dt)。"""
    msgs = conv.get("messages") if isinstance(conv, dict) else None
    if not isinstance(msgs, list) or not msgs:
        return "", None
    for m in reversed(msgs):
        if not isinstance(m, dict):
            continue
        if m.get("sender") != "system" and m.get("msg_type") != "card":
            continue
        txt = str(m.get("text") or "").strip().lower()
        if not txt:
            continue
        ts = _parse_utc_dt(m.get("created_at"))
        if any(tok in txt for tok in _MSG_CLOSED_TOKENS):
            return "closed", ts
        if any(tok in txt for tok in _MSG_SHIPPED_TOKENS):
            return "shipped", ts
        if any(tok in txt for tok in _MSG_ACTIVE_ORDER_TOKENS):
            return "active", ts
    return "", None


class ChannelService:
    """隔离具体销售平台的账户绑定、状态检测、在售同步、手动上下架与选品库对齐。"""

    def __init__(
        self,
        repo: WorkbenchRepository,
        registry: ChannelRegistry,
        *,
        inter_item_delay_range: Tuple[float, float] = (2.0, 4.5),
        upstream_verifier: Optional[Callable[[str, str, str], Dict[str, Any]]] = None,
    ) -> None:
        self.repo = repo
        self.registry = registry
        lo, hi = inter_item_delay_range
        self._inter_item_delay_range = (max(0.0, float(lo)), max(0.0, float(hi)))
        self._custom_upstream_verifier = upstream_verifier
        self._upstream_verifier = upstream_verifier or _default_upstream_verifier
        self._auto_republish_trigger: Optional[Callable[[str, str, str], Any]] = None

    def set_auto_republish_trigger(self, fn: Optional[Callable[[str, str, str], Any]]) -> None:
        self._auto_republish_trigger = fn

    def _adapter(self, channel_code: str) -> SellingChannel:
        try:
            return self.registry.get(channel_code)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"未接入销售渠道: {channel_code}") from exc

    def _persist_account_state(
        self,
        owner: str,
        channel_code: str,
        *,
        bound: bool,
        online: bool,
        account_id: str = "",
        nickname: str = "",
        error_code: str = "",
        message: str = "",
    ) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        existing = self.repo.get_channel_account(owner, channel_code) or {}
        eff_account_id = account_id or str(existing.get("account_id") or "").strip()
        eff_nick = nickname or str(existing.get("nickname") or "").strip()
        eff_bound = bool(bound or existing.get("bound") or eff_account_id)
        return self.repo.upsert_channel_account(
            owner,
            channel_code,
            {
                "bound": eff_bound,
                "online": bool(online),
                "account_id": eff_account_id,
                "nickname": eff_nick,
                "error_code": error_code,
                "message": message,
                "last_checked_at": now,
                "updated_at": now,
            },
        )

    def _load_owner_fulfillment_index(
        self,
        owner: str,
    ) -> Tuple[
        Dict[Tuple[str, str, str], Dict[str, Any]],
        Dict[Tuple[str, str], Dict[str, Any]],
        Dict[Tuple[str, str], List[Dict[str, Any]]],
    ]:
        """只读批量加载用户拼多多代拍履约记录，按会话/订单号/渠道商品建立索引。"""
        by_cid: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        by_oid: Dict[Tuple[str, str], Dict[str, Any]] = {}
        by_item: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        clean_owner = str(owner or "").strip()
        if not clean_owner:
            return by_cid, by_oid, by_item
        try:
            fcol = self.repo.db.get_collection("xy_pdd_fulfillments")
            for fdoc in fcol.find({"owner": clean_owner}, {"_id": 0}):
                if not isinstance(fdoc, dict):
                    continue
                fch = str(fdoc.get("channel") or "xianyu").strip().lower()
                feid = str(fdoc.get("external_item_id") or "").strip()
                fcid = str(fdoc.get("cid") or "").strip()
                foid = str(fdoc.get("xianyu_order_id") or "").strip()
                if fch and feid and fcid:
                    by_cid[(fch, feid, fcid)] = fdoc
                if fch and foid:
                    by_oid[(fch, foid)] = fdoc
                if fch and feid:
                    by_item.setdefault((fch, feid), []).append(fdoc)
        except Exception:
            pass
        return by_cid, by_oid, by_item

    @staticmethod
    def _resolve_item_fulfillment_todo(
        raw_entry: Dict[str, Any],
        *,
        ch_key: str,
        ext_id: str,
        status: str,
        raw_convs: Sequence[Dict[str, Any]],
        fulfill_by_cid: Dict[Tuple[str, str, str], Dict[str, Any]],
        fulfill_by_oid: Dict[Tuple[str, str], Dict[str, Any]],
        fulfill_by_item: Dict[Tuple[str, str], List[Dict[str, Any]]],
        linked_platform: str = "",
    ) -> Dict[str, Any]:
        """判定渠道商品是否处于『已付款/拍下但未代拍绑单』或自动化发货进度状态（Fail-Closed 防历史误报）。"""
        sold_oid = str(raw_entry.get("sold_order_id") or "").strip()
        paid_unshipped: List[Tuple[Dict[str, Any], Dict[str, Any], str]] = []
        shipped_convs: List[Tuple[Dict[str, Any], Dict[str, Any], str]] = []
        msg_shipped_convs: List[Tuple[Dict[str, Any], str]] = []
        unpaid_convs: List[Tuple[Dict[str, Any], Dict[str, Any], str]] = []
        any_refund_or_closed = False

        for c in raw_convs:
            ti = c.get("trade_info") if isinstance(c.get("trade_info"), dict) else {}
            msg_stage, msg_dt = _detect_conv_msg_trade_stage(c)
            if not ti.get("verified") or not ti.get("has_order"):
                if msg_stage == "shipped":
                    msg_shipped_convs.append((c, ""))
                elif msg_stage == "closed":
                    any_refund_or_closed = True
                continue
            oid = str(ti.get("order_id") or "").strip()
            tstate = str(ti.get("trade_state") or "").strip().lower()
            is_refunding = bool(ti.get("is_refunding"))
            is_closed = bool(ti.get("is_closed"))
            is_shipped = bool(ti.get("is_shipped"))
            is_paid = bool(ti.get("is_paid")) or tstate in ("paid", "shipped", "completed") or (
                bool(sold_oid) and oid == sold_oid
            )
            checked_dt = _parse_utc_dt(ti.get("checked_at"))
            msg_newer_than_ti = bool(msg_dt is not None and (checked_dt is None or msg_dt > checked_dt))
            if is_refunding or is_closed or (msg_stage == "closed" and msg_newer_than_ti):
                any_refund_or_closed = True
                continue
            if is_shipped or (msg_stage == "shipped" and msg_newer_than_ti):
                shipped_convs.append((c, ti, oid))
            elif is_paid:
                paid_unshipped.append((c, ti, oid))
            else:
                unpaid_convs.append((c, ti, oid))

        def _conv_peer(conv_obj: Optional[Dict[str, Any]]) -> Tuple[str, str]:
            if not isinstance(conv_obj, dict):
                return "", ""
            cid_v = str(conv_obj.get("cid") or "").strip()
            uid_v = str(conv_obj.get("peer_user_id") or "").strip()
            return cid_v, sanitize_peer_nick(conv_obj.get("peer_nick"), uid_v)

        def _fdoc_payload(
            todo: str,
            fdoc: Optional[Dict[str, Any]] = None,
            *,
            cid_v: str = "",
            nick_v: str = "",
            oid_v: str = "",
        ) -> Dict[str, Any]:
            fd = fdoc if isinstance(fdoc, dict) else {}
            fstate = str(fd.get("state") or "")
            return {
                "fulfillment_todo": todo,
                "needs_pdd_order_alert": todo == "needs_pdd_order",
                "unpaid_order_alert": todo == "unpaid_order",
                "pending_pdd_cid": cid_v or str(fd.get("cid") or ""),
                "pending_pdd_peer_nick": nick_v or str(fd.get("peer_nick") or ""),
                "pending_pdd_order_id": oid_v or str(fd.get("xianyu_order_id") or sold_oid),
                "pdd_fulfillment_state": fstate,
                "pdd_order_sn": str(fd.get("pdd_order_sn") or ""),
                "pdd_tracking_number": str(fd.get("pdd_tracking_number") or ""),
                "pdd_courier_name": str(fd.get("pdd_courier_name") or ""),
                "pdd_fulfillment_message": str(fd.get("last_message") or ""),
            }

        def _map_fdoc(
            fdoc: Dict[str, Any],
            *,
            cid_v: str = "",
            nick_v: str = "",
            oid_v: str = "",
        ) -> Dict[str, Any]:
            fst = str(fdoc.get("state") or "")
            if fst == "ignored":
                return _fdoc_payload("", fdoc, cid_v=cid_v, nick_v=nick_v, oid_v=oid_v)
            todo = "fulfillment_paused" if fst == "paused_error" else (fst or "waiting_pdd_ship")
            return _fdoc_payload(todo, fdoc, cid_v=cid_v, nick_v=nick_v, oid_v=oid_v)

        item_fdocs = fulfill_by_item.get((ch_key, ext_id)) or []
        item_ignored_f = next(
            (
                f
                for f in item_fdocs
                if f.get("state") == "ignored"
                and str(f.get("xianyu_order_id") or "").startswith("__ignored_item__:")
            ),
            None,
        )
        # 明确非拼多多货源（京东/淘宝）不强制纳入「去拼多多代拍绑单」队列（已主动绑定过拼多多单的仍继续跟踪）
        clean_plat = str(linked_platform or "").strip().lower()
        is_non_pdd = clean_plat in ("jd", "taobao", "tb")

        # 1. 明确有已付款且未发货订单：优先核对是否已绑拼多多单号或已忽略
        for c, _ti, oid in paid_unshipped:
            cid_v, nick_v = _conv_peer(c)
            matched_f = fulfill_by_cid.get((ch_key, ext_id, cid_v)) or (
                fulfill_by_oid.get((ch_key, oid)) if oid else None
            ) or item_ignored_f
            if matched_f:
                return _map_fdoc(matched_f, cid_v=cid_v, nick_v=nick_v, oid_v=oid)
            if not is_non_pdd:
                return _fdoc_payload("needs_pdd_order", None, cid_v=cid_v, nick_v=nick_v, oid_v=oid)

        # 2. 状态已标为 sold：仅在存在明确订单号 sold_oid 且未显示发货/完成/关闭/忽略时才触发待代拍（历史无验证旧单 Fail-Closed 不误报）
        if status == "sold" and not shipped_convs:
            matched_f = (fulfill_by_oid.get((ch_key, sold_oid)) if sold_oid else None) or item_ignored_f or (
                item_fdocs[0] if item_fdocs else None
            )
            if matched_f:
                return _map_fdoc(matched_f)
            if msg_shipped_convs:
                cid_v, nick_v = _conv_peer(msg_shipped_convs[0][0])
                return _fdoc_payload("shipped", None, cid_v=cid_v, nick_v=nick_v, oid_v=sold_oid)
            if sold_oid and not any_refund_or_closed and not unpaid_convs and not is_non_pdd:
                cand_c = raw_convs[0] if len(raw_convs) == 1 else next(
                    (
                        c
                        for c in raw_convs
                        if any(
                            isinstance(m, dict) and (m.get("sender") == "system" or m.get("msg_type") == "card")
                            for m in (c.get("messages") or [])
                        )
                    ),
                    raw_convs[0] if raw_convs else None,
                )
                cid_v, nick_v = _conv_peer(cand_c)
                return _fdoc_payload("needs_pdd_order", None, cid_v=cid_v, nick_v=nick_v, oid_v=sold_oid)

        # 3. 其它已有绑定履约记录的帖子（paused / waiting / shipping / shipped / ignored）
        paused_f = next((f for f in item_fdocs if f.get("state") == "paused_error"), None)
        if paused_f:
            return _fdoc_payload("fulfillment_paused", paused_f)
        active_f = next((f for f in item_fdocs if f.get("state") in ("waiting_pdd_ship", "shipping_xianyu")), None)
        if active_f:
            return _fdoc_payload(str(active_f.get("state") or ""), active_f)
        shipped_f = next((f for f in item_fdocs if f.get("state") == "shipped"), None)
        if shipped_f or shipped_convs or msg_shipped_convs:
            first_c = shipped_convs[0][0] if shipped_convs else (msg_shipped_convs[0][0] if msg_shipped_convs else None)
            cid_v, nick_v = _conv_peer(first_c)
            oid_v = shipped_convs[0][2] if shipped_convs else sold_oid
            return _fdoc_payload("shipped", shipped_f, cid_v=cid_v, nick_v=nick_v, oid_v=oid_v)
        ignored_f = item_ignored_f or next((f for f in item_fdocs if f.get("state") == "ignored"), None)
        if ignored_f:
            return _fdoc_payload("", ignored_f)

        # 4. 在售状态下买家已拍下等待付款（支持忽略）
        if status == "online" and unpaid_convs:
            c, _ti, oid = unpaid_convs[0]
            cid_v, nick_v = _conv_peer(c)
            matched_unpaid_f = fulfill_by_cid.get((ch_key, ext_id, cid_v)) or (
                fulfill_by_oid.get((ch_key, oid)) if oid else None
            ) or item_ignored_f
            if matched_unpaid_f:
                return _map_fdoc(matched_unpaid_f, cid_v=cid_v, nick_v=nick_v, oid_v=oid)
            if not is_non_pdd:
                return _fdoc_payload("unpaid_order", None, cid_v=cid_v, nick_v=nick_v, oid_v=oid)

        return _fdoc_payload("")

    def _decorate_channel_items(
        self,
        owner: str,
        raw_items: Sequence[Dict[str, Any]],
        *,
        channel_code: str = "",
    ) -> List[Dict[str, Any]]:
        listings = self.repo.list_all_active_listings(owner)
        by_id, by_norm_title, listing_norms = build_listing_lookup(listings)
        fulfill_by_cid, fulfill_by_oid, fulfill_by_item = self._load_owner_fulfillment_index(owner)

        missing_explicit_lids: List[str] = []
        for entry in raw_items:
            explicit_lid = str(entry.get("listing_id") or "").strip()
            if explicit_lid and explicit_lid not in by_id:
                missing_explicit_lids.append(explicit_lid)
        hist_by_id = (
            self.repo.batch_get_listings_by_ids(owner, missing_explicit_lids)
            if missing_explicit_lids
            else {}
        )

        matched_pairs: Dict[str, Tuple[Optional[Dict[str, Any]], str, str]] = {}
        keys: List[Tuple[str, str]] = []
        for entry in raw_items:
            ext_id = str(entry.get("external_item_id") or entry.get("item_id") or "").strip()
            if not ext_id:
                continue
            linked_lst, link_mode, resolved_lid = match_channel_item_listing(
                entry,
                by_id=by_id,
                by_norm_title=by_norm_title,
                listing_norms=listing_norms,
                hist_by_id=hist_by_id,
            )
            if resolved_lid:
                matched_pairs[ext_id] = (linked_lst, link_mode, resolved_lid)
                if linked_lst is not None:
                    keys.append((linked_lst.get("platform"), linked_lst.get("product_id")))

        prod_map = self.repo.batch_get_products(keys) if keys else {}
        ids_by_channel: Dict[str, List[str]] = {}
        for raw_entry in raw_items:
            eid = str(raw_entry.get("external_item_id") or raw_entry.get("item_id") or "").strip()
            ch_key = str(channel_code or raw_entry.get("channel") or "xianyu").strip().lower()
            if eid and ch_key:
                ids_by_channel.setdefault(ch_key, []).append(eid)
        ar_summaries: Dict[str, Dict[str, Any]] = {}
        for ch_key, eids in ids_by_channel.items():
            for eid, summary in self.repo.get_item_auto_reply_summaries(owner, ch_key, eids).items():
                formatted = dict(summary)
                if isinstance(formatted.get("last_log"), dict):
                    last = dict(formatted["last_log"])
                    last["created_at"] = iso_utc(last.get("created_at"))
                    formatted["last_log"] = last
                ar_summaries[eid] = formatted

        decorated: List[Dict[str, Any]] = []
        pending_site_updates: Dict[str, Dict[str, Dict[str, str]]] = {}
        for raw_entry in raw_items:
            ext_id = str(raw_entry.get("external_item_id") or raw_entry.get("item_id") or "").strip()
            status = str(raw_entry.get("status") or ("online" if raw_entry.get("is_online") else "abnormal")).strip().lower()
            raw_convs = [c for c in (raw_entry.get("conversations") or []) if isinstance(c, dict)]
            latest_conv = raw_convs[0] if raw_convs else None
            ch_item_key = str(channel_code or raw_entry.get("channel") or "xianyu").strip().lower()
            pair = matched_pairs.get(ext_id)
            linked_plat = (
                normalize_platform(pair[0].get("platform"), default="")
                if (pair and isinstance(pair[0], dict))
                else ""
            )
            fulfill_fields = self._resolve_item_fulfillment_todo(
                raw_entry,
                ch_key=ch_item_key,
                ext_id=ext_id,
                status=status,
                raw_convs=raw_convs,
                fulfill_by_cid=fulfill_by_cid,
                fulfill_by_oid=fulfill_by_oid,
                fulfill_by_item=fulfill_by_item,
                linked_platform=linked_plat,
            )
            item: Dict[str, Any] = {
                "item_id": ext_id,
                "external_item_id": ext_id,
                "status": status,
                "is_online": bool(raw_entry.get("is_online", status == "online")),
                "item_status": raw_entry.get("item_status"),
                "status_label": str(raw_entry.get("status_label") or ""),
                "title": str(raw_entry.get("title") or ""),
                "price": str(raw_entry.get("price") or ""),
                "post_info": str(raw_entry.get("post_info") or ""),
                "category_id": raw_entry.get("category_id"),
                "want_info": str(raw_entry.get("want_info") or ""),
                "pic_url": str(raw_entry.get("pic_url") or ""),
                "item_url": str(raw_entry.get("item_url") or ""),
                "link_source": str(raw_entry.get("link_source") or ""),
                "published_at": iso_utc(raw_entry.get("published_at")),
                "downshelved_at": iso_utc(raw_entry.get("downshelved_at")),
                "last_synced_at": iso_utc(raw_entry.get("last_synced_at")),
                "conversation_count": int(
                    raw_entry.get("conversation_count")
                    if raw_entry.get("conversation_count") is not None
                    else len(raw_convs)
                ),
                "unread_message_count": int(raw_entry.get("unread_message_count") or 0),
                "awaiting_reply_count": int(
                    raw_entry.get("awaiting_reply_count")
                    if raw_entry.get("awaiting_reply_count") is not None
                    else sum(self.repo._conv_awaiting_reply_count(c) for c in raw_convs)
                ),
                "last_message_at": iso_utc(
                    raw_entry.get("last_message_at") or (latest_conv or {}).get("last_message_at")
                ),
                "last_message_preview": str((latest_conv or {}).get("last_message_preview") or ""),
                "has_message_gap": any(bool(c.get("has_gap")) for c in raw_convs),
                "auto_reply_enabled": self.repo.is_item_auto_reply_enabled(raw_entry),
                "auto_republish_handled": bool(raw_entry.get("auto_republish_handled")),
                "auto_republish_status": str(raw_entry.get("auto_republish_status") or ""),
                "auto_republish_reason": str(raw_entry.get("auto_republish_reason") or ""),
                "auto_republish_new_item_id": str(raw_entry.get("auto_republish_new_item_id") or ""),
                "auto_republish_at": iso_utc(raw_entry.get("auto_republish_at")),
                "auto_reply_summary": ar_summaries.get(ext_id) or {
                    "total_count": 0,
                    "sent_count": 0,
                    "abstained_count": 0,
                    "ai_failed_count": 0,
                    "blocked_count": 0,
                    "last_log": None,
                },
                **fulfill_fields,
            }
            pair = matched_pairs.get(ext_id)
            if not pair:
                item.update({
                    "link_mode": "unlinked",
                    "linked_listing_id": "",
                    "linked_listing_title": "",
                    "linked_listing_status": "",
                    "linked_platform": "",
                    "linked_product_id": "",
                    "linked_main_item_code": "",
                    "main_item_code": "",
                    "linked_cloud_detail_url": "",
                    "cloud_detail_url": "",
                    "upstream_status": "unlinked",
                    "upstream_live_price": None,
                    "upstream_official_price": None,
                    "off_promotion_alert": False,
                    "price_inverted_alert": False,
                    "upstream_alert": False,
                    "upstream_alert_reason": "",
                    "upstream_scanned_at": "",
                    "listing_auto_republish_enabled": False,
                })
                decorated.append(item)
                continue

            lst, mode, lid = pair
            if lst is None:
                item.update({
                    "link_mode": mode,
                    "linked_listing_id": lid,
                    "linked_listing_title": str(raw_entry.get("title") or ""),
                    "linked_listing_status": "dismissed",
                    "linked_platform": "",
                    "linked_product_id": "",
                    "linked_main_item_code": "",
                    "main_item_code": "",
                    "linked_cloud_detail_url": "",
                    "cloud_detail_url": "",
                    "upstream_status": "removed",
                    "upstream_live_price": None,
                    "upstream_official_price": None,
                    "off_promotion_alert": False,
                    "price_inverted_alert": False,
                    "upstream_alert": False,
                    "upstream_alert_reason": "",
                    "upstream_scanned_at": "",
                    "listing_auto_republish_enabled": False,
                })
                decorated.append(item)
                continue

            plat = normalize_platform(lst.get("platform"))
            pid = clean_id(lst.get("product_id"))
            prod = prod_map.get((plat, pid))
            health = evaluate_listing_upstream_health(lst, prod)
            gsign = str((prod or {}).get("goods_sign") or "").strip()
            site_refs = self.repo.build_site_refs(plat, pid, gsign)
            if not site_refs["main_item_code"] and str(lst.get("main_item_code") or "").strip():
                site_refs = {
                    "main_item_code": str(lst.get("main_item_code") or "").strip(),
                    "cloud_detail_url": str(lst.get("cloud_detail_url") or "").strip(),
                }
            if site_refs["main_item_code"] and (
                str(raw_entry.get("main_item_code") or "").strip() != site_refs["main_item_code"]
                or str(raw_entry.get("cloud_detail_url") or "").strip() != site_refs["cloud_detail_url"]
            ):
                pending_site_updates.setdefault(ch_item_key, {})[ext_id] = dict(site_refs)
            item.update({
                "link_mode": mode,
                "linked_listing_id": lid,
                "linked_listing_title": str(lst.get("title") or raw_entry.get("title") or ""),
                "linked_listing_status": _normalize_listing_status(lst.get("status")),
                "linked_platform": plat,
                "linked_product_id": pid,
                "linked_main_item_code": site_refs["main_item_code"],
                "main_item_code": site_refs["main_item_code"],
                "linked_cloud_detail_url": site_refs["cloud_detail_url"],
                "cloud_detail_url": site_refs["cloud_detail_url"],
                "upstream_status": health["live_status"],
                "upstream_live_price": health["live_price"],
                "upstream_official_price": health["official_live_price"],
                "off_promotion_alert": health["off_promotion_alert"],
                "price_inverted_alert": health["price_inverted_alert"],
                "upstream_alert": health["upstream_alert"],
                "upstream_alert_reason": health["alert_reason"],
                "upstream_scanned_at": health["scanned_at"],
                "listing_auto_republish_enabled": self.repo.is_listing_auto_republish_enabled(lst),
            })
            decorated.append(item)
        if pending_site_updates:
            for ch_key, upd in pending_site_updates.items():
                self.repo.sync_channel_item_site_links(owner, ch_key, upd)
        return decorated

    @staticmethod
    def _derive_publications(decorated_items: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """从独立渠道商品实体中派生按 listing_id 索引的发布状态摘要（在售优先，其次最新记录）。"""
        pubs: Dict[str, Dict[str, Any]] = {}
        for item in decorated_items:
            lid = str(item.get("linked_listing_id") or "").strip()
            if not lid:
                continue
            if item.get("link_source") != "published" and not item.get("published_at"):
                continue
            cur_status = "online" if item.get("status") == "online" else "downshelf"
            candidate = {
                "listing_id": lid,
                "external_item_id": item["external_item_id"],
                "item_url": item.get("item_url") or "",
                "title": item.get("title") or "",
                "price": str(item.get("price") or ""),
                "status": cur_status,
                "published_at": item.get("published_at") or "",
                "downshelved_at": item.get("downshelved_at") or "",
            }
            existing = pubs.get(lid)
            if existing is None:
                pubs[lid] = candidate
                continue
            if existing.get("status") != "online" and cur_status == "online":
                pubs[lid] = candidate
            elif existing.get("status") == cur_status and candidate["published_at"] >= existing.get("published_at", ""):
                pubs[lid] = candidate
        return pubs

    def _enrich_selling_items(
        self,
        owner: str,
        channel_code: str,
        account_doc: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        raw_items = self.repo.list_channel_items(owner, channel_code)
        decorated = self._decorate_channel_items(owner, raw_items, channel_code=channel_code)
        online_items = [x for x in decorated if x["status"] == "online"]
        sold_items = sorted(
            (x for x in decorated if x["status"] == "sold"),
            key=lambda x: x.get("last_message_at") or x.get("last_synced_at") or "",
            reverse=True,
        )
        abnormal_items = [x for x in decorated if x["status"] == "abnormal"]
        downshelf_items = sorted(
            (x for x in decorated if x["status"] == "downshelf"),
            key=lambda x: x.get("downshelved_at") or x.get("last_synced_at") or "",
            reverse=True,
        )
        off_promotion_count = sum(
            1
            for item in online_items
            if item.get("off_promotion_alert") and item.get("link_mode") != "removed"
        )
        price_inverted_count = sum(
            1
            for item in online_items
            if item.get("price_inverted_alert") and item.get("link_mode") != "removed"
        )
        upstream_alert_count = sum(
            1
            for item in online_items
            if item.get("upstream_alert") and item.get("link_mode") != "removed"
        )
        pending_pdd_order_count = sum(
            1 for item in decorated if item.get("fulfillment_todo") == "needs_pdd_order"
        )
        unpaid_order_count = sum(
            1 for item in decorated if item.get("fulfillment_todo") == "unpaid_order"
        )
        fulfillment_paused_count = sum(
            1 for item in decorated if item.get("fulfillment_todo") == "fulfillment_paused"
        )
        pending_fulfillment_attention_count = (
            pending_pdd_order_count + unpaid_order_count + fulfillment_paused_count
        )
        total_unread_messages = sum(int(item.get("unread_message_count") or 0) for item in decorated)
        total_awaiting_reply = sum(int(item.get("awaiting_reply_count") or 0) for item in decorated)
        return {
            "online_items": online_items,
            "sold_items": sold_items,
            "abnormal_items": abnormal_items,
            "downshelf_items": downshelf_items,
            "publications": self._derive_publications(decorated),
            "online_count": len(online_items),
            "sold_count": len(sold_items),
            "abnormal_count": len(abnormal_items),
            "downshelf_count": len(downshelf_items),
            "off_promotion_alert_count": off_promotion_count,
            "price_inverted_alert_count": price_inverted_count,
            "upstream_alert_count": upstream_alert_count,
            "pending_pdd_order_count": pending_pdd_order_count,
            "unpaid_order_count": unpaid_order_count,
            "fulfillment_paused_count": fulfillment_paused_count,
            "pending_fulfillment_attention_count": pending_fulfillment_attention_count,
            "total_unread_messages": total_unread_messages,
            "total_awaiting_reply": total_awaiting_reply,
            "group_counts": dict((account_doc or {}).get("group_counts") or {}),
            "synced_at": iso_utc((account_doc or {}).get("synced_at")),
        }

    @staticmethod
    def _live_im_fields(owner: str, adapter: SellingChannel, doc: Dict[str, Any]) -> Dict[str, str]:
        im_state = str(doc.get("im_state") or "stopped")
        im_message = str(doc.get("im_message") or "")
        im_error_code = str(doc.get("im_error_code") or "")
        im_last_sync_at = iso_utc(doc.get("im_last_sync_at"))
        probe = getattr(adapter, "_live_status_probe_cb", None)
        if doc.get("bound") and callable(probe):
            try:
                live = probe(owner)
                if isinstance(live, dict) and live.get("im_state") and live.get("im_state") != "stopped":
                    im_state = str(live["im_state"])
                    im_message = str(live.get("im_message") or im_message)
                    im_error_code = str(live.get("im_error_code") or "")
                    if live.get("im_last_sync_at"):
                        im_last_sync_at = iso_utc(live["im_last_sync_at"])
            except Exception:
                pass
        return {
            "im_state": im_state,
            "im_message": im_message,
            "im_error_code": im_error_code,
            "im_last_sync_at": im_last_sync_at,
            "auto_reply_enabled": (
                True
                if "auto_reply_enabled" not in doc or doc.get("auto_reply_enabled") is None
                else bool(doc.get("auto_reply_enabled"))
            ),
            "auto_republish_enabled": bool(doc.get("auto_republish_enabled")),
        }

    def _build_selling_payload(
        self,
        owner: str,
        adapter: SellingChannel,
        account_doc: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        doc = (
            account_doc
            if isinstance(account_doc, dict)
            else (self.repo.get_channel_account(owner, adapter.channel_code) or {})
        )
        enriched = self._enrich_selling_items(owner, adapter.channel_code, doc)
        return {
            "channel": adapter.channel_code,
            "name": adapter.channel_name,
            "capabilities": adapter.capabilities.to_dict(),
            "bound": bool(doc.get("bound")),
            "online": bool(doc.get("online")),
            "account_id": str(doc.get("account_id") or ""),
            "nickname": str(doc.get("nickname") or ""),
            "last_checked_at": iso_utc(doc.get("last_checked_at")),
            **self._live_im_fields(owner, adapter, doc),
            **enriched,
        }

    def list_channels(self, owner: str) -> List[Dict[str, Any]]:
        ch_map = {
            str(d.get("channel") or ""): d for d in self.repo.list_channel_accounts(owner)
        }
        out: List[Dict[str, Any]] = []
        for adapter in self.registry.list_all():
            doc = ch_map.get(adapter.channel_code) or {}
            enriched = self._enrich_selling_items(owner, adapter.channel_code, doc)
            out.append({
                "channel": adapter.channel_code,
                "name": adapter.channel_name,
                "capabilities": adapter.capabilities.to_dict(),
                "bound": bool(doc.get("bound")),
                "online": bool(doc.get("online")),
                "account_id": str(doc.get("account_id") or ""),
                "nickname": str(doc.get("nickname") or ""),
                "error_code": str(doc.get("error_code") or ""),
                "message": str(doc.get("message") or ("未绑定账号" if not doc.get("bound") else "")),
                "last_checked_at": iso_utc(doc.get("last_checked_at")),
                **self._live_im_fields(owner, adapter, doc),
                "online_count": enriched["online_count"],
                "sold_count": enriched["sold_count"],
                "abnormal_count": enriched["abnormal_count"],
                "downshelf_count": enriched["downshelf_count"],
                "off_promotion_alert_count": enriched["off_promotion_alert_count"],
                "price_inverted_alert_count": enriched["price_inverted_alert_count"],
                "upstream_alert_count": enriched["upstream_alert_count"],
                "pending_pdd_order_count": enriched["pending_pdd_order_count"],
                "unpaid_order_count": enriched["unpaid_order_count"],
                "fulfillment_paused_count": enriched["fulfillment_paused_count"],
                "pending_fulfillment_attention_count": enriched["pending_fulfillment_attention_count"],
                "total_unread_messages": enriched["total_unread_messages"],
                "total_awaiting_reply": enriched["total_awaiting_reply"],
                "synced_at": enriched["synced_at"],
            })
        return out

    def get_listing_history(self, owner: str, listing_id: str) -> Dict[str, Any]:
        """聚合单件本地选品的全部历史渠道上架帖、标价、买家咨询记录及最终成交/代拍履约去向。"""
        clean_owner = str(owner or "").strip()
        lid = str(listing_id or "").strip()
        lst = self.repo.get_listing_by_id(clean_owner, lid)
        if not lst:
            raise HTTPException(status_code=404, detail="商品素材不存在或无权查看")

        raw_items = self.repo.list_channel_items(clean_owner, None, status="all")
        by_id, by_norm_title, listing_norms = build_listing_lookup([lst])
        hist_by_id = {lid: lst}

        matched_docs: List[Tuple[Dict[str, Any], str]] = []
        for entry in raw_items:
            linked_lst, link_mode, resolved_lid = match_channel_item_listing(
                entry,
                by_id=by_id,
                by_norm_title=by_norm_title,
                listing_norms=listing_norms,
                hist_by_id=hist_by_id,
            )
            if resolved_lid == lid:
                matched_docs.append((entry, link_mode))

        # 可选读取拼多多代拍履约单信息（只读，按会话或订单号补充快递追踪）
        fulfill_by_cid, fulfill_by_oid, _ = self._load_owner_fulfillment_index(clean_owner)

        posts: List[Dict[str, Any]] = []
        sold_buyers: List[Dict[str, Any]] = []
        inquirers_map: Dict[str, Dict[str, Any]] = {}
        status_counts = {"online": 0, "sold": 0, "downshelf": 0, "abnormal": 0}
        total_inquiries = 0

        for doc, link_mode in matched_docs:
            ch_code = str(doc.get("channel") or "xianyu").strip().lower()
            ext_id = str(doc.get("external_item_id") or doc.get("item_id") or "").strip()
            st = str(doc.get("status") or ("online" if doc.get("is_online") else "abnormal")).strip().lower()
            if st in status_counts:
                status_counts[st] += 1
            sold_oid = str(doc.get("sold_order_id") or "").strip()
            pub_at = iso_utc(doc.get("published_at"))
            sold_at = iso_utc(doc.get("sold_at"))
            dw_at = iso_utc(doc.get("downshelved_at"))
            sync_at = iso_utc(doc.get("last_synced_at"))
            upd_at = iso_utc(doc.get("updated_at"))
            sort_ts = max(
                (t for t in (sold_at, dw_at, pub_at, sync_at) if t),
                default=upd_at,
            )

            raw_convs = [c for c in (doc.get("conversations") or []) if isinstance(c, dict) and c.get("cid")]
            total_inquiries += len(raw_convs)

            buyers: List[Dict[str, Any]] = []
            for conv in raw_convs:
                cid = str(conv.get("cid") or "").strip()
                peer_uid = str(conv.get("peer_user_id") or "").strip()
                peer_nick = sanitize_peer_nick(conv.get("peer_nick"), peer_uid)
                msgs = [m for m in (conv.get("messages") or []) if isinstance(m, dict)]
                last_msg_at = iso_utc(conv.get("last_message_at") or (msgs[-1].get("created_at") if msgs else ""))
                last_preview = str(conv.get("last_message_preview") or (msgs[-1].get("text") if msgs else "") or "")
                ti = conv.get("trade_info") if isinstance(conv.get("trade_info"), dict) else {}
                msg_stage, _msg_dt = _detect_conv_msg_trade_stage(conv) if not ti.get("verified") else ("", None)
                order_id = str(ti.get("order_id") or "").strip()
                trade_state = str(ti.get("trade_state") or "").strip().lower()
                is_refunding = bool(ti.get("is_refunding"))
                is_closed = bool(ti.get("is_closed")) or msg_stage == "closed"
                is_shipped = bool(ti.get("is_shipped")) or msg_stage == "shipped"
                is_paid = (
                    bool(ti.get("is_paid"))
                    or is_shipped
                    or trade_state in ("paid", "shipped", "completed")
                    or (bool(sold_oid) and order_id == sold_oid)
                )

                if is_refunding:
                    outcome, outcome_label = "refunding", "退款/售后中"
                elif is_closed:
                    outcome, outcome_label = "closed", "交易关闭"
                elif is_shipped:
                    outcome, outcome_label = "paid", "已发货"
                elif is_paid:
                    outcome, outcome_label = "paid", "已付款"
                elif ti.get("has_order"):
                    outcome, outcome_label = "unpaid", "拍下待付款"
                else:
                    outcome, outcome_label = "inquired", "仅咨询"

                fdoc = fulfill_by_cid.get((ch_code, ext_id, cid)) or (
                    fulfill_by_oid.get((ch_code, order_id)) if order_id else None
                )
                buyer_row = {
                    "cid": cid,
                    "peer_user_id": peer_uid,
                    "peer_nick": peer_nick,
                    "outcome": outcome,
                    "outcome_label": outcome_label,
                    "order_id": order_id,
                    "status_name": str(ti.get("status_name") or ""),
                    "is_paid": is_paid and not is_refunding and not is_closed,
                    "is_shipped": is_shipped,
                    "is_refunding": is_refunding,
                    "message_count": len(msgs),
                    "unread_count": int(conv.get("unread_count") or 0),
                    "last_message_preview": last_preview,
                    "last_message_at": last_msg_at,
                    "pdd_order_sn": str((fdoc or {}).get("pdd_order_sn") or ""),
                    "pdd_tracking_number": str((fdoc or {}).get("pdd_tracking_number") or ""),
                    "pdd_courier_name": str((fdoc or {}).get("pdd_courier_name") or ""),
                    "fulfillment_state": str((fdoc or {}).get("state") or ""),
                }
                buyers.append(buyer_row)

                inq_key = peer_uid or cid
                existing_inq = inquirers_map.get(inq_key)
                if existing_inq is None:
                    inquirers_map[inq_key] = {
                        "peer_user_id": peer_uid,
                        "peer_nick": peer_nick,
                        "post_count": 1,
                        "post_item_ids": [ext_id],
                        "message_count": len(msgs),
                        "has_paid": outcome == "paid",
                        "latest_at": last_msg_at or sort_ts,
                        "latest_channel": ch_code,
                        "latest_item_id": ext_id,
                        "latest_cid": cid,
                        "latest_preview": last_preview,
                        "latest_price": str(doc.get("price") or ""),
                    }
                else:
                    if ext_id not in existing_inq["post_item_ids"]:
                        existing_inq["post_item_ids"].append(ext_id)
                        existing_inq["post_count"] += 1
                    existing_inq["message_count"] += len(msgs)
                    if outcome == "paid":
                        existing_inq["has_paid"] = True
                    cand_ts = last_msg_at or sort_ts
                    if cand_ts >= (existing_inq.get("latest_at") or ""):
                        existing_inq["latest_at"] = cand_ts
                        existing_inq["latest_channel"] = ch_code
                        existing_inq["latest_item_id"] = ext_id
                        existing_inq["latest_cid"] = cid
                        existing_inq["latest_preview"] = last_preview
                        existing_inq["latest_price"] = str(doc.get("price") or "")

            # Paid first, within same group newest message first
            paid_group = sorted((b for b in buyers if b["outcome"] == "paid"), key=lambda b: b.get("last_message_at") or "", reverse=True)
            other_group = sorted((b for b in buyers if b["outcome"] != "paid"), key=lambda b: b.get("last_message_at") or "", reverse=True)
            buyers = [*paid_group, *other_group]

            sold_to = [dict(b) for b in paid_group]
            if st == "sold" and not sold_to:
                fdoc = fulfill_by_oid.get((ch_code, sold_oid)) if sold_oid else None
                fallback_nick = str((fdoc or {}).get("peer_nick") or "").strip() or "已成交买家"
                sold_to.append({
                    "cid": str((fdoc or {}).get("cid") or ""),
                    "peer_user_id": "",
                    "peer_nick": fallback_nick,
                    "outcome": "paid",
                    "outcome_label": "已成交",
                    "order_id": sold_oid,
                    "status_name": "已卖出",
                    "is_paid": True,
                    "is_shipped": (fdoc or {}).get("state") == "shipped",
                    "is_refunding": False,
                    "message_count": 0,
                    "unread_count": 0,
                    "last_message_preview": "",
                    "last_message_at": sold_at or sort_ts,
                    "pdd_order_sn": str((fdoc or {}).get("pdd_order_sn") or ""),
                    "pdd_tracking_number": str((fdoc or {}).get("pdd_tracking_number") or ""),
                    "pdd_courier_name": str((fdoc or {}).get("pdd_courier_name") or ""),
                    "fulfillment_state": str((fdoc or {}).get("state") or ""),
                })

            for sb in sold_to:
                sold_buyers.append({
                    "channel": ch_code,
                    "item_id": ext_id,
                    "post_title": str(doc.get("title") or ""),
                    "price": str(doc.get("price") or ""),
                    "item_url": str(doc.get("item_url") or ""),
                    "sold_at": sold_at or sort_ts,
                    **sb,
                })

            posts.append({
                "channel": ch_code,
                "item_id": ext_id,
                "external_item_id": ext_id,
                "title": str(doc.get("title") or lst.get("title") or ""),
                "price": str(doc.get("price") or ""),
                "pic_url": str(doc.get("pic_url") or ""),
                "item_url": str(doc.get("item_url") or ""),
                "status": st,
                "status_label": str(doc.get("status_label") or ""),
                "link_mode": link_mode,
                "link_source": str(doc.get("link_source") or ""),
                "published_at": pub_at,
                "sold_at": sold_at,
                "downshelved_at": dw_at,
                "last_synced_at": sync_at,
                "sort_ts": sort_ts,
                "sold_order_id": sold_oid,
                "auto_republish_status": str(doc.get("auto_republish_status") or ""),
                "auto_republish_reason": str(doc.get("auto_republish_reason") or ""),
                "auto_republish_new_item_id": str(doc.get("auto_republish_new_item_id") or ""),
                "conversation_count": len(raw_convs),
                "unread_message_count": int(doc.get("unread_message_count") or 0),
                "buyers": buyers,
                "sold_to": sold_to,
            })

        posts.sort(key=lambda p: p.get("sort_ts") or "", reverse=True)
        posts.sort(key=lambda p: 0 if p["status"] == "online" else 1)
        sold_buyers.sort(key=lambda s: s.get("sold_at") or "", reverse=True)
        raw_inq = list(inquirers_map.values())
        paid_inq = sorted((x for x in raw_inq if x.get("has_paid")), key=lambda x: x.get("latest_at") or "", reverse=True)
        other_inq = sorted((x for x in raw_inq if not x.get("has_paid")), key=lambda x: x.get("latest_at") or "", reverse=True)
        inquirers = [*paid_inq, *other_inq]

        return {
            "listing_id": lid,
            "title": str(lst.get("title") or "").strip(),
            "platform": normalize_platform(lst.get("platform")),
            "product_id": clean_id(lst.get("product_id")),
            "current_price": listing_sell_price(lst),
            "listing_status": _normalize_listing_status(lst.get("status")),
            "summary": {
                "total_posts": len(posts),
                "online_count": status_counts["online"],
                "sold_count": status_counts["sold"],
                "downshelf_count": status_counts["downshelf"],
                "abnormal_count": status_counts["abnormal"],
                "total_inquiries": total_inquiries,
                "unique_inquirers": len(inquirers),
                "paid_count": len(sold_buyers),
            },
            "sold_buyers": sold_buyers,
            "inquirers": inquirers,
            "posts": posts,
        }

    # =========================================================================
    # 扫码登录绑定、状态检测、在售同步与手动关联
    # =========================================================================
    def start_qr_login(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.qr_login:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂不支持扫码绑定")
        try:
            snap = adapter.start_qr_login(owner)
        except RuntimeError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if snap.state == "success":
            self._persist_account_state(
                owner,
                adapter.channel_code,
                bound=True,
                online=True,
                account_id=snap.account_id,
                nickname=snap.nickname,
                message=snap.message,
            )
        return snap.to_dict()

    def get_qr_login_status(self, owner: str, channel_code: str, session_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        snap = adapter.get_qr_login_status(owner, session_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="扫码会话不存在或已清理")
        if snap.state == "success":
            self._persist_account_state(
                owner,
                adapter.channel_code,
                bound=True,
                online=True,
                account_id=snap.account_id,
                nickname=snap.nickname,
                message=snap.message,
            )
        elif snap.state == "risk_blocked":
            self._persist_account_state(
                owner,
                adapter.channel_code,
                bound=False,
                online=False,
                error_code=snap.error_code or "RISK_CONTROL_BLOCKED",
                message=snap.message,
            )
        return snap.to_dict()

    def get_qr_image_bytes(self, owner: str, channel_code: str, session_id: str) -> bytes:
        adapter = self._adapter(channel_code)
        snap = adapter.get_qr_login_status(owner, session_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="扫码会话不存在")
        png = adapter.get_qr_image_bytes(owner, session_id)
        if not png:
            raise HTTPException(status_code=404, detail="二维码尚未就绪")
        return png

    def cancel_qr_login(self, owner: str, channel_code: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        cancelled = adapter.cancel_qr_login(owner, session_id)
        return {"cancelled": cancelled}

    def check_account_status(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.status_check:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂不支持在线检测")
        st = adapter.check_status(owner)
        acct = self._persist_account_state(
            owner,
            adapter.channel_code,
            bound=st.online,
            online=st.online,
            account_id=st.account_id,
            nickname=st.nickname,
            error_code=st.error_code,
            message=st.message,
        )
        return {
            "channel": adapter.channel_code,
            "name": adapter.channel_name,
            "bound": bool(acct.get("bound")),
            "online": bool(acct.get("online")),
            "account_id": str(acct.get("account_id") or ""),
            "nickname": str(acct.get("nickname") or ""),
            "error_code": str(acct.get("error_code") or ""),
            "message": str(acct.get("message") or ""),
            "last_checked_at": iso_utc(acct.get("last_checked_at")),
        }

    def sync_selling(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.sync_selling:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂不支持同步在售")
        res = adapter.sync_selling_items(owner)
        if not res.ok:
            is_auth_or_risk = (
                res.error_code in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED")
                or not res.online
            )
            if is_auth_or_risk:
                self._persist_account_state(
                    owner,
                    adapter.channel_code,
                    bound=False,
                    online=False,
                    account_id=res.account_id,
                    nickname=res.nickname,
                    error_code=res.error_code,
                    message=res.message,
                )
                raise HTTPException(
                    status_code=409,
                    detail=res.message or "渠道账号未登录或已掉线，请重新扫码绑定",
                )
            raise HTTPException(
                status_code=502,
                detail=res.message or "拉取闲鱼在售列表失败，已保留原在售快照，请稍后重试",
            )

        self._persist_account_state(
            owner,
            adapter.channel_code,
            bound=True,
            online=True,
            account_id=res.account_id,
            nickname=res.nickname,
            error_code="",
            message="在售同步成功",
        )
        prev_online_ids = {
            str(x.get("external_item_id") or "")
            for x in self.repo.list_channel_items(owner, adapter.channel_code, status="online")
            if isinstance(x, dict) and x.get("external_item_id")
        }
        now = datetime.now(timezone.utc)
        saved = self.repo.upsert_channel_selling(
            owner,
            adapter.channel_code,
            online_items=res.online_items,
            sold_items=getattr(res, "sold_items", []),
            abnormal_items=res.abnormal_items,
            group_counts=res.group_counts,
            synced_at=now,
        )
        payload = self._build_selling_payload(owner, adapter, saved)
        online_lids = [
            str(x.get("linked_listing_id") or "").strip()
            for x in (payload.get("online_items") or [])
            if isinstance(x, dict) and x.get("linked_listing_id") and x.get("link_mode") != "removed"
        ]
        if online_lids:
            hist = self.repo.batch_get_listings_by_ids(owner, online_lids)
            for lid in online_lids:
                lst = hist.get(lid)
                if isinstance(lst, dict) and lst.get("publish_failure"):
                    self.repo.clear_listing_publish_failure(owner, lid)
        if self.repo.is_auto_republish_enabled(owner, adapter.channel_code) and callable(self._auto_republish_trigger):
            for sold_entry in payload.get("sold_items") or []:
                ext_id = str((sold_entry or {}).get("item_id") or "").strip()
                if ext_id and ext_id in prev_online_ids and not sold_entry.get("auto_republish_handled"):
                    try:
                        self._auto_republish_trigger(owner, adapter.channel_code, ext_id)
                    except Exception as exc:
                        LOGGER.warning("[同步触发自动补架异常] item=%s: %s", ext_id, exc)
        return payload

    def get_auto_republish_settings(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        return {
            "channel": adapter.channel_code,
            "enabled": self.repo.is_auto_republish_enabled(owner, adapter.channel_code),
        }

    def set_auto_republish_enabled(self, owner: str, channel_code: str, enabled: bool) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if enabled and not adapter.capabilities.auto_publish:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂未开启自动上架能力")
        doc = self.repo.set_auto_republish_enabled(owner, adapter.channel_code, bool(enabled))
        return {
            "channel": adapter.channel_code,
            "enabled": bool(doc.get("auto_republish_enabled")),
        }

    def verify_live_upstream_for_listing(self, owner: str, lst: Dict[str, Any]) -> Dict[str, Any]:
        """自动补架前强制官方实时验价与有效性检查（复用全站唯一 SSOT 健康判定，Fail-Closed）。"""
        plat = normalize_platform(lst.get("platform"))
        pid = clean_id(lst.get("product_id"))
        if not (plat and pid):
            return evaluate_listing_upstream_health(lst, None, require_live_ok=True)
        prod = self.repo.get_product_one(plat, pid)
        if isinstance(prod, dict) and prod.get("is_off_promotion") is True:
            return evaluate_listing_upstream_health(lst, prod, require_live_ok=True)
        gs = str((prod or {}).get("goods_sign") or "").strip()
        live = self._upstream_verifier(plat, pid, gs)
        return evaluate_listing_upstream_health(lst, prod, live_result=live, require_live_ok=True)

    def scan_upstream_listings(
        self,
        owner: str,
        channel_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """批量实时扫一遍活跃选品（及当前渠道在线关联品）的官网现价与状态，安全写回用户自有选品快照。"""
        clean_owner = str(owner or "").strip()
        all_active = self.repo.list_all_active_listings(clean_owner)
        target_listings: Dict[str, Dict[str, Any]] = {
            str(d.get("listing_id") or "").strip(): d
            for d in all_active
            if d.get("listing_id") and _normalize_listing_status(d.get("status")) == "ready"
        }
        if channel_code:
            adapter = self._adapter(channel_code)
            raw_items = self.repo.list_channel_items(clean_owner, adapter.channel_code, status="online")
            by_id = {str(d.get("listing_id") or "").strip(): d for d in all_active if d.get("listing_id")}
            for entry in raw_items:
                lid = str((entry or {}).get("listing_id") or "").strip()
                if lid and lid in by_id and _normalize_listing_status(by_id[lid].get("status")) == "ready":
                    target_listings[lid] = by_id[lid]

        listings_list = list(target_listings.values())
        if not listings_list:
            return {
                "scanned_count": 0,
                "checked_products": 0,
                "off_promotion_count": 0,
                "price_inverted_count": 0,
                "alert_count": 0,
                "failed_count": 0,
                "scanned_at": iso_utc(datetime.now(timezone.utc)),
            }

        keys = [(d.get("platform"), d.get("product_id")) for d in listings_list]
        prod_map = self.repo.batch_get_products(keys) if keys else {}

        entries_by_prod: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
        for d in listings_list:
            plat = normalize_platform(d.get("platform"))
            pid = clean_id(d.get("product_id"))
            if not (plat and pid):
                continue
            key = (plat, pid)
            if key not in entries_by_prod:
                prod = prod_map.get(key)
                gs = str((prod or {}).get("goods_sign") or "").strip()
                entries_by_prod[key] = (plat, pid, gs)

        if not entries_by_prod:
            return {
                "scanned_count": 0,
                "checked_products": 0,
                "off_promotion_count": 0,
                "price_inverted_count": 0,
                "alert_count": 0,
                "failed_count": 0,
                "scanned_at": iso_utc(datetime.now(timezone.utc)),
            }

        if self._custom_upstream_verifier is not None:
            live_map = {
                key: self._custom_upstream_verifier(plat, pid, gs)
                for key, (plat, pid, gs) in entries_by_prod.items()
            }
        else:
            live_map = _default_batch_upstream_verifier(list(entries_by_prod.values()), caller_mode="foreground")

        now_dt = datetime.now(timezone.utc)
        now_iso = iso_utc(now_dt)
        scans_to_save: Dict[str, Dict[str, Any]] = {}
        off_count = 0
        inverted_count = 0
        failed_products: set[Tuple[str, str]] = set()

        for lid, lst in target_listings.items():
            plat = normalize_platform(lst.get("platform"))
            pid = clean_id(lst.get("product_id"))
            if not (plat and pid):
                continue
            key = (plat, pid)
            live = live_map.get(key)
            if not isinstance(live, dict):
                failed_products.add(key)
                continue
            if live.get("off_promotion"):
                scans_to_save[lid] = {
                    "is_off_promotion": True,
                    "official_live_price": None,
                    "scanned_at": now_dt,
                }
                off_count += 1
                continue
            if not live.get("ok"):
                failed_products.add(key)
                continue

            official_p = parse_positive_price(live.get("live_price"))
            if official_p is None:
                failed_products.add(key)
                continue

            prod = prod_map.get(key)
            scan_payload = {
                "is_off_promotion": False,
                "official_live_price": official_p,
                "scanned_at": now_dt,
            }
            scans_to_save[lid] = scan_payload
            health = evaluate_listing_upstream_health(
                {**lst, "upstream_scan": scan_payload},
                prod,
                live_result=live,
            )
            if health["price_inverted_alert"]:
                inverted_count += 1

        if scans_to_save:
            self.repo.batch_update_listing_upstream_scans(clean_owner, scans_to_save)

        return {
            "scanned_count": len(scans_to_save),
            "checked_products": len(entries_by_prod),
            "off_promotion_count": off_count,
            "price_inverted_count": inverted_count,
            "alert_count": off_count + inverted_count,
            "failed_count": len(failed_products),
            "scanned_at": now_iso,
        }

    def get_selling_snapshot(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        account_doc = self.repo.get_channel_account(owner, adapter.channel_code)
        return self._build_selling_payload(owner, adapter, account_doc)

    def list_channel_items(
        self,
        owner: str,
        channel_code: str,
        *,
        status: str = "all",
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        eff = str(status or "all").strip().lower()
        if eff not in ("all", "online", "sold", "downshelf", "abnormal"):
            raise HTTPException(status_code=400, detail=f"不支持的渠道商品状态: {eff}")
        rows, total = self.repo.list_channel_items_paged(
            owner,
            adapter.channel_code,
            status=eff,
            page=page,
            page_size=page_size,
        )
        items = self._decorate_channel_items(owner, rows, channel_code=adapter.channel_code)
        counts = self.repo.get_channel_item_counts(owner, adapter.channel_code)
        account_doc = self.repo.get_channel_account(owner, adapter.channel_code) or {}
        safe_page = max(1, int(page or 1))
        safe_size = max(1, min(100, int(page_size or 50)))
        return {
            "channel": adapter.channel_code,
            "name": adapter.channel_name,
            "items": items,
            "total": total,
            "page": safe_page,
            "page_size": safe_size,
            "has_more": (safe_page * safe_size) < total,
            "counts": counts,
            "synced_at": iso_utc(account_doc.get("synced_at")),
        }

    def get_channel_item_detail(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        if not ext_id:
            raise HTTPException(status_code=400, detail="无效的渠道商品 ID")
        doc = self.repo.get_channel_item(owner, adapter.channel_code, ext_id)
        if not doc or doc.get("status") == "pending":
            raise HTTPException(status_code=404, detail="渠道商品不存在")
        return self._decorate_channel_items(owner, [doc], channel_code=adapter.channel_code)[0]

    def link_selling_item(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        listing_id: str,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        if not ext_id:
            raise HTTPException(status_code=400, detail="无效的渠道商品 ID")
        existing_item = self.repo.get_channel_item(owner, adapter.channel_code, ext_id)
        if not existing_item:
            raise HTTPException(status_code=404, detail="渠道商品不存在，请先刷新在售列表")
        clean_lid = str(listing_id or "").strip()
        if clean_lid:
            lst = self.repo.get_listing_by_id(owner, clean_lid)
            if not lst:
                raise HTTPException(status_code=404, detail="待关联的本地商品不存在")
        self.repo.update_channel_manual_link(owner, adapter.channel_code, ext_id, clean_lid)
        return self._build_selling_payload(owner, adapter)

    # =========================================================================
    # 单品手动上架、手动下架与发布追踪
    # =========================================================================
    def _execute_publish_one(
        self,
        owner: str,
        adapter: SellingChannel,
        lst: Dict[str, Any],
        *,
        product_doc: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        lid = str(lst.get("listing_id") or "").strip()
        title = str(lst.get("title") or "").strip()
        price = listing_sell_price(lst)
        images = lst.get("images") if isinstance(lst.get("images"), list) else []

        if not title:
            raise ValueError("商品标题不能为空")
        if price <= 0:
            raise ValueError("标价必须大于 0")
        if not images:
            raise ValueError("至少需要保留 1 张商品图片")

        if product_doc is None:
            product_doc = self.repo.get_product_one(lst.get("platform"), lst.get("product_id"))
        if evaluate_listing_upstream_health(lst, product_doc)["off_promotion_alert"]:
            raise ValueError("该商品上游活动已失效，暂不可上架")

        # 若为已完善好的草稿直接点上架，同步归入选品库 ready，避免对账误下架
        if _normalize_listing_status(lst.get("status")) != "ready":
            now = datetime.now(timezone.utc)
            self.repo.update_listing_by_id(owner, lid, {"status": "ready", "confirmed_at": now, "updated_at": now})

        eff_tids = resolve_listing_template_ids(lst)
        raw_desc = str(lst.get("description") or "").strip()
        full_desc = compose_full_description(raw_desc, eff_tids)
        clean_pub_title = strip_platform_names(title) or title
        clean_pub_desc = strip_platform_names(full_desc) or full_desc

        payload = {
            "listing_id": lid,
            "title": clean_pub_title,
            "description": clean_pub_desc,
            "images": images,
            "price": price,
        }
        res = adapter.publish_item(owner, payload)
        if not res.get("ok"):
            shot_url = str(res.get("failure_screenshot_url") or "").strip()
            err_code = str(res.get("error_code") or "PUBLISH_FAILED")
            self.repo.record_listing_publish_failure(
                owner,
                lid,
                {
                    "channel": adapter.channel_code,
                    "channel_name": adapter.channel_name,
                    "error_code": err_code,
                    "message": str(res.get("message") or "上架失败"),
                    "screenshot_url": shot_url,
                    "failed_at": iso_utc(datetime.now(timezone.utc)),
                },
            )
            if res.get("is_offline") or err_code in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED"):
                self._persist_account_state(
                    owner,
                    adapter.channel_code,
                    bound=False,
                    online=False,
                    error_code=err_code,
                    message=str(res.get("message") or "账号掉线，请重新扫码绑定"),
                )
            return {**res, "failure_screenshot_url": shot_url}

        ext_id = str(res.get("item_id") or res.get("external_item_id") or "").strip()
        item_url = str(res.get("item_url") or "").strip()
        first_pic = ""
        if images and isinstance(images[0], dict):
            first_pic = str(images[0].get("url") or "")
        elif images and isinstance(images[0], str):
            first_pic = images[0]

        self._persist_account_state(
            owner,
            adapter.channel_code,
            bound=True,
            online=True,
            account_id=str(res.get("account_id") or ""),
            nickname=str(res.get("nickname") or ""),
            error_code="",
            message="商品上架成功",
        )
        self.repo.clear_listing_publish_failure(owner, lid)
        self.repo.record_channel_publication(
            owner,
            adapter.channel_code,
            listing_id=lid,
            external_item_id=ext_id,
            item_url=item_url,
            title=str(res.get("title") or title),
            price=res.get("price") or f"{price:.2f}",
            pic_url=first_pic,
        )
        return {
            "ok": True,
            "listing_id": lid,
            "item_id": ext_id,
            "item_url": item_url,
            "title": str(res.get("title") or title),
            "price": str(res.get("price") or f"{price:.2f}"),
        }

    def publish_item(self, owner: str, channel_code: str, listing_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.auto_publish:
            raise HTTPException(
                status_code=501,
                detail=f"{adapter.channel_name} 暂未开启自动上架",
            )
        lst = self.repo.get_listing_by_id(owner, listing_id)
        if not lst:
            raise HTTPException(status_code=404, detail="选品库中未找到该商品")

        selling = self.get_selling_snapshot(owner, adapter.channel_code)
        for on in selling.get("online_items") or []:
            if str(on.get("linked_listing_id") or "") == str(lst.get("listing_id") or ""):
                raise HTTPException(
                    status_code=409,
                    detail=f"该商品已在{adapter.channel_name}上架（ID: {on.get('item_id')}），可直接点击查看",
                )

        try:
            res = self._execute_publish_one(owner, adapter, lst)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

        if not res.get("ok"):
            status_code = (
                409
                if res.get("is_offline") or res.get("error_code") in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED")
                else 400
            )
            raise HTTPException(status_code=status_code, detail=str(res.get("message") or "上架失败"))

        return {
            "published": True,
            **{k: res[k] for k in ("listing_id", "item_id", "item_url", "title", "price")},
            "selling": self.get_selling_snapshot(owner, adapter.channel_code),
        }

    def _execute_downshelf_one(
        self,
        owner: str,
        adapter: SellingChannel,
        external_item_id: str,
    ) -> Dict[str, Any]:
        ext_id = str(external_item_id or "").strip()
        if not ext_id:
            return {"ok": False, "error_code": "INVALID_ID", "message": "商品 ID 不能为空"}
        res = adapter.downshelf_item(owner, ext_id)
        if not res.get("ok"):
            if res.get("is_offline") or res.get("error_code") in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED"):
                self._persist_account_state(
                    owner,
                    adapter.channel_code,
                    bound=False,
                    online=False,
                    error_code=str(res.get("error_code") or "ACCOUNT_OFFLINE"),
                    message=str(res.get("message") or "账号掉线，请重新扫码绑定"),
                )
            return res

        self._persist_account_state(
            owner,
            adapter.channel_code,
            bound=True,
            online=True,
            account_id=str(res.get("account_id") or ""),
            nickname=str(res.get("nickname") or ""),
            error_code="",
            message="商品下架成功",
        )
        self.repo.mark_channel_downshelf(owner, adapter.channel_code, ext_id)
        return {"ok": True, "item_id": ext_id}

    def downshelf_item(self, owner: str, channel_code: str, external_item_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.auto_downshelf:
            raise HTTPException(
                status_code=501,
                detail=f"{adapter.channel_name} 暂未开启自动下架",
            )
        try:
            res = self._execute_downshelf_one(owner, adapter, external_item_id)
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

        if not res.get("ok"):
            status_code = (
                409
                if res.get("is_offline") or res.get("error_code") in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED")
                else 400
            )
            raise HTTPException(status_code=status_code, detail=str(res.get("message") or "下架失败"))

        return {
            "downshelved": True,
            "item_id": str(res["item_id"]),
            "selling": self.get_selling_snapshot(owner, adapter.channel_code),
        }

    # =========================================================================
    # 同步前置校验（供后台队列入队前即刻拦截非法请求）
    # =========================================================================
    def validate_sync_request(self, owner: str, channel_code: str) -> SellingChannel:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.sync_selling:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂不支持同步在售")
        return adapter

    def validate_publish_request(self, owner: str, channel_code: str, listing_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.auto_publish:
            raise HTTPException(
                status_code=501,
                detail=f"{adapter.channel_name} 暂未开启自动上架",
            )
        lst = self.repo.get_listing_by_id(owner, listing_id)
        if not lst:
            raise HTTPException(status_code=404, detail="选品库中未找到该商品")
        selling = self.get_selling_snapshot(owner, adapter.channel_code)
        for on in selling.get("online_items") or []:
            if str(on.get("linked_listing_id") or "") == str(lst.get("listing_id") or ""):
                raise HTTPException(
                    status_code=409,
                    detail=f"该商品已在{adapter.channel_name}上架（ID: {on.get('item_id')}），可直接点击查看",
                )
        title = str(lst.get("title") or "").strip()
        price = listing_sell_price(lst)
        images = lst.get("images") if isinstance(lst.get("images"), list) else []
        if not title:
            raise HTTPException(status_code=400, detail="商品标题不能为空")
        if price <= 0:
            raise HTTPException(status_code=400, detail="标价必须大于 0")
        if not images:
            raise HTTPException(status_code=400, detail="至少需要保留 1 张商品图片")
        prod = self.repo.get_product_one(lst.get("platform"), lst.get("product_id"))
        if evaluate_listing_upstream_health(lst, prod)["off_promotion_alert"]:
            raise HTTPException(status_code=400, detail="该商品上游活动已失效，暂不可上架")
        return lst

    def validate_downshelf_request(self, owner: str, channel_code: str, external_item_id: str) -> str:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.auto_downshelf:
            raise HTTPException(
                status_code=501,
                detail=f"{adapter.channel_name} 暂未开启自动下架",
            )
        ext_id = str(external_item_id or "").strip()
        if not ext_id:
            raise HTTPException(status_code=400, detail="商品 ID 不能为空")
        return ext_id

    def validate_reconcile_request(
        self,
        owner: str,
        channel_code: str,
        publish_listing_ids: Sequence[str],
        downshelf_item_ids: Sequence[str],
    ) -> Tuple[List[str], List[str]]:
        adapter = self._adapter(channel_code)
        if not (adapter.capabilities.auto_publish and adapter.capabilities.auto_downshelf):
            raise HTTPException(
                status_code=501,
                detail=f"{adapter.channel_name} 暂不支持选品库自动同步对齐",
            )
        pub_ids = list(dict.fromkeys(str(x or "").strip() for x in publish_listing_ids if str(x or "").strip()))
        dw_ids = list(dict.fromkeys(str(x or "").strip() for x in downshelf_item_ids if str(x or "").strip()))
        if not pub_ids and not dw_ids:
            raise HTTPException(status_code=400, detail="请至少选择 1 件待上架或待下架商品")
        return pub_ids, dw_ids

    # =========================================================================
    # 声明式「同步选品库」对齐（缺少上架、多余下架；默认读取快照秒开，防误杀外部帖子）
    # =========================================================================
    def preview_reconcile(
        self,
        owner: str,
        channel_code: str,
        *,
        refresh: bool = False,
        scan_upstream: bool = False,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not (adapter.capabilities.auto_publish and adapter.capabilities.auto_downshelf):
            raise HTTPException(
                status_code=501,
                detail=f"{adapter.channel_name} 暂不支持选品库自动同步对齐",
            )

        scan_summary = self.scan_upstream_listings(owner, adapter.channel_code) if scan_upstream else None
        selling = (
            self.sync_selling(owner, adapter.channel_code)
            if refresh
            else self.get_selling_snapshot(owner, adapter.channel_code)
        )
        all_active = self.repo.list_all_active_listings(owner)
        ready_listings = [
            d for d in all_active if _normalize_listing_status(d.get("status")) == "ready"
        ]
        ready_map = {str(d["listing_id"]): d for d in ready_listings if d.get("listing_id")}

        keys = [(d.get("platform"), d.get("product_id")) for d in ready_listings]
        prod_map = self.repo.batch_get_products(keys) if keys else {}

        to_downshelf: List[Dict[str, Any]] = []
        already_synced: List[Dict[str, Any]] = []
        online_matched_lids = set()

        for on in selling.get("online_items") or []:
            lid = str(on.get("linked_listing_id") or "").strip()
            lid_status = str(on.get("linked_listing_status") or "").strip()
            ext_id = str(on.get("item_id") or "").strip()
            if lid and lid in ready_map:
                lst = ready_map[lid]
                prod = prod_map.get((normalize_platform(lst.get("platform")), clean_id(lst.get("product_id"))))
                health = evaluate_listing_upstream_health(lst, prod)
                if health["off_promotion_alert"]:
                    to_downshelf.append({
                        "item_id": ext_id,
                        "title": str(on.get("title") or ""),
                        "price": str(on.get("price") or ""),
                        "pic_url": str(on.get("pic_url") or ""),
                        "item_url": str(on.get("item_url") or ""),
                        "linked_listing_id": lid,
                        "downshelf_category": "off_promotion",
                        "recommended": True,
                        "reason": health["alert_reason"] or "上游活动已失效",
                    })
                elif health["price_inverted_alert"]:
                    to_downshelf.append({
                        "item_id": ext_id,
                        "title": str(on.get("title") or ""),
                        "price": str(on.get("price") or ""),
                        "pic_url": str(on.get("pic_url") or ""),
                        "item_url": str(on.get("item_url") or ""),
                        "linked_listing_id": lid,
                        "downshelf_category": "price_inverted",
                        "live_price": health["live_price"],
                        "official_live_price": health["official_live_price"],
                        "recommended": True,
                        "reason": health["alert_reason"],
                    })
                else:
                    online_matched_lids.add(lid)
                    already_synced.append({
                        "listing_id": lid,
                        "item_id": ext_id,
                        "title": str(on.get("title") or ""),
                        "price": str(on.get("price") or ""),
                        "item_url": str(on.get("item_url") or ""),
                    })
            elif lid:
                to_downshelf.append({
                    "item_id": ext_id,
                    "title": str(on.get("title") or ""),
                    "price": str(on.get("price") or ""),
                    "pic_url": str(on.get("pic_url") or ""),
                    "item_url": str(on.get("item_url") or ""),
                    "linked_listing_id": lid,
                    "downshelf_category": "removed_from_library",
                    "recommended": True,
                    "reason": "已退回草稿" if lid_status == "draft" else "已从选品库删除",
                })
            else:
                to_downshelf.append({
                    "item_id": ext_id,
                    "title": str(on.get("title") or ""),
                    "price": str(on.get("price") or ""),
                    "pic_url": str(on.get("pic_url") or ""),
                    "item_url": str(on.get("item_url") or ""),
                    "linked_listing_id": "",
                    "downshelf_category": "external_unlinked",
                    "recommended": False,
                    "reason": "非选品库商品（外部发布）",
                })

        to_downshelf.sort(key=lambda x: 0 if x.get("recommended") else 1)

        to_publish: List[Dict[str, Any]] = []
        skipped_off_promotion: List[Dict[str, Any]] = []
        for lst in ready_listings:
            lid = str(lst.get("listing_id") or "").strip()
            if not lid or lid in online_matched_lids:
                continue
            prod = prod_map.get((normalize_platform(lst.get("platform")), clean_id(lst.get("product_id"))))
            health = evaluate_listing_upstream_health(lst, prod)
            imgs = lst.get("images") if isinstance(lst.get("images"), list) else []
            pic_url = str(imgs[0].get("url") or "") if imgs and isinstance(imgs[0], dict) else ""
            entry = {
                "listing_id": lid,
                "title": str(lst.get("title") or "").strip(),
                "price": listing_sell_price(lst),
                "pic_url": pic_url,
                "platform": normalize_platform(lst.get("platform")),
            }
            if health["off_promotion_alert"] or health["price_inverted_alert"]:
                skipped_off_promotion.append({
                    **entry,
                    "alert_type": health["alert_type"],
                    "reason": health["alert_reason"] or "上游活动已失效",
                })
            else:
                to_publish.append(entry)

        return {
            "channel": adapter.channel_code,
            "channel_name": adapter.channel_name,
            "synced_at": str(selling.get("synced_at") or ""),
            "ready_count": len(ready_listings),
            "online_count": len(selling.get("online_items") or []),
            "to_publish": to_publish,
            "to_downshelf": to_downshelf,
            "recommended_downshelf_count": sum(1 for x in to_downshelf if x.get("recommended")),
            "already_synced": already_synced,
            "skipped_off_promotion": skipped_off_promotion,
            "scan_summary": scan_summary,
            "selling": selling,
        }

    def _sleep_interruptible(self, should_cancel: Optional[Callable[[], bool]]) -> bool:
        lo, hi = self._inter_item_delay_range
        if hi <= 0:
            return bool(should_cancel and should_cancel())
        delay = random.uniform(lo, max(lo, hi))
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if should_cancel and should_cancel():
                return True
            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        return bool(should_cancel and should_cancel())

    def apply_reconcile(
        self,
        owner: str,
        channel_code: str,
        *,
        publish_listing_ids: Sequence[str] = (),
        downshelf_item_ids: Sequence[str] = (),
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not (adapter.capabilities.auto_publish and adapter.capabilities.auto_downshelf):
            raise HTTPException(
                status_code=501,
                detail=f"{adapter.channel_name} 暂不支持选品库自动同步对齐",
            )

        dw_ids = list(dict.fromkeys(str(x or "").strip() for x in downshelf_item_ids if str(x or "").strip()))
        pub_ids = list(dict.fromkeys(str(x or "").strip() for x in publish_listing_ids if str(x or "").strip()))
        total = len(dw_ids) + len(pub_ids)
        completed = 0

        downshelved: List[Dict[str, Any]] = []
        published: List[Dict[str, Any]] = []
        failed: List[Dict[str, Any]] = []
        aborted_reason = ""
        cancelled = False

        def _emit(current_label: str = "") -> None:
            if callable(on_progress):
                on_progress({
                    "total": total,
                    "completed": completed,
                    "current_label": current_label,
                    "published": list(published),
                    "downshelved": list(downshelved),
                    "failed": list(failed),
                    "aborted_reason": aborted_reason,
                })

        with adapter.batch_session(owner) as session_adapter:
            # 1. 先下架多余商品，避免占坑
            for idx, raw_ext_id in enumerate(dw_ids):
                if should_cancel and should_cancel():
                    cancelled = True
                    aborted_reason = "已按请求停止后续同步"
                    break
                _emit(f"正在下架 {raw_ext_id}")
                res = self._execute_downshelf_one(owner, session_adapter, raw_ext_id)
                completed += 1
                if res.get("ok"):
                    downshelved.append({"item_id": raw_ext_id})
                else:
                    failed.append({
                        "action": "downshelf",
                        "item_id": raw_ext_id,
                        "message": str(res.get("message") or "下架失败"),
                    })
                    if res.get("is_offline") or res.get("error_code") in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED"):
                        aborted_reason = str(res.get("message") or "账号掉线或触发安全校验，已中止同步")
                        _emit("")
                        break
                _emit("")
                has_more = (idx + 1 < len(dw_ids)) or bool(pub_ids)
                if has_more and self._sleep_interruptible(should_cancel):
                    cancelled = True
                    aborted_reason = "已按请求停止后续同步"
                    break

            # 2. 再补上架缺少的选品
            if not aborted_reason and not cancelled and pub_ids:
                current_online_lids = {
                    str(x.get("linked_listing_id") or "").strip()
                    for x in (self.get_selling_snapshot(owner, adapter.channel_code).get("online_items") or [])
                    if x.get("linked_listing_id")
                }
                for idx, raw_lid in enumerate(pub_ids):
                    if should_cancel and should_cancel():
                        cancelled = True
                        aborted_reason = "已按请求停止后续同步"
                        break
                    if raw_lid in current_online_lids:
                        completed += 1
                        _emit("")
                        continue
                    lst = self.repo.get_listing_by_id(owner, raw_lid)
                    if not lst:
                        completed += 1
                        failed.append({"action": "publish", "listing_id": raw_lid, "message": "选品不存在"})
                        _emit("")
                        continue

                    item_title = str(lst.get("title") or raw_lid).strip()[:20]
                    _emit(f"正在上架：{item_title}")
                    did_browser_op = True
                    try:
                        res = self._execute_publish_one(owner, session_adapter, lst)
                    except ValueError as exc:
                        completed += 1
                        failed.append({"action": "publish", "listing_id": raw_lid, "message": str(exc)})
                        _emit("")
                        continue

                    completed += 1
                    if res.get("ok"):
                        current_online_lids.add(res["listing_id"])
                        published.append({
                            "listing_id": res["listing_id"],
                            "item_id": res["item_id"],
                            "item_url": res["item_url"],
                            "title": res["title"],
                            "price": res["price"],
                        })
                    else:
                        failed.append({
                            "action": "publish",
                            "listing_id": raw_lid,
                            "error_code": str(res.get("error_code") or "PUBLISH_FAILED"),
                            "message": str(res.get("message") or "上架失败"),
                            "screenshot_url": str(res.get("failure_screenshot_url") or ""),
                        })
                        if res.get("is_offline") or res.get("error_code") in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED"):
                            aborted_reason = str(res.get("message") or "账号掉线或触发安全校验，已中止同步")
                            _emit("")
                            break
                    _emit("")
                    if did_browser_op and idx + 1 < len(pub_ids):
                        if self._sleep_interruptible(should_cancel):
                            cancelled = True
                            aborted_reason = "已按请求停止后续同步"
                            break

        return {
            "downshelved": downshelved,
            "published": published,
            "failed": failed,
            "aborted_reason": aborted_reason,
            "cancelled": cancelled,
            "selling": self.get_selling_snapshot(owner, adapter.channel_code),
        }
