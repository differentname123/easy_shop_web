# -*- coding: utf-8 -*-
"""
订单中枢（Order Service · 模块 4）：
================================================================================
全系统唯一订单真相源（读写 `xy_orders`），兼具「被动实时查」与「主动防漏单」双驱动：
1. 被动接口：供 AI 客服回复前、拼多多绑单/发货前实时刷新 `headinfo` 拿此刻订单态；
2. 主动防漏单：
   - 监听 `im.conversations_synced`：捕捉协议层系统/卡片交易消息，及宕机重连首轮同步时复核未结订单；
   - 监听 `shelf.post_sold`：店铺同步发现变已售时核实对应会话订单；
   - 挂入 IM 维护心跳（60s）：仅复核 48h 内处于 `unpaid` 待付款状态的订单防静默付款漏单；
3. 状态跃迁广播：
   - 首次确证 `is_paid && !is_refunding && !is_shipped && !is_closed` 时：
     · 更新帖子状态为 `sold`；
     · 仅当商品上游平台为 `pdd` 时初始化 `fulfillment_state="needs_pdd_order"`（京东/淘宝设为 `not_required`）；
     · 原子广播 `order.paid` 事件给上下架中心（决定补架）与履约中心！
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import logging
import re
import threading
from typing import Any, Dict, List, Optional, Set, Tuple
import uuid

from .events import (
    EVENT_IM_CONVERSATIONS_SYNCED,
    EVENT_ORDER_PAID,
    EVENT_SHELF_POST_SOLD,
    EventBus,
)
from .im_service import ChannelIMService
from .repo import (
    WorkbenchRepository,
    _parse_utc_dt,
    get_order_courier_name,
    get_order_note,
    get_order_stage,
    get_order_tracking_no,
    get_order_upstream_no,
    is_order_active,
    is_order_seller_ordered,
    is_order_seller_shipped,
    is_order_shipped_verified,
    normalize_platform,
    order_needs_forced_reminder,
    parse_nonneg_float,
)

logger = logging.getLogger("xianyu_workbench.order_service")


class OrderService:
    """独立订单真相中枢：收敛闲鱼交易态核验、履约待办初始化与 `order.paid` 广播。"""

    def __init__(
        self,
        repo: WorkbenchRepository,
        im_service: ChannelIMService,
        event_bus: EventBus,
    ) -> None:
        self.repo = repo
        self.im_service = im_service
        self.event_bus = event_bus

        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xy_order_probe")
        self._lock = threading.Lock()
        self._inflight: Set[Tuple[str, str, str, str]] = set()
        self._shutting_down = False

        self.event_bus.subscribe(EVENT_IM_CONVERSATIONS_SYNCED, self._on_im_conversations_synced)
        self.event_bus.subscribe(EVENT_SHELF_POST_SOLD, self._on_shelf_post_sold)
        self.im_service.add_maintenance_hook(self.run_maintenance_tick)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            self._shutting_down = True
        try:
            self._executor.shutdown(wait=wait, cancel_futures=True)
        except TypeError:
            self._executor.shutdown(wait=wait)

    def get_order(self, owner: str, channel: str, cid: str) -> Optional[Dict[str, Any]]:
        return self.repo.get_order(owner, channel, cid)

    def schedule_refresh(self, owner: str, channel: str, external_item_id: str, cid: str) -> None:
        key = (str(owner).strip(), str(channel).strip().lower(), str(external_item_id).strip(), str(cid).strip())
        if not all(key):
            return
        with self._lock:
            if self._shutting_down or key in self._inflight:
                return
            self._inflight.add(key)

        def _worker() -> None:
            try:
                self.refresh_order(key[0], key[1], key[2], key[3])
            except Exception as exc:
                logger.debug("[订单后台核验异常] %s: %s", key, exc)
            finally:
                with self._lock:
                    self._inflight.discard(key)

        try:
            self._executor.submit(_worker)
        except RuntimeError:
            with self._lock:
                self._inflight.discard(key)

    def refresh_order_with_status(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
    ) -> Tuple[bool, Dict[str, Any], str]:
        """实时调用闲鱼 headinfo 刷新并落盘订单真相，返回 `(live_ok, order_doc, message)`。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()

        res = self.im_service.fetch_trade_headinfo(clean_owner, clean_ch, ext_id, clean_cid)
        ti = res.get("trade_info") if isinstance(res, dict) and isinstance(res.get("trade_info"), dict) else None
        if not (isinstance(res, dict) and res.get("ok") and ti and ti.get("verified")):
            existing = self.repo.get_order(clean_owner, clean_ch, clean_cid)
            fallback = existing or {
                "verified": False,
                "has_order": None,
                "trade_state": "unknown",
                "status_name": "实时订单核验暂不可用",
                "is_paid": False,
                "is_shipped": False,
                "is_refunding": False,
                "is_closed": False,
            }
            err_msg = str((res or {}).get("message") or "实时订单核验暂不可用").strip()
            return False, fallback, err_msg
        saved = self.record_verified_trade_info(clean_owner, clean_ch, ext_id, clean_cid, ti)
        return True, saved, "已拉取最新闲鱼订单状态"

    def refresh_order(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
    ) -> Dict[str, Any]:
        """实时调用闲鱼 headinfo 刷新并落盘订单唯一真相，必要时广播 `order.paid`。"""
        _, doc, _ = self.refresh_order_with_status(owner, channel, external_item_id, cid)
        return doc

    def record_verified_trade_info(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        cid: str,
        trade_info: Dict[str, Any],
    ) -> Dict[str, Any]:
        """将已验证的闲鱼 headinfo 原子落盘至 `xy_orders`，驱动帖子已售、履约初始化与 `order.paid` 广播。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        now = datetime.now(timezone.utc)

        existing = self.repo.get_order(clean_owner, clean_ch, clean_cid) or {}
        post = self.repo.get_post(clean_owner, clean_ch, ext_id) or {}
        conv = self.repo.get_conversation(clean_owner, clean_ch, clean_cid) or {}
        lid = str(post.get("listing_id") or existing.get("listing_id") or "").strip()
        lst = self.repo.get_listing_by_id(clean_owner, lid) if lid else None
        plat = normalize_platform((lst or {}).get("platform"), default="") if lst else str(existing.get("platform") or "")

        is_paid = bool(trade_info.get("is_paid"))
        is_shipped = bool(trade_info.get("is_shipped"))
        is_refunding = bool(trade_info.get("is_refunding"))
        is_closed = bool(trade_info.get("is_closed"))
        order_id = str(trade_info.get("order_id") or existing.get("order_id") or "").strip()
        trade_state = str(trade_info.get("trade_state") or "no_order").strip()

        cur_fulfill = str(existing.get("fulfillment_state") or "not_required")
        next_fulfill = cur_fulfill
        if cur_fulfill != "ignored":
            if is_shipped and cur_fulfill != "shipped":
                next_fulfill = "shipped"
            elif cur_fulfill == "needs_pdd_order":
                next_fulfill = "not_required"

        doc: Dict[str, Any] = {
            "owner": clean_owner,
            "channel": clean_ch,
            "cid": clean_cid,
            "external_item_id": ext_id,
            "listing_id": lid,
            "platform": plat,
            "fulfillment_id": str(existing.get("fulfillment_id") or f"pf_{uuid.uuid4().hex[:14]}"),
            "peer_user_id": str(conv.get("peer_user_id") or existing.get("peer_user_id") or ""),
            "peer_nick": str(conv.get("peer_nick") or existing.get("peer_nick") or ""),
            "item_title": str(post.get("title") or (lst or {}).get("title") or existing.get("item_title") or ""),
            "item_pic_url": str(post.get("pic_url") or existing.get("item_pic_url") or ""),
            "price": parse_nonneg_float(post.get("price") or (lst or {}).get("price") or existing.get("price"), 0.0),
            "order_id": order_id,
            "has_order": bool(trade_info.get("has_order") and order_id),
            "trade_state": trade_state,
            "status_name": str(trade_info.get("status_name") or ""),
            "tips": str(trade_info.get("tips") or ""),
            "actions": list(trade_info.get("actions") or []),
            "is_paid": is_paid,
            "is_shipped": is_shipped,
            "is_refunding": is_refunding,
            "is_closed": is_closed,
            "verified": True,
            "checked_at": now,
            "fulfillment_state": next_fulfill,
            "updated_at": now,
        }
        if is_shipped and str(existing.get("fulfillment_error_code") or "") == "SHIP_UNCONFIRMED":
            doc["fulfillment_error_code"] = ""
            doc["fulfillment_message"] = "闲鱼实时状态已确认发货"
        set_on_insert = {
            "paid_event_emitted": False,
            "paid_notice_sent": False,
            "paid_notice_sent_at": None,
            "paid_notice_order_id": "",
            "paid_notice_text": "",
            "order_note": "",
            "tracking_no": "",
            "courier_name": "",
            "pdd_order_sn": "",
            "pdd_status_prompt": "",
            "pdd_goods_name": "",
            "pdd_spec": "",
            "pdd_tracking_number": "",
            "pdd_shipping_id": "",
            "pdd_courier_name": "",
            "xianyu_cp_code": "",
            "xianyu_cp_name": "",
            "fulfillment_error_code": "",
            "fulfillment_message": "",
            "poll_count": 0,
            "last_checked_at": None,
            "next_poll_at": None,
            "shipped_at": None,
            "seller_ordered": False,
            "seller_ordered_at": None,
            "upstream_order_no": "",
            "created_at": now,
        }
        self.repo.orders_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
            {"$set": doc, "$setOnInsert": {k: v for k, v in set_on_insert.items() if k not in doc}},
            upsert=True,
        )
        saved = self.repo.get_order(clean_owner, clean_ch, clean_cid) or doc

        if is_paid and not is_refunding and not is_closed and not is_shipped and order_id:
            if post.get("status") == "online":
                self.repo.mark_post_sold(clean_owner, clean_ch, ext_id)
            if self.repo.claim_order_paid_event(clean_owner, clean_ch, clean_cid):
                self.event_bus.publish(
                    EVENT_ORDER_PAID,
                    {
                        "owner": clean_owner,
                        "channel": clean_ch,
                        "cid": clean_cid,
                        "order_id": order_id,
                        "external_item_id": ext_id,
                        "listing_id": lid,
                        "platform": plat,
                    },
                )
        return saved

    def set_seller_ordered(
        self,
        owner: str,
        channel: str,
        cid: str,
        *,
        ordered: bool,
        upstream_order_no: str = "",
        order_note: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """阶段 1->2：确认或撤回已下单（确认时强制记录上游采购单号并支持备注，全平台统一）。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        clean_cid = str(cid or "").strip()
        if not (clean_owner and clean_ch and clean_cid):
            return None
        existing = self.repo.get_order(clean_owner, clean_ch, clean_cid)
        if not existing or not str(existing.get("order_id") or "").strip():
            return None

        now = datetime.now(timezone.utc)
        if ordered:
            clean_no = str(upstream_order_no or "").strip()
            if not clean_no:
                raise ValueError("请先输入上游采购订单号，方便后续追溯")
            set_fields: Dict[str, Any] = {
                "seller_ordered": True,
                "seller_ordered_at": now,
                "upstream_order_no": clean_no,
                "updated_at": now,
            }
            if order_note is not None:
                set_fields["order_note"] = str(order_note).strip()[:500]
            self.repo.orders_col.update_one(
                {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
                {"$set": set_fields},
            )
            self.repo.append_log({
                "owner": clean_owner,
                "channel": clean_ch,
                "kind": "ship",
                "outcome": "success",
                "external_item_id": str(existing.get("external_item_id") or ""),
                "listing_id": str(existing.get("listing_id") or ""),
                "cid": clean_cid,
                "order_id": str(existing.get("order_id") or ""),
                "reason": f"已确认下单（采购单号 {clean_no}）",
                "detail": {
                    "seller_ordered": True,
                    "upstream_order_no": clean_no,
                    "order_note": set_fields.get("order_note", get_order_note(existing)),
                },
            })
        else:
            if is_order_shipped_verified(existing) or existing.get("fulfillment_state") == "shipping_xianyu":
                raise RuntimeError("闲鱼已确认发货或正在提交发货，不可撤回未下单")
            set_fields = {
                "seller_ordered": False,
                "seller_ordered_at": None,
                "upstream_order_no": "",
                "updated_at": now,
            }
            if existing.get("pdd_order_sn") or existing.get("fulfillment_state") not in ("", "not_required", "ignored"):
                set_fields.update({
                    "fulfillment_state": "not_required",
                    "pdd_order_sn": "",
                    "pdd_status_prompt": "",
                    "pdd_tracking_number": "",
                    "pdd_courier_name": "",
                    "fulfillment_error_code": "",
                    "fulfillment_message": "",
                    "next_poll_at": None,
                })
            self.repo.orders_col.update_one(
                {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
                {"$set": set_fields},
            )
            self.repo.append_log({
                "owner": clean_owner,
                "channel": clean_ch,
                "kind": "ship",
                "outcome": "success",
                "external_item_id": str(existing.get("external_item_id") or ""),
                "listing_id": str(existing.get("listing_id") or ""),
                "cid": clean_cid,
                "order_id": str(existing.get("order_id") or ""),
                "reason": "已撤回为未下单状态",
                "detail": {"seller_ordered": False},
            })
        return self.repo.get_order(clean_owner, clean_ch, clean_cid)

    def update_order_note(
        self,
        owner: str,
        channel: str,
        cid: str,
        *,
        order_note: str,
    ) -> Optional[Dict[str, Any]]:
        """更新订单自定义备注。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        clean_cid = str(cid or "").strip()
        if not (clean_owner and clean_ch and clean_cid):
            return None
        existing = self.repo.get_order(clean_owner, clean_ch, clean_cid)
        if not existing or not str(existing.get("order_id") or "").strip():
            return None
        clean_note = str(order_note or "").strip()[:500]
        now = datetime.now(timezone.utc)
        self.repo.orders_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
            {"$set": {"order_note": clean_note, "updated_at": now}},
        )
        return self.repo.get_order(clean_owner, clean_ch, clean_cid)

    def submit_order_tracking(
        self,
        owner: str,
        channel: str,
        cid: str,
        *,
        tracking_no: str,
        order_note: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], str, bool]:
        """阶段 2->3：提交物流单号到闲鱼并实时回查，严格以闲鱼真实已发货反馈为准（Fail-Closed）。"""
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        clean_cid = str(cid or "").strip()
        clean_tracking = re.sub(r"\s+", "", str(tracking_no or "").strip())
        if not clean_tracking:
            raise ValueError("请先输入物流快递单号")
        if not (clean_owner and clean_ch and clean_cid):
            return None, "未找到对应有效订单", False

        existing = self.repo.get_order(clean_owner, clean_ch, clean_cid)
        order_id = str((existing or {}).get("order_id") or "").strip()
        if not existing or not order_id:
            return None, "未找到对应有效订单", False

        if existing.get("is_closed") or str(existing.get("trade_state") or "") in ("completed", "closed"):
            raise RuntimeError("该闲鱼订单已结束或关闭，无法提交发货")
        if existing.get("is_refunding") or str(existing.get("trade_state") or "") == "refunding":
            raise RuntimeError("该闲鱼订单正在退款/售后中，已拦截提交发货")

        ext_id = str(existing.get("external_item_id") or "").strip()
        now = datetime.now(timezone.utc)
        res = self.im_service.consign_offline_order(
            clean_owner,
            clean_ch,
            ext_id,
            clean_cid,
            order_id=order_id,
            mail_no=clean_tracking,
            expected_courier_name="",
        )
        ok_ship = bool(isinstance(res, dict) and res.get("ok") and res.get("verified_shipped"))
        err_code = str((res or {}).get("error_code") or "")
        already_shipped = bool(not ok_ship and err_code == "XIANYU_ALREADY_SHIPPED")
        post_ti = res.get("trade_info") if isinstance(res, dict) and isinstance(res.get("trade_info"), dict) else None
        confirmed_by_xianyu = bool((ok_ship or already_shipped) and post_ti and post_ti.get("is_shipped"))

        if confirmed_by_xianyu:
            assert post_ti is not None
            self.record_verified_trade_info(clean_owner, clean_ch, ext_id, clean_cid, post_ti)
            cp_code = str((res or {}).get("cp_code") or existing.get("xianyu_cp_code") or "").strip()
            cp_name = str((res or {}).get("cp_name") or existing.get("courier_name") or existing.get("xianyu_cp_name") or "").strip()
            msg = (
                f"闲鱼订单此前已发货，已登记物流单号（{clean_tracking}）"
                if already_shipped
                else str((res or {}).get("message") or f"闲鱼已确认发货（{cp_name or '快递'} {clean_tracking}）")
            )
            ship_set: Dict[str, Any] = {
                "tracking_no": clean_tracking,
                "courier_name": cp_name,
                "xianyu_cp_code": cp_code,
                "xianyu_cp_name": cp_name,
                "seller_ordered": True,
                "seller_ordered_at": existing.get("seller_ordered_at") or now,
                "shipped_at": existing.get("shipped_at") or now,
                "fulfillment_state": "shipped",
                "fulfillment_error_code": "",
                "fulfillment_message": msg,
                "updated_at": now,
            }
            if order_note is not None:
                ship_set["order_note"] = str(order_note).strip()[:500]
            self.repo.orders_col.update_one(
                {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
                {"$set": ship_set},
            )
            self.repo.append_log({
                "owner": clean_owner,
                "channel": clean_ch,
                "kind": "ship",
                "outcome": "success",
                "external_item_id": ext_id,
                "listing_id": str(existing.get("listing_id") or ""),
                "cid": clean_cid,
                "order_id": order_id,
                "reason": msg,
                "detail": {"tracking_no": clean_tracking, "courier": cp_name, "already_shipped": already_shipped},
            })
            return self.repo.get_order(clean_owner, clean_ch, clean_cid), msg, already_shipped

        if post_ti and post_ti.get("verified"):
            self.record_verified_trade_info(clean_owner, clean_ch, ext_id, clean_cid, post_ti)

        fail_code = err_code or ("SHIP_UNCONFIRMED" if (ok_ship or already_shipped) else "CONSIGN_FAILED")
        err_msg = str(
            (res or {}).get("message")
            or "闲鱼尚未确认发货，请核对闲鱼账号在线状态与快递单号"
        ).strip()
        err_set: Dict[str, Any] = {
            "fulfillment_error_code": fail_code,
            "fulfillment_message": err_msg,
            "updated_at": now,
        }
        if bool((res or {}).get("submitted")):
            err_set["tracking_no"] = clean_tracking
            err_set["courier_name"] = str((res or {}).get("cp_name") or existing.get("courier_name") or "").strip()
            err_set["xianyu_cp_code"] = str((res or {}).get("cp_code") or existing.get("xianyu_cp_code") or "").strip()
            err_set["xianyu_cp_name"] = str((res or {}).get("cp_name") or existing.get("xianyu_cp_name") or "").strip()
        if order_note is not None:
            err_set["order_note"] = str(order_note).strip()[:500]
        self.repo.orders_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
            {"$set": err_set},
        )
        self.repo.append_log({
            "owner": clean_owner,
            "channel": clean_ch,
            "kind": "ship",
            "outcome": "failed",
            "external_item_id": ext_id,
            "listing_id": str(existing.get("listing_id") or ""),
            "cid": clean_cid,
            "order_id": order_id,
            "reason": err_msg,
            "detail": {"error_code": fail_code, "tracking_no": clean_tracking},
        })
        raise RuntimeError(err_msg)

    # =========================================================================
    # 主动防漏单监听（IM 同步 / 宕机恢复 / 店铺同步已售 / 60s 未付巡检）
    # =========================================================================
    def _on_im_conversations_synced(self, event: Dict[str, Any]) -> None:
        owner = str(event.get("owner") or "").strip()
        channel = str(event.get("channel") or "xianyu").strip().lower()
        is_initial = bool(event.get("is_initial_sync"))
        for item in event.get("items") or []:
            cid = str(item.get("cid") or "").strip()
            ext_id = str(item.get("external_item_id") or "").strip()
            if not (cid and ext_id):
                continue
            existing = self.repo.get_order(owner, channel, cid)
            has_signal = bool(item.get("has_trade_signal"))
            needs_recover = bool(
                is_initial
                and existing is not None
                and existing.get("trade_state") in ("unpaid", "paid_to_ship", "shipped", "ordered", "refunding", "unknown")
            )
            if has_signal or needs_recover:
                self.schedule_refresh(owner, channel, ext_id, cid)

    def _on_shelf_post_sold(self, event: Dict[str, Any]) -> None:
        owner = str(event.get("owner") or "").strip()
        channel = str(event.get("channel") or "xianyu").strip().lower()
        ext_id = str(event.get("external_item_id") or "").strip()
        if not (owner and channel and ext_id):
            return
        convs = self.repo.list_conversations(owner, channel, external_item_id=ext_id, limit=5)
        for c in convs:
            cid = str(c.get("cid") or "").strip()
            if cid:
                self.schedule_refresh(owner, channel, ext_id, cid)

    def run_maintenance_tick(self, owner: str, channel: str) -> None:
        """轻量巡检：60s 复核 48h 内未付款订单；15m 兜底刷新未结束生命周期订单状态。"""
        now = datetime.now(timezone.utc)
        unpaid_cutoff = now - timedelta(seconds=60)
        unpaid_stale = now - timedelta(hours=48)
        active_cutoff = now - timedelta(minutes=15)
        active_stale = now - timedelta(days=30)
        orders = self.repo.list_orders(owner, channel, limit=100)
        checked = 0
        for o in orders:
            if o.get("is_closed"):
                continue
            ts = str(o.get("trade_state") or "").strip().lower()
            checked_dt = _parse_utc_dt(o.get("checked_at"))
            created_dt = _parse_utc_dt(o.get("created_at")) or checked_dt
            if ts == "unpaid":
                if created_dt is not None and created_dt < unpaid_stale:
                    continue
                if checked_dt is not None and checked_dt > unpaid_cutoff:
                    continue
            elif ts in ("paid_to_ship", "shipped", "ordered", "refunding"):
                if created_dt is not None and created_dt < active_stale:
                    continue
                if checked_dt is not None and checked_dt > active_cutoff:
                    continue
            else:
                continue
            ext_id = str(o.get("external_item_id") or "").strip()
            cid = str(o.get("cid") or "").strip()
            if ext_id and cid:
                self.schedule_refresh(owner, channel, ext_id, cid)
                checked += 1
                if checked >= 5:
                    break
