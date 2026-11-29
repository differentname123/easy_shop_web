# -*- coding: utf-8 -*-
"""拼多多采购单绑定与闲鱼自动发货协调服务（高内聚、零闲鱼模块硬依赖）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence
import uuid

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from .contracts import PddAccountStatus, PddOfflineError, PddOrderLogistics, normalize_pdd_order_sn

logger = logging.getLogger("xianyu_workbench.pdd_buyer.fulfillment")

_DEFAULT_POLL_INTERVAL_SEC = 180.0
_DEFAULT_ERROR_BACKOFF_SEC = 300.0
_ACTIVE_PDD_STATES = ("waiting_pdd_ship", "shipping_xianyu", "shipped")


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
    """
    管理「闲鱼订单 ↔ 拼多多订单号」绑定、无头静默查单号、触发闲鱼线下发货的全闭环服务。
    只通过注入回调与销售渠道通信，保持 `pdd_buyer` 整包可插拔、低耦合。
    """

    COLLECTION_NAME = "xy_pdd_fulfillments"

    def __init__(
        self,
        db: Any,
        pdd_buyer_service: Any,
        *,
        get_conv_context_fn: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
        ship_order_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        auto_start: bool = True,
        poll_interval_sec: float = _DEFAULT_POLL_INTERVAL_SEC,
        error_backoff_sec: float = _DEFAULT_ERROR_BACKOFF_SEC,
    ) -> None:
        self.db = db
        self.pdd_buyer_service = pdd_buyer_service
        self._get_conv_context_fn = get_conv_context_fn
        self._ship_order_fn = ship_order_fn
        self.auto_start = bool(auto_start)
        self.poll_interval_sec = max(5.0, float(poll_interval_sec or _DEFAULT_POLL_INTERVAL_SEC))
        self.error_backoff_sec = max(10.0, float(error_backoff_sec or _DEFAULT_ERROR_BACKOFF_SEC))

        self._indexes_ready = False
        self._op_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def col(self):
        return self.db.get_collection(self.COLLECTION_NAME)

    def set_channel_hooks(
        self,
        *,
        get_conv_context_fn: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
        ship_order_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self._get_conv_context_fn = get_conv_context_fn
        self._ship_order_fn = ship_order_fn

    def ensure_indexes(self) -> None:
        if self._indexes_ready or self.db is None:
            return
        try:
            self.col.create_index([("owner", 1), ("fulfillment_id", 1)], unique=True)
            self.col.create_index([("owner", 1), ("channel", 1), ("xianyu_order_id", 1)], unique=True)
            self.col.create_index([("state", 1), ("updated_at", -1)])
            self._indexes_ready = True
        except Exception:
            pass

    @staticmethod
    def _serialize(doc: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "fulfillment_id": str(doc.get("fulfillment_id") or ""),
            "channel": str(doc.get("channel") or "xianyu"),
            "external_item_id": str(doc.get("external_item_id") or ""),
            "cid": str(doc.get("cid") or ""),
            "peer_nick": str(doc.get("peer_nick") or ""),
            "item_title": str(doc.get("item_title") or ""),
            "xianyu_order_id": str(doc.get("xianyu_order_id") or ""),
            "pdd_order_sn": str(doc.get("pdd_order_sn") or ""),
            "state": str(doc.get("state") or "waiting_pdd_ship"),
            "pdd_status_prompt": str(doc.get("pdd_status_prompt") or ""),
            "pdd_goods_name": str(doc.get("pdd_goods_name") or ""),
            "pdd_spec": str(doc.get("pdd_spec") or ""),
            "pdd_tracking_number": str(doc.get("pdd_tracking_number") or ""),
            "pdd_shipping_id": str(doc.get("pdd_shipping_id") or ""),
            "pdd_courier_name": str(doc.get("pdd_courier_name") or ""),
            "xianyu_cp_code": str(doc.get("xianyu_cp_code") or ""),
            "xianyu_cp_name": str(doc.get("xianyu_cp_name") or ""),
            "last_error_code": str(doc.get("last_error_code") or ""),
            "last_message": str(doc.get("last_message") or ""),
            "poll_count": int(doc.get("poll_count") or 0),
            "last_checked_at": _iso_utc(doc.get("last_checked_at")),
            "next_poll_at": _iso_utc(doc.get("next_poll_at")),
            "shipped_at": _iso_utc(doc.get("shipped_at")),
            "created_at": _iso_utc(doc.get("created_at")),
            "updated_at": _iso_utc(doc.get("updated_at")),
        }

    def start(self) -> None:
        self.ensure_indexes()
        self.recover_stale_shipping()
        if not self.auto_start:
            return
        with self._op_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            t = threading.Thread(
                target=self._poll_loop,
                name="pdd-fulfillment-monitor",
                daemon=True,
            )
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
        """重启恢复：若服务崩溃时正处于 `shipping_xianyu`，保守暂停待人工复核后重试。"""
        self.ensure_indexes()
        now = _now_utc()
        res = self.col.update_many(
            {"state": "shipping_xianyu"},
            {
                "$set": {
                    "state": "paused_error",
                    "last_error_code": "RESTART_INTERRUPTED",
                    "last_message": "服务重启前正在提交闲鱼发货，为防重发已暂停，请核对闲鱼订单后点重试",
                    "updated_at": now,
                }
            },
        )
        return int(getattr(res, "modified_count", 0) or 0)

    def resume_pdd_offline_for(self, owner: str) -> int:
        """当用户重新绑定拼多多后，自动恢复此前因拼多多掉线而暂停的监控单。"""
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        if not clean_owner:
            return 0
        now = _now_utc()
        res = self.col.update_many(
            {
                "owner": clean_owner,
                "state": "paused_error",
                "last_error_code": "ACCOUNT_OFFLINE",
            },
            {
                "$set": {
                    "state": "waiting_pdd_ship",
                    "last_error_code": "",
                    "last_message": "拼多多账号已重新在线，已恢复后台静默查单",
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
        state: str = "",
        limit: int = 100,
    ) -> Dict[str, Any]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        query: Dict[str, Any] = {"owner": clean_owner}
        clean_item = str(external_item_id or "").strip()
        if clean_item:
            query["external_item_id"] = clean_item
        clean_state = str(state or "").strip()
        if clean_state and clean_state != "all":
            query["state"] = clean_state

        rows = list(self.col.find(query, {"_id": 0}).sort([("updated_at", -1)]).limit(max(1, min(200, int(limit)))))
        serialized = [self._serialize(r) for r in rows]

        all_owner_rows = list(self.col.find({"owner": clean_owner}, {"_id": 0, "state": 1}))
        summary = {
            "total": len(all_owner_rows),
            "waiting_count": sum(1 for r in all_owner_rows if r.get("state") == "waiting_pdd_ship"),
            "shipping_count": sum(1 for r in all_owner_rows if r.get("state") == "shipping_xianyu"),
            "shipped_count": sum(1 for r in all_owner_rows if r.get("state") == "shipped"),
            "paused_count": sum(1 for r in all_owner_rows if r.get("state") == "paused_error"),
            "ignored_count": sum(1 for r in all_owner_rows if r.get("state") == "ignored"),
        }
        return {"fulfillments": serialized, "summary": summary}

    def bind_order(
        self,
        owner: str,
        *,
        channel: str = "xianyu",
        external_item_id: str,
        cid: str,
        pdd_order_sn: str,
    ) -> Dict[str, Any]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        clean_sn = normalize_pdd_order_sn(pdd_order_sn)
        if not clean_sn:
            raise HTTPException(
                status_code=400,
                detail="拼多多订单号格式不正确，应为类似 261129-060869906781111",
            )
        if not (ext_id and clean_cid):
            raise HTTPException(status_code=400, detail="缺少闲鱼商品或买家会话标识")

        pdd_status = self.pdd_buyer_service.get_account_status(clean_owner)
        if not pdd_status.get("bound"):
            raise HTTPException(status_code=409, detail="请先在「我的 → 采购账号（拼多多网页版）」绑定拼多多账号")

        if not callable(self._get_conv_context_fn):
            raise HTTPException(status_code=503, detail="闲鱼会话服务尚未就绪")
        ctx = self._get_conv_context_fn(clean_owner, clean_ch, ext_id, clean_cid, refresh=True)
        if not ctx:
            raise HTTPException(status_code=404, detail="未找到对应的闲鱼买家会话")
        ti = ctx.get("trade_info") if isinstance(ctx.get("trade_info"), dict) else {}
        xianyu_order_id = str(ti.get("order_id") or "").strip()
        if not (ti.get("verified") and ti.get("has_order") and xianyu_order_id):
            raise HTTPException(status_code=409, detail="当前买家尚未生成有效闲鱼订单，暂不可绑定拼多多发货")
        if ti.get("is_refunding"):
            raise HTTPException(status_code=409, detail="该闲鱼订单正在退款/售后中，禁止绑定自动发货")
        if ti.get("is_closed"):
            raise HTTPException(status_code=409, detail="该闲鱼订单已关闭，不可绑定自动发货")
        if ti.get("is_shipped"):
            raise HTTPException(status_code=409, detail="该闲鱼订单已发货，无需再绑定")
        if not ti.get("is_paid"):
            raise HTTPException(status_code=409, detail="买家尚未完成付款，请等待付款后再绑定拼多多单号")

        now = _now_utc()
        with self._op_lock:
            conflict_pdd = self.col.find_one(
                {
                    "owner": clean_owner,
                    "pdd_order_sn": clean_sn,
                    "state": {"$in": list(_ACTIVE_PDD_STATES)},
                },
                {"_id": 0},
            )
            if conflict_pdd and (
                conflict_pdd.get("channel") != clean_ch
                or str(conflict_pdd.get("xianyu_order_id") or "") != xianyu_order_id
            ):
                raise HTTPException(
                    status_code=409,
                    detail=f"拼多多订单号 {clean_sn} 已绑定到另一笔闲鱼订单（{conflict_pdd.get('xianyu_order_id')}），严防一单多发",
                )

            existing = self.col.find_one(
                {
                    "owner": clean_owner,
                    "channel": clean_ch,
                    "xianyu_order_id": xianyu_order_id,
                },
                {"_id": 0},
            )
            if existing and existing.get("state") in ("shipped", "shipping_xianyu"):
                raise HTTPException(status_code=409, detail="该闲鱼订单已完成或正在执行自动发货，不可覆盖绑定")

            fid = str((existing or {}).get("fulfillment_id") or f"pf_{uuid.uuid4().hex[:14]}")
            doc = {
                "fulfillment_id": fid,
                "owner": clean_owner,
                "channel": clean_ch,
                "external_item_id": ext_id,
                "cid": clean_cid,
                "peer_nick": str(ctx.get("peer_nick") or ""),
                "item_title": str(ctx.get("item_title") or ""),
                "xianyu_order_id": xianyu_order_id,
                "pdd_order_sn": clean_sn,
                "state": "waiting_pdd_ship",
                "pdd_status_prompt": "已绑定，等待首次后台无头查单",
                "pdd_goods_name": "",
                "pdd_spec": "",
                "pdd_tracking_number": "",
                "pdd_shipping_id": "",
                "pdd_courier_name": "",
                "xianyu_cp_code": "",
                "xianyu_cp_name": "",
                "last_error_code": "",
                "last_message": "已绑定拼多多单号，后台将低频无头监控出单号后自动闲鱼发货",
                "poll_count": int((existing or {}).get("poll_count") or 0),
                "last_checked_at": (existing or {}).get("last_checked_at"),
                "next_poll_at": now,
                "shipped_at": None,
                "created_at": (existing or {}).get("created_at") or now,
                "updated_at": now,
            }
            try:
                self.col.update_one(
                    {"owner": clean_owner, "channel": clean_ch, "xianyu_order_id": xianyu_order_id},
                    {"$set": doc},
                    upsert=True,
                )
            except DuplicateKeyError as exc:
                raise HTTPException(status_code=409, detail="存在并发重复绑定，请刷新重试") from exc

        self.wake()
        return self._serialize(doc)

    def ignore_order(
        self,
        owner: str,
        *,
        channel: str = "xianyu",
        external_item_id: str,
        cid: str = "",
        xianyu_order_id: str = "",
    ) -> Dict[str, Any]:
        """将某笔订单或商品标记为『无需拼多多代拍/已手动处理』，不再出现在待代拍强提醒队列。"""
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_cid = str(cid or "").strip()
        explicit_oid = str(xianyu_order_id or "").strip()
        if not ext_id:
            raise HTTPException(status_code=400, detail="缺少渠道商品 ID")

        ctx: Optional[Dict[str, Any]] = None
        if clean_cid and callable(self._get_conv_context_fn):
            try:
                ctx = self._get_conv_context_fn(clean_owner, clean_ch, ext_id, clean_cid, refresh=False)
            except Exception:
                ctx = None

        ti = ctx.get("trade_info") if isinstance(ctx, dict) and isinstance(ctx.get("trade_info"), dict) else {}
        resolved_oid = explicit_oid or str(ti.get("order_id") or "").strip()
        # 无真实订单号时使用非冲突隔离键，避免同一店铺多件忽略商品触发 (owner, channel, xianyu_order_id) 唯一索引冲突
        storage_oid = resolved_oid or (
            f"__ignored_cid__:{ext_id}:{clean_cid}" if clean_cid else f"__ignored_item__:{ext_id}"
        )

        now = _now_utc()
        with self._op_lock:
            existing = self.col.find_one(
                {
                    "owner": clean_owner,
                    "channel": clean_ch,
                    "xianyu_order_id": storage_oid,
                },
                {"_id": 0},
            )
            if existing and existing.get("state") in ("shipped", "shipping_xianyu"):
                raise HTTPException(status_code=409, detail="该订单正在或已完成自动发货，无需忽略")

            fid = str((existing or {}).get("fulfillment_id") or f"pf_{uuid.uuid4().hex[:14]}")
            doc = {
                "fulfillment_id": fid,
                "owner": clean_owner,
                "channel": clean_ch,
                "external_item_id": ext_id,
                "cid": clean_cid or str((existing or {}).get("cid") or ""),
                "peer_nick": str((ctx or {}).get("peer_nick") or (existing or {}).get("peer_nick") or ""),
                "item_title": str((ctx or {}).get("item_title") or (existing or {}).get("item_title") or ""),
                "xianyu_order_id": storage_oid,
                "pdd_order_sn": str((existing or {}).get("pdd_order_sn") or ""),
                "state": "ignored",
                "pdd_status_prompt": "无需拼多多代拍（已忽略）",
                "pdd_goods_name": str((existing or {}).get("pdd_goods_name") or ""),
                "pdd_spec": str((existing or {}).get("pdd_spec") or ""),
                "pdd_tracking_number": str((existing or {}).get("pdd_tracking_number") or ""),
                "pdd_shipping_id": str((existing or {}).get("pdd_shipping_id") or ""),
                "pdd_courier_name": str((existing or {}).get("pdd_courier_name") or ""),
                "xianyu_cp_code": str((existing or {}).get("xianyu_cp_code") or ""),
                "xianyu_cp_name": str((existing or {}).get("xianyu_cp_name") or ""),
                "last_error_code": "",
                "last_message": "已设为无需拼多多代拍，不再弹出绑单提醒（可在买家对话内恢复）",
                "poll_count": int((existing or {}).get("poll_count") or 0),
                "last_checked_at": (existing or {}).get("last_checked_at"),
                "next_poll_at": None,
                "shipped_at": None,
                "created_at": (existing or {}).get("created_at") or now,
                "updated_at": now,
            }
            try:
                self.col.update_one(
                    {"owner": clean_owner, "channel": clean_ch, "xianyu_order_id": storage_oid},
                    {"$set": doc},
                    upsert=True,
                )
            except DuplicateKeyError as exc:
                raise HTTPException(status_code=409, detail="存在并发更新，请刷新重试") from exc

        return self._serialize(doc)

    def unbind_order(self, owner: str, fulfillment_id: str) -> Dict[str, Any]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_fid = str(fulfillment_id or "").strip()
        with self._op_lock:
            existing = self.col.find_one({"owner": clean_owner, "fulfillment_id": clean_fid}, {"_id": 0})
            if existing is None:
                raise HTTPException(status_code=404, detail="未找到该绑定记录")
            if existing.get("state") in ("shipped", "shipping_xianyu"):
                raise HTTPException(status_code=409, detail="该订单正在或已完成自动发货，不可解绑")
            self.col.delete_many({"owner": clean_owner, "fulfillment_id": clean_fid})
        return {"unbound": True, "fulfillment_id": clean_fid}

    def sync_one(self, owner: str, fulfillment_id: str, *, allow_retry_paused: bool = False) -> Dict[str, Any]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_fid = str(fulfillment_id or "").strip()
        doc = self.col.find_one({"owner": clean_owner, "fulfillment_id": clean_fid}, {"_id": 0})
        if doc is None:
            raise HTTPException(status_code=404, detail="未找到该自动发货绑定记录")
        if doc.get("state") == "shipped":
            return self._serialize(doc)
        if doc.get("state") == "shipping_xianyu":
            raise HTTPException(status_code=409, detail="正在提交闲鱼发货中，请稍候刷新")
        if doc.get("state") == "paused_error":
            if not allow_retry_paused:
                return self._serialize(doc)
            now = _now_utc()
            self.col.update_one(
                {"owner": clean_owner, "fulfillment_id": clean_fid},
                {
                    "$set": {
                        "state": "waiting_pdd_ship",
                        "last_error_code": "",
                        "last_message": "正在重新核查拼多多物流...",
                        "next_poll_at": now,
                        "updated_at": now,
                    }
                },
            )
            doc = self.col.find_one({"owner": clean_owner, "fulfillment_id": clean_fid}, {"_id": 0})
            assert doc is not None

        self._process_owner_docs(clean_owner, [doc])
        updated = self.col.find_one({"owner": clean_owner, "fulfillment_id": clean_fid}, {"_id": 0})
        return self._serialize(updated or doc)

    def poll_due_once(self) -> int:
        """执行一轮到期绑定单的无头监控与发货尝试，返回处理记录数。"""
        self.ensure_indexes()
        now = _now_utc()
        waiting = list(self.col.find({"state": "waiting_pdd_ship"}, {"_id": 0}))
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
            logistics_map = self.pdd_buyer_service.client.query_orders_logistics(
                owner,
                order_sns,
                resolve_courier_names=True,
            )
        except PddOfflineError as exc:
            try:
                self.pdd_buyer_service.save_status(
                    owner,
                    PddAccountStatus(
                        bound=True,
                        online=False,
                        error_code=exc.error_code,
                        message=exc.reason,
                        checked_at=_iso_utc(now),
                    ),
                )
            except Exception:
                pass
            for d in docs:
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": d["fulfillment_id"], "state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            "state": "paused_error",
                            "last_error_code": exc.error_code or "ACCOUNT_OFFLINE",
                            "last_message": exc.reason or "拼多多登录态已失效，请重新交互扫码绑定",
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
                    {"owner": owner, "fulfillment_id": d["fulfillment_id"], "state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            "last_error_code": "PDD_QUERY_TRANSIENT",
                            "last_message": f"拼多多查询暂遇异常，稍后自动重试: {exc}",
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
                    {"owner": owner, "fulfillment_id": fid, "state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            "pdd_status_prompt": "暂未在待处理列表查到该单号",
                            "last_error_code": "",
                            "last_message": "暂未在拼多多查到该单号，将于下一周期自动复核（请核对单号是否输错）",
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
                    {"owner": owner, "fulfillment_id": fid, "state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            **base_patch,
                            "state": "paused_error",
                            "last_error_code": "PDD_ORDER_REFUND_OR_CLOSED",
                            "last_message": f"拼多多订单异常（{logi.order_status_prompt or '退款/关闭'}），已熔断自动发货",
                        }
                    },
                )
                continue

            if not (logi.is_shipped and logi.tracking_number):
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": fid, "state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            **base_patch,
                            "last_error_code": "",
                            "last_message": logi.order_status_prompt or "拼多多暂未发货，继续静默监控中",
                            "next_poll_at": now + timedelta(seconds=self.poll_interval_sec),
                        }
                    },
                )
                continue

            # 已拿到拼多多运单号：原子切换为 shipping_xianyu 后调用闲鱼发货
            with self._op_lock:
                cur_doc = self.col.find_one({"owner": owner, "fulfillment_id": fid}, {"_id": 0})
                if not cur_doc or cur_doc.get("state") != "waiting_pdd_ship":
                    continue
                self.col.update_one(
                    {"owner": owner, "fulfillment_id": fid, "state": "waiting_pdd_ship"},
                    {
                        "$set": {
                            **base_patch,
                            "state": "shipping_xianyu",
                            "last_error_code": "",
                            "last_message": f"已取得运单号 {logi.tracking_number}，正在自动提交闲鱼发货...",
                        }
                    },
                )

            self._execute_xianyu_ship(owner, doc, logi)

        return len(docs)

    def _execute_xianyu_ship(self, owner: str, doc: Dict[str, Any], logi: PddOrderLogistics) -> None:
        fid = str(doc.get("fulfillment_id") or "")
        now = _now_utc()
        if not callable(self._ship_order_fn):
            self.col.update_one(
                {"owner": owner, "fulfillment_id": fid, "state": "shipping_xianyu"},
                {
                    "$set": {
                        "state": "paused_error",
                        "last_error_code": "XIANYU_SHIP_NOT_WIRED",
                        "last_message": "闲鱼发货执行通道尚未就绪",
                        "updated_at": now,
                    }
                },
            )
            return

        try:
            res = self._ship_order_fn(
                owner,
                str(doc.get("channel") or "xianyu"),
                str(doc.get("external_item_id") or ""),
                str(doc.get("cid") or ""),
                order_id=str(doc.get("xianyu_order_id") or ""),
                mail_no=logi.tracking_number,
                expected_courier_name=logi.courier_name,
            )
        except Exception as exc:
            res = {"ok": False, "error_code": "XIANYU_SHIP_EXCEPTION", "message": f"闲鱼发货异常: {exc}"}

        done_at = _now_utc()
        if isinstance(res, dict) and res.get("ok"):
            cp_code = str(res.get("cp_code") or "").strip()
            cp_name = str(res.get("cp_name") or logi.courier_name or cp_code).strip()
            self.col.update_one(
                {"owner": owner, "fulfillment_id": fid},
                {
                    "$set": {
                        "state": "shipped",
                        "pdd_courier_name": logi.courier_name or cp_name,
                        "xianyu_cp_code": cp_code,
                        "xianyu_cp_name": cp_name,
                        "last_error_code": "",
                        "last_message": str(res.get("message") or f"已自动提交闲鱼发货（{cp_name} {logi.tracking_number}）"),
                        "shipped_at": done_at,
                        "updated_at": done_at,
                    }
                },
            )
        else:
            err_code = str((res or {}).get("error_code") or "XIANYU_SHIP_FAILED").strip()
            err_msg = str((res or {}).get("message") or "闲鱼自动发货未成功，请人工核对").strip()
            self.col.update_one(
                {"owner": owner, "fulfillment_id": fid},
                {
                    "$set": {
                        "state": "paused_error",
                        "last_error_code": err_code,
                        "last_message": err_msg,
                        "updated_at": done_at,
                    }
                },
            )
