# -*- coding: utf-8 -*-
"""拼多多网页版买家账号服务与独立 FastAPI 路由（可整包插拔，零侵入闲鱼主业务）。"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from .client import PddBuyerClient
from .contracts import PddAccountStatus
from .fulfillment import PddFulfillmentService


class PddClickRequest(BaseModel):
    rx: float = Field(..., ge=0.0, le=1.0)
    ry: float = Field(..., ge=0.0, le=1.0)


class PddInputRequest(BaseModel):
    text: str = Field(..., max_length=120)
    clear_first: bool = False


class PddCancelRequest(BaseModel):
    session_id: Optional[str] = Field(None, max_length=64)


class PddFulfillmentBindRequest(BaseModel):
    channel: str = Field("xianyu", max_length=32)
    external_item_id: str = Field(..., min_length=1, max_length=64)
    cid: str = Field(..., min_length=1, max_length=128)
    pdd_order_sn: str = Field(..., min_length=6, max_length=64)


class PddFulfillmentIgnoreRequest(BaseModel):
    channel: str = Field("xianyu", max_length=32)
    external_item_id: str = Field(..., min_length=1, max_length=64)
    cid: str = Field("", max_length=128)
    xianyu_order_id: str = Field("", max_length=64)


def _iso_utc(val: Any) -> str:
    if isinstance(val, datetime):
        dt = val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    return str(val or "")


class PddBuyerService:
    """高内聚账号绑定协调器，仅读写独立集合 xy_pdd_accounts。"""

    COLLECTION_NAME = "xy_pdd_accounts"

    def __init__(
        self,
        db: Any,
        profiles_root: Path,
        *,
        client: Optional[PddBuyerClient] = None,
    ) -> None:
        self.db = db
        self._indexes_ready = False
        self._on_bound_callbacks: list[Callable[[str], Any]] = []
        self.client = client if client is not None else PddBuyerClient(
            profiles_root,
            on_account_bound=self._on_client_bound,
        )
        if getattr(self.client, "_on_account_bound", None) is None:
            self.client._on_account_bound = self._on_client_bound

    def add_on_bound_listener(self, fn: Callable[[str], Any]) -> None:
        if callable(fn) and fn not in self._on_bound_callbacks:
            self._on_bound_callbacks.append(fn)

    @property
    def col(self):
        return self.db.get_collection(self.COLLECTION_NAME)

    def ensure_indexes(self) -> None:
        if self._indexes_ready or self.db is None:
            return
        try:
            self.col.create_index([("owner", 1)], unique=True)
            self._indexes_ready = True
        except Exception:
            pass

    def _on_client_bound(self, owner: str, account_id: str, nickname: str) -> None:
        self.save_status(
            owner,
            PddAccountStatus(
                bound=True,
                online=True,
                account_id=str(account_id or "").strip(),
                nickname=str(nickname or "").strip(),
                auth_method="remote_interactive",
                error_code="",
                message=f"拼多多账号已绑定（{nickname or account_id or '已登录'}）",
                checked_at=_iso_utc(datetime.now(timezone.utc)),
            ),
        )
        for cb in list(self._on_bound_callbacks):
            try:
                cb(owner)
            except Exception:
                pass

    def save_status(self, owner: str, status: PddAccountStatus) -> Dict[str, Any]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        now = datetime.now(timezone.utc)
        doc = {
            "owner": clean_owner,
            "bound": bool(status.bound),
            "online": bool(status.online),
            "account_id": str(status.account_id or "").strip(),
            "nickname": str(status.nickname or "").strip(),
            "auth_method": str(status.auth_method or "").strip(),
            "error_code": str(status.error_code or "").strip(),
            "message": str(status.message or "").strip(),
            "checked_at": status.checked_at or _iso_utc(now),
            "updated_at": now,
        }
        self.col.update_one({"owner": clean_owner}, {"$set": doc}, upsert=True)
        return self._serialize(doc)

    @staticmethod
    def _serialize(doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not isinstance(doc, dict) or not doc.get("bound"):
            return PddAccountStatus(
                bound=False,
                online=False,
                message="尚未绑定拼多多网页版账号",
                checked_at=_iso_utc((doc or {}).get("checked_at")),
            ).to_dict()
        return PddAccountStatus(
            bound=bool(doc.get("bound")),
            online=bool(doc.get("online")),
            account_id=str(doc.get("account_id") or ""),
            nickname=str(doc.get("nickname") or ""),
            auth_method=str(doc.get("auth_method") or ""),
            error_code=str(doc.get("error_code") or ""),
            message=str(doc.get("message") or ""),
            checked_at=_iso_utc(doc.get("checked_at")),
        ).to_dict()

    def get_account_status(self, owner: str) -> Dict[str, Any]:
        self.ensure_indexes()
        doc = self.col.find_one({"owner": str(owner or "").strip()}, {"_id": 0})
        return self._serialize(doc)

    def check_account_status(self, owner: str) -> Dict[str, Any]:
        existing = self.get_account_status(owner)
        st = self.client.check_status(owner)
        if not st.bound:
            merged = PddAccountStatus(
                bound=False,
                online=False,
                error_code=st.error_code,
                message=st.message,
                checked_at=st.checked_at,
            )
            return self.save_status(owner, merged)
        merged = PddAccountStatus(
            bound=True,
            online=st.online,
            account_id=st.account_id or str(existing.get("account_id") or ""),
            nickname=st.nickname or str(existing.get("nickname") or ""),
            auth_method=st.auth_method or str(existing.get("auth_method") or "remote_interactive"),
            error_code=st.error_code,
            message=st.message,
            checked_at=st.checked_at,
        )
        return self.save_status(owner, merged)

    def start_login(self, owner: str) -> Dict[str, Any]:
        try:
            snap = self.client.start_interactive_login(owner)
        except RuntimeError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return snap.to_dict()

    def get_login_status(self, owner: str, session_id: str) -> Dict[str, Any]:
        snap = self.client.get_login_status(owner, session_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="拼多多登录会话不存在或已清理")
        return snap.to_dict()

    def get_login_screenshot(self, owner: str, session_id: str) -> bytes:
        snap = self.client.get_login_status(owner, session_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="拼多多登录会话不存在")
        raw = self.client.get_login_screenshot(owner, session_id)
        if not raw:
            raise HTTPException(status_code=404, detail="登录画面尚未就绪")
        return raw

    def click_login(self, owner: str, session_id: str, *, rx: float, ry: float) -> Dict[str, Any]:
        res = self.client.click_login_page(owner, session_id, rx=rx, ry=ry)
        if res is None:
            raise HTTPException(status_code=404, detail="拼多多登录会话不存在")
        snap = res.get("snapshot")
        return {
            "ok": bool(res.get("ok")),
            "message": str(res.get("message") or ""),
            "snapshot": snap.to_dict() if hasattr(snap, "to_dict") else snap,
        }

    def input_login(self, owner: str, session_id: str, *, text: str, clear_first: bool = False) -> Dict[str, Any]:
        res = self.client.input_login_text(owner, session_id, text=text, clear_first=clear_first)
        if res is None:
            raise HTTPException(status_code=404, detail="拼多多登录会话不存在")
        snap = res.get("snapshot")
        return {
            "ok": bool(res.get("ok")),
            "message": str(res.get("message") or ""),
            "snapshot": snap.to_dict() if hasattr(snap, "to_dict") else snap,
        }

    def refresh_login(self, owner: str, session_id: str) -> Dict[str, Any]:
        res = self.client.refresh_login_screenshot(owner, session_id)
        if res is None:
            raise HTTPException(status_code=404, detail="拼多多登录会话不存在")
        snap = res.get("snapshot")
        return {
            "ok": bool(res.get("ok")),
            "message": str(res.get("message") or ""),
            "snapshot": snap.to_dict() if hasattr(snap, "to_dict") else snap,
        }

    def finish_login(self, owner: str, session_id: str) -> Dict[str, Any]:
        res = self.client.finish_interactive_login(owner, session_id)
        if res is None:
            raise HTTPException(status_code=404, detail="拼多多登录会话不存在")
        snap = res.get("snapshot")
        snap_dict = snap.to_dict() if hasattr(snap, "to_dict") else snap
        if res.get("ok") and isinstance(snap_dict, dict) and snap_dict.get("state") == "success":
            self._on_client_bound(
                owner,
                str(snap_dict.get("account_id") or ""),
                str(snap_dict.get("nickname") or ""),
            )
        return {
            "ok": bool(res.get("ok")),
            "message": str(res.get("message") or ""),
            "snapshot": snap_dict,
            "account": self.get_account_status(owner),
        }

    def cancel_login(self, owner: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        return {"cancelled": bool(self.client.cancel_login(owner, session_id))}

    def logout_account(self, owner: str) -> Dict[str, Any]:
        self.client.clear_profile(owner)
        return self.save_status(
            owner,
            PddAccountStatus(
                bound=False,
                online=False,
                error_code="",
                message="已解除拼多多网页版绑定",
                checked_at=_iso_utc(datetime.now(timezone.utc)),
            ),
        )

    def shutdown(self) -> None:
        self.client.shutdown()


def create_pdd_buyer_router(
    get_service: Callable[[], PddBuyerService],
    require_owner: Callable[[Request], str],
    get_fulfillment_service: Optional[Callable[[], PddFulfillmentService]] = None,
) -> APIRouter:
    """构建完全独立的拼多多网页版账号绑定路由。"""
    router = APIRouter(prefix="/api/pdd-buyer", tags=["pdd-buyer"])

    @router.get("/status")
    def get_pdd_status(request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": get_service().get_account_status(owner)}

    @router.post("/status/check")
    def check_pdd_status(request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": get_service().check_account_status(owner)}

    @router.post("/logout")
    def logout_pdd(request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": get_service().logout_account(owner)}

    @router.post("/login/start")
    def start_pdd_login(request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": get_service().start_login(owner)}

    @router.get("/login/{session_id}/status")
    def get_pdd_login_status(session_id: str, request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": get_service().get_login_status(owner, session_id)}

    @router.get("/login/{session_id}/screenshot")
    def get_pdd_login_screenshot(session_id: str, request: Request):
        owner = require_owner(request)
        jpg = get_service().get_login_screenshot(owner, session_id)
        return Response(
            content=jpg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @router.post("/login/{session_id}/click")
    def click_pdd_login(session_id: str, req: PddClickRequest, request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": get_service().click_login(owner, session_id, rx=req.rx, ry=req.ry)}

    @router.post("/login/{session_id}/input")
    def input_pdd_login(session_id: str, req: PddInputRequest, request: Request):
        owner = require_owner(request)
        return {
            "status": "success",
            "data": get_service().input_login(owner, session_id, text=req.text, clear_first=req.clear_first),
        }

    @router.post("/login/{session_id}/refresh")
    def refresh_pdd_login(session_id: str, request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": get_service().refresh_login(owner, session_id)}

    @router.post("/login/{session_id}/finish")
    def finish_pdd_login(session_id: str, request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": get_service().finish_login(owner, session_id)}

    @router.post("/login/cancel")
    def cancel_pdd_login(request: Request, req: Optional[PddCancelRequest] = None):
        owner = require_owner(request)
        sid = req.session_id if req else None
        return {"status": "success", "data": get_service().cancel_login(owner, sid)}

    def _fsvc() -> PddFulfillmentService:
        if not callable(get_fulfillment_service):
            raise HTTPException(status_code=503, detail="拼多多自动发货服务未启用")
        return get_fulfillment_service()

    @router.get("/fulfillments")
    def list_pdd_fulfillments(
        request: Request,
        external_item_id: str = Query("", max_length=64),
        state: str = Query(
            "all",
            pattern="^(all|needs_pdd_order|waiting_pdd_ship|shipping_xianyu|shipped|paused_error|ignored)$",
        ),
    ):
        owner = require_owner(request)
        return {
            "status": "success",
            "data": _fsvc().list_fulfillments(owner, external_item_id=external_item_id, state=state),
        }

    @router.post("/fulfillments/bind")
    def bind_pdd_fulfillment(req: PddFulfillmentBindRequest, request: Request):
        owner = require_owner(request)
        rec = _fsvc().bind_order(
            owner,
            channel=req.channel,
            external_item_id=req.external_item_id,
            cid=req.cid,
            pdd_order_sn=req.pdd_order_sn,
        )
        return {"status": "success", "data": rec}

    @router.post("/fulfillments/ignore")
    def ignore_pdd_fulfillment(req: PddFulfillmentIgnoreRequest, request: Request):
        owner = require_owner(request)
        rec = _fsvc().ignore_order(
            owner,
            channel=req.channel,
            external_item_id=req.external_item_id,
            cid=req.cid,
            xianyu_order_id=req.xianyu_order_id,
        )
        return {"status": "success", "data": rec}

    @router.post("/fulfillments/{fulfillment_id}/sync")
    def sync_pdd_fulfillment(fulfillment_id: str, request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": _fsvc().sync_one(owner, fulfillment_id, allow_retry_paused=False)}

    @router.post("/fulfillments/{fulfillment_id}/retry")
    def retry_pdd_fulfillment(fulfillment_id: str, request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": _fsvc().sync_one(owner, fulfillment_id, allow_retry_paused=True)}

    @router.delete("/fulfillments/{fulfillment_id}")
    def unbind_pdd_fulfillment(fulfillment_id: str, request: Request):
        owner = require_owner(request)
        return {"status": "success", "data": _fsvc().unbind_order(owner, fulfillment_id)}

    return router
