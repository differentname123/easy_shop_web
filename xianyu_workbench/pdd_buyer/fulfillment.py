# -*- coding: utf-8 -*-
"""
拼多多履约发货中心（Pdd Fulfillment Service · 模块 6）：
================================================================================
以 `xy_orders` 作为唯一数据源（零双表同步、零 3 表拼装）：
- 非拼多多货源（jd/taobao）在 `OrderService` 中标记 `not_required`，绝不催填拼多多单号；
- 绑定拼多多单号前做 4 重核验（账号在线 / 闲鱼实付未发未退 / 单号正则 / 1-to-1 防串货）；
- 每 180 秒（报错退避 300 秒）静默查拼多多物流 -> 退款冻结 / 掉线暂停（重绑自恢复）；
- 出运单号后：原子锁定 `shipping_xianyu`（重启保守挂起）-> 复核闲鱼未退款 ->
  菜鸟单号识别 + 快递家族同源比对 -> 闲鱼线下发货 -> 二次查头确证已发货！
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence
import uuid

from fastapi import HTTPException

from ..repo import (
    get_order_courier_name,
    get_order_note,
    get_order_stage,
    get_order_tracking_no,
    get_order_upstream_no,
    is_order_seller_ordered,
    is_order_shipped_verified,
    order_needs_forced_reminder,
)
from .contracts import PddAccountStatus, PddOfflineError, PddOrderLogistics, normalize_pdd_order_sn

logger = logging.getLogger("xianyu_workbench.pdd_buyer.fulfillment")

_DEFAULT_POLL_INTERVAL_SEC = 180.0
_DEFAULT_ERROR_BACKOFF_SEC = 300.0
_ACTIVE_FULFILL_STATES = ("waiting_pdd_ship", "shipping_xianyu", "shipped")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(val: Any) -> str:
    if isinstance(val, datetime):
        dt = val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    return str(val or "")


def _parse_utc(val: Any) -> Optional[datetime]:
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


class PddFulfillmentService:
    """基于唯一订单真相表 `xy_orders` 的拼多多自动查单与闲鱼发货服务。"""

    COLLECTION_NAME = "xy_orders"

    def __init__(
        self,
        db: Any,
        pdd_buyer_service: Any,
        *,
        refresh_order_fn: Optional[Callable[[str, str, str, str], Dict[str, Any]]] = None,
        ship_order_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        append_log_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
        auto_start: bool = True,
        poll_interval_sec: float = _DEFAULT_POLL_INTERVAL_SEC,
        error_backoff_sec: float = _DEFAULT_ERROR_BACKOFF_SEC,
    ) -> None:
        self.db = db
        self.pdd_buyer_service = pdd_buyer_service
        self._refresh_order_fn = refresh_order_fn
        self._ship_order_fn = ship_order_fn
        self._append_log_fn = append_log_fn
        self.auto_start = bool(auto_start)
        self.poll_interval_sec = max(5.0, float(poll_interval_sec or _DEFAULT_POLL_INTERVAL_SEC))
        self.error_backoff_sec = max(10.0, float(error_backoff_sec or _DEFAULT_ERROR_BACKOFF_SEC))

        self._op_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def col(self):
        return self.db.get_collection(self.COLLECTION_NAME)

    def set_hooks(
        self,
        *,
        refresh_order_fn: Optional[Callable[[str, str, str, str], Dict[str, Any]]] = None,
        ship_order_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        append_log_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self._refresh_order_fn = refresh_order_fn
        self._ship_order_fn = ship_order_fn
        self._append_log_fn = append_log_fn

    @staticmethod
    def _serialize(doc: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "fulfillment_id": str(doc.get("fulfillment_id") or ""),
            "channel": str(doc.get("channel") or "xianyu"),
            "external_item_id": str(doc.get("external_item_id") or ""),
            "cid": str(doc.get("cid") or ""),
            "peer_nick": str(doc.get("peer_nick") or ""),
            "item_title": str(doc.get("item_title") or ""),
            "platform": str(doc.get("platform") or ""),
            "price": float(doc.get("price") or 0.0),
            "xianyu_order_id": str(doc.get("order_id") or ""),
            "trade_state": str(doc.get("trade_state") or ""),
            "status_name": str(doc.get("status_name") or ""),
            "is_paid": bool(doc.get("is_paid")),
            "is_shipped": is_order_shipped_verified(doc),
            "is_refunding": bool(doc.get("is_refunding")),
            "is_closed": bool(doc.get("is_closed")),
            "upstream_order_no": get_order_upstream_no(doc),
            "order_note": get_order_note(doc),
            "tracking_no": get_order_tracking_no(doc),
            "courier_name": get_order_courier_name(doc),
            "seller_ordered": is_order_seller_ordered(doc),
            "seller_ordered_at": _iso_utc(doc.get("seller_ordered_at")),
            "seller_shipped": is_order_shipped_verified(doc),
            "seller_shipped_at": _iso_utc(doc.get("shipped_at") or doc.get("seller_shipped_at")),
            "order_stage": get_order_stage(doc),
            "needs_reminder": order_needs_forced_reminder(doc),
            "pdd_order_sn": str(doc.get("pdd_order_sn") or ""),
            "state": str(doc.get("fulfillment_state") or "not_required"),
            "pdd_status_prompt": str(doc.get("pdd_status_prompt") or ""),
            "pdd_goods_name": str(doc.get("pdd_goods_name") or ""),
            "pdd_spec": str(doc.get("pdd_spec") or ""),
            "pdd_tracking_number": str(doc.get("pdd_tracking_number") or ""),
            "pdd_shipping_id": str(doc.get("pdd_shipping_id") or ""),
            "pdd_courier_name": str(doc.get("pdd_courier_name") or ""),
            "xianyu_cp_code": str(doc.get("xianyu_cp_code") or ""),
            "xianyu_cp_name": str(doc.get("xianyu_cp_name") or ""),
            "last_error_code": str(doc.get("fulfillment_error_code") or ""),
            "last_message": str(doc.get("fulfillment_message") or ""),
            "poll_count": int(doc.get("poll_count") or 0),
            "checked_at": _iso_utc(doc.get("checked_at")),
            "last_checked_at": _iso_utc(doc.get("last_checked_at")),
            "next_poll_at": _iso_utc(doc.get("next_poll_at")),
            "shipped_at": _iso_utc(doc.get("shipped_at")),
            "created_at": _iso_utc(doc.get("created_at")),
            "updated_at": _iso_utc(doc.get("updated_at")),
        }

    def start(self) -> None:
        self.recover_stale_shipping()
        if not self.auto_start:
            return
        with self._op_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            t = threading.Thread(target=self._poll_loop, name="pdd-fulfillment-monitor", daemon=True)
            self._thread = t
            t.start()

    def shutdown(self, timeout_sec: float = 4.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._op_lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=max(0.5, float(timeout_sec)))

    def wake(self) -> None:
        self._wake_event.set()

    def recover_stale_shipping(self) -> int:
        now = _now_utc()
        res = self.col.update_many(
            {"fulfillment_state": "shipping_xianyu"},
            {
                "$set": {
                    "fulfillment_state": "paused_error",
                    "fulfillment_error_code": "RESTART_INTERRUPTED",
                    "fulfillment_message": "服务重启前正在提交闲鱼发货，为防重发已暂停，请核对闲鱼订单后点重试",
                    "updated_at": now,
                }
            },
        )
        return int(getattr(res, "modified_count", 0) or 0)

    def resume_pdd_offline_for(self, owner: str) -> int:
        clean_owner = str(owner or "").strip()
        if not clean_owner:
            return 0
        now = _now_utc()
        res = self.col.update_many(
            {
                "owner": clean_owner,
                "fulfillment_state": "paused_error",
                "fulfillment_error_code": "ACCOUNT_OFFLINE",
            },
            {
                "$set": {
                    "fulfillment_state": "waiting_pdd_ship",
                    "fulfillment_error_code": "",
                    "fulfillment_message": "拼多多账号已重新在线，已恢复后台静默查单",
                    "next_poll_at": now,
                    "updated_at": now,
                }
            },
        )
        count = int(getattr(res, "modified_count", 0) or 0)
        if count > 0:
            self.wake()
        return count

    def list_fulfillments(
        self,
        owner: str,
        *,
        external_item_id: str = "",
        state: str = "all",
        limit: int = 100,
    ) -> Dict[str, Any]:
        clean_owner = str(owner or "").strip()
        q: Dict[str, Any] = {
            "owner": clean_owner,
            "fulfillment_state": {"$in": ["needs_pdd_order", "waiting_pdd_ship", "shipping_xianyu", "shipped", "paused_error", "ignored"]},
        }
        if external_item_id:
            q["external_item_id"] = str(external_item_id).strip()
        if state and state != "all":
            q["fulfillment_state"] = str(state).strip()
        rows = list(self.col.find(q, {"_id": 0}).sort([("updated_at", -1)]).limit(max(1, min(200, int(limit)))))
        all_rows = list(self.col.find({"owner": clean_owner}, {"_id": 0, "fulfillment_state": 1}))
        summary = {
            "needs_order_count": sum(1 for r in all_rows if r.get("fulfillment_state") == "needs_pdd_order"),
            "waiting_count": sum(1 for r in all_rows if r.get("fulfillment_state") == "waiting_pdd_ship"),
            "shipping_count": sum(1 for r in all_rows if r.get("fulfillment_state") == "shipping_xianyu"),
            "shipped_count": sum(1 for r in all_rows if r.get("fulfillment_state") == "shipped"),
            "paused_count": sum(1 for r in all_rows if r.get("fulfillment_state") == "paused_error"),
            "ignored_count": sum(1 for r in all_rows if r.get("fulfillment_state") == "ignored"),
        }
        return {"fulfillments": [self._serialize(r) for r in rows], "summary": summary}

    def bind_order(
        self,
        owner: str,
        *,
        channel: str = "xianyu",
        external_item_id: str,
        cid: str,
        pdd_order_sn: str,
    ) -> Dict[str, Any]:
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        clean_sn = normalize_pdd_order_sn(pdd_order_sn)
        if not clean_sn:
            raise HTTPException(status_code=400, detail="拼多多订单号格式不正确（示例：261129-060869906781111）")
        if not (ext_id and clean_cid):
            raise HTTPException(status_code=400, detail="缺少闲鱼商品或买家会话标识")

        pdd_status = self.pdd_buyer_service.get_account_status(clean_owner)
        if not pdd_status.get("bound"):
            raise HTTPException(status_code=409, detail="请先在「我的」中绑定拼多多买家账号")

        if not callable(self._refresh_order_fn):
            raise HTTPException(status_code=503, detail="订单核验服务尚未就绪")
        order_doc = self._refresh_order_fn(clean_owner, clean_ch, ext_id, clean_cid)
        xianyu_order_id = str((order_doc or {}).get("order_id") or "").strip()
        if not (order_doc and order_doc.get("verified") and order_doc.get("has_order") and xianyu_order_id):
            raise HTTPException(status_code=409, detail="当前买家尚未生成有效闲鱼订单，不可绑定")
        if order_doc.get("is_refunding"):
            raise HTTPException(status_code=409, detail="该闲鱼订单正在退款/售后中，禁止绑定自动发货")
        if order_doc.get("is_closed"):
            raise HTTPException(status_code=409, detail="该闲鱼订单已关闭，不可绑定")
        if order_doc.get("is_shipped"):
            raise HTTPException(status_code=409, detail="该闲鱼订单已发货，无需再绑定")
        if not order_doc.get("is_paid"):
            raise HTTPException(status_code=409, detail="买家尚未完成付款，请等待付款后再绑定")

        now = _now_utc()
        with self._op_lock:
            for existing in self.col.find(
                {
                    "owner": clean_owner,
                    "pdd_order_sn": clean_sn,
                    "fulfillment_state": {"$in": list(_ACTIVE_FULFILL_STATES)},
                },
                {"_id": 0},
            ):
                if str(existing.get("cid") or "") != clean_cid or existing.get("channel") != clean_ch:
                    raise HTTPException(
                        status_code=409,
                        detail=f"拼多多订单号 {clean_sn} 已绑定到另一笔闲鱼订单（{existing.get('order_id')}），严防一单多发",
                    )

            cur = self.col.find_one({"owner": clean_owner, "channel": clean_ch, "cid": clean_cid}, {"_id": 0}) or {}
            if cur.get("fulfillment_state") in ("shipped", "shipping_xianyu"):
                raise HTTPException(status_code=409, detail="该订单正在或已完成自动发货，不可覆盖绑定")

            fid = str(cur.get("fulfillment_id") or f"pf_{uuid.uuid4().hex[:14]}")
            self.col.update_one(
                {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
                {
                    "$set": {
                        "fulfillment_id": fid,
                        "external_item_id": ext_id,
                        "order_id": xianyu_order_id,
                        "peer_nick": str(order_doc.get("peer_nick") or cur.get("peer_nick") or ""),
                        "item_title": str(order_doc.get("item_title") or cur.get("item_title") or ""),
                        "upstream_order_no": clean_sn,
                        "seller_ordered": True,
                        "seller_ordered_at": cur.get("seller_ordered_at") or now,
                        "pdd_order_sn": clean_sn,
                        "fulfillment_state": "waiting_pdd_ship",
                        "pdd_status_prompt": "已绑定，等待后台查单",
                        "pdd_tracking_number": "",
                        "pdd_courier_name": "",
                        "fulfillment_error_code": "",
                        "fulfillment_message": "已绑定拼多多单号，后台每 180 秒静默查单出号自动发货",
                        "next_poll_at": now,
                        "updated_at": now,
                    },
                    "$setOnInsert": {
                        "owner": clean_owner,
                        "channel": clean_ch,
                        "cid": clean_cid,
                        "created_at": now,
                    },
                },
                upsert=True,
            )
            saved = self.col.find_one({"owner": clean_owner, "channel": clean_ch, "cid": clean_cid}, {"_id": 0}) or cur

        self.wake()
        return self._serialize(saved)

    def ignore_order(
        self,
        owner: str,
        *,
        channel: str = "xianyu",
        external_item_id: str,
        cid: str = "",
        xianyu_order_id: str = "",
    ) -> Dict[str, Any]:
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        if not (ext_id and clean_cid):
            raise HTTPException(status_code=400, detail="缺少商品或会话标识")
        now = _now_utc()
        with self._op_lock:
            existing = self.col.find_one({"owner": clean_owner, "channel": clean_ch, "cid": clean_cid}, {"_id": 0})
            if existing and existing.get("fulfillment_state") in ("shipped", "shipping_xianyu"):
                raise HTTPException(status_code=409, detail="该订单正在或已完成自动发货，无需忽略")
            fid = str((existing or {}).get("fulfillment_id") or f"pf_{uuid.uuid4().hex[:14]}")
            self.col.update_one(
                {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
                {
                    "$set": {
                        "fulfillment_id": fid,
                        "external_item_id": ext_id,
                        "order_id": str(xianyu_order_id or (existing or {}).get("order_id") or ""),
                        "fulfillment_state": "ignored",
                        "fulfillment_error_code": "",
                        "fulfillment_message": "已标为无需拼多多代拍",
                        "next_poll_at": None,
                        "updated_at": now,
                    },
                    "$setOnInsert": {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid, "created_at": now},
                },
                upsert=True,
            )
            saved = self.col.find_one({"owner": clean_owner, "channel": clean_ch, "cid": clean_cid}, {"_id": 0}) or {}
        return self._serialize(saved)

    def unbind_order(self, owner: str, fulfillment_id: str) -> Dict[str, Any]:
        clean_owner = str(owner or "").strip()
        clean_fid = str(fulfillment_id or "").strip()
        with self._op_lock:
            existing = self.col.find_one({"owner": clean_owner, "fulfillment_id": clean_fid}, {"_id": 0})
            if existing is None:
                raise HTTPException(status_code=404, detail="未找到该履约记录")
            if existing.get("fulfillment_state") in ("shipped", "shipping_xianyu"):
                raise HTTPException(status_code=409, detail="该订单正在或已完成自动发货，不可解绑")
            back_state = (
                "needs_pdd_order"
                if existing.get("platform") == "pdd" and existing.get("is_paid") and not existing.get("is_refunding")
                else "not_required"
            )
            self.col.update_one(
                {"owner": clean_owner, "fulfillment_id": clean_fid},
                {
                    "$set": {
                        "fulfillment_state": back_state,
                        "pdd_order_sn": "",
                        "pdd_status_prompt": "",
                        "pdd_tracking_number": "",
                        "pdd_courier_name": "",
                        "fulfillment_error_code": "",
                        "fulfillment_message": "已解绑拼多多单号",
                        "next_poll_at": None,
                        "updated_at": _now_utc(),
                    }
                },
            )
        return {"unbound": True, "fulfillment_id": clean_fid}

    def sync_one(self, owner: str, fulfillment_id: str, *, allow_retry_paused: bool = False) -> Dict[str, Any]:
        clean_owner = str(owner or "").strip()
        clean_fid = str(fulfillment_id or "").strip()
        doc = self.col.find_one({"owner": clean_owner, "fulfillment_id": clean_fid}, {"_id": 0})
        if doc is None:
            raise HTTPException(status_code=404, detail="未找到该自动发货绑定记录")
        st = str(doc.get("fulfillment_state") or "")
        if st == "shipped":
            return self._serialize(doc)
        if st == "shipping_xianyu":
            raise HTTPException(status_code=409, detail="正在提交闲鱼发货中，请稍候刷新")
        if st == "paused_error":
            if not allow_retry_paused:
                return self._serialize(doc)
            now = _now_utc()
            self.col.update_one(
                {"owner": clean_owner, "fulfillment_id": clean_fid},
                {
                    "$set": {
                        "fulfillment_state": "waiting_pdd_ship",
                        "fulfillment_error_code": "",
                        "fulfillment_message": "正在重新核查拼多多物流...",
                        "next_poll_at": now,
                        "updated_at": now,
                    }
                },
            )
            doc = self.col.find_one({"owner": clean_owner, "fulfillment_id": clean_fid}, {"_id": 0}) or doc

        self._process_owner_docs(clean_owner, [doc])
        updated = self.col.find_one({"owner": clean_owner, "fulfillment_id": clean_fid}, {"_id": 0}) or doc
        return self._serialize(updated)

    def poll_due_once(self) -> int:
        now = _now_utc()
        waiting = list(self.col.find({"fulfillment_state": "waiting_pdd_ship"}, {"_id": 0}))
        due_by_owner: Dict[str, List[Dict[str, Any]]] = {}
        for doc in waiting:
            next_at = _parse_utc(doc.get("next_poll_at"))
            if next_at is not None and next_at > now:
                continue
            owner = str(doc.get("owner") or "").strip()
            if owner:
                due_by_owner.setdefault(owner, []).append(doc)
        processed = 0
        for owner, docs in due_by_owner.items():
            if self._stop_event.is_set():
                break
            processed += self._process_owner_docs(owner, docs)
        return processed

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_due_once()
            except Exception as exc:
                logger.warning("[拼多多履约监控异常] %s", exc)
            self._wake_event.wait(timeout=15.0)
            self._wake_event.clear()

    def _process_owner_docs(self, owner: str, docs: Sequence[Dict[str, Any]]) -> int:
        if not docs:
            return 0
        order_sns = [str(d.get("pdd_order_sn") or "") for d in docs if d.get("pdd_order_sn")]
        now = _now_utc()
        try:
            logistics_map = self.pdd_buyer_service.client.query_orders_logistics(owner, order_sns, resolve_courier_names=True)
        except PddOfflineError as exc:
            try:
                self.pdd_buyer_service.save_status(
                    owner,
                    PddAccountStatus(bound=True, online=False, error_code=exc.error_code, message=exc.reason, checked_at=_iso_utc(now)),
                )
            except Exception:
                pass
            for d in docs:
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": d["fulfillment_id"], "fulfillment_state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            "fulfillment_state": "paused_error",
                            "fulfillment_error_code": exc.error_code or "ACCOUNT_OFFLINE",
                            "fulfillment_message": exc.reason or "拼多多登录态已失效，请重新交互登录",
                            "last_checked_at": now,
                            "updated_at": now,
                        }
                    },
                )
            return len(docs)
        except Exception as exc:
            next_at = now + timedelta(seconds=self.error_backoff_sec)
            for d in docs:
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": d["fulfillment_id"], "fulfillment_state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            "fulfillment_error_code": "PDD_QUERY_TRANSIENT",
                            "fulfillment_message": f"拼多多查询暂遇异常，稍后自动重试: {exc}",
                            "last_checked_at": now,
                            "next_poll_at": next_at,
                            "poll_count": int(d.get("poll_count") or 0) + 1,
                            "updated_at": now,
                        }
                    },
                )
            return len(docs)

        for doc in docs:
            fid = str(doc.get("fulfillment_id") or "")
            sn = str(doc.get("pdd_order_sn") or "")
            logi: Optional[PddOrderLogistics] = logistics_map.get(sn)
            poll_count = int(doc.get("poll_count") or 0) + 1
            if logi is None or not logi.found:
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": fid, "fulfillment_state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            "pdd_status_prompt": "暂未在拼多多查到该单号",
                            "fulfillment_error_code": "",
                            "fulfillment_message": "暂未查到该单号，将于下一周期自动复核",
                            "poll_count": poll_count,
                            "last_checked_at": now,
                            "next_poll_at": now + timedelta(seconds=self.poll_interval_sec),
                            "updated_at": now,
                        }
                    },
                )
                continue

            base_patch: Dict[str, Any] = {
                "pdd_status_prompt": logi.order_status_prompt or doc.get("pdd_status_prompt") or "",
                "pdd_goods_name": logi.goods_name or doc.get("pdd_goods_name") or "",
                "pdd_spec": logi.spec or doc.get("pdd_spec") or "",
                "pdd_tracking_number": logi.tracking_number or "",
                "pdd_shipping_id": logi.shipping_id or "",
                "pdd_courier_name": logi.courier_name or "",
                "poll_count": poll_count,
                "last_checked_at": now,
                "updated_at": now,
            }
            if logi.is_refund_or_closed:
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": fid, "fulfillment_state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            **base_patch,
                            "fulfillment_state": "paused_error",
                            "fulfillment_error_code": "PDD_ORDER_REFUND_OR_CLOSED",
                            "fulfillment_message": f"拼多多订单异常（{logi.order_status_prompt or '退款/关闭'}），已熔断发货",
                        }
                    },
                )
                continue
            if not (logi.is_shipped and logi.tracking_number):
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": fid, "fulfillment_state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            **base_patch,
                            "fulfillment_error_code": "",
                            "fulfillment_message": logi.order_status_prompt or "拼多多暂未发货，静默监控中",
                            "next_poll_at": now + timedelta(seconds=self.poll_interval_sec),
                        }
                    },
                )
                continue

            with self._op_lock:
                cur = self.col.find_one({"owner": owner, "fulfillment_id": fid}, {"_id": 0})
                if not cur or cur.get("fulfillment_state") != "waiting_pdd_ship":
                    continue
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": fid, "fulfillment_state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            **base_patch,
                            "fulfillment_state": "shipping_xianyu",
                            "fulfillment_error_code": "",
                            "fulfillment_message": f"已取得运单号 {logi.tracking_number}，正在自动提交闲鱼发货...",
                        }
                    },
                )
            self._execute_xianyu_ship(owner, doc, logi)
        return len(docs)

    def _execute_xianyu_ship(self, owner: str, doc: Dict[str, Any], logi: PddOrderLogistics) -> None:
        fid = str(doc.get("fulfillment_id") or "")
        ch = str(doc.get("channel") or "xianyu")
        ext_id = str(doc.get("external_item_id") or "")
        cid = str(doc.get("cid") or "")
        oid = str(doc.get("order_id") or "")

        if not callable(self._ship_order_fn):
            self.col.update_one(
                {"owner": owner, "fulfillment_id": fid, "fulfillment_state": "shipping_xianyu"},
                {
                    "$set": {
                        "fulfillment_state": "paused_error",
                        "fulfillment_error_code": "XIANYU_SHIP_NOT_WIRED",
                        "fulfillment_message": "闲鱼发货通道尚未就绪",
                        "updated_at": _now_utc(),
                    }
                },
            )
            return

        if callable(self._refresh_order_fn):
            fresh = self._refresh_order_fn(owner, ch, ext_id, cid)
            if fresh.get("is_refunding"):
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": fid, "fulfillment_state": "shipping_xianyu"},
                    {
                        "$set": {
                            "fulfillment_state": "paused_error",
                            "fulfillment_error_code": "XIANYU_ORDER_REFUNDING",
                            "fulfillment_message": "闲鱼买家已申请退款，已熔断自动发货",
                            "updated_at": _now_utc(),
                        }
                    },
                )
                return

        try:
            res = self._ship_order_fn(
                owner,
                ch,
                ext_id,
                cid,
                order_id=oid,
                mail_no=logi.tracking_number,
                expected_courier_name=logi.courier_name,
            )
        except Exception as exc:
            res = {"ok": False, "error_code": "XIANYU_SHIP_EXCEPTION", "message": f"闲鱼发货异常: {exc}"}

        done_at = _now_utc()
        if isinstance(res, dict) and res.get("ok"):
            cp_code = str(res.get("cp_code") or "").strip()
            cp_name = str(res.get("cp_name") or logi.courier_name or cp_code).strip()
            msg = str(res.get("message") or f"已自动提交闲鱼发货（{cp_name} {logi.tracking_number}）")
            self.col.update_one(
                {"owner": owner, "fulfillment_id": fid},
                {
                    "$set": {
                        "fulfillment_state": "shipped",
                        "is_shipped": True,
                        "trade_state": "shipped",
                        "status_name": "已发货",
                        "tracking_no": logi.tracking_number,
                        "courier_name": cp_name or logi.courier_name,
                        "pdd_courier_name": logi.courier_name or cp_name,
                        "xianyu_cp_code": cp_code,
                        "xianyu_cp_name": cp_name,
                        "fulfillment_error_code": "",
                        "fulfillment_message": msg,
                        "shipped_at": done_at,
                        "updated_at": done_at,
                    }
                },
            )
            if callable(self._append_log_fn):
                self._append_log_fn({
                    "owner": owner,
                    "channel": ch,
                    "kind": "ship",
                    "external_item_id": ext_id,
                    "listing_id": str(doc.get("listing_id") or ""),
                    "cid": cid,
                    "order_id": oid,
                    "outcome": "success",
                    "reason": msg,
                    "detail": {"tracking_no": logi.tracking_number, "courier": cp_name},
                })
        else:
            err_code = str((res or {}).get("error_code") or "XIANYU_SHIP_FAILED").strip()
            err_msg = str((res or {}).get("message") or "闲鱼自动发货未成功，请人工核对").strip()
            self.col.update_one(
                {"owner": owner, "fulfillment_id": fid},
                {
                    "$set": {
                        "fulfillment_state": "paused_error",
                        "fulfillment_error_code": err_code,
                        "fulfillment_message": err_msg,
                        "updated_at": done_at,
                    }
                },
            )
            if callable(self._append_log_fn):
                self._append_log_fn({
                    "owner": owner,
                    "channel": ch,
                    "kind": "ship",
                    "external_item_id": ext_id,
                    "listing_id": str(doc.get("listing_id") or ""),
                    "cid": cid,
                    "order_id": oid,
                    "outcome": "failed",
                    "reason": err_msg,
                    "detail": {"error_code": err_code, "tracking_no": logi.tracking_number},
                })
