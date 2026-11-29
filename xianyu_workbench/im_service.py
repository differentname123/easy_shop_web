# -*- coding: utf-8 -*-
"""渠道实时消息与回复服务：衔接轻量长连接中枢与数据库商品对话记录，职责内聚。"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import uuid

from fastapi import HTTPException
from PIL import Image

from .auto_reply import AutoReplyService
from .channels import ChannelRegistry
from .client.im_ws import XianyuIMHub, sanitize_peer_nick
from .client.seller import validate_reply_text
from .repo import WorkbenchRepository

logger = logging.getLogger("xianyu_workbench.im_service")


def _iso_utc(val: Any) -> str:
    if isinstance(val, datetime):
        dt = val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    return str(val or "")


def _account_key(owner: str, channel: str) -> str:
    return f"{str(channel or '').strip().lower()}::{str(owner or '').strip()}"


def _parse_account_key(key: str) -> Tuple[str, str]:
    ch, _, owner = str(key or "").partition("::")
    return owner, ch


def _serialize_message(m: Dict[str, Any]) -> Dict[str, Any]:
    raw_sender = m.get("sender")
    sender = raw_sender if raw_sender in ("me", "peer", "system") else "peer"
    return {
        "message_id": str(m.get("message_id") or ""),
        "client_uuid": str(m.get("client_uuid") or ""),
        "sender": sender,
        "msg_type": str(m.get("msg_type") or "text"),
        "text": str(m.get("text") or ""),
        "image_url": str(m.get("image_url") or ""),
        "created_at_ms": int(m.get("created_at_ms") or 0),
        "created_at": _iso_utc(m.get("created_at")),
        "delivery_status": str(m.get("delivery_status") or "sent"),
        "reply_source": str(m.get("reply_source") or ""),
        "error": str(m.get("error") or ""),
    }


def _serialize_trade_info(t: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(t, dict) or not t:
        return None
    out = dict(t)
    if "checked_at" in out:
        out["checked_at"] = _iso_utc(out.get("checked_at"))
    return out


def _serialize_conversation(c: Dict[str, Any]) -> Dict[str, Any]:
    peer_uid = str(c.get("peer_user_id") or "")
    unread = max(0, int(c.get("unread_count") or 0))
    awaiting_reply_cnt = WorkbenchRepository._conv_awaiting_reply_count(c)
    return {
        "cid": str(c.get("cid") or ""),
        "peer_user_id": peer_uid,
        "peer_nick": sanitize_peer_nick(c.get("peer_nick"), peer_uid),
        "unread_count": unread,
        "awaiting_reply": awaiting_reply_cnt > 0,
        "human_read_at": _iso_utc(c.get("human_read_at")),
        "has_gap": bool(c.get("has_gap", False)),
        "last_message_preview": str(c.get("last_message_preview") or ""),
        "last_message_at": _iso_utc(c.get("last_message_at")),
        "trade_info": _serialize_trade_info(c.get("trade_info")),
        "messages": [_serialize_message(m) for m in (c.get("messages") or []) if isinstance(m, dict)],
    }


_MAX_CHAT_IMAGE_BYTES = 5 * 1024 * 1024


def _decode_chat_image_base64(image_base64: str) -> Tuple[bytes, str, str]:
    raw = str(image_base64 or "").strip()
    if "," in raw and raw[:40].lower().startswith("data:image/"):
        raw = raw.split(",", 1)[1].strip()
    try:
        decoded = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="图片编码格式无效") from exc
    if not decoded or len(decoded) > _MAX_CHAT_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="图片不能为空且大小不能超过 5MB")
    try:
        with Image.open(io.BytesIO(decoded)) as im:
            fmt = (im.format or "JPEG").upper()
            out = io.BytesIO()
            if fmt == "PNG":
                im.save(out, format="PNG", optimize=True)
                return out.getvalue(), "chat.png", "image/png"
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            im.save(out, format="JPEG", quality=88, optimize=True)
            return out.getvalue(), "chat.jpg", "image/jpeg"
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="无法识别的图片文件，请重新选择") from exc


class ChannelIMService:
    """统一管理各账号实时消息监听、状态同步、按商品对话查询与指定回复发送。"""

    def __init__(
        self,
        repo: WorkbenchRepository,
        registry: ChannelRegistry,
        *,
        hub: Optional[XianyuIMHub] = None,
        auto_start: bool = True,
        auto_reply_service: Optional[AutoReplyService] = None,
    ) -> None:
        self.repo = repo
        self.registry = registry
        self.hub = hub if hub is not None else XianyuIMHub()
        self.auto_start = bool(auto_start)
        self.auto_reply = (
            auto_reply_service
            if auto_reply_service is not None
            else AutoReplyService(
                repo,
                send_reply_fn=lambda owner, ch, ext_id, cid, text: self.send_item_reply(
                    owner, ch, ext_id, cid, text, reply_source="auto"
                ),
                sync_now_fn=lambda owner, ch: self.hub.sync_now(_account_key(owner, ch)),
                fetch_trade_info_fn=self.query_conversation_trade_info,
            )
        )
        self._auto_republish_trigger: Optional[Callable[[str, str, str], Any]] = None
        self._order_probe_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xy_order_probe")
        self._order_probe_lock = threading.Lock()
        self._inflight_order_probes: Set[Tuple[str, str, str, str]] = set()
        self._shutting_down = False
        self._bind_adapter_hooks()

    def set_auto_republish_trigger(self, fn: Optional[Callable[[str, str, str], Any]]) -> None:
        self._auto_republish_trigger = fn

    def _maybe_handle_paid_trade_info(
        self,
        owner: str,
        channel: str,
        ext_id: str,
        trade_info: Optional[Dict[str, Any]],
    ) -> None:
        if not (
            callable(self._auto_republish_trigger)
            and self.repo.is_auto_republish_enabled(owner, channel)
            and isinstance(trade_info, dict)
            and trade_info.get("verified")
            and trade_info.get("has_order")
            and trade_info.get("is_paid")
            and not trade_info.get("is_refunding")
        ):
            return
        if self.repo.mark_channel_item_sold_from_im(
            owner,
            channel,
            ext_id,
            order_id=str(trade_info.get("order_id") or ""),
        ):
            try:
                self._auto_republish_trigger(owner, channel, ext_id)
            except Exception as exc:
                logger.warning("[IM实付触发自动补架异常] item=%s: %s", ext_id, exc)

    def _schedule_order_probe(self, owner: str, channel: str, ext_id: str, cid: str) -> None:
        key = (owner, channel, ext_id, cid)
        with self._order_probe_lock:
            if self._shutting_down or key in self._inflight_order_probes:
                return
            self._inflight_order_probes.add(key)

        def _worker() -> None:
            try:
                self.query_conversation_trade_info(owner, channel, ext_id, cid)
            finally:
                with self._order_probe_lock:
                    self._inflight_order_probes.discard(key)

        try:
            self._order_probe_executor.submit(_worker)
        except RuntimeError:
            with self._order_probe_lock:
                self._inflight_order_probes.discard(key)

    def _bind_adapter_hooks(self) -> None:
        for adapter in self.registry.list_all():
            if hasattr(adapter, "set_im_hooks") and getattr(adapter.capabilities, "im_messaging", False):
                ch = adapter.channel_code
                adapter.set_im_hooks(
                    on_before_profile_replace=lambda owner, c=ch: self.stop_account_monitoring(owner, c),
                    live_status_probe=lambda owner, c=ch: self.hub.get_status(_account_key(owner, c)),
                )

    def _adapter(self, channel_code: str):
        try:
            adapter = self.registry.get(channel_code)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"未接入销售渠道: {channel_code}") from exc
        if not getattr(adapter.capabilities, "im_messaging", False):
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂未开启实时消息功能")
        return adapter

    def _on_conversations_sync(self, key: str, convs: List[Dict[str, Any]]) -> None:
        owner, channel = _parse_account_key(key)
        if not owner or not channel:
            return
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        item_metas: Dict[str, Dict[str, Any]] = {}
        for c in convs:
            ext_id = str(c.get("external_item_id") or "").strip()
            if not ext_id:
                continue
            grouped.setdefault(ext_id, []).append(c)
            if ext_id not in item_metas:
                item_metas[ext_id] = {
                    "title": c.get("item_title") or "",
                    "pic_url": c.get("item_pic") or "",
                    "item_url": c.get("item_url") or "",
                }
        for ext_id, group_convs in grouped.items():
            self.repo.upsert_channel_item_conversations(
                owner,
                channel,
                ext_id,
                conversations=group_convs,
                item_meta=item_metas.get(ext_id),
            )
            self.auto_reply.notify_conversations(
                owner,
                channel,
                ext_id,
                [str(c.get("cid") or "") for c in group_convs if isinstance(c, dict) and c.get("cid")],
            )
            if callable(self._auto_republish_trigger) and self.repo.is_auto_republish_enabled(owner, channel):
                item_doc = self.repo.get_channel_item(owner, channel, ext_id)
                if item_doc and item_doc.get("status") == "online" and str(item_doc.get("listing_id") or "").strip():
                    for c in group_convs:
                        if not isinstance(c, dict):
                            continue
                        cid_val = str(c.get("cid") or "").strip()
                        if isinstance(c.get("trade_info"), dict) and c["trade_info"].get("is_paid"):
                            self._maybe_handle_paid_trade_info(owner, channel, ext_id, c["trade_info"])
                        elif cid_val and any(
                            isinstance(m, dict) and (m.get("sender") == "system" or m.get("msg_type") == "card")
                            for m in (c.get("messages") or [])
                        ):
                            self._schedule_order_probe(owner, channel, ext_id, cid_val)

    def _on_im_state_change(self, key: str, info: Dict[str, Any]) -> None:
        owner, channel = _parse_account_key(key)
        if not owner or not channel:
            return
        self.repo.update_channel_im_state(
            owner,
            channel,
            im_state=str(info.get("im_state") or "stopped"),
            im_message=str(info.get("im_message") or ""),
            im_error_code=str(info.get("im_error_code") or ""),
            im_last_sync_at=info.get("im_last_sync_at"),
            account_id=str(info.get("user_id") or ""),
            nickname=str(info.get("nickname") or ""),
        )

    def start_all_bound_accounts(self) -> int:
        if not self.auto_start:
            return 0
        started = 0
        for adapter in self.registry.list_all():
            if not getattr(adapter.capabilities, "im_messaging", False):
                continue
            for acct in self.repo.list_all_bound_channel_accounts(adapter.channel_code):
                owner = str(acct.get("owner") or "").strip()
                if not owner:
                    continue
                try:
                    self.ensure_account_monitoring(owner, adapter.channel_code)
                    started += 1
                except Exception as exc:
                    logger.warning("[自动启动IM监控失败] owner=%s ch=%s: %s", owner, adapter.channel_code, exc)
        return started

    def ensure_account_monitoring(
        self,
        owner: str,
        channel_code: str,
        *,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        profile_dir = str(adapter.profile_dir_for(owner))
        key = _account_key(owner, adapter.channel_code)
        return self.hub.ensure_started(
            key,
            profile_dir=profile_dir,
            owner=owner,
            channel=adapter.channel_code,
            on_conversations=self._on_conversations_sync,
            on_state_change=self._on_im_state_change,
            on_maintenance_tick=self._on_im_maintenance_tick,
            force_refresh=force_refresh,
        )

    def _on_im_maintenance_tick(self, key: str) -> None:
        """定期兜底复核待付款或未核验的在线商品订单，防首轮超时或拍下后秒付漏触发补架。"""
        owner, channel = _parse_account_key(key)
        if not owner or not channel:
            return
        with self._order_probe_lock:
            if self._shutting_down:
                return
        if not self.repo.is_auto_republish_enabled(owner, channel):
            return
        now = datetime.now(timezone.utc)
        recheck_cutoff = now - timedelta(seconds=60)
        stale_cutoff = now - timedelta(hours=48)
        candidates: List[Tuple[str, str]] = []
        for doc in self.repo.list_channel_items(owner, channel, status="online"):
            ext_id = str(doc.get("external_item_id") or "").strip()
            if not (ext_id and str(doc.get("listing_id") or "").strip()):
                continue
            for c in doc.get("conversations") or []:
                if not isinstance(c, dict):
                    continue
                cid_val = str(c.get("cid") or "").strip()
                if not cid_val:
                    continue
                has_trade_msg = any(
                    isinstance(m, dict) and (m.get("sender") == "system" or m.get("msg_type") == "card")
                    for m in (c.get("messages") or [])
                )
                if not has_trade_msg:
                    continue
                ti = c.get("trade_info") if isinstance(c.get("trade_info"), dict) else {}
                checked_raw = ti.get("checked_at")
                checked_dt: Optional[datetime] = None
                if isinstance(checked_raw, datetime):
                    checked_dt = checked_raw.replace(tzinfo=timezone.utc) if checked_raw.tzinfo is None else checked_raw.astimezone(timezone.utc)
                elif isinstance(checked_raw, str) and checked_raw.strip():
                    try:
                        checked_dt = datetime.fromisoformat(checked_raw.strip().replace("Z", "+00:00"))
                        if checked_dt.tzinfo is None:
                            checked_dt = checked_dt.replace(tzinfo=timezone.utc)
                    except ValueError:
                        checked_dt = None

                needs_probe = not ti or not ti.get("verified")
                if not needs_probe and ti.get("trade_state") == "unpaid":
                    last_msg_raw = c.get("last_message_at")
                    last_msg_dt = (
                        (last_msg_raw.replace(tzinfo=timezone.utc) if last_msg_raw.tzinfo is None else last_msg_raw.astimezone(timezone.utc))
                        if isinstance(last_msg_raw, datetime)
                        else checked_dt
                    )
                    recent_enough = last_msg_dt is None or last_msg_dt >= stale_cutoff
                    if recent_enough and (checked_dt is None or checked_dt <= recheck_cutoff):
                        needs_probe = True
                if needs_probe:
                    candidates.append((ext_id, cid_val))
                    if len(candidates) >= 5:
                        break
            if len(candidates) >= 5:
                break
        for ext_id, cid_val in candidates:
            self._schedule_order_probe(owner, channel, ext_id, cid_val)

    def stop_account_monitoring(self, owner: str, channel_code: str) -> None:
        clean_ch = str(channel_code or "").strip().lower()
        self.hub.stop_account(_account_key(owner, clean_ch))

    def reconnect_account(
        self,
        owner: str,
        channel_code: str,
        *,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        acct = self.repo.get_channel_account(owner, adapter.channel_code) or {}
        if not acct.get("bound"):
            raise HTTPException(status_code=409, detail=f"{adapter.channel_name}账号尚未绑定，请先扫码绑定")
        st = self.hub.get_status(_account_key(owner, adapter.channel_code))
        if st.get("im_state") == "online" and not force_refresh:
            self.hub.sync_now(_account_key(owner, adapter.channel_code))
        else:
            self.ensure_account_monitoring(owner, adapter.channel_code, force_refresh=force_refresh)
        return self.get_im_status(owner, adapter.channel_code)

    def get_im_status(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        acct = self.repo.get_channel_account(owner, adapter.channel_code) or {}
        live = self.hub.get_status(_account_key(owner, adapter.channel_code))
        im_state = live.get("im_state")
        if not acct.get("bound"):
            im_state = "stopped"
        elif im_state == "stopped" and acct.get("im_state"):
            im_state = str(acct.get("im_state") or "stopped")

        items = self.repo.list_channel_items(owner, adapter.channel_code)
        total_unread = sum(int(it.get("unread_message_count") or 0) for it in items)
        total_awaiting = sum(
            sum(WorkbenchRepository._conv_awaiting_reply_count(c) for c in (it.get("conversations") or []) if isinstance(c, dict))
            for it in items
        )
        return {
            "channel": adapter.channel_code,
            "name": adapter.channel_name,
            "bound": bool(acct.get("bound")),
            "online": bool(acct.get("online")),
            "im_state": im_state,
            "im_message": str(live.get("im_message") or acct.get("im_message") or ""),
            "im_error_code": str(live.get("im_error_code") or acct.get("im_error_code") or ""),
            "im_last_sync_at": str(live.get("im_last_sync_at") or _iso_utc(acct.get("im_last_sync_at"))),
            "auto_reply_enabled": self.repo.is_auto_reply_enabled(owner, adapter.channel_code),
            "total_unread_messages": total_unread,
            "total_awaiting_reply": total_awaiting,
        }

    def get_auto_reply_settings(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        return {
            "channel": adapter.channel_code,
            "enabled": self.repo.is_auto_reply_enabled(owner, adapter.channel_code),
        }

    def set_auto_reply_enabled(self, owner: str, channel_code: str, enabled: bool) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        doc = self.repo.set_auto_reply_enabled(owner, adapter.channel_code, bool(enabled))
        is_on = bool(doc.get("auto_reply_enabled", enabled))
        scanned = self.auto_reply.scan_account_pending(owner, adapter.channel_code) if is_on else 0
        return {
            "channel": adapter.channel_code,
            "enabled": is_on,
            "scanned": scanned,
        }

    def set_item_auto_reply_enabled(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        enabled: bool,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        if not ext_id:
            raise HTTPException(status_code=400, detail="无效的商品 ID")
        doc = self.repo.set_channel_item_auto_reply(owner, adapter.channel_code, ext_id, bool(enabled))
        if not doc or doc.get("status") == "pending":
            raise HTTPException(status_code=404, detail="未找到该渠道商品")
        is_on = self.repo.is_item_auto_reply_enabled(doc)
        account_on = self.repo.is_auto_reply_enabled(owner, adapter.channel_code)
        scanned = (
            self.auto_reply.scan_item_pending(owner, adapter.channel_code, ext_id)
            if (is_on and account_on)
            else 0
        )
        return {
            "channel": adapter.channel_code,
            "external_item_id": ext_id,
            "enabled": is_on,
            "account_enabled": account_on,
            "scanned": scanned,
        }

    def list_auto_reply_logs(
        self,
        owner: str,
        channel_code: str,
        *,
        external_item_id: str = "",
        outcome: str = "all",
        limit: int = 50,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        clean_ext_id = str(external_item_id or "").strip()
        rows = self.repo.list_auto_reply_logs(
            owner,
            adapter.channel_code,
            external_item_id=clean_ext_id,
            outcome=outcome,
            limit=limit,
        )
        logs = []
        for row in rows:
            item = dict(row)
            item["created_at"] = _iso_utc(item.get("created_at"))
            logs.append(item)
        return {
            "channel": adapter.channel_code,
            "external_item_id": clean_ext_id,
            "enabled": self.repo.is_auto_reply_enabled(owner, adapter.channel_code),
            "logs": logs,
        }

    def query_conversation_trade_info(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        cid: str,
    ) -> Dict[str, Any]:
        """实时核验单个买家会话的闲鱼订单与退款状态并落库，绝不因失败阻断主流程。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel_code or "").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        if not (clean_owner and clean_ch and ext_id and clean_cid):
            return {"verified": False}
        try:
            res = self.hub.query_trade_headinfo(
                _account_key(clean_owner, clean_ch),
                item_id=ext_id,
                cid=clean_cid,
            )
            if res.get("ok") and isinstance(res.get("trade_info"), dict):
                info = dict(res["trade_info"])
                self.repo.update_conv_trade_info(clean_owner, clean_ch, ext_id, clean_cid, info)
                self._maybe_handle_paid_trade_info(clean_owner, clean_ch, ext_id, info)
                return info
        except Exception as exc:
            logger.debug("[实时订单核验失败] item=%s cid=%s: %s", ext_id, clean_cid, exc)
        return {"verified": False}

    def get_conversation_trade_context(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        cid: str,
        *,
        refresh: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """供外围履约模块读取买家会话与实时交易状态（可选主动刷新 headinfo）。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel_code or "").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        doc = self.repo.get_channel_item(clean_owner, clean_ch, ext_id)
        if not doc or doc.get("status") == "pending":
            return None
        conv = next(
            (c for c in (doc.get("conversations") or []) if isinstance(c, dict) and str(c.get("cid") or "") == clean_cid),
            None,
        )
        if conv is None:
            return None
        if refresh or not isinstance(conv.get("trade_info"), dict) or not conv["trade_info"].get("verified"):
            live_ti = self.query_conversation_trade_info(clean_owner, clean_ch, ext_id, clean_cid)
            if live_ti.get("verified"):
                conv = dict(conv)
                conv["trade_info"] = live_ti
        return {
            "channel": clean_ch,
            "external_item_id": ext_id,
            "cid": clean_cid,
            "peer_user_id": str(conv.get("peer_user_id") or ""),
            "peer_nick": sanitize_peer_nick(conv.get("peer_nick"), str(conv.get("peer_user_id") or "")),
            "item_title": str(doc.get("title") or ""),
            "trade_info": _serialize_trade_info(conv.get("trade_info")),
        }

    def ship_conversation_order(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        cid: str,
        *,
        order_id: str,
        mail_no: str,
        expected_courier_name: str = "",
    ) -> Dict[str, Any]:
        """供外围履约模块执行闲鱼线下单号自动发货并回写会话交易状态。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel_code or "").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        key = _account_key(clean_owner, clean_ch)
        res = self.hub.consign_offline_order(
            key,
            item_id=ext_id,
            cid=clean_cid,
            order_id=order_id,
            mail_no=mail_no,
            expected_courier_name=expected_courier_name,
        )
        if isinstance(res.get("trade_info"), dict) and res["trade_info"].get("verified"):
            try:
                self.repo.update_conv_trade_info(clean_owner, clean_ch, ext_id, clean_cid, dict(res["trade_info"]))
            except Exception:
                pass
        return res

    def get_item_conversations(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        if not ext_id:
            raise HTTPException(status_code=400, detail="无效的商品 ID")
        doc = self.repo.get_channel_item(owner, adapter.channel_code, ext_id)
        if not doc or doc.get("status") == "pending":
            raise HTTPException(status_code=404, detail="未找到该渠道商品")

        im_st = self.get_im_status(owner, adapter.channel_code)
        raw_convs = [c for c in (doc.get("conversations") or []) if isinstance(c, dict)]
        if im_st.get("im_state") == "online":
            for c in raw_convs[:5]:
                cid_val = str(c.get("cid") or "").strip()
                if cid_val and not isinstance(c.get("trade_info"), dict):
                    self.query_conversation_trade_info(owner, adapter.channel_code, ext_id, cid_val)
            refreshed_doc = self.repo.get_channel_item(owner, adapter.channel_code, ext_id)
            if refreshed_doc:
                raw_convs = [c for c in (refreshed_doc.get("conversations") or []) if isinstance(c, dict)]

        convs = [_serialize_conversation(c) for c in raw_convs]
        awaiting_cnt = sum(
            WorkbenchRepository._conv_awaiting_reply_count(c) for c in raw_convs
        )
        return {
            "channel": adapter.channel_code,
            "external_item_id": ext_id,
            "title": str(doc.get("title") or ""),
            "price": str(doc.get("price") or ""),
            "pic_url": str(doc.get("pic_url") or ""),
            "item_url": str(doc.get("item_url") or ""),
            "status": str(doc.get("status") or ""),
            "im_state": im_st["im_state"],
            "im_message": im_st["im_message"],
            "auto_reply_enabled": self.repo.is_item_auto_reply_enabled(doc),
            "account_auto_reply_enabled": self.repo.is_auto_reply_enabled(owner, adapter.channel_code),
            "unread_message_count": int(doc.get("unread_message_count") or 0),
            "awaiting_reply_count": awaiting_cnt,
            "conversation_count": len(convs),
            "conversations": convs,
        }

    def mark_conversation_read(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        cid: str,
    ) -> Dict[str, Any]:
        """由卖家本人在控制台手动标记该买家会话『已看过』，消除小红点直到买家发来新消息。"""
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        if not ext_id or not clean_cid:
            raise HTTPException(status_code=400, detail="缺少商品或会话标识")
        updated_doc = self.repo.mark_conv_human_read(owner, adapter.channel_code, ext_id, clean_cid)
        if not updated_doc:
            raise HTTPException(status_code=404, detail="未找到对应的渠道商品或买家会话")
        raw_convs = [c for c in (updated_doc.get("conversations") or []) if isinstance(c, dict)]
        convs = [_serialize_conversation(c) for c in raw_convs]
        target_conv = next((c for c in convs if c["cid"] == clean_cid), None)
        awaiting_cnt = sum(WorkbenchRepository._conv_awaiting_reply_count(c) for c in raw_convs)
        return {
            "marked_read": True,
            "channel": adapter.channel_code,
            "external_item_id": ext_id,
            "cid": clean_cid,
            "unread_message_count": int(updated_doc.get("unread_message_count") or 0),
            "awaiting_reply_count": awaiting_cnt,
            "conversation": target_conv,
            "conversations": convs,
        }

    def _prepare_reply_context(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        cid: str,
    ) -> Tuple[Any, str, str, str, str]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        if not ext_id or not clean_cid:
            raise HTTPException(status_code=400, detail="缺少商品或会话标识")

        doc = self.repo.get_channel_item(owner, adapter.channel_code, ext_id)
        if not doc or doc.get("status") == "pending":
            raise HTTPException(status_code=404, detail="未找到该渠道商品")
        conv = next(
            (c for c in (doc.get("conversations") or []) if isinstance(c, dict) and str(c.get("cid") or "") == clean_cid),
            None,
        )
        if conv is None:
            raise HTTPException(status_code=404, detail="未找到该商品下对应的买家会话")

        peer_uid = str(conv.get("peer_user_id") or "").strip()
        if not peer_uid:
            raise HTTPException(status_code=400, detail="该会话缺失买家身份标识，请刷新后重试")

        acct = self.repo.get_channel_account(owner, adapter.channel_code) or {}
        if not acct.get("bound"):
            raise HTTPException(status_code=409, detail="渠道账号尚未绑定，请先扫码绑定")

        key = _account_key(owner, adapter.channel_code)
        live = self.hub.get_status(key)
        if live.get("im_state") in ("offline", "paused_risk"):
            raise HTTPException(status_code=409, detail=live.get("im_message") or "实时消息通道已暂停，请先重连或扫码")

        if live.get("im_state") == "stopped":
            self.ensure_account_monitoring(owner, adapter.channel_code)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                live = self.hub.get_status(key)
                if live.get("im_state") in ("online", "offline", "paused_risk"):
                    break
                time.sleep(0.1)
            if live.get("im_state") != "online":
                raise HTTPException(status_code=409, detail=live.get("im_message") or "实时消息通道正在连接中，请稍候重试")

        return adapter, ext_id, clean_cid, peer_uid, key

    def _execute_reply(
        self,
        owner: str,
        adapter: Any,
        ext_id: str,
        clean_cid: str,
        *,
        msg_type: str,
        preview_text: str,
        send_fn: Callable[[], Dict[str, Any]],
        reply_source: str = "human",
    ) -> Dict[str, Any]:
        client_uuid = f"-{int(time.time() * 1000)}{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        pending_msg = {
            "message_id": client_uuid,
            "client_uuid": client_uuid,
            "sender": "me",
            "msg_type": msg_type,
            "text": preview_text,
            "image_url": "",
            "created_at_ms": int(now.timestamp() * 1000),
            "created_at": now,
            "delivery_status": "sending",
            "reply_source": reply_source if reply_source in ("auto", "human") else "human",
            "error": "",
        }
        self.repo.append_channel_item_message(owner, adapter.channel_code, ext_id, clean_cid, pending_msg)

        send_res = send_fn()
        delivery_status = str(send_res.get("delivery_status") or ("sent" if send_res.get("ok") else "failed"))
        updated_doc = self.repo.update_channel_item_message_status(
            owner,
            adapter.channel_code,
            ext_id,
            clean_cid,
            client_uuid,
            delivery_status=delivery_status,
            message_id=str(send_res.get("message_id") or ""),
            image_url=str(send_res.get("image_url") or ""),
            created_at=send_res.get("created_at"),
            created_at_ms=int(send_res.get("created_at_ms") or 0),
            error="" if send_res.get("ok") else str(send_res.get("message") or "发送失败"),
        )
        updated_convs = [
            _serialize_conversation(c)
            for c in ((updated_doc or {}).get("conversations") or [])
            if isinstance(c, dict)
        ]
        target_conv = next((c for c in updated_convs if c["cid"] == clean_cid), None)
        return {
            "ok": bool(send_res.get("ok")),
            "delivery_status": delivery_status,
            "error_code": "" if send_res.get("ok") else str(send_res.get("error_code") or "SEND_FAILED"),
            "message": "已发送" if send_res.get("ok") else str(send_res.get("message") or "发送失败"),
            "conversation": target_conv,
            "conversations": updated_convs,
        }

    def send_item_reply(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        cid: str,
        text: str,
        *,
        reply_source: str = "human",
    ) -> Dict[str, Any]:
        ok_txt, clean_or_err = validate_reply_text(text)
        if not ok_txt:
            raise HTTPException(status_code=400, detail=clean_or_err)
        adapter, ext_id, clean_cid, peer_uid, key = self._prepare_reply_context(
            owner, channel_code, external_item_id, cid
        )
        return self._execute_reply(
            owner,
            adapter,
            ext_id,
            clean_cid,
            msg_type="text",
            preview_text=clean_or_err,
            reply_source=reply_source,
            send_fn=lambda: self.hub.send_message(
                key,
                cid=clean_cid,
                peer_user_id=peer_uid,
                text=clean_or_err,
            ),
        )

    def send_item_image_reply(
        self,
        owner: str,
        channel_code: str,
        external_item_id: str,
        cid: str,
        image_base64: str,
    ) -> Dict[str, Any]:
        image_bytes, filename, mime_type = _decode_chat_image_base64(image_base64)
        adapter, ext_id, clean_cid, peer_uid, key = self._prepare_reply_context(
            owner, channel_code, external_item_id, cid
        )
        return self._execute_reply(
            owner,
            adapter,
            ext_id,
            clean_cid,
            msg_type="image",
            preview_text="[图片]",
            reply_source="human",
            send_fn=lambda: self.hub.send_image_message(
                key,
                cid=clean_cid,
                peer_user_id=peer_uid,
                image_bytes=image_bytes,
                filename=filename,
                mime_type=mime_type,
            ),
        )

    def shutdown(self) -> None:
        with self._order_probe_lock:
            self._shutting_down = True
        try:
            self._order_probe_executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            self._order_probe_executor.shutdown(wait=False)
        self.auto_reply.shutdown()
        self.hub.shutdown()
