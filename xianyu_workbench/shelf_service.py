# -*- coding: utf-8 -*-
"""
上下架与店铺同步中心（Shelf Service · 模块 2）：
================================================================================
职责边界（高内聚、单一管道）：
- 管理渠道账号扫码绑定、在线态检测与全店在售同步（只认显式关联，绝不靠猜标题乱绑定）；
- 维护按 `(owner, channel)` 隔离的串行后台任务队列（同步 / 上架 / 下架 / 对账）；
- 全系统唯一上架管道 `_publish_one`：手动上架、批量对账上架、售罄自动补架 100% 共用，
  全部强制通过「模块 1 货源守门员」实时联网核价（人工上架也不允许无视倒挂或失效继续发）；
- 订阅 `order.paid` 事件：按商品自身 `auto_republish_enabled` 属性（默认开启）决定是否原子补架。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import random
import threading
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple
import uuid

from fastapi import HTTPException

from .channels import ChannelRegistry
from .channels.base import SellingChannel
from .copy_templates import compose_full_description, resolve_listing_template_ids, strip_platform_names
from .events import EVENT_ORDER_PAID, EVENT_SHELF_POST_SOLD, EventBus
from .repo import (
    WorkbenchRepository,
    clean_id,
    get_order_courier_name,
    get_order_note,
    get_order_stage,
    get_order_tracking_no,
    get_order_upstream_no,
    is_order_seller_ordered,
    is_order_shipped_verified,
    iso_utc,
    listing_sell_price,
    normalize_platform,
    parse_nonneg_float,
)
from .upstream_guard import UpstreamGuard

LOGGER = logging.getLogger("xianyu_workbench.shelf")

MAX_PENDING_JOBS_PER_CHANNEL = 20
DEFAULT_OP_DELAY_RANGE: Tuple[float, float] = (2.0, 4.5)


def _clean_channel_error_message(raw_msg: str) -> str:
    """剥离闲鱼 MTOP 协议错误前后缀，保留核心人类可读原因。"""
    txt = str(raw_msg or "").strip()
    if txt.startswith("下架失败："):
        txt = txt[len("下架失败："):].strip()
    if "::" in txt:
        prefix, rest = txt.split("::", 1)
        if prefix.strip().replace("_", "").isupper() and rest.strip():
            txt = rest.strip()
    if "||" in txt:
        body, tail = txt.rsplit("||", 1)
        if tail.strip().replace("_", "").isupper() and body.strip():
            txt = body.strip()
    return txt


def _serialize_job(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(doc)
    for key in ("created_at", "started_at", "finished_at", "updated_at"):
        out[key] = iso_utc(out.get(key)) if out.get(key) else ""
    out["target_listing_ids"] = list(out.get("target_listing_ids") or [])
    out["target_item_ids"] = list(out.get("target_item_ids") or [])
    out["published"] = list(out.get("published") or [])
    out["downshelved"] = list(out.get("downshelved") or [])
    out["failed"] = list(out.get("failed") or [])
    out["total"] = int(out.get("total") or 0)
    out["completed"] = int(out.get("completed") or 0)
    out["cancel_requested"] = bool(out.get("cancel_requested"))
    return out


@dataclass
class _QueuedTask:
    job_id: str
    owner: str
    channel: str
    kind: str
    payload: Dict[str, Any]
    cancel_event: threading.Event = field(default_factory=threading.Event)


class ShelfService:
    """统一管理渠道登录、在售坑位台账、唯一上架管道、对账与串行后台队列。"""

    def __init__(
        self,
        repo: WorkbenchRepository,
        registry: ChannelRegistry,
        upstream_guard: UpstreamGuard,
        event_bus: EventBus,
        *,
        op_delay_range: Tuple[float, float] = DEFAULT_OP_DELAY_RANGE,
    ) -> None:
        self.repo = repo
        self.registry = registry
        self.upstream_guard = upstream_guard
        self.event_bus = event_bus
        self.op_delay_range = (
            max(0.0, float(op_delay_range[0])),
            max(float(op_delay_range[0]), float(op_delay_range[1])),
        )

        self._lock = threading.Lock()
        self._queues: Dict[Tuple[str, str], Deque[_QueuedTask]] = {}
        self._workers: Dict[Tuple[str, str], threading.Thread] = {}
        self._tasks_by_id: Dict[str, _QueuedTask] = {}
        self._active_by_key: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._shutting_down = False

        self.event_bus.subscribe(EVENT_ORDER_PAID, self.on_order_paid)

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
        fields: Dict[str, Any] = {
            "bound": bool(bound),
            "online": bool(online),
            "error_code": str(error_code or ""),
            "message": str(message or ""),
            "last_checked_at": datetime.now(timezone.utc),
        }
        if account_id:
            fields["account_id"] = str(account_id).strip()
        if nickname:
            fields["nickname"] = str(nickname).strip()
        return self.repo.upsert_channel_account(owner, channel_code, fields)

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
        }

    # =========================================================================
    # 一、账号扫码绑定与状态检测
    # =========================================================================
    def list_channels(self, owner: str) -> List[Dict[str, Any]]:
        ch_map = {str(d.get("channel") or ""): d for d in self.repo.list_channel_accounts(owner)}
        out: List[Dict[str, Any]] = []
        for adapter in self.registry.list_all():
            doc = ch_map.get(adapter.channel_code) or {}
            posts = self.repo.list_posts(owner, adapter.channel_code, status="all", limit=1000)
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
                "synced_at": iso_utc(doc.get("synced_at")),
                **self._live_im_fields(owner, adapter, doc),
                "online_count": sum(1 for p in posts if p.get("status") == "online"),
                "sold_count": sum(1 for p in posts if p.get("status") == "sold"),
                "downshelf_count": sum(1 for p in posts if p.get("status") == "downshelf"),
                "abnormal_count": sum(1 for p in posts if p.get("status") == "abnormal"),
            })
        return out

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
        return {"cancelled": bool(adapter.cancel_qr_login(owner, session_id))}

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

    # =========================================================================
    # 二、帖子查询、显式绑定与商品历史
    # =========================================================================
    def _decorate_posts(self, owner: str, channel_code: str, posts: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        lids = [str(p.get("listing_id") or "").strip() for p in posts if p.get("listing_id")]
        listing_map = self.repo.batch_get_listings_by_ids(owner, lids) if lids else {}
        prod_keys = [
            (lst.get("platform"), lst.get("product_id"))
            for lst in listing_map.values()
            if lst.get("platform") and lst.get("product_id")
        ]
        prod_map = self.repo.batch_get_products(prod_keys) if prod_keys else {}
        convs = self.repo.list_conversations(owner, channel_code, limit=500)
        conv_by_item: Dict[str, List[Dict[str, Any]]] = {}
        for c in convs:
            ext = str(c.get("external_item_id") or "").strip()
            if ext:
                conv_by_item.setdefault(ext, []).append(c)
        orders = self.repo.list_orders(owner, channel_code, limit=500)
        orders_by_item: Dict[str, List[Dict[str, Any]]] = {}
        for o in orders:
            ext = str(o.get("external_item_id") or "").strip()
            if ext:
                orders_by_item.setdefault(ext, []).append(o)

        out: List[Dict[str, Any]] = []
        for p in posts:
            ext_id = str(p.get("external_item_id") or "").strip()
            lid = str(p.get("listing_id") or "").strip()
            lst = listing_map.get(lid) if lid else None
            prod = (
                prod_map.get((normalize_platform(lst.get("platform")), clean_id(lst.get("product_id"))))
                if lst
                else None
            )
            health = self.upstream_guard.check_cached(lst, prod) if lst and lst.get("status") != "dismissed" else None
            item_convs = conv_by_item.get(ext_id) or []
            item_orders = orders_by_item.get(ext_id) or []
            unread_cnt = sum(int(c.get("unread_count") or 0) for c in item_convs)
            ai_unread_cnt = sum(1 for c in item_convs if c.get("ai_replied_unread"))
            paid_order = next((o for o in item_orders if o.get("is_paid") and not o.get("is_closed")), None)
            latest_order = paid_order or (item_orders[0] if item_orders else None)

            if not lid:
                link_state = "external"
            elif lst is None or lst.get("status") == "dismissed":
                link_state = "removed"
            else:
                link_state = "linked"

            cloud_url = str((lst or {}).get("cloud_detail_url") or "").strip()
            if not cloud_url and lst and lst.get("platform") and lst.get("product_id"):
                cloud_url = self.repo.build_site_refs(
                    lst.get("platform"),
                    lst.get("product_id"),
                    (prod or {}).get("goods_sign") or lst.get("goods_sign") or "",
                )["cloud_detail_url"]

            sell_p = parse_nonneg_float(p.get("price"), 0.0) or (listing_sell_price(lst) if lst else 0.0)
            out.append({
                "external_item_id": ext_id,
                "item_id": ext_id,
                "channel": channel_code,
                "title": str(p.get("title") or (lst or {}).get("title") or ""),
                "price": str(p.get("price") or (f"{sell_p:.2f}" if sell_p > 0 else "")),
                "sell_price": sell_p,
                "pic_url": str(p.get("pic_url") or ""),
                "item_url": str(p.get("item_url") or ""),
                "post_info": str(p.get("post_info") or ""),
                "want_info": str(p.get("want_info") or ""),
                "status": str(p.get("status") or "online"),
                "listing_id": lid,
                "link_state": link_state,
                "listing_title": str((lst or {}).get("title") or ""),
                "listing_status": str((lst or {}).get("status") or ""),
                "platform": normalize_platform((lst or {}).get("platform"), default="") if lst else "",
                "main_item_code": str((lst or {}).get("main_item_code") or ""),
                "cloud_detail_url": cloud_url,
                "auto_reply_enabled": bool((lst or {}).get("auto_reply_enabled", True)) if lst else False,
                "auto_republish_enabled": bool((lst or {}).get("auto_republish_enabled", True)) if lst else False,
                "live_status": (health or {}).get("live_status") or ("unlinked" if link_state != "linked" else "online"),
                "live_price": (health or {}).get("live_price"),
                "official_live_price": (health or {}).get("official_live_price"),
                "off_promotion_alert": bool((health or {}).get("off_promotion_alert")),
                "price_inverted_alert": bool((health or {}).get("price_inverted_alert")),
                "upstream_alert": bool((health or {}).get("upstream_alert")),
                "upstream_alert_reason": str((health or {}).get("alert_reason") or ""),
                "republish_state": str(p.get("republish_state") or ""),
                "republish_reason": str(p.get("republish_reason") or ""),
                "republish_new_item_id": str(p.get("republish_new_item_id") or ""),
                "last_downshelf_error": p.get("last_downshelf_error") or None,
                "conversation_count": len(item_convs),
                "unread_count": unread_cnt,
                "ai_replied_unread_count": ai_unread_cnt,
                "latest_order_state": str((latest_order or {}).get("trade_state") or ""),
                "latest_order_label": str((latest_order or {}).get("status_name") or ""),
                "latest_order_id": str((latest_order or {}).get("order_id") or ""),
                "latest_order_cid": str((latest_order or {}).get("cid") or ""),
                "latest_order_peer_nick": str((latest_order or {}).get("peer_nick") or ""),
                "latest_order_checked_at": iso_utc((latest_order or {}).get("checked_at")),
                "latest_upstream_order_no": get_order_upstream_no(latest_order),
                "latest_order_note": get_order_note(latest_order),
                "latest_tracking_no": get_order_tracking_no(latest_order),
                "latest_courier_name": get_order_courier_name(latest_order),
                "latest_order_stage": get_order_stage(latest_order) if latest_order else "",
                "fulfillment_state": str((latest_order or {}).get("fulfillment_state") or ""),
                "latest_pdd_order_sn": str((latest_order or {}).get("pdd_order_sn") or ""),
                "latest_pdd_status_prompt": str((latest_order or {}).get("pdd_status_prompt") or ""),
                "latest_pdd_tracking_number": str((latest_order or {}).get("pdd_tracking_number") or ""),
                "latest_pdd_courier_name": str((latest_order or {}).get("pdd_courier_name") or ""),
                "latest_pdd_checked_at": iso_utc((latest_order or {}).get("last_checked_at")),
                "latest_pdd_next_poll_at": iso_utc((latest_order or {}).get("next_poll_at")),
                "latest_shipped_at": iso_utc((latest_order or {}).get("shipped_at")),
                "first_seen_at": iso_utc(p.get("first_seen_at")),
                "sold_at": iso_utc(p.get("sold_at")),
                "updated_at": iso_utc(p.get("updated_at")),
            })
        return out

    def list_posts(self, owner: str, channel_code: str, *, status: str = "all") -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        raw = self.repo.list_posts(owner, adapter.channel_code, status=status, limit=500)
        decorated = self._decorate_posts(owner, adapter.channel_code, raw)
        all_posts = raw if status == "all" else self.repo.list_posts(owner, adapter.channel_code, status="all", limit=1000)
        counts = {
            "online": sum(1 for p in all_posts if p.get("status") == "online"),
            "sold": sum(1 for p in all_posts if p.get("status") == "sold"),
            "downshelf": sum(1 for p in all_posts if p.get("status") == "downshelf"),
            "abnormal": sum(1 for p in all_posts if p.get("status") == "abnormal"),
        }
        return {"channel": adapter.channel_code, "items": decorated, "counts": counts}

    def link_post(self, owner: str, channel_code: str, external_item_id: str, listing_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        clean_lid = str(listing_id or "").strip()
        if not ext_id:
            raise HTTPException(status_code=400, detail="无效的帖子 ID")
        if clean_lid:
            lst = self.repo.get_listing_by_id(owner, clean_lid)
            if not lst or lst.get("status") == "dismissed":
                raise HTTPException(status_code=404, detail="目标商品不存在或已移出选品库")
        updated = self.repo.set_post_listing_link(owner, adapter.channel_code, ext_id, clean_lid)
        if not updated:
            raise HTTPException(status_code=404, detail="未找到该线上帖子，请先同步店铺")
        return self._decorate_posts(owner, adapter.channel_code, [updated])[0]

    def get_listing_history(self, owner: str, listing_id: str, channel_code: str = "xianyu") -> Dict[str, Any]:
        lst = self.repo.get_listing_by_id(owner, listing_id)
        if not lst:
            raise HTTPException(status_code=404, detail="商品素材不存在")
        posts = self.repo.list_posts(owner, channel_code, listing_id=listing_id, limit=200)
        decorated_posts = self._decorate_posts(owner, channel_code, posts)
        decorated_posts.sort(
            key=lambda p: (
                1 if p.get("status") == "online" else 0,
                str(p.get("sold_at") or p.get("updated_at") or p.get("first_seen_at") or ""),
            ),
            reverse=True,
        )
        post_ids = {p["external_item_id"] for p in decorated_posts}
        all_orders = self.repo.list_orders(owner, channel_code, limit=500)
        orders = [
            {
                "cid": str(o.get("cid") or ""),
                "external_item_id": str(o.get("external_item_id") or ""),
                "order_id": str(o.get("order_id") or ""),
                "peer_nick": str(o.get("peer_nick") or ""),
                "trade_state": str(o.get("trade_state") or ""),
                "status_name": str(o.get("status_name") or ""),
                "platform": str(o.get("platform") or ""),
                "upstream_order_no": get_order_upstream_no(o),
                "order_note": get_order_note(o),
                "tracking_no": get_order_tracking_no(o),
                "courier_name": get_order_courier_name(o),
                "order_stage": get_order_stage(o),
                "is_shipped": is_order_shipped_verified(o),
                "seller_ordered": is_order_seller_ordered(o),
                "seller_shipped": is_order_shipped_verified(o),
                "fulfillment_state": str(o.get("fulfillment_state") or ""),
                "pdd_order_sn": str(o.get("pdd_order_sn") or ""),
                "pdd_status_prompt": str(o.get("pdd_status_prompt") or ""),
                "pdd_tracking_number": str(o.get("pdd_tracking_number") or ""),
                "pdd_courier_name": str(o.get("pdd_courier_name") or ""),
                "checked_at": iso_utc(o.get("checked_at")),
                "last_checked_at": iso_utc(o.get("last_checked_at")),
                "shipped_at": iso_utc(o.get("shipped_at")),
                "updated_at": iso_utc(o.get("updated_at")),
            }
            for o in all_orders
            if str(o.get("listing_id") or "") == listing_id or str(o.get("external_item_id") or "") in post_ids
        ]
        return {
            "listing_id": listing_id,
            "title": str(lst.get("title") or ""),
            "price": listing_sell_price(lst),
            "status": str(lst.get("status") or ""),
            "posts": decorated_posts,
            "orders": orders,
        }

    # =========================================================================
    # 三、唯一上架管道 / 下架 / 同步 / 极简对账
    # =========================================================================
    def _publish_one(
        self,
        owner: str,
        adapter: SellingChannel,
        listing_id: str,
        *,
        source: str = "manual",
        from_sold_item_id: str = "",
    ) -> Dict[str, Any]:
        """全系统唯一上架管道（手动上架 / 对账上架 / 自动补架全部走此处，强制联网实价核验）。"""
        lid = str(listing_id or "").strip()
        log_kind = "republish" if source == "auto_republish" else "publish"

        def _record_block(err_code: str, reason: str, *, shot_url: str = "") -> Dict[str, Any]:
            now = datetime.now(timezone.utc)
            self.repo.update_listing_by_id(
                owner,
                lid,
                {
                    "last_publish_error": {
                        "channel": adapter.channel_code,
                        "source": source,
                        "error_code": err_code,
                        "message": reason,
                        "screenshot_url": shot_url,
                        "at": iso_utc(now),
                    },
                    "updated_at": now,
                },
            )
            if from_sold_item_id:
                self.repo.update_post_republish(
                    owner,
                    adapter.channel_code,
                    from_sold_item_id,
                    state="blocked" if err_code.startswith("BLOCKED_") else "failed",
                    reason=reason,
                )
            self.repo.append_log({
                "owner": owner,
                "channel": adapter.channel_code,
                "kind": log_kind,
                "listing_id": lid,
                "external_item_id": from_sold_item_id,
                "outcome": "blocked" if err_code.startswith("BLOCKED_") else "failed",
                "reason": reason,
                "detail": {"source": source, "error_code": err_code, "screenshot_url": shot_url},
            })
            return {"ok": False, "error_code": err_code, "message": reason, "failure_screenshot_url": shot_url}

        lst = self.repo.get_listing_by_id(owner, lid)
        if not lst or lst.get("status") == "dismissed":
            return _record_block("BLOCKED_NOT_FOUND", "选品不存在或已移出选品库")
        title = str(lst.get("title") or "").strip()
        price = listing_sell_price(lst)
        images = lst.get("images") if isinstance(lst.get("images"), list) else []
        if not title or price <= 0 or not images:
            return _record_block("BLOCKED_INVALID_LISTING", "商品缺少标题、有效售价或图片，无法上架")

        online_posts = self.repo.list_posts(owner, adapter.channel_code, status="online", listing_id=lid, limit=5)
        if online_posts:
            existing_id = online_posts[0]["external_item_id"]
            if from_sold_item_id:
                self.repo.update_post_republish(
                    owner,
                    adapter.channel_code,
                    from_sold_item_id,
                    state="skipped_already_online",
                    reason=f"该选品已有在售帖子 {existing_id}",
                )
            return {
                "ok": False,
                "skipped": True,
                "error_code": "ALREADY_ONLINE",
                "message": f"该商品已在售（ID: {existing_id}）",
            }

        # ★ 唯一硬核门禁：无论人工、对账还是自动补架，一律强制联网核验上游价格与推广状态
        caller_mode = "background" if source == "auto_republish" else "foreground"
        verdict = self.upstream_guard.check_live(owner, lst, caller_mode=caller_mode)
        if not verdict.get("ok"):
            code = str(verdict.get("status") or "blocked_upstream_unverified").upper()
            return _record_block(code, str(verdict.get("reason") or "上游核验未通过，禁止上架"))

        if lst.get("status") != "ready":
            now = datetime.now(timezone.utc)
            self.repo.update_listing_by_id(owner, lid, {"status": "ready", "confirmed_at": now, "updated_at": now})

        eff_tids = resolve_listing_template_ids(lst)
        full_desc = compose_full_description(
            str(lst.get("description") or "").strip(),
            eff_tids,
            sell_price=price,
            upstream_price=verdict.get("live_price"),
        )
        pub_payload = {
            "listing_id": lid,
            "title": strip_platform_names(title) or title,
            "description": strip_platform_names(full_desc) or full_desc,
            "images": images,
            "price": price,
        }
        res = adapter.publish_item(owner, pub_payload)
        if not res.get("ok"):
            err_code = str(res.get("error_code") or "PUBLISH_FAILED")
            shot_url = str(res.get("failure_screenshot_url") or "")
            if res.get("is_offline") or err_code in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED"):
                self._persist_account_state(
                    owner,
                    adapter.channel_code,
                    bound=False,
                    online=False,
                    error_code=err_code,
                    message=str(res.get("message") or "账号掉线或触发安全校验"),
                )
            out_err = _record_block(err_code, str(res.get("message") or "上架失败"), shot_url=shot_url)
            out_err["is_offline"] = bool(res.get("is_offline"))
            return out_err

        ext_id = str(res.get("item_id") or res.get("external_item_id") or "").strip()
        item_url = str(res.get("item_url") or "").strip()
        first_pic = str(images[0].get("url") if isinstance(images[0], dict) else images[0] or "")
        now = datetime.now(timezone.utc)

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
        self.repo.update_listing_by_id(owner, lid, {"last_publish_error": None, "updated_at": now})
        self.repo.upsert_post(
            owner,
            adapter.channel_code,
            ext_id,
            set_fields={
                "listing_id": lid,
                "status": "online",
                "title": str(res.get("title") or title),
                "price": str(res.get("price") or f"{price:.2f}"),
                "pic_url": first_pic,
                "item_url": item_url,
                "updated_at": now,
            },
        )
        if from_sold_item_id:
            self.repo.update_post_republish(
                owner,
                adapter.channel_code,
                from_sold_item_id,
                state="published",
                reason=f"上游实价 ¥{float(verdict['live_price']):.2f} 正常，已补架 {ext_id}",
                new_item_id=ext_id,
            )
        self.repo.append_log({
            "owner": owner,
            "channel": adapter.channel_code,
            "kind": log_kind,
            "listing_id": lid,
            "external_item_id": ext_id,
            "outcome": "success",
            "reason": f"上架成功（实价 ¥{float(verdict['live_price']):.2f} -> 售价 ¥{price:.2f}）",
            "detail": {"source": source, "from_sold_item_id": from_sold_item_id, "item_url": item_url},
        })
        return {
            "ok": True,
            "listing_id": lid,
            "item_id": ext_id,
            "item_url": item_url,
            "title": str(res.get("title") or title),
            "price": str(res.get("price") or f"{price:.2f}"),
        }

    def clear_post_downshelf_error(self, owner: str, channel_code: str, external_item_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        post = self.repo.get_post(owner, adapter.channel_code, ext_id)
        if not post:
            raise HTTPException(status_code=404, detail="未找到对应帖子")
        self.repo.upsert_post(
            owner,
            adapter.channel_code,
            ext_id,
            set_fields={"last_downshelf_error": None, "updated_at": datetime.now(timezone.utc)},
        )
        return {"cleared": True, "external_item_id": ext_id}

    def _downshelf_one(self, owner: str, adapter: SellingChannel, external_item_id: str) -> Dict[str, Any]:
        ext_id = str(external_item_id or "").strip()
        if not ext_id:
            return {"ok": False, "error_code": "INVALID_ID", "message": "商品 ID 不能为空"}
        post = self.repo.get_post(owner, adapter.channel_code, ext_id) or {}
        lid = str(post.get("listing_id") or "").strip()
        res = adapter.downshelf_item(owner, ext_id)
        now = datetime.now(timezone.utc)
        if not res.get("ok"):
            err_code = str(res.get("error_code") or "DOWNSHELF_FAILED")
            clean_msg = _clean_channel_error_message(str(res.get("message") or "下架失败")) or "下架失败"
            if res.get("is_offline") or err_code in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED"):
                self._persist_account_state(
                    owner,
                    adapter.channel_code,
                    bound=False,
                    online=False,
                    error_code=err_code,
                    message=clean_msg or "账号掉线，请重新扫码绑定",
                )
            if post:
                self.repo.upsert_post(
                    owner,
                    adapter.channel_code,
                    ext_id,
                    set_fields={
                        "last_downshelf_error": {
                            "error_code": err_code,
                            "message": clean_msg,
                            "at": iso_utc(now),
                        },
                        "updated_at": now,
                    },
                )
            self.repo.append_log({
                "owner": owner,
                "channel": adapter.channel_code,
                "kind": "downshelf",
                "listing_id": lid,
                "external_item_id": ext_id,
                "outcome": "failed",
                "reason": clean_msg,
                "detail": {"error_code": err_code, "raw_message": str(res.get("message") or "")},
            })
            return {**res, "error_code": err_code, "message": clean_msg}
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
        self.repo.mark_post_downshelf(owner, adapter.channel_code, ext_id)
        self.repo.append_log({
            "owner": owner,
            "channel": adapter.channel_code,
            "kind": "downshelf",
            "listing_id": lid,
            "external_item_id": ext_id,
            "outcome": "success",
            "reason": f"下架成功：{post.get('title') or ext_id}",
        })
        return {"ok": True, "item_id": ext_id}

    def sync_selling_now(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.sync_selling:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂不支持同步在售")
        res = adapter.sync_selling_items(owner)
        if not res.ok:
            if res.error_code in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED") or not res.online:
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
                raise HTTPException(status_code=409, detail=res.message or "渠道账号掉线，请重新扫码")
            raise HTTPException(status_code=502, detail=res.message or "同步失败，已保留原在售台账")

        now = datetime.now(timezone.utc)
        self.repo.upsert_channel_account(
            owner,
            adapter.channel_code,
            {
                "bound": True,
                "online": True,
                "account_id": str(res.account_id or ""),
                "nickname": str(res.nickname or ""),
                "error_code": "",
                "message": "店铺同步成功",
                "group_counts": dict(res.group_counts or {}),
                "synced_at": now,
                "last_checked_at": now,
            },
        )
        sync_info = self.repo.upsert_synced_posts(
            owner,
            adapter.channel_code,
            online_entries=res.online_items,
            sold_entries=getattr(res, "sold_items", []),
            abnormal_entries=res.abnormal_items,
        )

        online_posts = self.repo.list_posts(owner, adapter.channel_code, status="online", limit=500)
        linked_lids = [str(p.get("listing_id") or "") for p in online_posts if p.get("listing_id")]
        if linked_lids:
            lst_map = self.repo.batch_get_listings_by_ids(owner, linked_lids)
            active_lsts = [d for d in lst_map.values() if d.get("status") != "dismissed"]
            if active_lsts:
                self.upstream_guard.batch_refresh(owner, active_lsts, caller_mode="foreground")

        for ext_id in sync_info.get("newly_sold_item_ids") or []:
            post_doc = self.repo.get_post(owner, adapter.channel_code, ext_id) or {}
            self.event_bus.publish(
                EVENT_SHELF_POST_SOLD,
                {
                    "owner": owner,
                    "channel": adapter.channel_code,
                    "external_item_id": ext_id,
                    "listing_id": str(post_doc.get("listing_id") or ""),
                },
            )
        return self.list_posts(owner, adapter.channel_code, status="all")

    def preview_reconcile(
        self,
        owner: str,
        channel_code: str,
        *,
        refresh: bool = False,
        scan_upstream: bool = True,
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if refresh:
            self.sync_selling_now(owner, adapter.channel_code)

        active_listings = self.repo.list_all_active_listings(owner)
        ready_listings = [d for d in active_listings if d.get("status") == "ready"]
        if scan_upstream and ready_listings:
            self.upstream_guard.batch_refresh(owner, ready_listings, caller_mode="foreground")
            ready_listings = [d for d in self.repo.list_all_active_listings(owner) if d.get("status") == "ready"]

        online_posts = self._decorate_posts(
            owner,
            adapter.channel_code,
            self.repo.list_posts(owner, adapter.channel_code, status="online", limit=500),
        )
        online_lids = {p["listing_id"] for p in online_posts if p.get("listing_id")}

        to_downshelf: List[Dict[str, Any]] = []
        external_protected_count = 0
        for p in online_posts:
            if p["link_state"] == "external":
                external_protected_count += 1
                continue
            if p["link_state"] == "removed":
                to_downshelf.append({**p, "reason": "商品已从选品库移出"})
            elif p["upstream_alert"]:
                to_downshelf.append({**p, "reason": p["upstream_alert_reason"] or "上游失效或价格倒挂"})

        to_publish: List[Dict[str, Any]] = []
        blocked_listings: List[Dict[str, Any]] = []
        for lst in ready_listings:
            lid = str(lst.get("listing_id") or "")
            if lid in online_lids:
                continue
            health = self.upstream_guard.check_cached(lst)
            entry = {
                "listing_id": lid,
                "title": str(lst.get("title") or ""),
                "price": listing_sell_price(lst),
                "live_price": health.get("live_price"),
                "reason": health.get("alert_reason") or "",
            }
            if health.get("upstream_alert"):
                blocked_listings.append(entry)
            else:
                to_publish.append(entry)

        return {
            "channel": adapter.channel_code,
            "to_downshelf": to_downshelf,
            "to_publish": to_publish,
            "blocked_listings": blocked_listings,
            "external_protected_count": external_protected_count,
        }

    # =========================================================================
    # 四、自动补架响应（订阅 order.paid —— 商品级开关，零全局总开关）
    # =========================================================================
    def on_order_paid(self, event: Dict[str, Any]) -> None:
        owner = str(event.get("owner") or "").strip()
        channel = str(event.get("channel") or "xianyu").strip().lower()
        ext_id = str(event.get("external_item_id") or "").strip()
        lid = str(event.get("listing_id") or "").strip()
        if not (owner and channel and ext_id and lid):
            return
        try:
            adapter = self._adapter(channel)
        except HTTPException:
            return
        if not adapter.capabilities.auto_publish:
            return
        self._trigger_auto_republish(owner, adapter.channel_code, ext_id, lid)

    def _trigger_auto_republish(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        listing_id: str,
    ) -> Optional[Dict[str, Any]]:
        lst = self.repo.get_listing_by_id(owner, listing_id)
        if not lst or lst.get("status") != "ready":
            return None
        if not bool(lst.get("auto_republish_enabled", True)):
            return None

        post_orders = self.repo.list_orders(owner, channel, external_item_id=external_item_id, limit=50)
        if any(o.get("verified") and o.get("trade_state") == "unpaid" for o in post_orders):
            return None

        if self.repo.list_posts(owner, channel, status="online", listing_id=listing_id, limit=1):
            return None

        if not self.repo.claim_post_republish(owner, channel, external_item_id):
            return None

        acct = self.repo.get_channel_account(owner, channel) or {}
        if not (acct.get("bound") and acct.get("online")):
            self.repo.update_post_republish(
                owner,
                channel,
                external_item_id,
                state="blocked",
                reason="渠道账号未在线，暂停自动补架",
            )
            return None

        title = str(lst.get("title") or listing_id).strip()[:18]
        try:
            job = self._enqueue(
                owner=owner,
                channel=channel,
                kind="publish",
                label=f"自动补架：{title}",
                total=1,
                target_listing_ids=[listing_id],
                payload={
                    "listing_id": listing_id,
                    "title": title,
                    "source": "auto_republish",
                    "from_sold_item_id": external_item_id,
                },
            )
            self.repo.update_post_republish(
                owner,
                channel,
                external_item_id,
                state="queued",
                reason="已加入后台自动补架队列",
                job_id=job["job_id"],
            )
            return job
        except HTTPException as exc:
            self.repo.update_post_republish(
                owner,
                channel,
                external_item_id,
                state="failed",
                reason=str(exc.detail or "补架入队失败"),
            )
            return None

    def retry_republish(self, owner: str, channel_code: str, external_item_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        ext_id = str(external_item_id or "").strip()
        post = self.repo.get_post(owner, adapter.channel_code, ext_id)
        if not post:
            raise HTTPException(status_code=404, detail="未找到该帖子记录")
        lid = str(post.get("listing_id") or "").strip()
        if not lid:
            raise HTTPException(status_code=400, detail="该帖子未关联本地商品，无法补架")
        if not self.repo.reset_post_republish_for_retry(owner, adapter.channel_code, ext_id):
            raise HTTPException(status_code=409, detail="当前状态不可重试补架")
        job = self._trigger_auto_republish(owner, adapter.channel_code, ext_id, lid)
        latest = self.repo.get_post(owner, adapter.channel_code, ext_id) or {}
        return {
            "external_item_id": ext_id,
            "republish_state": str(latest.get("republish_state") or ""),
            "republish_reason": str(latest.get("republish_reason") or ""),
            "job": job,
        }

    # =========================================================================
    # 五、单店串行后台任务队列
    # =========================================================================
    def recover_stale_jobs(self) -> int:
        with self._lock:
            active_ids = list(self._tasks_by_id.keys())
        return self.repo.mark_stale_channel_jobs_failed(active_ids)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            self._shutting_down = True
            for task in self._tasks_by_id.values():
                task.cancel_event.set()
            workers = list(self._workers.values())
        if wait:
            for w in workers:
                if w.is_alive():
                    w.join(timeout=3.0)

    def _enqueue(
        self,
        *,
        owner: str,
        channel: str,
        kind: str,
        label: str,
        total: int,
        target_listing_ids: Sequence[str] = (),
        target_item_ids: Sequence[str] = (),
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        key = (clean_owner, clean_ch)
        pub_targets = list(target_listing_ids)
        dw_targets = list(target_item_ids)

        with self._lock:
            if self._shutting_down:
                raise HTTPException(status_code=503, detail="服务正在停机，暂不接收新任务")
            active_list = self._active_by_key.get(key) or []
            if kind == "sync":
                for entry in active_list:
                    if entry["kind"] == "sync":
                        existing = self.repo.get_channel_job(clean_owner, clean_ch, entry["job_id"])
                        if existing:
                            return _serialize_job(existing)
            elif kind == "publish" and pub_targets:
                lid = pub_targets[0]
                for entry in active_list:
                    if lid in entry["target_listing_ids"]:
                        existing = self.repo.get_channel_job(clean_owner, clean_ch, entry["job_id"])
                        if existing:
                            return _serialize_job(existing)
            elif kind == "downshelf" and dw_targets:
                ext = dw_targets[0]
                for entry in active_list:
                    if ext in entry["target_item_ids"]:
                        existing = self.repo.get_channel_job(clean_owner, clean_ch, entry["job_id"])
                        if existing:
                            return _serialize_job(existing)
            elif kind == "reconcile":
                for entry in active_list:
                    if entry["kind"] == "reconcile":
                        raise HTTPException(status_code=409, detail="当前已有对账任务正在执行")

            if len(active_list) >= MAX_PENDING_JOBS_PER_CHANNEL:
                raise HTTPException(status_code=429, detail="后台排队任务过多，请稍候")

            now = datetime.now(timezone.utc)
            job_id = f"job_{uuid.uuid4().hex[:12]}"
            job_doc = {
                "job_id": job_id,
                "owner": clean_owner,
                "channel": clean_ch,
                "kind": kind,
                "label": label,
                "status": "queued",
                "total": max(1, int(total)),
                "completed": 0,
                "current_label": "排队等待执行...",
                "target_listing_ids": pub_targets,
                "target_item_ids": dw_targets,
                "published": [],
                "downshelved": [],
                "failed": [],
                "aborted_reason": "",
                "error_code": "",
                "error": "",
                "cancel_requested": False,
                "created_at": now,
                "started_at": None,
                "finished_at": None,
                "updated_at": now,
            }
            created = self.repo.create_channel_job(job_doc)
            task = _QueuedTask(job_id=job_id, owner=clean_owner, channel=clean_ch, kind=kind, payload=dict(payload or {}))
            self._tasks_by_id[job_id] = task
            self._active_by_key.setdefault(key, []).append({
                "job_id": job_id,
                "kind": kind,
                "target_listing_ids": set(pub_targets),
                "target_item_ids": set(dw_targets),
            })
            self._queues.setdefault(key, deque()).append(task)
            worker = self._workers.get(key)
            if worker is None or not worker.is_alive():
                t = threading.Thread(
                    target=self._worker_loop,
                    args=(key,),
                    name=f"xy-shelf-{clean_ch}-{clean_owner[:10]}",
                    daemon=True,
                )
                self._workers[key] = t
                t.start()
            return _serialize_job(created)

    def submit_sync(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.sync_selling:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂不支持同步")
        return self._enqueue(owner=owner, channel=adapter.channel_code, kind="sync", label=f"同步{adapter.channel_name}店铺", total=1)

    def submit_publish(self, owner: str, channel_code: str, listing_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.auto_publish:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂未开启自动上架")
        lst = self.repo.get_listing_by_id(owner, listing_id)
        if not lst or lst.get("status") == "dismissed":
            raise HTTPException(status_code=404, detail="商品素材不存在")
        if not str(lst.get("title") or "").strip() or listing_sell_price(lst) <= 0 or not (lst.get("images") or []):
            raise HTTPException(status_code=400, detail="请先补全标题、标价与至少 1 张商品图")
        if self.repo.list_posts(owner, adapter.channel_code, status="online", listing_id=listing_id, limit=1):
            raise HTTPException(status_code=409, detail="该商品已在闲鱼在售中，无需重复上架")
        title = str(lst.get("title") or listing_id).strip()[:18]
        return self._enqueue(
            owner=owner,
            channel=adapter.channel_code,
            kind="publish",
            label=f"上架：{title}",
            total=1,
            target_listing_ids=[listing_id],
            payload={"listing_id": listing_id, "title": title, "source": "manual"},
        )

    def submit_downshelf(self, owner: str, channel_code: str, external_item_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not adapter.capabilities.auto_downshelf:
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂未开启自动下架")
        ext_id = str(external_item_id or "").strip()
        if not ext_id:
            raise HTTPException(status_code=400, detail="无效的商品 ID")
        return self._enqueue(
            owner=owner,
            channel=adapter.channel_code,
            kind="downshelf",
            label=f"下架商品 {ext_id}",
            total=1,
            target_item_ids=[ext_id],
            payload={"external_item_id": ext_id},
        )

    def submit_reconcile(
        self,
        owner: str,
        channel_code: str,
        *,
        publish_listing_ids: Sequence[str] = (),
        downshelf_item_ids: Sequence[str] = (),
    ) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        if not (adapter.capabilities.auto_publish and adapter.capabilities.auto_downshelf):
            raise HTTPException(status_code=501, detail=f"{adapter.channel_name} 暂不支持批量对账")
        dw_ids = list(dict.fromkeys(str(x or "").strip() for x in downshelf_item_ids if str(x or "").strip()))
        pub_ids = list(dict.fromkeys(str(x or "").strip() for x in publish_listing_ids if str(x or "").strip()))
        if not (dw_ids or pub_ids):
            raise HTTPException(status_code=400, detail="对账清单为空，无需执行")
        return self._enqueue(
            owner=owner,
            channel=adapter.channel_code,
            kind="reconcile",
            label=f"对账同步（下架 {len(dw_ids)} / 上架 {len(pub_ids)}）",
            total=len(dw_ids) + len(pub_ids),
            target_listing_ids=pub_ids,
            target_item_ids=dw_ids,
            payload={"publish_listing_ids": pub_ids, "downshelf_item_ids": dw_ids},
        )

    def list_jobs(self, owner: str, channel_code: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        rows = self.repo.list_channel_jobs(owner, adapter.channel_code, limit=20)
        return {"channel": adapter.channel_code, "jobs": [_serialize_job(r) for r in rows]}

    def get_job(self, owner: str, channel_code: str, job_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        doc = self.repo.get_channel_job(owner, adapter.channel_code, job_id)
        if not doc:
            raise HTTPException(status_code=404, detail="任务不存在")
        return _serialize_job(doc)

    def cancel_job(self, owner: str, channel_code: str, job_id: str) -> Dict[str, Any]:
        adapter = self._adapter(channel_code)
        doc = self.repo.get_channel_job(owner, adapter.channel_code, job_id)
        if not doc:
            raise HTTPException(status_code=404, detail="任务不存在")
        with self._lock:
            task = self._tasks_by_id.get(job_id)
            if task is not None:
                task.cancel_event.set()
        updated = self.repo.update_channel_job(
            job_id,
            {"cancel_requested": True, "updated_at": datetime.now(timezone.utc)},
        )
        return _serialize_job(updated or doc)

    def _sleep_interruptible(self, cancel_event: threading.Event) -> bool:
        lo, hi = self.op_delay_range
        if hi <= 0:
            return cancel_event.is_set()
        return cancel_event.wait(timeout=random.uniform(lo, hi))

    def _worker_loop(self, key: Tuple[str, str]) -> None:
        while True:
            with self._lock:
                q = self._queues.get(key)
                if not q:
                    self._workers.pop(key, None)
                    return
                task = q.popleft()
            try:
                self._execute_task(task)
            except Exception as exc:
                LOGGER.exception("[后台任务未捕获异常] job=%s: %s", task.job_id, exc)
                now = datetime.now(timezone.utc)
                self.repo.update_channel_job(
                    task.job_id,
                    {"status": "failed", "error_code": "UNEXPECTED_ERROR", "error": str(exc), "finished_at": now, "updated_at": now},
                )
            finally:
                with self._lock:
                    self._tasks_by_id.pop(task.job_id, None)
                    act = self._active_by_key.get(key) or []
                    self._active_by_key[key] = [e for e in act if e["job_id"] != task.job_id]
                try:
                    self.repo.prune_channel_jobs(task.owner, task.channel, keep=20)
                except Exception:
                    pass

    def _execute_task(self, task: _QueuedTask) -> None:
        now = datetime.now(timezone.utc)
        if task.cancel_event.is_set():
            self.repo.update_channel_job(
                task.job_id,
                {"status": "cancelled", "aborted_reason": "任务已取消", "finished_at": now, "updated_at": now},
            )
            return
        self.repo.update_channel_job(task.job_id, {"status": "running", "started_at": now, "updated_at": now})

        adapter = self._adapter(task.channel)
        if task.kind == "sync":
            try:
                self.sync_selling_now(task.owner, task.channel)
                fin = datetime.now(timezone.utc)
                self.repo.update_channel_job(
                    task.job_id,
                    {"status": "completed", "completed": 1, "current_label": "", "finished_at": fin, "updated_at": fin},
                )
            except HTTPException as exc:
                fin = datetime.now(timezone.utc)
                self.repo.update_channel_job(
                    task.job_id,
                    {"status": "failed", "completed": 1, "error": str(exc.detail), "finished_at": fin, "updated_at": fin},
                )
        elif task.kind == "publish":
            lid = str(task.payload.get("listing_id") or "")
            source = str(task.payload.get("source") or "manual")
            from_sold = str(task.payload.get("from_sold_item_id") or "")
            res = self._publish_one(task.owner, adapter, lid, source=source, from_sold_item_id=from_sold)
            fin = datetime.now(timezone.utc)
            if res.get("ok"):
                self.repo.update_channel_job(
                    task.job_id,
                    {
                        "status": "completed",
                        "completed": 1,
                        "current_label": "",
                        "published": [{k: res[k] for k in ("listing_id", "item_id", "item_url", "title", "price")}],
                        "finished_at": fin,
                        "updated_at": fin,
                    },
                )
            else:
                self.repo.update_channel_job(
                    task.job_id,
                    {
                        "status": "cancelled" if res.get("skipped") else "failed",
                        "completed": 1,
                        "current_label": "",
                        "error_code": str(res.get("error_code") or "PUBLISH_FAILED"),
                        "error": str(res.get("message") or "上架失败"),
                        "failed": [{
                            "action": "publish",
                            "listing_id": lid,
                            "error_code": str(res.get("error_code") or ""),
                            "message": str(res.get("message") or "上架失败"),
                            "screenshot_url": str(res.get("failure_screenshot_url") or ""),
                        }],
                        "finished_at": fin,
                        "updated_at": fin,
                    },
                )
        elif task.kind == "downshelf":
            ext_id = str(task.payload.get("external_item_id") or "")
            res = self._downshelf_one(task.owner, adapter, ext_id)
            fin = datetime.now(timezone.utc)
            if res.get("ok"):
                self.repo.update_channel_job(
                    task.job_id,
                    {
                        "status": "completed",
                        "completed": 1,
                        "current_label": "",
                        "downshelved": [{"item_id": ext_id}],
                        "finished_at": fin,
                        "updated_at": fin,
                    },
                )
            else:
                self.repo.update_channel_job(
                    task.job_id,
                    {
                        "status": "failed",
                        "completed": 1,
                        "error_code": str(res.get("error_code") or "DOWNSHELF_FAILED"),
                        "error": str(res.get("message") or "下架失败"),
                        "failed": [{"action": "downshelf", "item_id": ext_id, "message": str(res.get("message") or "下架失败")}],
                        "finished_at": fin,
                        "updated_at": fin,
                    },
                )
        elif task.kind == "reconcile":
            self._run_reconcile(task, adapter)

    def _run_reconcile(self, task: _QueuedTask, adapter: SellingChannel) -> None:
        dw_ids = list(task.payload.get("downshelf_item_ids") or [])
        pub_ids = list(task.payload.get("publish_listing_ids") or [])
        published: List[Dict[str, Any]] = []
        downshelved: List[Dict[str, Any]] = []
        failed: List[Dict[str, Any]] = []
        completed = 0
        aborted_reason = ""
        cancelled = False

        def _prog(label: str) -> None:
            self.repo.update_channel_job(
                task.job_id,
                {
                    "completed": completed,
                    "current_label": label,
                    "published": list(published),
                    "downshelved": list(downshelved),
                    "failed": list(failed),
                    "updated_at": datetime.now(timezone.utc),
                },
            )

        with adapter.batch_session(task.owner) as session_adapter:
            for idx, ext_id in enumerate(dw_ids):
                if task.cancel_event.is_set():
                    cancelled = True
                    aborted_reason = "已按请求停止同步"
                    break
                _prog(f"正在下架 {ext_id}")
                res = self._downshelf_one(task.owner, session_adapter, ext_id)
                completed += 1
                if res.get("ok"):
                    downshelved.append({"item_id": ext_id})
                else:
                    failed.append({"action": "downshelf", "item_id": ext_id, "message": str(res.get("message") or "下架失败")})
                    if res.get("is_offline") or res.get("error_code") in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED"):
                        aborted_reason = str(res.get("message") or "账号掉线或触发风控，中止对账")
                        break
                if (idx + 1 < len(dw_ids) or pub_ids) and self._sleep_interruptible(task.cancel_event):
                    cancelled = True
                    aborted_reason = "已按请求停止同步"
                    break

            if not aborted_reason and not cancelled:
                for idx, lid in enumerate(pub_ids):
                    if task.cancel_event.is_set():
                        cancelled = True
                        aborted_reason = "已按请求停止同步"
                        break
                    _prog(f"正在上架 {lid}")
                    res = self._publish_one(task.owner, session_adapter, lid, source="reconcile")
                    completed += 1
                    if res.get("ok"):
                        published.append({k: res[k] for k in ("listing_id", "item_id", "item_url", "title", "price")})
                    elif not res.get("skipped"):
                        failed.append({
                            "action": "publish",
                            "listing_id": lid,
                            "error_code": str(res.get("error_code") or ""),
                            "message": str(res.get("message") or "上架失败"),
                            "screenshot_url": str(res.get("failure_screenshot_url") or ""),
                        })
                        if res.get("is_offline") or res.get("error_code") in ("ACCOUNT_OFFLINE", "RISK_CONTROL_BLOCKED"):
                            aborted_reason = str(res.get("message") or "账号掉线或触发风控，中止对账")
                            break
                    if idx + 1 < len(pub_ids) and self._sleep_interruptible(task.cancel_event):
                        cancelled = True
                        aborted_reason = "已按请求停止同步"
                        break

        fin = datetime.now(timezone.utc)
        if cancelled:
            final_status = "cancelled"
        elif failed and (published or downshelved):
            final_status = "partial"
        elif failed:
            final_status = "failed"
        else:
            final_status = "completed"
        self.repo.update_channel_job(
            task.job_id,
            {
                "status": final_status,
                "completed": completed,
                "current_label": "",
                "published": published,
                "downshelved": downshelved,
                "failed": failed,
                "aborted_reason": aborted_reason,
                "error": aborted_reason or (failed[0]["message"] if failed else ""),
                "finished_at": fin,
                "updated_at": fin,
            },
        )
