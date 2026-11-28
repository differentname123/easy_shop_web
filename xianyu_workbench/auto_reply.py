# -*- coding: utf-8 -*-
"""闲鱼工作台安全自动回复模块：收到即生成、发前再校验、全程可复盘。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .bridge import generate_ai_copy, parse_ai_json, sanitize_ecommerce_text
from .channel_service import resolve_channel_item_context
from .client.seller import validate_reply_text
from .config import WORKBENCH_DIR
from .copy_templates import compose_full_description, resolve_listing_template_ids, strip_platform_names
from .repo import WorkbenchRepository, _parse_utc_dt

LOGGER = logging.getLogger("xianyu_workbench.auto_reply")

AUTO_REPLY_PROMPT_PATH = WORKBENCH_DIR / "prompts" / "auto_reply.txt"
DEFAULT_MAX_MESSAGE_AGE_SEC = 86400.0  # 一天以内（24 小时）

_ROLE_LABELS = {"peer": "买家", "me": "我", "system": "系统"}


def _clean_text(raw: Any, *, preserve_newlines: bool = True) -> str:
    stripped = sanitize_ecommerce_text(raw, preserve_newlines=preserve_newlines)
    return strip_platform_names(stripped)


def _positive_price(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val.to_decimal() if hasattr(val, "to_decimal") else val)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(num, 2) if math.isfinite(num) and num > 0 else None


def _iso_utc(val: Any) -> str:
    dt = _parse_utc_dt(val)
    if dt is not None:
        return dt.isoformat().replace("+00:00", "Z")
    return str(val or "")


def _extract_core_entities(prod: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(prod, dict):
        return []
    candidates: List[Dict[str, Any]] = []
    di = prod.get("deal_info") if isinstance(prod.get("deal_info"), dict) else {}
    deal_fmt = di.get("format_info") if isinstance(di.get("format_info"), dict) else None
    if deal_fmt and isinstance(deal_fmt.get("core_entities"), list):
        candidates.append(deal_fmt)
    fi = prod.get("format_info") if isinstance(prod.get("format_info"), dict) else {}
    for entry in fi.values():
        if isinstance(entry, dict) and isinstance(entry.get("core_entities"), list):
            candidates.append(entry)
            break
    out: List[Dict[str, Any]] = []
    for fmt in candidates[:1]:
        for ce in fmt.get("core_entities") or []:
            if not isinstance(ce, dict):
                continue
            item = {
                k: _clean_text(v, preserve_newlines=False) if isinstance(v, str) else v
                for k, v in ce.items()
                if v not in (None, "", [])
            }
            if item:
                out.append(item)
    return out


def _build_order_status_block(trade_info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if isinstance(trade_info, dict) and trade_info.get("verified"):
        if not trade_info.get("has_order"):
            return {
                "verified": True,
                "has_order": False,
                "trade_state": "no_order",
                "status_label": "未下单",
                "fact": "平台交易后台实时核验：该买家名下暂无该商品的任何订单记录",
            }
        actions = [
            str(a.get("name") or "").strip()
            for a in (trade_info.get("actions") or [])
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        ]
        return {
            "verified": True,
            "has_order": True,
            "order_id": str(trade_info.get("order_id") or ""),
            "trade_state": str(trade_info.get("trade_state") or "ordered"),
            "status_label": str(trade_info.get("status_name") or "已有订单"),
            "is_paid": bool(trade_info.get("is_paid")),
            "is_shipped": bool(trade_info.get("is_shipped")),
            "is_refunding": bool(trade_info.get("is_refunding")),
            "is_closed": bool(trade_info.get("is_closed")),
            "available_actions": actions,
        }
    return {
        "verified": False,
        "has_order": None,
        "status_label": "实时订单核验暂不可用",
        "fact": "当前未获取到平台交易接口的实时订单状态，严禁附和或确认买家自称已拍、已付款或答应发货",
    }


def build_reply_context(
    item_doc: Dict[str, Any],
    listing_doc: Dict[str, Any],
    product_doc: Optional[Dict[str, Any]],
    conv_doc: Dict[str, Any],
    *,
    trade_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """装配脱敏、客观、结构化的商品与对话背景，供大模型决策使用。"""
    tids = resolve_listing_template_ids(listing_doc)
    full_desc = _clean_text(compose_full_description(str(listing_doc.get("description") or ""), tids))

    clean_specs: List[Dict[str, str]] = []
    prod = product_doc if isinstance(product_doc, dict) else {}
    for sp in prod.get("specs") or []:
        if not isinstance(sp, dict):
            continue
        lbl = _clean_text(sp.get("label"), preserve_newlines=False)
        val = _clean_text(sp.get("value"), preserve_newlines=False)
        if not lbl or not val or lbl in ("店铺名称", "平台"):
            continue
        clean_specs.append({"label": lbl, "value": val})

    di = prod.get("deal_info") if isinstance(prod.get("deal_info"), dict) else {}
    product_info = {
        k: v
        for k, v in {
            "name": _clean_text(prod.get("name"), preserve_newlines=False),
            "brand": _clean_text(prod.get("brand"), preserve_newlines=False),
            "category": _clean_text(prod.get("category"), preserve_newlines=False),
            "shop_source": _clean_text(prod.get("mall_name") or prod.get("shop_name"), preserve_newlines=False),
            "specs": clean_specs,
            "core_entities": _extract_core_entities(prod),
            "card_highlight": _clean_text(di.get("card_highlight"), preserve_newlines=False),
        }.items()
        if v
    }

    xianyu_price = _positive_price(item_doc.get("price")) or _positive_price(listing_doc.get("price"))
    xianyu_info = {
        k: v
        for k, v in {
            "title": _clean_text(item_doc.get("title"), preserve_newlines=False),
            "price": xianyu_price,
            "post_info": _clean_text(item_doc.get("post_info"), preserve_newlines=False),
        }.items()
        if v not in (None, "")
    }
    listing_info = {
        k: v
        for k, v in {
            "title": _clean_text(listing_doc.get("title"), preserve_newlines=False),
            "full_description": full_desc,
            "price": _positive_price(listing_doc.get("price")),
        }.items()
        if v not in (None, "")
    }

    msgs = [m for m in (conv_doc.get("messages") or []) if isinstance(m, dict)][-20:]
    conv_lines = [
        {
            "role": _ROLE_LABELS.get(str(m.get("sender") or ""), "买家"),
            "text": str(m.get("text") or "").strip(),
            "time": _iso_utc(m.get("created_at")),
        }
        for m in msgs
        if str(m.get("text") or "").strip()
    ]

    eff_trade = trade_info if isinstance(trade_info, dict) else conv_doc.get("trade_info")
    return {
        "xianyu_item": xianyu_info,
        "listing": listing_info,
        "product": product_info,
        "order_status": _build_order_status_block(eff_trade),
        "conversation": conv_lines,
    }


def _default_ai_caller(prompt: str) -> Dict[str, Any]:
    return generate_ai_copy(
        prompt,
        timeout=25.0,
        preset_model_group="medium",
        stop_on_timeout=True,
        max_retries_per_model=1,
    )


class AutoReplyService:
    """高内聚自动回复协调器：非阻塞接收对话更新，立即生成、发前重验、全量落盘可复盘。"""

    def __init__(
        self,
        repo: WorkbenchRepository,
        *,
        send_reply_fn: Callable[[str, str, str, str, str], Dict[str, Any]],
        sync_now_fn: Optional[Callable[[str, str], Dict[str, Any]]] = None,
        fetch_trade_info_fn: Optional[Callable[[str, str, str, str], Dict[str, Any]]] = None,
        ai_generator: Optional[Callable[[str], Dict[str, Any]]] = None,
        json_parser: Optional[Callable[[str], Any]] = None,
        max_message_age_sec: float = DEFAULT_MAX_MESSAGE_AGE_SEC,
        min_reply_delay_sec: float = 2.0,
        max_burst_reruns: int = 3,
        max_ai_retries: int = 3,
        ai_retry_delay_sec: float = 1.0,
        max_deferred_retries: int = 3,
        deferred_retry_delay_sec: float = 300.0,
    ) -> None:
        self.repo = repo
        self._send_reply_fn = send_reply_fn
        self._sync_now_fn = sync_now_fn
        self._fetch_trade_info_fn = fetch_trade_info_fn
        self._ai_generator = ai_generator or _default_ai_caller
        self._json_parser = json_parser or parse_ai_json
        self.max_message_age_sec = max(60.0, float(max_message_age_sec))
        self.min_reply_delay_sec = max(0.0, float(min_reply_delay_sec))
        self.max_burst_reruns = max(1, int(max_burst_reruns))
        self.max_ai_retries = max(0, int(max_ai_retries))
        self.ai_retry_delay_sec = max(0.0, float(ai_retry_delay_sec))
        self.max_deferred_retries = max(0, int(max_deferred_retries))
        self.deferred_retry_delay_sec = max(0.0, float(deferred_retry_delay_sec))

        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="xy_auto_reply")
        self._lock = threading.Lock()
        self._inflight: Set[Tuple[str, str, str, str]] = set()
        self._pending_rerun: Set[Tuple[str, str, str, str]] = set()
        self._retry_timers: Dict[Tuple[str, str, str, str], threading.Timer] = {}
        self._shutting_down = False

    def _cancel_retry_timer_locked(self, key: Tuple[str, str, str, str]) -> None:
        existing = self._retry_timers.pop(key, None)
        if existing is not None:
            try:
                existing.cancel()
            except Exception:
                pass

    def _schedule_retry_timer(self, key: Tuple[str, str, str, str], delay_sec: float) -> None:
        safe_delay = float(delay_sec or 0.0)
        if safe_delay <= 0.0:
            return
        owner, channel, ext_id, cid = key
        with self._lock:
            if self._shutting_down:
                return
            self._cancel_retry_timer_locked(key)

            def _on_fire() -> None:
                with self._lock:
                    if self._retry_timers.get(key) is timer:
                        self._retry_timers.pop(key, None)
                    if self._shutting_down:
                        return
                self.notify_conversations(owner, channel, ext_id, [cid])

            timer = threading.Timer(safe_delay, _on_fire)
            timer.daemon = True
            self._retry_timers[key] = timer
            timer.start()

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            self._shutting_down = True
            self._pending_rerun.clear()
            for timer in list(self._retry_timers.values()):
                try:
                    timer.cancel()
                except Exception:
                    pass
            self._retry_timers.clear()
        try:
            self._executor.shutdown(wait=wait, cancel_futures=True)
        except TypeError:
            self._executor.shutdown(wait=wait)

    def notify_conversations(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cids: List[str],
    ) -> None:
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        ext_id = str(external_item_id or "").strip()
        if not (clean_owner and clean_ch and ext_id and cids):
            return
        if not self.repo.is_auto_reply_enabled(clean_owner, clean_ch):
            return
        item_doc = self.repo.get_channel_item(clean_owner, clean_ch, ext_id)
        if item_doc and not self.repo.is_item_auto_reply_enabled(item_doc):
            return
        for raw_cid in cids:
            cid = str(raw_cid or "").strip()
            if not cid:
                continue
            key = (clean_owner, clean_ch, ext_id, cid)
            with self._lock:
                if self._shutting_down:
                    return
                self._cancel_retry_timer_locked(key)
                if key in self._inflight:
                    self._pending_rerun.add(key)
                    continue
                self._inflight.add(key)
            try:
                self._executor.submit(self._worker_entry, key)
            except Exception:
                with self._lock:
                    self._inflight.discard(key)

    def _pending_cids_for_item(self, item: Optional[Dict[str, Any]]) -> List[str]:
        if not item or not self.repo.is_item_auto_reply_enabled(item):
            return []
        out: List[str] = []
        for c in item.get("conversations") or []:
            if not isinstance(c, dict) or not c.get("cid"):
                continue
            msgs = c.get("messages") or []
            if not msgs or msgs[-1].get("sender") != "peer":
                continue
            mid = str(msgs[-1].get("message_id") or msgs[-1].get("client_uuid") or "").strip()
            if mid and mid == str(c.get("auto_handled_msg_id") or "").strip():
                continue
            out.append(str(c["cid"]).strip())
        return out

    def scan_item_pending(self, owner: str, channel: str, external_item_id: str) -> int:
        """重新打开单品自动回复开关时，扫描该商品一天内待回复会话。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        clean_ext_id = str(external_item_id or "").strip()
        if not clean_ext_id or not self.repo.is_auto_reply_enabled(clean_owner, clean_ch):
            return 0
        item = self.repo.get_channel_item(clean_owner, clean_ch, clean_ext_id)
        if not item or item.get("status") != "online" or not item.get("is_online"):
            return 0
        cids = self._pending_cids_for_item(item)
        if cids:
            self.notify_conversations(clean_owner, clean_ch, clean_ext_id, cids)
        return len(cids)

    def scan_account_pending(self, owner: str, channel: str) -> int:
        """重新打开开关时，扫描一天内待回复的平台在售商品会话。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        if not self.repo.is_auto_reply_enabled(clean_owner, clean_ch):
            return 0
        scheduled = 0
        for item in self.repo.list_channel_items(clean_owner, clean_ch, status="online"):
            ext_id = str(item.get("external_item_id") or "").strip()
            if not ext_id:
                continue
            cids = self._pending_cids_for_item(item)
            if cids:
                self.notify_conversations(clean_owner, clean_ch, ext_id, cids)
                scheduled += len(cids)
        return scheduled

    def _worker_entry(self, key: Tuple[str, str, str, str]) -> None:
        owner, channel, ext_id, cid = key
        try:
            self.process_conversation(owner, channel, ext_id, cid)
        except Exception as exc:
            LOGGER.exception("[自动回复任务异常] owner=%s ch=%s item=%s cid=%s: %s", owner, channel, ext_id, cid, exc)
        finally:
            resubmit = False
            with self._lock:
                if key in self._pending_rerun and not self._shutting_down:
                    self._pending_rerun.discard(key)
                    resubmit = True
                else:
                    self._inflight.discard(key)
            if resubmit:
                try:
                    self._executor.submit(self._worker_entry, key)
                except Exception:
                    with self._lock:
                        self._inflight.discard(key)

    def _check_eligibility(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        acct = self.repo.get_channel_account(owner, channel) or {}
        if not self.repo.is_auto_reply_enabled(owner, channel):
            return False, "disabled", {}
        if not acct.get("bound") or not acct.get("online") or acct.get("im_state") != "online":
            return False, "channel_not_online", {}

        item_doc = self.repo.get_channel_item(owner, channel, external_item_id)
        if not item_doc or item_doc.get("status") != "online" or not item_doc.get("is_online"):
            return False, "item_not_online", {}
        if not self.repo.is_item_auto_reply_enabled(item_doc):
            return False, "item_auto_reply_disabled", {}

        conv = next(
            (c for c in (item_doc.get("conversations") or []) if isinstance(c, dict) and str(c.get("cid") or "") == cid),
            None,
        )
        if conv is None:
            return False, "conv_missing", {}
        if conv.get("has_gap"):
            return False, "conv_has_gap", {}

        msgs = [m for m in (conv.get("messages") or []) if isinstance(m, dict)]
        if not msgs:
            return False, "no_messages", {}
        last_msg = msgs[-1]
        if last_msg.get("sender") != "peer":
            return False, "last_not_peer", {}

        target_msg_id = str(last_msg.get("message_id") or last_msg.get("client_uuid") or "").strip()
        if not target_msg_id:
            return False, "missing_msg_id", {}
        if target_msg_id == str(conv.get("auto_handled_msg_id") or "").strip():
            return False, "already_handled", {}

        if str(conv.get("ai_fail_msg_id") or "").strip() == target_msg_id:
            fail_count = int(conv.get("ai_fail_count") or 0)
            if self.max_deferred_retries > 0 and fail_count > self.max_deferred_retries:
                return False, "ai_retry_exhausted", {}
            retry_after = _parse_utc_dt(conv.get("ai_retry_after"))
            if retry_after is not None:
                remaining = (retry_after - datetime.now(timezone.utc)).total_seconds()
                if remaining > 0.0:
                    return False, "ai_retry_cooldown", {"retry_after": retry_after, "retry_in_sec": remaining}

        msg_dt = _parse_utc_dt(last_msg.get("created_at"))
        if msg_dt is None:
            return False, "missing_msg_time", {}
        age_sec = (datetime.now(timezone.utc) - msg_dt).total_seconds()
        if age_sec > self.max_message_age_sec:
            return False, "message_older_than_1d", {}

        ctx_info = resolve_channel_item_context(self.repo, owner, item_doc)
        listing = ctx_info.get("listing")
        if listing is None:
            return False, "unlinked_item", {}

        xy_price = _positive_price(item_doc.get("price")) or _positive_price(listing.get("price"))
        base_snap = {
            "item_doc": item_doc,
            "listing": listing,
            "product": ctx_info.get("product"),
            "conv": conv,
            "msgs": msgs,
            "target_msg_id": target_msg_id,
            "xy_price": xy_price,
        }

        up_status = str(ctx_info.get("upstream_status") or "")
        up_price = ctx_info.get("upstream_live_price")
        if up_status != "online":
            return False, "upstream_invalid", base_snap
        if up_price is not None and xy_price is not None and xy_price > 0 and float(up_price) > float(xy_price):
            return False, "price_inverted", base_snap

        if any(m.get("sender") == "me" and m.get("reply_source") != "auto" for m in msgs):
            return False, "manual_replied", base_snap
        if any(m.get("sender") == "peer" and m.get("msg_type") != "text" for m in msgs):
            return False, "non_text_peer_message", base_snap

        return True, "ok", base_snap

    def _record_log(
        self,
        *,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
        snap: Dict[str, Any],
        prompt_context: Optional[Dict[str, Any]],
        outcome: str,
        outcome_reason: str,
        llm_raw_output: str = "",
        llm_model_used: str = "",
        llm_reason: str = "",
        generated_reply: str = "",
        final_reply_text: str = "",
        ai_attempts: int = 1,
        started_mono: float = 0.0,
    ) -> None:
        item_doc = snap.get("item_doc") or {}
        listing = snap.get("listing") or {}
        conv = snap.get("conv") or {}
        msgs = snap.get("msgs") or []
        latency_ms = int(round((time.monotonic() - started_mono) * 1000)) if started_mono > 0 else 0
        buyer_msgs = [
            {
                "sender": str(m.get("sender") or ""),
                "msg_type": str(m.get("msg_type") or "text"),
                "text": str(m.get("text") or ""),
                "reply_source": str(m.get("reply_source") or ""),
                "created_at": _iso_utc(m.get("created_at")),
            }
            for m in msgs[-20:]
        ]
        try:
            self.repo.insert_auto_reply_log({
                "owner": owner,
                "channel": channel,
                "external_item_id": external_item_id,
                "listing_id": str(listing.get("listing_id") or ""),
                "cid": cid,
                "peer_user_id": str(conv.get("peer_user_id") or ""),
                "peer_nick": str(conv.get("peer_nick") or ""),
                "trigger_message_id": str(snap.get("target_msg_id") or ""),
                "item_title": str(item_doc.get("title") or listing.get("title") or ""),
                "xianyu_price": snap.get("xy_price"),
                "buyer_messages": buyer_msgs,
                "prompt_context": prompt_context or {},
                "llm_raw_output": llm_raw_output,
                "llm_model_used": llm_model_used,
                "llm_reason": llm_reason,
                "generated_reply": generated_reply,
                "final_reply_text": final_reply_text,
                "ai_attempts": max(1, int(ai_attempts or 1)),
                "outcome": outcome,
                "outcome_reason": outcome_reason,
                "latency_ms": latency_ms,
                "created_at": datetime.now(timezone.utc),
            })
        except Exception as exc:
            LOGGER.warning("[自动回复日志写入失败] cid=%s: %s", cid, exc)

    def _invoke_llm_once(self, full_prompt: str) -> Dict[str, Any]:
        try:
            res = self._ai_generator(full_prompt)
        except Exception as exc:
            return {"ok": False, "error": f"AI 调用异常: {exc}", "raw": "", "model_used": ""}
        raw_content = str((res or {}).get("content") or "").strip()
        status_str = str((res or {}).get("status") or "")
        model_used = str(((res or {}).get("metrics") or {}).get("model_used") or "")
        if ("失败" in status_str and not raw_content) or not raw_content:
            return {"ok": False, "error": status_str or "AI 返回空内容", "raw": raw_content, "model_used": model_used}

        try:
            parsed = self._json_parser(raw_content)
        except Exception as exc:
            return {"ok": False, "error": f"AI JSON 解析失败: {exc}", "raw": raw_content, "model_used": model_used}
        if not isinstance(parsed, dict):
            return {"ok": False, "error": "AI 返回非 JSON 对象", "raw": raw_content, "model_used": model_used}

        raw_reply = parsed.get("reply")
        llm_reason = str(parsed.get("reason") or "").strip()
        reply_str = raw_reply.strip() if isinstance(raw_reply, str) else ""
        if not reply_str or reply_str.lower() == "null":
            return {
                "ok": True,
                "reply": None,
                "reason": llm_reason or "模型判定暂不回复",
                "raw": raw_content,
                "model_used": model_used,
            }
        return {
            "ok": True,
            "reply": reply_str,
            "reason": llm_reason,
            "raw": raw_content,
            "model_used": model_used,
        }

    def _invoke_llm(
        self,
        prompt_context: Dict[str, Any],
        *,
        abort_check_fn: Optional[Callable[[], Optional[str]]] = None,
    ) -> Dict[str, Any]:
        template = AUTO_REPLY_PROMPT_PATH.read_text(encoding="utf-8")
        full_prompt = (
            f"{template.rstrip()}\n\n"
            f"<reply_context>\n{json.dumps(prompt_context, ensure_ascii=False, indent=2)}\n</reply_context>"
        )
        total_budget = 1 + self.max_ai_retries
        last_res: Dict[str, Any] = {"ok": False, "error": "AI 生成失败", "raw": "", "model_used": ""}

        for attempt_idx in range(total_budget):
            if attempt_idx > 0:
                if self._shutting_down:
                    return {**last_res, "ok": False, "abort_state": "shutdown", "attempts": attempt_idx}
                if callable(abort_check_fn):
                    abort_state = abort_check_fn()
                    if abort_state:
                        return {**last_res, "ok": False, "abort_state": abort_state, "attempts": attempt_idx}
                delay = min(3.0, self.ai_retry_delay_sec * attempt_idx)
                if delay > 0:
                    time.sleep(delay)
                if self._shutting_down:
                    return {**last_res, "ok": False, "abort_state": "shutdown", "attempts": attempt_idx}
                if callable(abort_check_fn):
                    abort_state = abort_check_fn()
                    if abort_state:
                        return {**last_res, "ok": False, "abort_state": abort_state, "attempts": attempt_idx}

            once = self._invoke_llm_once(full_prompt)
            once["attempts"] = attempt_idx + 1
            if once.get("ok"):
                return once
            last_res = once
            LOGGER.warning(
                "[自动回复 AI 尝试失败] attempt=%s/%s err=%s",
                attempt_idx + 1,
                total_budget,
                once.get("error"),
            )

        retries_used = max(0, total_budget - 1)
        last_err = str(last_res.get("error") or "AI 生成失败")
        if retries_used > 0 and "重试" not in last_err:
            last_err = f"AI 重试 {retries_used} 次后仍失败: {last_err}"
        return {**last_res, "error": last_err, "attempts": total_budget}

    def _resolve_trade_info(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
        *,
        fallback: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if callable(self._fetch_trade_info_fn):
            try:
                res = self._fetch_trade_info_fn(owner, channel, external_item_id, cid)
                if isinstance(res, dict) and res.get("verified"):
                    return res
            except Exception as exc:
                LOGGER.debug("[自动回复订单状态核验异常] cid=%s: %s", cid, exc)
            return {"verified": False}
        if isinstance(fallback, dict) and fallback.get("verified"):
            return dict(fallback)
        return {"verified": False}

    def process_conversation(self, owner: str, channel: str, external_item_id: str, cid: str) -> str:
        """执行单次会话的完整自动回复周期，返回最终处理状态码。"""
        _BLOCK_REASONS = {
            "upstream_invalid": "上游商品已失效或缺失",
            "price_inverted": "上游商品当前价高于闲鱼售价",
            "manual_replied": "卖家已手动回复过该买家",
            "non_text_peer_message": "买家消息包含非纯文本内容",
        }

        for _attempt in range(self.max_burst_reruns):
            if self._shutting_down:
                return "shutdown"
            started_mono = time.monotonic()
            eligible, reason, snap = self._check_eligibility(owner, channel, external_item_id, cid)
            if not eligible:
                if reason == "ai_retry_cooldown":
                    self._schedule_retry_timer(
                        (owner, channel, external_item_id, cid),
                        float(snap.get("retry_in_sec") or 0.0),
                    )
                if reason in _BLOCK_REASONS and snap.get("target_msg_id"):
                    self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, snap["target_msg_id"])
                    self._record_log(
                        owner=owner,
                        channel=channel,
                        external_item_id=external_item_id,
                        cid=cid,
                        snap=snap,
                        prompt_context=None,
                        outcome="blocked_guard",
                        outcome_reason=_BLOCK_REASONS[reason],
                        started_mono=started_mono,
                    )
                return reason

            target_msg_id = snap["target_msg_id"]
            trade_info = self._resolve_trade_info(
                owner,
                channel,
                external_item_id,
                cid,
                fallback=(snap.get("conv") or {}).get("trade_info"),
            )
            prompt_context = build_reply_context(
                snap["item_doc"],
                snap["listing"],
                snap["product"],
                snap["conv"],
                trade_info=trade_info,
            )
            if trade_info.get("verified") and trade_info.get("is_refunding"):
                self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, target_msg_id)
                self._record_log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    cid=cid,
                    snap=snap,
                    prompt_context=prompt_context,
                    outcome="blocked_guard",
                    outcome_reason=f"买家存在退款/售后处理状态({trade_info.get('status_name') or '退款中'})，已转人工处理",
                    started_mono=started_mono,
                )
                return "refund_in_progress"

            def _check_before_ai_retry() -> Optional[str]:
                still_ok, r_chk, snap_chk = self._check_eligibility(owner, channel, external_item_id, cid)
                if not still_ok:
                    if r_chk in _BLOCK_REASONS and snap_chk.get("target_msg_id"):
                        self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, snap_chk["target_msg_id"])
                        self._record_log(
                            owner=owner,
                            channel=channel,
                            external_item_id=external_item_id,
                            cid=cid,
                            snap=snap_chk,
                            prompt_context=prompt_context,
                            outcome="blocked_guard",
                            outcome_reason=_BLOCK_REASONS[r_chk],
                            started_mono=started_mono,
                        )
                    return r_chk
                if snap_chk.get("target_msg_id") != target_msg_id:
                    return "restart"
                return None

            llm_res = self._invoke_llm(prompt_context, abort_check_fn=_check_before_ai_retry)
            abort_state = str(llm_res.get("abort_state") or "")
            if abort_state == "restart":
                continue
            if abort_state:
                return abort_state

            ai_attempts = int(llm_res.get("attempts") or 1)
            if not llm_res.get("ok"):
                conv_now = snap.get("conv") or {}
                prev_fails = (
                    int(conv_now.get("ai_fail_count") or 0)
                    if str(conv_now.get("ai_fail_msg_id") or "").strip() == target_msg_id
                    else 0
                )
                next_fails = prev_fails + 1
                err_text = str(llm_res.get("error") or "AI 生成失败")
                if self.max_deferred_retries > 0 and next_fails <= self.max_deferred_retries:
                    retry_at = datetime.now(timezone.utc) + timedelta(seconds=self.deferred_retry_delay_sec)
                    self.repo.mark_conv_ai_failed_retry(
                        owner,
                        channel,
                        external_item_id,
                        cid,
                        target_msg_id,
                        fail_count=next_fails,
                        retry_after=retry_at,
                    )
                    self._schedule_retry_timer(
                        (owner, channel, external_item_id, cid),
                        self.deferred_retry_delay_sec,
                    )
                    wait_desc = (
                        f"{int(round(self.deferred_retry_delay_sec / 60))} 分钟"
                        if self.deferred_retry_delay_sec >= 60
                        else f"{self.deferred_retry_delay_sec:g} 秒"
                    )
                    self._record_log(
                        owner=owner,
                        channel=channel,
                        external_item_id=external_item_id,
                        cid=cid,
                        snap=snap,
                        prompt_context=prompt_context,
                        outcome="ai_failed",
                        outcome_reason=f"{err_text}（将在 {wait_desc}后第 {next_fails}/{self.max_deferred_retries} 次自动重试）",
                        llm_raw_output=str(llm_res.get("raw") or ""),
                        llm_model_used=str(llm_res.get("model_used") or ""),
                        ai_attempts=ai_attempts,
                        started_mono=started_mono,
                    )
                    return "ai_failed_retry_scheduled"

                self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, target_msg_id)
                exhaust_note = (
                    f"（已达 {self.max_deferred_retries} 次延迟重试上限，转人工处理）"
                    if self.max_deferred_retries > 0
                    else ""
                )
                self._record_log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    cid=cid,
                    snap=snap,
                    prompt_context=prompt_context,
                    outcome="ai_failed",
                    outcome_reason=f"{err_text}{exhaust_note}",
                    llm_raw_output=str(llm_res.get("raw") or ""),
                    llm_model_used=str(llm_res.get("model_used") or ""),
                    ai_attempts=ai_attempts,
                    started_mono=started_mono,
                )
                return "ai_failed"

            raw_reply = llm_res.get("reply")
            llm_reason = str(llm_res.get("reason") or "")
            if not raw_reply:
                self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, target_msg_id)
                self._record_log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    cid=cid,
                    snap=snap,
                    prompt_context=prompt_context,
                    outcome="abstained",
                    outcome_reason=llm_reason or "模型判定暂不自动回复",
                    llm_raw_output=str(llm_res.get("raw") or ""),
                    llm_model_used=str(llm_res.get("model_used") or ""),
                    llm_reason=llm_reason,
                    ai_attempts=ai_attempts,
                    started_mono=started_mono,
                )
                return "abstained"

            ok_txt, clean_or_err = validate_reply_text(raw_reply)
            if not ok_txt:
                self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, target_msg_id)
                self._record_log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    cid=cid,
                    snap=snap,
                    prompt_context=prompt_context,
                    outcome="blocked_guard",
                    outcome_reason=f"合规门禁拦截: {clean_or_err}",
                    llm_raw_output=str(llm_res.get("raw") or ""),
                    llm_model_used=str(llm_res.get("model_used") or ""),
                    llm_reason=llm_reason,
                    generated_reply=str(raw_reply),
                    ai_attempts=ai_attempts,
                    started_mono=started_mono,
                )
                return "blocked_compliance"

            # 锁外自然停顿补足（若 LLM 已耗时超过阈值则直接跳过）
            elapsed = time.monotonic() - started_mono
            if self.min_reply_delay_sec > elapsed and not self._shutting_down:
                time.sleep(self.min_reply_delay_sec - elapsed)
            if self._shutting_down:
                return "shutdown"

            # 发前再同步一次实时态并二次校验所有条件
            if callable(self._sync_now_fn):
                try:
                    self._sync_now_fn(owner, channel)
                except Exception:
                    pass

            still_ok, reason2, snap2 = self._check_eligibility(owner, channel, external_item_id, cid)
            if still_ok and snap2.get("target_msg_id") == target_msg_id:
                if callable(self._fetch_trade_info_fn):
                    trade_info2 = self._resolve_trade_info(owner, channel, external_item_id, cid)
                    if trade_info2.get("verified") and trade_info2.get("is_refunding"):
                        self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, target_msg_id)
                        self._record_log(
                            owner=owner,
                            channel=channel,
                            external_item_id=external_item_id,
                            cid=cid,
                            snap=snap2,
                            prompt_context=prompt_context,
                            outcome="aborted_changed",
                            outcome_reason=f"发送前检测到买家存在退款/售后状态({trade_info2.get('status_name') or '退款中'})，已中止发送",
                            llm_raw_output=str(llm_res.get("raw") or ""),
                            llm_model_used=str(llm_res.get("model_used") or ""),
                            llm_reason=llm_reason,
                            generated_reply=clean_or_err,
                            ai_attempts=ai_attempts,
                            started_mono=started_mono,
                        )
                        return "aborted_refund_in_progress"
                    if trade_info2.get("verified") and trade_info.get("verified") and (
                        bool(trade_info2.get("has_order")) != bool(trade_info.get("has_order"))
                        or str(trade_info2.get("trade_state") or "") != str(trade_info.get("trade_state") or "")
                    ):
                        self._record_log(
                            owner=owner,
                            channel=channel,
                            external_item_id=external_item_id,
                            cid=cid,
                            snap=snap2,
                            prompt_context=prompt_context,
                            outcome="aborted_changed",
                            outcome_reason=(
                                f"生成期间订单状态变更({trade_info.get('status_name') or '未知'} -> "
                                f"{trade_info2.get('status_name') or '未知'})，重新生成"
                            ),
                            llm_raw_output=str(llm_res.get("raw") or ""),
                            llm_model_used=str(llm_res.get("model_used") or ""),
                            llm_reason=llm_reason,
                            generated_reply=clean_or_err,
                            ai_attempts=ai_attempts,
                            started_mono=started_mono,
                        )
                        continue
                try:
                    send_res = self._send_reply_fn(owner, channel, external_item_id, cid, clean_or_err)
                    sent_ok = bool(isinstance(send_res, dict) and send_res.get("ok"))
                    send_err = "" if sent_ok else str((send_res or {}).get("message") or "发送失败")
                except Exception as exc:
                    sent_ok = False
                    send_err = str(getattr(exc, "detail", None) or exc)
                self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, target_msg_id)
                self._record_log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    cid=cid,
                    snap=snap2,
                    prompt_context=prompt_context,
                    outcome="sent" if sent_ok else "send_failed",
                    outcome_reason="已自动回复" if sent_ok else (send_err or "发送失败"),
                    llm_raw_output=str(llm_res.get("raw") or ""),
                    llm_model_used=str(llm_res.get("model_used") or ""),
                    llm_reason=llm_reason,
                    generated_reply=clean_or_err,
                    final_reply_text=clean_or_err if sent_ok else "",
                    ai_attempts=ai_attempts,
                    started_mono=started_mono,
                )
                return "sent" if sent_ok else "send_failed"

            if still_ok and snap2.get("target_msg_id") != target_msg_id:
                self._record_log(
                    owner=owner,
                    channel=channel,
                    external_item_id=external_item_id,
                    cid=cid,
                    snap=snap,
                    prompt_context=prompt_context,
                    outcome="aborted_changed",
                    outcome_reason=f"生成期间买家发送新消息({snap2.get('target_msg_id')})，重新生成",
                    llm_raw_output=str(llm_res.get("raw") or ""),
                    llm_model_used=str(llm_res.get("model_used") or ""),
                    llm_reason=llm_reason,
                    generated_reply=clean_or_err,
                    ai_attempts=ai_attempts,
                    started_mono=started_mono,
                )
                continue

            if reason2 in _BLOCK_REASONS and snap2.get("target_msg_id"):
                self.repo.mark_conv_auto_handled(owner, channel, external_item_id, cid, snap2["target_msg_id"])
            self._record_log(
                owner=owner,
                channel=channel,
                external_item_id=external_item_id,
                cid=cid,
                snap=snap,
                prompt_context=prompt_context,
                outcome="aborted_changed",
                outcome_reason=f"发送前复核未通过({ _BLOCK_REASONS.get(reason2, reason2) })",
                llm_raw_output=str(llm_res.get("raw") or ""),
                llm_model_used=str(llm_res.get("model_used") or ""),
                llm_reason=llm_reason,
                generated_reply=clean_or_err,
                ai_attempts=ai_attempts,
                started_mono=started_mono,
            )
            return f"aborted_{reason2}"

        return "burst_exhausted"
