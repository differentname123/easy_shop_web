# -*- coding: utf-8 -*-
"""
纯实时消息通道服务（IM Service · 模块 3）：
================================================================================
严格脚手架边界：
- 只负责维护闲鱼长连接、全量覆盖合并消息至 `xy_conversations`（绝不消手机未读红点）、
  管理真人已读水位线、收发文本/图片消息，以及向下层暴露订单头查询与线下发货原子能力；
- 收到同步会话后仅对外广播 `im.conversations_synced` 事件；
- 完全不认识 AI 自动回复、不认识自动补架、不认识拼多多！
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import io
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import uuid

from fastapi import HTTPException
from PIL import Image

from .channels import ChannelRegistry
from .client.im_ws import XianyuIMHub, sanitize_peer_nick
from .client.seller import validate_reply_text
from .events import EVENT_IM_CONVERSATIONS_SYNCED, EventBus
from .repo import (
    WorkbenchRepository,
    get_order_courier_name,
    get_order_note,
    get_order_stage,
    get_order_tracking_no,
    get_order_upstream_no,
    is_order_seller_ordered,
    is_order_shipped_verified,
    iso_utc,
)

logger = logging.getLogger("xianyu_workbench.im_service")
_MAX_CHAT_IMAGE_BYTES = 5 * 1024 * 1024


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
        "created_at": iso_utc(m.get("created_at")),
        "delivery_status": str(m.get("delivery_status") or "sent"),
        "reply_source": str(m.get("reply_source") or ""),
        "error": str(m.get("error") or ""),
    }


def serialize_conversation(c: Dict[str, Any], order_doc: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    peer_uid = str(c.get("peer_user_id") or "")
    trade_block = None
    if isinstance(order_doc, dict) and order_doc:
        trade_block = {
            "verified": bool(order_doc.get("verified")),
            "has_order": bool(order_doc.get("order_id")),
            "order_id": str(order_doc.get("order_id") or ""),
            "trade_state": str(order_doc.get("trade_state") or "unknown"),
            "status_name": str(order_doc.get("status_name") or ""),
            "tips": str(order_doc.get("tips") or ""),
            "is_paid": bool(order_doc.get("is_paid")),
            "is_shipped": is_order_shipped_verified(order_doc),
            "is_refunding": bool(order_doc.get("is_refunding")),
            "is_closed": bool(order_doc.get("is_closed")),
            "fulfillment_state": str(order_doc.get("fulfillment_state") or "not_required"),
            "fulfillment_id": str(order_doc.get("fulfillment_id") or ""),
            "platform": str(order_doc.get("platform") or ""),
            "pdd_order_sn": str(order_doc.get("pdd_order_sn") or ""),
            "pdd_status_prompt": str(order_doc.get("pdd_status_prompt") or ""),
            "pdd_goods_name": str(order_doc.get("pdd_goods_name") or ""),
            "pdd_spec": str(order_doc.get("pdd_spec") or ""),
            "pdd_tracking_number": str(order_doc.get("pdd_tracking_number") or ""),
            "pdd_courier_name": str(order_doc.get("pdd_courier_name") or ""),
            "xianyu_cp_name": str(order_doc.get("xianyu_cp_name") or ""),
            "last_error_code": str(order_doc.get("fulfillment_error_code") or ""),
            "last_message": str(order_doc.get("fulfillment_message") or ""),
            "poll_count": int(order_doc.get("poll_count") or 0),
            "checked_at": iso_utc(order_doc.get("checked_at")),
            "last_checked_at": iso_utc(order_doc.get("last_checked_at")),
            "next_poll_at": iso_utc(order_doc.get("next_poll_at")),
            "shipped_at": iso_utc(order_doc.get("shipped_at")),
            "upstream_order_no": get_order_upstream_no(order_doc),
            "order_note": get_order_note(order_doc),
            "tracking_no": get_order_tracking_no(order_doc),
            "courier_name": get_order_courier_name(order_doc),
            "seller_ordered": is_order_seller_ordered(order_doc),
            "seller_ordered_at": iso_utc(order_doc.get("seller_ordered_at")),
            "seller_shipped": is_order_shipped_verified(order_doc),
            "seller_shipped_at": iso_utc(order_doc.get("shipped_at") or order_doc.get("seller_shipped_at")),
            "order_stage": get_order_stage(order_doc),
        }
    return {
        "cid": str(c.get("cid") or ""),
        "external_item_id": str(c.get("external_item_id") or ""),
        "peer_user_id": peer_uid,
        "peer_nick": sanitize_peer_nick(c.get("peer_nick"), peer_uid),
        "unread_count": int(c.get("unread_count") or 0),
        "awaiting_reply": bool(c.get("awaiting_reply")),
        "ai_replied_unread": bool(c.get("ai_replied_unread")),
        "human_intervened": bool(c.get("human_intervened")),
        "has_gap": bool(c.get("has_gap", False)),
        "last_message_preview": str(c.get("last_message_preview") or ""),
        "last_message_at": iso_utc(c.get("last_message_at")),
        "order": trade_block,
        "messages": [_serialize_message(m) for m in (c.get("messages") or []) if isinstance(m, dict)],
    }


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
    """纯实时消息脚手架：收发消息、维护长连接与真人已读水位线，通过 EventBus 通知上层业务。"""

    def __init__(
        self,
        repo: WorkbenchRepository,
        registry: ChannelRegistry,
        event_bus: EventBus,
        *,
        hub: Optional[XianyuIMHub] = None,
        auto_start: bool = True,
    ) -> None:
        self.repo = repo
        self.registry = registry
        self.event_bus = event_bus
        self.hub = hub if hub is not None else XianyuIMHub()
        self.auto_start = bool(auto_start)
        self._tick_lock = threading.Lock()
        self._maintenance_hooks: List[Callable[[str, str], None]] = []
        self._synced_once_keys: set[str] = set()
        self._bind_adapter_hooks()

    def add_maintenance_hook(self, fn: Callable[[str, str], None]) -> None:
        if callable(fn):
            with self._tick_lock:
                if fn not in self._maintenance_hooks:
                    self._maintenance_hooks.append(fn)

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

    # =========================================================================
    # 一、长连接回调（落库 + 广播干净事件）
    # =========================================================================
    def _on_conversations_sync(self, key: str, convs: List[Dict[str, Any]]) -> None:
        owner, channel = _parse_account_key(key)
        if not owner or not channel:
            return
        with self._tick_lock:
            is_initial = key not in self._synced_once_keys
            self._synced_once_keys.add(key)

        synced_items: List[Dict[str, Any]] = []
        for c in convs:
            if not isinstance(c, dict):
                continue
            ext_id = str(c.get("external_item_id") or "").strip()
            cid = str(c.get("cid") or "").strip()
            if not (ext_id and cid):
                continue
            if self.repo.get_post(owner, channel, ext_id) is None:
                self.repo.upsert_post(
                    owner,
                    channel,
                    ext_id,
                    set_fields={
                        "title": str(c.get("item_title") or ""),
                        "pic_url": str(c.get("item_pic") or ""),
                        "item_url": str(c.get("item_url") or ""),
                    },
                )
            msgs = [m for m in (c.get("messages") or []) if isinstance(m, dict)]
            saved = self.repo.upsert_conversation_messages(
                owner,
                channel,
                external_item_id=ext_id,
                cid=cid,
                peer_user_id=str(c.get("peer_user_id") or ""),
                peer_nick=str(c.get("peer_nick") or ""),
                incoming_messages=msgs,
                has_gap=bool(c.get("has_gap", False)),
            )
            has_trade_signal = any(
                m.get("sender") == "system" or m.get("msg_type") == "card"
                for m in (saved.get("messages") or [])
            )
            synced_items.append({
                "cid": cid,
                "external_item_id": ext_id,
                "has_trade_signal": has_trade_signal,
                "peer_latest_changed": bool(saved.get("peer_latest_changed")),
            })

        if synced_items:
            self.event_bus.publish(
                EVENT_IM_CONVERSATIONS_SYNCED,
                {
                    "owner": owner,
                    "channel": channel,
                    "items": synced_items,
                    "is_initial_sync": is_initial,
                },
            )

    def _on_im_state_change(self, key: str, info: Dict[str, Any]) -> None:
        owner, channel = _parse_account_key(key)
        if not owner or not channel:
            return
        if info.get("im_state") in ("recovering", "offline", "paused_risk"):
            with self._tick_lock:
                self._synced_once_keys.discard(key)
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

    def _on_maintenance_tick(self, key: str) -> None:
        owner, channel = _parse_account_key(key)
        if not owner or not channel:
            return
        with self._tick_lock:
            hooks = list(self._maintenance_hooks)
        for fn in hooks:
            try:
                fn(owner, channel)
            except Exception as exc:
                logger.debug("[IM维护心跳回调异常] %s", exc)

    # =========================================================================
    # 二、监控启停与状态查询
    # =========================================================================
    def start_all_bound_accounts(self) -> int:
        if not self.auto_start:
            return 0
        started = 0
        for adapter in self.registry.list_all():
            if not getattr(adapter.capabilities, "im_messaging", False):
                continue
            for acct in self.repo.list_all_bound_channel_accounts(adapter.channel_code):
                owner = str(acct.get("owner") or "").strip()
                if owner:
                    try:
                        self.ensure_account_monitoring(owner, adapter.channel_code)
                        started += 1
                    except Exception as exc:
                        logger.warning("[启动IM监控失败] owner=%s ch=%s: %s", owner, adapter.channel_code, exc)
        return started

    def ensure_account_monitoring(self, owner: str, channel_code: str, *, force_refresh: bool = False) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        key = _account_key(owner, adapter.channel_code)
        if force_refresh:
            with self._tick_lock:
                self._synced_once_keys.discard(key)
        return self.hub.ensure_started(
            key,
            profile_dir=str(adapter.profile_dir_for(owner)),
            owner=owner,
            channel=adapter.channel_code,
            on_conversations=self._on_conversations_sync,
            on_state_change=self._on_im_state_change,
            on_maintenance_tick=self._on_maintenance_tick,
            force_refresh=force_refresh,
        )

    def stop_account_monitoring(self, owner: str, channel_code: str) -> None:
        key = _account_key(owner, channel_code)
        with self._tick_lock:
            self._synced_once_keys.discard(key)
        self.hub.stop_account(key)

    def shutdown(self) -> None:
        self.hub.shutdown()

    def reconnect_account(self, owner: str, channel_code: str, *, force_refresh: bool = False) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        acct = self.repo.get_channel_account(owner, adapter.channel_code) or {}
        if not acct.get("bound"):
            raise HTTPException(status_code=409, detail=f"{adapter.channel_name}账号尚未绑定，请先扫码绑定")
        key = _account_key(owner, adapter.channel_code)
        st = self.hub.get_status(key)
        if st.get("im_state") == "online" and not force_refresh:
            self.hub.sync_now(key)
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
        convs = self.repo.list_conversations(owner, adapter.channel_code, limit=500)
        return {
            "channel": adapter.channel_code,
            "name": adapter.channel_name,
            "bound": bool(acct.get("bound")),
            "online": bool(acct.get("online")),
            "im_state": im_state,
            "im_message": str(live.get("im_message") or acct.get("im_message") or ""),
            "im_error_code": str(live.get("im_error_code") or acct.get("im_error_code") or ""),
            "im_last_sync_at": str(live.get("im_last_sync_at") or iso_utc(acct.get("im_last_sync_at"))),
            "total_unread_messages": sum(int(c.get("unread_count") or 0) for c in convs),
            "total_awaiting_reply": sum(1 for c in convs if c.get("awaiting_reply")),
        }

    def sync_now(self, owner: str, channel_code: str) -> Dict[str, Any]:
        return self.hub.sync_now(_account_key(owner, channel_code))

    # =========================================================================
    # 三、底层原子透传（供 OrderService 与 FulfillmentService 调用）
    # =========================================================================
    def fetch_trade_headinfo(self, owner: str, channel_code: str, external_item_id: str, cid: str) -> Dict[str, Any]:
        key = _account_key(owner, channel_code)
        return self.hub.query_trade_headinfo(key, item_id=str(external_item_id or "").strip(), cid=str(cid or "").strip())

    def consign_offline_order(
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
        key = _account_key(owner, channel_code)
        return self.hub.consign_offline_order(
            key,
            item_id=str(external_item_id or "").strip(),
            cid=str(cid or "").strip(),
            order_id=str(order_id or "").strip(),
            mail_no=str(mail_no or "").strip(),
            expected_courier_name=str(expected_courier_name or "").strip(),
        )

    # =========================================================================
    # 四、会话读写、真人已读标记与消息发送
    # =========================================================================
    def get_post_conversations(self, owner: str, channel_code: str, external_item_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        post = self.repo.get_post(owner, adapter.channel_code, ext_id)
        if not post:
            raise HTTPException(status_code=404, detail="未找到该线上商品帖子")
        lid = str(post.get("listing_id") or "").strip()
        lst = self.repo.get_listing_by_id(owner, lid) if lid else None
        cloud_detail_url = str((lst or {}).get("cloud_detail_url") or "").strip()
        if not cloud_detail_url and lst and lst.get("platform") and lst.get("product_id"):
            cloud_detail_url = self.repo.build_site_refs(
                lst.get("platform"),
                lst.get("product_id"),
                lst.get("goods_sign") or "",
            )["cloud_detail_url"]
        convs = self.repo.list_conversations(owner, adapter.channel_code, external_item_id=ext_id, limit=50)
        order_map = {
            str(o.get("cid") or ""): o
            for o in self.repo.list_orders(owner, adapter.channel_code, external_item_id=ext_id, limit=50)
        }
        im_st = self.get_im_status(owner, adapter.channel_code)
        related_posts: List[Dict[str, Any]] = []
        if lid:
            siblings = [
                sp for sp in self.repo.list_posts(owner, adapter.channel_code, listing_id=lid, limit=50)
                if str(sp.get("external_item_id") or "") != ext_id
            ]
            if siblings:
                all_convs = self.repo.list_conversations(owner, adapter.channel_code, limit=300)
                all_orders = self.repo.list_orders(owner, adapter.channel_code, limit=300)
                convs_by_ext: Dict[str, List[Dict[str, Any]]] = {}
                for sc in all_convs:
                    sext = str(sc.get("external_item_id") or "").strip()
                    if sext:
                        convs_by_ext.setdefault(sext, []).append(sc)
                orders_by_ext: Dict[str, List[Dict[str, Any]]] = {}
                for so in all_orders:
                    sext = str(so.get("external_item_id") or "").strip()
                    if sext:
                        orders_by_ext.setdefault(sext, []).append(so)
                siblings.sort(
                    key=lambda sp: str(iso_utc(sp.get("sold_at")) or iso_utc(sp.get("updated_at")) or ""),
                    reverse=True,
                )
                for sp in siblings:
                    sext = str(sp.get("external_item_id") or "").strip()
                    sconvs = convs_by_ext.get(sext) or []
                    sorders = orders_by_ext.get(sext) or []
                    if not sconvs and not sorders:
                        continue
                    paid_ord = next((o for o in sorders if o.get("is_paid") and not o.get("is_closed")), None)
                    rep_ord = paid_ord or (sorders[0] if sorders else None)
                    related_posts.append({
                        "external_item_id": sext,
                        "status": str(sp.get("status") or ""),
                        "sold_at": iso_utc(sp.get("sold_at")),
                        "updated_at": iso_utc(sp.get("updated_at")),
                        "conversation_count": len(sconvs),
                        "peer_nick": sanitize_peer_nick((sconvs[0] if sconvs else {}).get("peer_nick"), "") if sconvs else "",
                        "latest_order_label": str((rep_ord or {}).get("status_name") or ""),
                        "has_paid_order": bool(paid_ord),
                    })
                    if len(related_posts) >= 8:
                        break
        return {
            "channel": adapter.channel_code,
            "external_item_id": ext_id,
            "listing_id": lid,
            "cloud_detail_url": cloud_detail_url,
            "title": str(post.get("title") or (lst or {}).get("title") or ""),
            "price": str(post.get("price") or ""),
            "pic_url": str(post.get("pic_url") or ""),
            "item_url": str(post.get("item_url") or ""),
            "status": str(post.get("status") or ""),
            "auto_reply_enabled": bool((lst or {}).get("auto_reply_enabled", True)) if lst else False,
            "im_state": im_st["im_state"],
            "im_message": im_st["im_message"],
            "related_posts": related_posts,
            "conversations": [serialize_conversation(c, order_map.get(str(c.get("cid") or ""))) for c in convs],
        }

    def serialize_enriched_conversations(
        self,
        owner: str,
        channel_code: str,
        *,
        convs: Optional[Sequence[Dict[str, Any]]] = None,
        post_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
        order_by_cid: Optional[Dict[str, Dict[str, Any]]] = None,
        limit: int = 80,
    ) -> List[Dict[str, Any]]:
        """聚合会话与帖子/选品/订单信息，供工作台首页待办与全部对话共用（SSOT）。"""
        adapter = self._adapter(channel_code)
        ch = adapter.channel_code
        raw_convs = list(convs) if convs is not None else self.repo.list_conversations(owner, ch, limit=limit)
        posts_map = post_by_id if post_by_id is not None else {
            str(p.get("external_item_id") or ""): p
            for p in self.repo.list_posts(owner, ch, status="all", limit=500)
        }
        orders_map = order_by_cid if order_by_cid is not None else {
            str(o.get("cid") or ""): o
            for o in self.repo.list_orders(owner, ch, limit=300)
        }
        lids = [
            str((posts_map.get(str(c.get("external_item_id") or "")) or {}).get("listing_id") or "").strip()
            for c in raw_convs
        ]
        listing_map = self.repo.batch_get_listings_by_ids(owner, [x for x in lids if x]) if any(lids) else {}
        out: List[Dict[str, Any]] = []
        for c in raw_convs:
            ext_id = str(c.get("external_item_id") or "")
            pinfo = posts_map.get(ext_id) or {}
            lid = str(pinfo.get("listing_id") or "").strip()
            lst = listing_map.get(lid) if lid else None
            cloud_url = str(pinfo.get("cloud_detail_url") or (lst or {}).get("cloud_detail_url") or "").strip()
            if not cloud_url and lst and lst.get("platform") and lst.get("product_id"):
                cloud_url = self.repo.build_site_refs(
                    lst.get("platform"),
                    lst.get("product_id"),
                    lst.get("goods_sign") or "",
                )["cloud_detail_url"]
            ser = serialize_conversation(c, orders_map.get(str(c.get("cid") or "")))
            ser["item_title"] = pinfo.get("title") or (lst or {}).get("title") or ""
            ser["item_pic_url"] = pinfo.get("pic_url") or ""
            ser["item_price"] = pinfo.get("price") or ""
            ser["post_status"] = pinfo.get("status") or ""
            ser["listing_id"] = lid
            ser["cloud_detail_url"] = cloud_url
            ser["auto_reply_enabled"] = bool(
                pinfo.get("auto_reply_enabled")
                if "auto_reply_enabled" in pinfo
                else ((lst or {}).get("auto_reply_enabled", True) if lid else False)
            )
            out.append(ser)
        return out

    def mark_conversation_read(self, owner: str, channel_code: str, cid: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        clean_cid = str(cid or "").strip()
        updated = self.repo.mark_conversation_human_read(owner, adapter.channel_code, clean_cid)
        if not updated:
            raise HTTPException(status_code=404, detail="未找到对应买家会话")
        order_doc = self.repo.get_order(owner, adapter.channel_code, clean_cid)
        return {"marked_read": True, "conversation": serialize_conversation(updated, order_doc)}

    def _prepare_send(self, owner: str, channel_code: str, cid: str) -> Tuple[Any, str, str, str]:
        adapter = self._adapter(channel_code)
        clean_cid = str(cid or "").strip()
        conv = self.repo.get_conversation(owner, adapter.channel_code, clean_cid)
        if not conv:
            raise HTTPException(status_code=404, detail="未找到该买家会话")
        peer_uid = str(conv.get("peer_user_id") or "").strip()
        if not peer_uid:
            raise HTTPException(status_code=400, detail="会话缺少买家身份标识，请刷新重试")
        acct = self.repo.get_channel_account(owner, adapter.channel_code) or {}
        if not acct.get("bound"):
            raise HTTPException(status_code=409, detail="渠道账号尚未绑定，请先扫码绑定")
        key = _account_key(owner, adapter.channel_code)
        live = self.hub.get_status(key)
        if live.get("im_state") in ("offline", "paused_risk"):
            raise HTTPException(status_code=409, detail=live.get("im_message") or "消息通道已暂停，请重新连接")
        if live.get("im_state") == "stopped":
            self.ensure_account_monitoring(owner, adapter.channel_code)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                live = self.hub.get_status(key)
                if live.get("im_state") in ("online", "offline", "paused_risk"):
                    break
                time.sleep(0.1)
            if live.get("im_state") != "online":
                raise HTTPException(status_code=409, detail=live.get("im_message") or "实时消息通道连接中，请稍候")
        return adapter, clean_cid, peer_uid, key

    def _execute_send(
        self,
        owner: str,
        adapter: Any,
        cid: str,
        *,
        msg_type: str,
        preview_text: str,
        send_fn: Callable[[], Dict[str, Any]],
        reply_source: str = "human",
    ) -> Dict[str, Any]:
        client_uuid = f"-{int(time.time() * 1000)}{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        src = "auto" if reply_source == "auto" else "human"
        self.repo.append_local_message(
            owner,
            adapter.channel_code,
            cid,
            {
                "message_id": client_uuid,
                "client_uuid": client_uuid,
                "sender": "me",
                "msg_type": msg_type,
                "text": preview_text,
                "image_url": "",
                "created_at_ms": int(now.timestamp() * 1000),
                "created_at": now,
                "delivery_status": "sending",
                "reply_source": src,
                "error": "",
            },
        )
        send_res = send_fn()
        delivery_status = str(send_res.get("delivery_status") or ("sent" if send_res.get("ok") else "failed"))
        updated = self.repo.update_local_message_status(
            owner,
            adapter.channel_code,
            cid,
            client_uuid,
            delivery_status=delivery_status,
            message_id=str(send_res.get("message_id") or ""),
            image_url=str(send_res.get("image_url") or ""),
            created_at=send_res.get("created_at"),
            created_at_ms=int(send_res.get("created_at_ms") or 0),
            error="" if send_res.get("ok") else str(send_res.get("message") or "发送失败"),
        )
        order_doc = self.repo.get_order(owner, adapter.channel_code, cid)
        return {
            "ok": bool(send_res.get("ok")),
            "delivery_status": delivery_status,
            "error_code": "" if send_res.get("ok") else str(send_res.get("error_code") or "SEND_FAILED"),
            "message": "已发送" if send_res.get("ok") else str(send_res.get("message") or "发送失败"),
            "conversation": serialize_conversation(updated, order_doc) if updated else None,
        }

    def send_text_reply(
        self,
        owner: str,
        channel_code: str,
        cid: str,
        text: str,
        *,
        reply_source: str = "human",
    ) -> Dict[str, Any]:
        ok_txt, clean_or_err = validate_reply_text(text)
        if not ok_txt:
            raise HTTPException(status_code=400, detail=clean_or_err)
        adapter, clean_cid, peer_uid, key = self._prepare_send(owner, channel_code, cid)
        return self._execute_send(
            owner,
            adapter,
            clean_cid,
            msg_type="text",
            preview_text=clean_or_err,
            reply_source=reply_source,
            send_fn=lambda: self.hub.send_message(key, cid=clean_cid, peer_user_id=peer_uid, text=clean_or_err),
        )

    def send_image_reply(
        self,
        owner: str,
        channel_code: str,
        cid: str,
        image_base64: str,
    ) -> Dict[str, Any]:
        img_bytes, filename, mime_type = _decode_chat_image_base64(image_base64)
        adapter, clean_cid, peer_uid, key = self._prepare_send(owner, channel_code, cid)
        return self._execute_send(
            owner,
            adapter,
            clean_cid,
            msg_type="image",
            preview_text="[图片]",
            reply_source="human",
            send_fn=lambda: self.hub.send_image_message(
                key,
                cid=clean_cid,
                peer_user_id=peer_uid,
                image_bytes=img_bytes,
                filename=filename,
                mime_type=mime_type,
            ),
        )
