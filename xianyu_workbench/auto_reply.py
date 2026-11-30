# -*- coding: utf-8 -*-
"""
独立安全 AI 客服模块（AutoReply Service · 模块 5）：
================================================================================
第一性原理极简重构（从 983 行瘦身至 ~250 行）：
- 订阅 `im.conversations_synced`，完全独立于消息通道脚手架；
- 无全局总开关：直接读取关联商品的 `auto_reply_enabled` 属性（新建默认开启）；
- 每轮回复前必向 `OrderService` 实时拉取该买家关于此商品的真实订单态喂给大模型；
- 极简“安全副驾”哲学：砍掉 5 分钟延迟重试定时器与突发连击循环，
  遇到退款、价格倒挂、人工已介入、非纯文字、AI 失败或发前现场变化，直接安静留给真人兜底（手机红点绝不被消）。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import inspect
import json
import logging
import math
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .bridge import generate_ai_copy, parse_ai_json, sanitize_ecommerce_text
from .client.seller import validate_reply_text
from .config import WORKBENCH_DIR
from .copy_templates import compose_full_description, resolve_listing_template_ids, strip_platform_names
from .events import EVENT_IM_CONVERSATIONS_SYNCED, EVENT_ORDER_PAID, EventBus
from .im_service import ChannelIMService
from .order_service import OrderService
from .repo import WorkbenchRepository, _parse_utc_dt, iso_utc, listing_sell_price
from .upstream_guard import UpstreamGuard, evaluate_upstream_health

LOGGER = logging.getLogger("xianyu_workbench.auto_reply")
AUTO_REPLY_PROMPT_PATH = WORKBENCH_DIR / "prompts" / "auto_reply.txt"
DEFAULT_MAX_MESSAGE_AGE_SEC = 86400.0
PAID_NOTICE_MAX_AGE_SEC = 48 * 3600.0
PAID_NOTICE_TEXT = "收到 已下单安排发货 物流更新会慢半拍 晚点就同步上来了"
SELF_BUY_LINK_SUFFIX = "点开看看自己有没有券 没有的话直接在这边拍 我帮你下"
_ROLE_LABELS = {"peer": "买家", "me": "我", "system": "系统"}


def _is_paid_notice_marked(order_doc: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(order_doc, dict) or not order_doc.get("paid_notice_sent"):
        return False
    notice_oid = str(order_doc.get("paid_notice_order_id") or "").strip()
    cur_oid = str(order_doc.get("order_id") or "").strip()
    return (not notice_oid) or (not cur_oid) or (notice_oid == cur_oid)


def _check_paid_notice_conv_state(conv: Dict[str, Any], notice_text: str) -> str:
    """检查会话消息是否已发送过付款确认或已有人工接手；返回 '' 表示可发送。"""
    msgs = [m for m in (conv.get("messages") or []) if isinstance(m, dict)]
    paid_card_idx = -1
    for i, m in enumerate(msgs):
        if m.get("msg_type") == "card" and "已付款" in str(m.get("text") or ""):
            paid_card_idx = i

    scope_msgs = msgs[paid_card_idx + 1 :] if paid_card_idx >= 0 else msgs
    for m in scope_msgs:
        if m.get("sender") != "me" or m.get("delivery_status") == "failed":
            continue
        if str(m.get("text") or "").strip() == notice_text:
            return "already_sent"
        if paid_card_idx >= 0 and m.get("reply_source") != "auto":
            return "human_after_paid"

    if paid_card_idx < 0 and conv.get("human_intervened"):
        return "human_history"
    return ""


def _clean_text(raw: Any, *, preserve_newlines: bool = True) -> str:
    return strip_platform_names(sanitize_ecommerce_text(raw, preserve_newlines=preserve_newlines))


def _pos_price(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val.to_decimal() if hasattr(val, "to_decimal") else val)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(num, 2) if math.isfinite(num) and num > 0 else None


def _build_order_status_block(order_doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if isinstance(order_doc, dict) and order_doc.get("verified"):
        if not order_doc.get("has_order"):
            return {
                "verified": True,
                "has_order": False,
                "trade_state": "no_order",
                "status_label": "未下单",
                "fact": "平台交易后台实时核验：该买家名下暂无该商品的任何订单记录",
            }
        actions = [
            str(a.get("name") or "").strip()
            for a in (order_doc.get("actions") or [])
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        ]
        return {
            "verified": True,
            "has_order": True,
            "order_id": str(order_doc.get("order_id") or ""),
            "trade_state": str(order_doc.get("trade_state") or "ordered"),
            "status_label": str(order_doc.get("status_name") or "已有订单"),
            "is_paid": bool(order_doc.get("is_paid")),
            "is_shipped": bool(order_doc.get("is_shipped")),
            "is_refunding": bool(order_doc.get("is_refunding")),
            "is_closed": bool(order_doc.get("is_closed")),
            "available_actions": actions,
        }
    return {
        "verified": False,
        "has_order": None,
        "status_label": "实时订单核验暂不可用",
        "fact": "当前未获取到平台交易接口的实时订单状态，严禁附和或确认买家自称已拍、已付款或答应发货",
    }


def build_reply_context(
    post_doc: Dict[str, Any],
    listing_doc: Dict[str, Any],
    product_doc: Optional[Dict[str, Any]],
    conv_doc: Dict[str, Any],
    order_doc: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    tids = resolve_listing_template_ids(listing_doc)
    health = evaluate_upstream_health(listing_doc, product_doc)
    eff_sell_price = _pos_price(post_doc.get("price")) or listing_sell_price(listing_doc)
    full_desc = _clean_text(
        compose_full_description(
            str(listing_doc.get("description") or ""),
            tids,
            sell_price=eff_sell_price,
            upstream_price=health.get("live_price"),
        )
    )
    prod = product_doc if isinstance(product_doc, dict) else {}
    clean_specs = [
        {"label": _clean_text(sp.get("label"), preserve_newlines=False), "value": _clean_text(sp.get("value"), preserve_newlines=False)}
        for sp in (prod.get("specs") or [])
        if isinstance(sp, dict)
        and _clean_text(sp.get("label"), preserve_newlines=False) not in ("", "店铺名称", "平台")
        and _clean_text(sp.get("value"), preserve_newlines=False)
    ]
    di = prod.get("deal_info") if isinstance(prod.get("deal_info"), dict) else {}
    product_info = {
        k: v
        for k, v in {
            "name": _clean_text(prod.get("name"), preserve_newlines=False),
            "brand": _clean_text(prod.get("brand"), preserve_newlines=False),
            "category": _clean_text(prod.get("category"), preserve_newlines=False),
            "specs": clean_specs,
            "card_highlight": _clean_text(di.get("card_highlight"), preserve_newlines=False),
        }.items()
        if v
    }
    msgs = [m for m in (conv_doc.get("messages") or []) if isinstance(m, dict)][-20:]
    conv_lines = [
        {
            "role": _ROLE_LABELS.get(str(m.get("sender") or ""), "买家"),
            "text": str(m.get("text") or "").strip(),
            "time": iso_utc(m.get("created_at")),
        }
        for m in msgs
        if str(m.get("text") or "").strip()
    ]
    return {
        "xianyu_item": {
            k: v
            for k, v in {
                "title": _clean_text(post_doc.get("title"), preserve_newlines=False),
                "price": _pos_price(post_doc.get("price")) or _pos_price(listing_doc.get("price")),
                "post_info": _clean_text(post_doc.get("post_info"), preserve_newlines=False),
            }.items()
            if v not in (None, "")
        },
        "listing": {
            "title": _clean_text(listing_doc.get("title"), preserve_newlines=False),
            "full_description": full_desc,
            "price": _pos_price(listing_doc.get("price")),
        },
        "product": product_info,
        "order_status": _build_order_status_block(order_doc),
        "conversation": conv_lines,
    }


def count_buyer_turns(conv_doc: Optional[Dict[str, Any]]) -> int:
    """统计有效对话中的买家发问轮次（连续买家气泡合并为 1 轮，忽略系统消息与发送失败记录）。"""
    msgs = (conv_doc or {}).get("messages") or []
    turns = 0
    in_peer_burst = False
    for m in msgs:
        if not isinstance(m, dict):
            continue
        sender = str(m.get("sender") or "")
        if sender == "system":
            continue
        if sender == "me":
            if m.get("delivery_status") == "failed":
                continue
            in_peer_burst = False
            continue
        if sender == "peer":
            if not in_peer_burst:
                turns += 1
                in_peer_burst = True
    return turns


def select_reply_model_group(conv_doc: Optional[Dict[str, Any]]) -> str:
    """前 2 轮买家对话使用轻量高速 `low` 模型组，第 3 轮起切换 `medium`。"""
    return "low" if count_buyer_turns(conv_doc) <= 2 else "medium"


def _accepts_model_group(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "preset_model_group"
        for p in sig.parameters.values()
    )


def _default_ai_caller(prompt: str, *, preset_model_group: str = "medium") -> Dict[str, Any]:
    group = preset_model_group if preset_model_group in ("low", "medium", "high") else "medium"
    return generate_ai_copy(
        prompt,
        timeout=15.0 if group == "low" else 25.0,
        preset_model_group=group,
        stop_on_timeout=False,
        max_retries_per_model=1,
    )


class AutoReplyService:
    """独立 AI 副驾客服：监听新消息 -> 实时核订单 -> 有界纠错重试生成 -> 发前快检 -> 遇险安静转人工。"""

    def __init__(
        self,
        repo: WorkbenchRepository,
        im_service: ChannelIMService,
        order_service: OrderService,
        upstream_guard: UpstreamGuard,
        event_bus: EventBus,
        *,
        ai_generator: Optional[Callable[..., Dict[str, Any]]] = None,
        json_parser: Optional[Callable[[str], Any]] = None,
        min_reply_delay_sec: float = 0.0,
        max_message_age_sec: float = DEFAULT_MAX_MESSAGE_AGE_SEC,
        max_ai_attempts: int = 3,
        ai_retry_delay_sec: float = 0.0,
        multi_msg_gap_sec: float = 0.0,
    ) -> None:
        self.repo = repo
        self.im_service = im_service
        self.order_service = order_service
        self.upstream_guard = upstream_guard
        self.event_bus = event_bus
        self._ai_generator = ai_generator or _default_ai_caller
        self._ai_generator_accepts_group = _accepts_model_group(self._ai_generator)
        self._json_parser = json_parser or parse_ai_json
        self.min_reply_delay_sec = max(0.0, float(min_reply_delay_sec))
        self.max_message_age_sec = max(60.0, float(max_message_age_sec))
        self.max_ai_attempts = max(1, int(max_ai_attempts or 1))
        self.ai_retry_delay_sec = max(0.0, float(ai_retry_delay_sec))
        self.multi_msg_gap_sec = max(0.0, float(multi_msg_gap_sec))

        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="xy_ai_reply")
        self._lock = threading.Lock()
        self._inflight: Set[Tuple[str, str, str]] = set()
        self._paid_inflight: Set[Tuple[str, str, str]] = set()
        self._paid_stripes: List[threading.Lock] = [threading.Lock() for _ in range(64)]
        self._shutting_down = False

        self.event_bus.subscribe(EVENT_IM_CONVERSATIONS_SYNCED, self._on_conversations_synced)
        self.event_bus.subscribe(EVENT_ORDER_PAID, self._on_order_paid)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            self._shutting_down = True
        try:
            self._executor.shutdown(wait=wait, cancel_futures=True)
        except TypeError:
            self._executor.shutdown(wait=wait)

    def _paid_lock_for(self, owner: str, channel: str, cid: str) -> threading.Lock:
        return self._paid_stripes[hash((owner, channel, cid)) % len(self._paid_stripes)]

    def _on_order_paid(self, event: Dict[str, Any]) -> None:
        owner = str(event.get("owner") or "").strip()
        channel = str(event.get("channel") or "xianyu").strip().lower()
        cid = str(event.get("cid") or "").strip()
        ext_id = str(event.get("external_item_id") or "").strip()
        if owner and channel and cid and ext_id:
            self._submit_paid_notice(owner, channel, ext_id, cid, verify_live=False)

    def _recover_pending_paid_notices(self, owner: str, channel: str) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=PAID_NOTICE_MAX_AGE_SEC)
        for o in self.repo.list_orders(owner, channel, limit=50):
            if not (
                o.get("is_paid")
                and o.get("order_id")
                and not o.get("is_shipped")
                and not o.get("is_refunding")
                and not o.get("is_closed")
            ):
                continue
            if _is_paid_notice_marked(o):
                continue
            ref_dt = _parse_utc_dt(o.get("created_at") or o.get("checked_at"))
            if ref_dt is not None and ref_dt < cutoff:
                continue
            cid = str(o.get("cid") or "").strip()
            ext_id = str(o.get("external_item_id") or "").strip()
            if cid and ext_id:
                self._submit_paid_notice(owner, channel, ext_id, cid, verify_live=True)

    def _on_conversations_synced(self, event: Dict[str, Any]) -> None:
        owner = str(event.get("owner") or "").strip()
        channel = str(event.get("channel") or "xianyu").strip().lower()
        is_initial = bool(event.get("is_initial_sync"))
        for item in event.get("items") or []:
            if not item.get("peer_latest_changed"):
                continue
            cid = str(item.get("cid") or "").strip()
            ext_id = str(item.get("external_item_id") or "").strip()
            if cid and ext_id:
                self._submit(owner, channel, ext_id, cid)
                if not is_initial:
                    ord_doc = self.repo.get_order(owner, channel, cid)
                    if (
                        isinstance(ord_doc, dict)
                        and ord_doc.get("is_paid")
                        and ord_doc.get("order_id")
                        and not ord_doc.get("is_shipped")
                        and not ord_doc.get("is_refunding")
                        and not ord_doc.get("is_closed")
                        and not _is_paid_notice_marked(ord_doc)
                    ):
                        self._submit_paid_notice(owner, channel, ext_id, cid, verify_live=True)
        if is_initial and owner and channel:
            self._recover_pending_paid_notices(owner, channel)

    def _submit_paid_notice(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
        *,
        verify_live: bool = False,
    ) -> None:
        key = (owner, channel, cid)
        with self._lock:
            if self._shutting_down or key in self._paid_inflight:
                return
            self._paid_inflight.add(key)

        def _worker() -> None:
            try:
                self._ensure_paid_notice(owner, channel, external_item_id, cid, verify_live=verify_live)
            except Exception as exc:
                LOGGER.warning("[付款确认话术异常] owner=%s cid=%s: %s", owner, cid, exc)
            finally:
                with self._lock:
                    self._paid_inflight.discard(key)

        try:
            self._executor.submit(_worker)
        except RuntimeError:
            with self._lock:
                self._paid_inflight.discard(key)

    def _ensure_paid_notice(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
        *,
        verify_live: bool = False,
        order_doc: Optional[Dict[str, Any]] = None,
    ) -> str:
        """买家已付款且未退款时，立即发送单一固定确认话术（严格幂等，重连自愈且发前实证）。"""
        with self._paid_lock_for(owner, channel, cid):
            acct = self.repo.get_channel_account(owner, channel) or {}
            if not (acct.get("bound") and acct.get("online")):
                return "skipped"
            im_st = self.im_service.get_im_status(owner, channel)
            if im_st.get("im_state") != "online":
                return "skipped"

            cur_order = order_doc or self.order_service.get_order(owner, channel, cid)
            if isinstance(cur_order, dict) and _is_paid_notice_marked(cur_order):
                return "skipped"
            if isinstance(cur_order, dict):
                ref_dt = _parse_utc_dt(cur_order.get("created_at") or cur_order.get("checked_at"))
                if ref_dt is not None and (datetime.now(timezone.utc) - ref_dt).total_seconds() > PAID_NOTICE_MAX_AGE_SEC:
                    return "skipped"

            post = self.repo.get_post(owner, channel, external_item_id) or {}
            lid = str(post.get("listing_id") or (cur_order or {}).get("listing_id") or "").strip()
            lst = self.repo.get_listing_by_id(owner, lid) if lid else None
            if lst is not None and not bool(lst.get("auto_reply_enabled", True)):
                return "skipped"

            conv = self.repo.get_conversation(owner, channel, cid)
            if not conv or conv.get("has_gap"):
                return "skipped"
            conv_state = _check_paid_notice_conv_state(conv, PAID_NOTICE_TEXT)
            if conv_state:
                if conv_state == "already_sent" and isinstance(cur_order, dict):
                    self.repo.mark_order_paid_notice_sent(
                        owner,
                        channel,
                        cid,
                        order_id=str(cur_order.get("order_id") or ""),
                        text=PAID_NOTICE_TEXT,
                    )
                return "skipped"

            if verify_live:
                ok_ref, live_order, _ = self.order_service.refresh_order_with_status(owner, channel, external_item_id, cid)
                if not ok_ref or not isinstance(live_order, dict):
                    return "deferred"
                cur_order = live_order

            if not isinstance(cur_order, dict) or _is_paid_notice_marked(cur_order):
                return "skipped"
            order_id = str(cur_order.get("order_id") or "").strip()
            if not (cur_order.get("is_paid") and order_id):
                return "skipped"
            if cur_order.get("is_refunding") or cur_order.get("is_closed") or cur_order.get("is_shipped"):
                return "skipped"

            ref_dt = _parse_utc_dt(cur_order.get("created_at") or cur_order.get("checked_at"))
            if ref_dt is not None and (datetime.now(timezone.utc) - ref_dt).total_seconds() > PAID_NOTICE_MAX_AGE_SEC:
                return "skipped"

            try:
                send_res = self.im_service.send_text_reply(owner, channel, cid, PAID_NOTICE_TEXT, reply_source="auto")
            except Exception as exc:
                send_res = {"ok": False, "message": str(exc)}

            order_state = str(cur_order.get("trade_state") or "paid_to_ship")
            if send_res.get("ok"):
                self.repo.mark_order_paid_notice_sent(
                    owner,
                    channel,
                    cid,
                    order_id=order_id,
                    text=PAID_NOTICE_TEXT,
                )
                self._log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    listing_id=lid,
                    cid=cid,
                    outcome="sent",
                    reason="买家已付款且未退款，已发送固定确认下单话术",
                    reply_text=PAID_NOTICE_TEXT,
                    order_state=order_state,
                    extra_detail={"paid_notice": True, "order_id": order_id},
                )
                return "sent"

            self._log(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                listing_id=lid,
                cid=cid,
                outcome="send_failed",
                reason=str(send_res.get("message") or "付款确认话术发送失败"),
                reply_text=PAID_NOTICE_TEXT,
                order_state=order_state,
                extra_detail={"paid_notice": True, "order_id": order_id},
            )
            return "send_failed"

    def _submit(self, owner: str, channel: str, external_item_id: str, cid: str) -> None:
        key = (owner, channel, cid)
        with self._lock:
            if self._shutting_down or key in self._inflight:
                return
            self._inflight.add(key)

        def _worker() -> None:
            try:
                self.process_conversation(owner, channel, external_item_id, cid)
            except Exception as exc:
                LOGGER.warning("[AI回复执行异常] owner=%s cid=%s: %s", owner, cid, exc)
            finally:
                with self._lock:
                    self._inflight.discard(key)

        try:
            self._executor.submit(_worker)
        except RuntimeError:
            with self._lock:
                self._inflight.discard(key)

    def _record_sent(
        self,
        *,
        owner: str,
        channel: str,
        external_item_id: str,
        listing_id: str,
        cid: str,
        reason: str,
        reply_text: str,
        buyer_text: str,
        order_state: str,
        sent_product_link: bool,
        product_link_url: str,
        message_count: int,
        model_group: str,
        model_used: str,
        order_ms: int,
        t_ai0: float,
        t0: float,
    ) -> str:
        LOGGER.info(
            "[AI自动回复完成] cid=%s group=%s model=%s order_ms=%d ai_ms=%d total_ms=%d link=%s",
            cid,
            model_group,
            model_used or "-",
            order_ms,
            int((time.monotonic() - t_ai0) * 1000),
            int((time.monotonic() - t0) * 1000),
            sent_product_link,
        )
        self._log(
            owner=owner,
            channel=channel,
            external_item_id=external_item_id,
            listing_id=listing_id,
            cid=cid,
            outcome="sent",
            reason=reason,
            reply_text=reply_text,
            buyer_text=buyer_text,
            order_state=order_state,
            extra_detail={
                "sent_product_link": sent_product_link,
                "product_link_url": product_link_url,
                "message_count": message_count,
                "model_group": model_group,
                "model_used": model_used,
            },
        )
        return "sent"

    def _log(
        self,
        *,
        owner: str,
        channel: str,
        external_item_id: str,
        listing_id: str,
        cid: str,
        outcome: str,
        reason: str,
        reply_text: str = "",
        buyer_text: str = "",
        order_state: str = "",
        extra_detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        detail: Dict[str, Any] = {
            "buyer_text": buyer_text[:200],
            "reply_text": reply_text[:500],
            "order_state": order_state,
        }
        if isinstance(extra_detail, dict):
            detail.update(extra_detail)
        self.repo.append_log({
            "owner": owner,
            "channel": channel,
            "kind": "ai_reply",
            "external_item_id": external_item_id,
            "listing_id": listing_id,
            "cid": cid,
            "outcome": outcome,
            "reason": reason,
            "detail": detail,
        })

    def _check_gate(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        acct = self.repo.get_channel_account(owner, channel) or {}
        if not (acct.get("bound") and acct.get("online")):
            return False, "渠道账号未在线", {}
        im_st = self.im_service.get_im_status(owner, channel)
        if im_st.get("im_state") != "online":
            return False, "IM 通道未在线", {}

        post = self.repo.get_post(owner, channel, external_item_id)
        if not post or post.get("status") != "online":
            return False, "帖子非在售状态", {}
        lid = str(post.get("listing_id") or "").strip()
        lst = self.repo.get_listing_by_id(owner, lid) if lid else None
        if not lst or lst.get("status") != "ready":
            return False, "未关联就绪选品库商品", {}
        if not bool(lst.get("auto_reply_enabled", True)):
            return False, "该商品已关闭 AI 自动回复", {"listing": lst}

        health = self.upstream_guard.check_cached(lst)
        if not health.get("ok"):
            return False, f"货源异常暂停自动回复：{health.get('alert_reason') or health.get('status')}", {"listing": lst}

        conv = self.repo.get_conversation(owner, channel, cid)
        if not conv or conv.get("has_gap"):
            return False, "会话不存在或消息有缺口", {"listing": lst}
        if conv.get("human_intervened"):
            return False, "人工已介入此对话，AI 永久退出", {"listing": lst}

        msgs = [m for m in (conv.get("messages") or []) if isinstance(m, dict)]
        if not msgs or msgs[-1].get("sender") != "peer":
            return False, "最新消息非买家发出", {"listing": lst}
        tail = msgs[-1]
        tail_id = str(tail.get("message_id") or tail.get("client_uuid") or "").strip()
        if tail_id and tail_id == str(conv.get("ai_handled_msg_id") or "").strip():
            return False, "该消息已处理过", {"listing": lst}

        msg_dt = _parse_utc_dt(tail.get("created_at"))
        if msg_dt is not None and (datetime.now(timezone.utc) - msg_dt).total_seconds() > self.max_message_age_sec:
            return False, "消息超过 24 小时，不再自动回复", {"listing": lst}

        if any(m.get("msg_type") != "text" for m in msgs if m.get("sender") == "peer"):
            return False, "买家发过图片/非纯文字消息，转人工处理", {"listing": lst}

        return True, "", {"post": post, "listing": lst, "conv": conv, "tail_id": tail_id, "buyer_text": str(tail.get("text") or "")}

    def process_conversation(self, owner: str, channel: str, external_item_id: str, cid: str) -> str:
        t0 = time.monotonic()
        ok, reason, ctx = self._check_gate(owner, channel, external_item_id, cid)
        if not ok:
            return "skipped"

        post = ctx["post"]
        lst = ctx["listing"]
        lid = str(lst["listing_id"])
        conv = ctx["conv"]
        tail_id = ctx["tail_id"]
        buyer_text = ctx["buyer_text"]

        # ★ 每轮回复前必须向 OrderService 实时获取该买家关于此商品的真实订单态！
        t_order0 = time.monotonic()
        order_doc = self.order_service.refresh_order(owner, channel, external_item_id, cid)
        order_ms = int((time.monotonic() - t_order0) * 1000)
        if order_doc.get("is_refunding"):
            self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
            self._log(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                listing_id=lid,
                cid=cid,
                outcome="blocked_guard",
                reason="买家正在申请退款/售后，拦截 AI 转人工",
                buyer_text=buyer_text,
                order_state=str(order_doc.get("trade_state") or "refunding"),
            )
            return "blocked_guard"
        if (
            order_doc.get("is_paid")
            and order_doc.get("order_id")
            and not order_doc.get("is_closed")
            and not order_doc.get("is_shipped")
            and not _is_paid_notice_marked(order_doc)
        ):
            notice_res = self._ensure_paid_notice(
                owner,
                channel,
                external_item_id,
                cid,
                verify_live=False,
                order_doc=order_doc,
            )
            if notice_res == "sent":
                self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
                return "sent"
            latest_after = self.order_service.get_order(owner, channel, cid)
            if _is_paid_notice_marked(latest_after):
                self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
                return "skipped"

        prod = self.repo.get_product_one(lst.get("platform"), lst.get("product_id"))
        model_group = select_reply_model_group(conv)
        prompt_ctx = build_reply_context(post, lst, prod, conv, order_doc)
        prompt_tpl = AUTO_REPLY_PROMPT_PATH.read_text(encoding="utf-8")
        full_prompt = (
            f"{prompt_tpl}\n\n"
            f"<reply_context>\n{json.dumps(prompt_ctx, ensure_ascii=False, indent=2)}\n</reply_context>\n\n"
            '请务必只输出一个以 { 开头、以 } 结尾的合法 JSON 对象（严禁输出纯文本或 Markdown 代码块）：{"reply": "...", "send_product_link": false, "reason": "..."}'
        )

        parsed: Optional[Dict[str, Any]] = None
        last_err = ""
        last_raw_preview = ""
        last_model_used = ""
        last_was_format_error = False
        attempts_made = 0
        t_ai0 = time.monotonic()

        for attempt in range(1, self.max_ai_attempts + 1):
            if attempt > 1:
                if self.ai_retry_delay_sec > 0:
                    time.sleep(min(3.0, self.ai_retry_delay_sec * (attempt - 1)))
                ok_re, reason_re, ctx_re = self._check_gate(owner, channel, external_item_id, cid)
                cur_order = self.order_service.get_order(owner, channel, cid) or order_doc
                if (not ok_re) or (ctx_re.get("tail_id") != tail_id) or cur_order.get("is_refunding"):
                    self._log(
                        owner=owner,
                        channel=channel,
                        external_item_id=external_item_id,
                        listing_id=lid,
                        cid=cid,
                        outcome="aborted_changed",
                        reason=reason_re or ("买家已申请退款" if cur_order.get("is_refunding") else "重试前收到新消息或人工已介入，中止自动回复"),
                        buyer_text=buyer_text,
                        order_state=str(cur_order.get("trade_state") or ""),
                    )
                    return "aborted_changed"

            attempt_prompt = full_prompt
            if attempt > 1 and last_was_format_error:
                attempt_prompt += (
                    '\n\n【格式纠错重试】你上一次的输出未能解析为合法 JSON，请绝不要直接回复聊天句子，'
                    '严格只输出一行标准 JSON：{"reply": "...", "send_product_link": false, "reason": "..."}。'
                )

            attempts_made = attempt
            last_was_format_error = False
            raw = ""
            try:
                ai_res = (
                    self._ai_generator(attempt_prompt, preset_model_group=model_group)
                    if self._ai_generator_accepts_group
                    else self._ai_generator(attempt_prompt)
                )
                if isinstance(ai_res, dict):
                    metrics = ai_res.get("metrics") if isinstance(ai_res.get("metrics"), dict) else {}
                    if metrics.get("model_used"):
                        last_model_used = str(metrics.get("model_used"))
                    st_txt = str(ai_res.get("status") or "")
                    if ai_res.get("ok") is False or "失败" in st_txt or "❌" in st_txt:
                        raise RuntimeError(str(ai_res.get("error") or ai_res.get("content") or st_txt or "模型接口返回失败"))
                    raw = str(ai_res.get("content") or "").strip()
                else:
                    raw = str(ai_res or "").strip()

                if not raw:
                    last_was_format_error = True
                    raise ValueError("模型返回内容为空")

                last_raw_preview = raw[:160]
                try:
                    candidate = self._json_parser(raw)
                except Exception as parse_exc:
                    last_was_format_error = True
                    raise ValueError(str(parse_exc)) from parse_exc

                if not isinstance(candidate, dict) or "reply" not in candidate:
                    last_was_format_error = True
                    raise ValueError(f"模型未返回包含 reply 字段的合法 JSON（原始输出: {raw[:120]!r}）")

                parsed = candidate
                break
            except Exception as exc:
                last_err = str(exc)
                LOGGER.warning(
                    "[AI回复第 %d/%d 次失败] cid=%s model=%s err=%s",
                    attempt,
                    self.max_ai_attempts,
                    cid,
                    last_model_used or "-",
                    last_err,
                )

        if parsed is None:
            self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
            self._log(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                listing_id=lid,
                cid=cid,
                outcome="ai_failed",
                reason=f"AI 连续 {attempts_made} 次失败，转人工：{last_err}",
                buyer_text=buyer_text,
                order_state=str(order_doc.get("trade_state") or ""),
                extra_detail={
                    "attempts": attempts_made,
                    "model_group": model_group,
                    "model_used": last_model_used,
                    "raw_preview": last_raw_preview,
                },
            )
            return "ai_failed"

        reply_val = parsed.get("reply")
        wants_link = parsed.get("send_product_link") is True
        llm_reason = str(parsed.get("reason") or "").strip()
        if reply_val is None or (not str(reply_val).strip() and not wants_link):
            self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
            self._log(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                listing_id=lid,
                cid=cid,
                outcome="abstained",
                reason=llm_reason or "AI 判定需人工介入，主动弃答",
                buyer_text=buyer_text,
                order_state=str(order_doc.get("trade_state") or ""),
            )
            return "abstained"

        clean_reply = ""
        if str(reply_val or "").strip():
            ok_txt, clean_reply_or_err = validate_reply_text(str(reply_val))
            if not ok_txt:
                self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
                self._log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    listing_id=lid,
                    cid=cid,
                    outcome="blocked_guard",
                    reason=clean_reply_or_err,
                    buyer_text=buyer_text,
                    order_state=str(order_doc.get("trade_state") or ""),
                )
                return "blocked_guard"
            clean_reply = clean_reply_or_err

        remain = self.min_reply_delay_sec - (time.monotonic() - t0)
        if remain > 0:
            time.sleep(remain)

        ok2, reason2, ctx2 = self._check_gate(owner, channel, external_item_id, cid)
        latest_order = self.order_service.get_order(owner, channel, cid) or order_doc
        if (not ok2) or (ctx2.get("tail_id") != tail_id) or latest_order.get("is_refunding"):
            self._log(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                listing_id=lid,
                cid=cid,
                outcome="aborted_changed",
                reason=reason2 or ("买家已申请退款" if latest_order.get("is_refunding") else "发前收到新消息，中止发送转人工"),
                reply_text=clean_reply,
                buyer_text=buyer_text,
                order_state=str(latest_order.get("trade_state") or ""),
            )
            return "aborted_changed"

        cloud_url = ""
        if wants_link:
            cloud_url = str(lst.get("cloud_detail_url") or "").strip()
            if not cloud_url and lst.get("platform") and lst.get("product_id"):
                cloud_url = self.repo.build_site_refs(
                    lst.get("platform"),
                    lst.get("product_id"),
                    (prod or {}).get("goods_sign") or lst.get("goods_sign") or "",
                )["cloud_detail_url"]

        if wants_link and cloud_url.startswith(("http://", "https://")):
            self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
            try:
                res1 = self.im_service.send_text_reply(owner, channel, cid, cloud_url, reply_source="auto")
            except Exception as exc:
                res1 = {"ok": False, "message": str(exc)}

            if not res1.get("ok"):
                self._log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    listing_id=lid,
                    cid=cid,
                    outcome="send_failed",
                    reason=str(res1.get("message") or "商品链接发送失败"),
                    reply_text=cloud_url,
                    buyer_text=buyer_text,
                    order_state=str(latest_order.get("trade_state") or ""),
                )
                return "send_failed"

            if self.multi_msg_gap_sec > 0:
                time.sleep(self.multi_msg_gap_sec)

            try:
                res2 = self.im_service.send_text_reply(owner, channel, cid, SELF_BUY_LINK_SUFFIX, reply_source="auto")
            except Exception as exc:
                res2 = {"ok": False, "message": str(exc)}

            combined_text = f"{cloud_url}\n{SELF_BUY_LINK_SUFFIX}"
            if res2.get("ok"):
                return self._record_sent(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    listing_id=lid,
                    cid=cid,
                    reason=llm_reason or "已单独发送商品链接及固定引导话术",
                    reply_text=combined_text,
                    buyer_text=buyer_text,
                    order_state=str(latest_order.get("trade_state") or ""),
                    sent_product_link=True,
                    product_link_url=cloud_url,
                    message_count=2,
                    model_group=model_group,
                    model_used=last_model_used,
                    order_ms=order_ms,
                    t_ai0=t_ai0,
                    t0=t0,
                )

            self._log(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                listing_id=lid,
                cid=cid,
                outcome="send_failed",
                reason=str(res2.get("message") or "引导话术发送失败"),
                reply_text=combined_text,
                buyer_text=buyer_text,
                order_state=str(latest_order.get("trade_state") or ""),
            )
            return "send_failed"

        if not clean_reply:
            self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
            self._log(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                listing_id=lid,
                cid=cid,
                outcome="abstained",
                reason=llm_reason or "无有效原商品链接且无文本回复，转人工",
                buyer_text=buyer_text,
                order_state=str(latest_order.get("trade_state") or ""),
            )
            return "abstained"

        self.repo.mark_conversation_ai_handled(owner, channel, cid, tail_id)
        try:
            send_res = self.im_service.send_text_reply(owner, channel, cid, clean_reply, reply_source="auto")
        except Exception as exc:
            send_res = {"ok": False, "message": str(exc)}

        if send_res.get("ok"):
            return self._record_sent(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                listing_id=lid,
                cid=cid,
                reason=llm_reason or "自动回复已发出",
                reply_text=clean_reply,
                buyer_text=buyer_text,
                order_state=str(latest_order.get("trade_state") or ""),
                sent_product_link=False,
                product_link_url="",
                message_count=1,
                model_group=model_group,
                model_used=last_model_used,
                order_ms=order_ms,
                t_ai0=t_ai0,
                t0=t0,
            )

        self._log(
            owner=owner,
            channel=channel,
            external_item_id=external_item_id,
            listing_id=lid,
            cid=cid,
            outcome="send_failed",
            reason=str(send_res.get("message") or "发送失败"),
            reply_text=clean_reply,
            buyer_text=buyer_text,
            order_state=str(latest_order.get("trade_state") or ""),
        )
        return "send_failed"
