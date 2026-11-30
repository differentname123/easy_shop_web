# -*- coding: utf-8 -*-
"""闲鱼工作台 V2 FastAPI 应用：单一总览聚合、高内聚事件驱动装配、零全局开关包袱。"""
from __future__ import annotations

from contextlib import asynccontextmanager
import re
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import COOKIE_NAME, require_current_username
from .auto_reply import AutoReplyService
from .bridge import open_mongo_connection
from .channels import ChannelRegistry, build_default_channel_registry
from .config import WORKBENCH_DIR, WorkbenchConfig, load_config
from .copy_templates import DEFAULT_TEMPLATE_ID, DEFAULT_TEMPLATE_IDS, list_copy_templates
from .events import EventBus
from .im_service import ChannelIMService, serialize_conversation
from .order_service import OrderService
from .pdd_buyer import PddBuyerService, PddFulfillmentService, create_pdd_buyer_router
from .repo import WorkbenchRepository, is_order_active, iso_utc
from .service import WorkbenchService
from .shelf_service import ShelfService
from .upstream_guard import UpstreamGuard

STATIC_DIR = WORKBENCH_DIR / "static"
_SCREENSHOT_FILE_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}\.jpg$")
_UPLOAD_FILE_RE = re.compile(r"^upl_[0-9a-f]{16}\.jpg$")
_PUBFAIL_FILE_RE = re.compile(r"^pubfail_\d+_[0-9a-f]{8}\.jpg$")
_DEAL_IMAGE_ID_RE = re.compile(r"^dsi_[0-9a-f]{20}$")


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class BindingUpdateRequest(BaseModel):
    shop_uid: str = Field("", max_length=64)
    shop_phone: str = Field("", max_length=32)


class DismissCandidateRequest(BaseModel):
    platform: str = Field(..., min_length=1, max_length=32)
    product_id: str = Field(..., min_length=1, max_length=128)
    source_origin: str = Field("xianyu_eval", max_length=32)


class DraftCreateRequest(BaseModel):
    platform: str = Field(..., min_length=1, max_length=32)
    product_id: str = Field(..., min_length=1, max_length=128)
    source_origin: str = Field("favorite", max_length=32)
    auto_generate_copy: bool = Field(True)


class ItemUpdateRequest(BaseModel):
    title: Optional[str] = Field(None, max_length=100)
    description: Optional[str] = Field(None, max_length=4000)
    template_id: Optional[str] = Field(None, max_length=32)
    template_ids: Optional[List[str]] = Field(None, max_length=12)
    images: Optional[List[Any]] = None
    price: Optional[float] = None
    status: Optional[str] = Field(None, max_length=32)
    auto_reply_enabled: Optional[bool] = None
    auto_republish_enabled: Optional[bool] = None


class LinkPostRequest(BaseModel):
    listing_id: str = Field("", max_length=64)


class PublishRequest(BaseModel):
    listing_id: str = Field(..., min_length=1, max_length=64)


class DownshelfRequest(BaseModel):
    external_item_id: str = Field(..., min_length=1, max_length=64)


class OrderShipSubmitRequest(BaseModel):
    tracking_no: str = Field("", max_length=128)
    order_note: Optional[str] = Field(None, max_length=500)


class OrderPlacedConfirmRequest(BaseModel):
    ordered: bool = Field(True)
    upstream_order_no: str = Field("", max_length=128)
    order_note: Optional[str] = Field(None, max_length=500)


class OrderNoteUpdateRequest(BaseModel):
    order_note: str = Field("", max_length=500)


class ReconcilePreviewRequest(BaseModel):
    refresh: bool = False
    scan_upstream: bool = True


class ReconcileApplyRequest(BaseModel):
    publish_listing_ids: List[str] = Field(default_factory=list)
    downshelf_item_ids: List[str] = Field(default_factory=list)


class CancelQrRequest(BaseModel):
    session_id: Optional[str] = Field(None, max_length=64)


class ImReconnectRequest(BaseModel):
    force_refresh: bool = False


class ReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=600)


class UploadImageRequest(BaseModel):
    image_base64: str = Field(..., min_length=8)


def create_app(
    config: Optional[WorkbenchConfig] = None,
    *,
    db: Any = None,
    event_bus: Optional[EventBus] = None,
    upstream_guard: Optional[UpstreamGuard] = None,
    service: Optional[WorkbenchService] = None,
    channel_registry: Optional[ChannelRegistry] = None,
    shelf_service: Optional[ShelfService] = None,
    im_service: Optional[ChannelIMService] = None,
    order_service: Optional[OrderService] = None,
    auto_reply_service: Optional[AutoReplyService] = None,
    pdd_buyer_service: Optional[PddBuyerService] = None,
    pdd_fulfillment_service: Optional[PddFulfillmentService] = None,
) -> FastAPI:
    cfg = config or load_config()
    registry = channel_registry or build_default_channel_registry(cfg)
    bus = event_bus or EventBus()
    state: Dict[str, Any] = {
        "repo": None,
        "bus": bus,
        "upstream_guard": upstream_guard,
        "service": service,
        "shelf_service": shelf_service,
        "im_service": im_service,
        "order_service": order_service,
        "auto_reply_service": auto_reply_service,
        "pdd_buyer_service": pdd_buyer_service,
        "pdd_fulfillment_service": pdd_fulfillment_service,
        "close_db": None,
    }

    def _assemble(repo: WorkbenchRepository) -> None:
        state["repo"] = repo
        if state["upstream_guard"] is None:
            state["upstream_guard"] = UpstreamGuard(repo)
        if state["service"] is None:
            state["service"] = WorkbenchService(repo, cfg)
        if state["im_service"] is None:
            state["im_service"] = ChannelIMService(repo, registry, bus)
        if state["order_service"] is None:
            state["order_service"] = OrderService(repo, state["im_service"], bus)
        if state["shelf_service"] is None:
            state["shelf_service"] = ShelfService(repo, registry, state["upstream_guard"], bus)
        if state["auto_reply_service"] is None:
            state["auto_reply_service"] = AutoReplyService(
                repo,
                state["im_service"],
                state["order_service"],
                state["upstream_guard"],
                bus,
            )
        if state["pdd_buyer_service"] is None:
            state["pdd_buyer_service"] = PddBuyerService(repo.db, cfg.data_dir / "pdd_buyer_profiles")
        if state["pdd_fulfillment_service"] is None:
            state["pdd_fulfillment_service"] = PddFulfillmentService(
                repo.db,
                state["pdd_buyer_service"],
                auto_start=False,
            )

        pfs: PddFulfillmentService = state["pdd_fulfillment_service"]
        osvc: OrderService = state["order_service"]
        ims: ChannelIMService = state["im_service"]
        psvc: PddBuyerService = state["pdd_buyer_service"]
        ssvc: ShelfService = state["shelf_service"]

        pfs.set_hooks(
            refresh_order_fn=osvc.refresh_order,
            ship_order_fn=ims.consign_offline_order,
            append_log_fn=repo.append_log,
        )
        psvc.add_on_bound_listener(pfs.resume_pdd_offline_for)
        ssvc.recover_stale_jobs()

    if db is not None:
        repo = WorkbenchRepository(db, site_base_url=cfg.main_site_base_url)
        repo.ensure_indexes()
        _assemble(repo)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if state["repo"] is None:
            mongo_db, close_fn = open_mongo_connection(cfg)
            state["close_db"] = close_fn
            repo = WorkbenchRepository(mongo_db, site_base_url=cfg.main_site_base_url)
            repo.ensure_indexes()
            _assemble(repo)

        try:
            state["im_service"].start_all_bound_accounts()
        except Exception:
            pass
        try:
            yield
        finally:
            for key, call in (
                ("pdd_fulfillment_service", lambda x: x.shutdown()),
                ("auto_reply_service", lambda x: x.shutdown(wait=True)),
                ("order_service", lambda x: x.shutdown(wait=True)),
                ("im_service", lambda x: x.shutdown()),
                ("shelf_service", lambda x: x.shutdown(wait=True)),
                ("service", lambda x: x.shutdown(wait=True)),
                ("pdd_buyer_service", lambda x: x.shutdown()),
            ):
                obj = state.get(key)
                if obj is not None:
                    try:
                        call(obj)
                    except Exception:
                        pass
            try:
                registry.shutdown()
            except Exception:
                pass
            close_fn = state.get("close_db")
            state["close_db"] = None
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    app = FastAPI(title="帮拍选品工作台 V2", lifespan=lifespan)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="workbench_static")

    def _repo() -> WorkbenchRepository:
        r = state.get("repo")
        if r is None:
            raise HTTPException(status_code=503, detail="仓储服务尚未就绪")
        return r

    def _svc() -> WorkbenchService:
        return state["service"]

    def _shelf() -> ShelfService:
        return state["shelf_service"]

    def _im() -> ChannelIMService:
        return state["im_service"]

    def _pdd() -> PddBuyerService:
        return state["pdd_buyer_service"]

    def _pdd_fulfill() -> PddFulfillmentService:
        return state["pdd_fulfillment_service"]

    def _orders() -> OrderService:
        return state["order_service"]

    def _uid(request: Request) -> str:
        return require_current_username(request, cfg.auth_secret)

    app.include_router(create_pdd_buyer_router(_pdd, _uid, get_fulfillment_service=_pdd_fulfill))

    # =========================================================================
    # 一、账号登录与主站收藏绑定
    # =========================================================================
    @app.post("/api/auth/login")
    def login(req: LoginRequest, response: Response):
        data = _svc().authenticate(req.username, req.password)
        response.set_cookie(
            key=COOKIE_NAME,
            value=data["token"],
            max_age=cfg.token_ttl_seconds,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return {"status": "success", "data": data}

    @app.post("/api/auth/logout")
    def logout(response: Response):
        response.delete_cookie(key=COOKIE_NAME, path="/")
        return {"status": "success", "data": {"logged_out": True}}

    @app.get("/api/auth/me")
    def get_me(request: Request):
        return {"status": "success", "data": _svc().get_me(_uid(request))}

    @app.patch("/api/auth/binding")
    def update_binding(req: BindingUpdateRequest, request: Request):
        data = _svc().update_binding(_uid(request), shop_uid=req.shop_uid, shop_phone=req.shop_phone)
        return {"status": "success", "data": data}

    # =========================================================================
    # 二、决策者首页聚合看板（「待办」首页核心接口）
    # =========================================================================
    @app.get("/api/workbench/overview")
    def get_workbench_overview(request: Request, channel: str = Query("xianyu", max_length=32)):
        owner = _uid(request)
        repo = _repo()
        shelf = _shelf()
        channels = shelf.list_channels(owner)
        acct = next((c for c in channels if c["channel"] == channel), channels[0] if channels else {})
        pdd_acct = _pdd().get_account_status(owner)

        posts_res = shelf.list_posts(owner, channel, status="all")
        all_posts = posts_res["items"]
        post_by_id = {p["external_item_id"]: p for p in all_posts}

        alerts = [p for p in all_posts if p["status"] == "online" and p["link_state"] == "linked" and p["upstream_alert"]]
        republish_alerts = [
            p for p in all_posts if p["status"] == "sold" and p["republish_state"] in ("blocked", "failed")
        ]

        convs = repo.list_conversations(owner, channel, limit=200)
        orders = repo.list_orders(owner, channel, limit=300)
        order_by_cid = {str(o.get("cid") or ""): o for o in orders}
        attention_convs = [
            c for c in convs
            if (int(c.get("unread_count") or 0) > 0 or c.get("awaiting_reply") or c.get("ai_replied_unread"))
        ]
        inbox_chats = _im().serialize_enriched_conversations(
            owner,
            channel,
            convs=attention_convs,
            post_by_id=post_by_id,
            order_by_cid=order_by_cid,
        )

        active_orders: List[Dict[str, Any]] = []
        for o in orders:
            if not is_order_active(o):
                continue
            item = PddFulfillmentService._serialize(o)
            ext_id = str(o.get("external_item_id") or "")
            pinfo = post_by_id.get(ext_id) or {}
            item["cloud_detail_url"] = pinfo.get("cloud_detail_url") or ""
            item["item_url"] = pinfo.get("item_url") or (f"https://www.goofish.com/item?id={ext_id}" if ext_id else "")
            active_orders.append(item)
        _STAGE_PRIORITY = {"refunding": 4, "to_order": 3, "ordered_waiting_ship": 2, "shipped": 1, "unpaid": 0}
        active_orders.sort(
            key=lambda x: (_STAGE_PRIORITY.get(str(x.get("order_stage") or ""), 1), str(x.get("updated_at") or "")),
            reverse=True,
        )
        fulfillment_todos = [x for x in active_orders if x["needs_reminder"]]
        to_order_orders = sum(1 for x in active_orders if x.get("order_stage") == "to_order")
        waiting_ship_orders = sum(1 for x in active_orders if x.get("order_stage") == "ordered_waiting_ship")

        jobs = shelf.list_jobs(owner, channel)["jobs"]
        active_jobs = [j for j in jobs if j.get("status") in ("queued", "running")]
        item_counts = repo.get_item_counts(owner)

        return {
            "status": "success",
            "data": {
                "channel": channel,
                "account": acct,
                "pdd_account": pdd_acct,
                "active_jobs": active_jobs,
                "counts": {
                    "alerts": len(alerts),
                    "chats_attention": len(inbox_chats),
                    "fulfillment_todos": len(fulfillment_todos),
                    "order_reminders": len(fulfillment_todos),
                    "to_order_orders": to_order_orders,
                    "waiting_ship_orders": waiting_ship_orders,
                    "active_orders": len(active_orders),
                    "republish_alerts": len(republish_alerts),
                    "online_posts": posts_res["counts"]["online"],
                    "sold_posts": posts_res["counts"]["sold"],
                    "ready_listings": item_counts["ready"],
                    "draft_listings": item_counts["draft"],
                },
                "alerts": alerts,
                "inbox_chats": inbox_chats,
                "active_orders": active_orders,
                "fulfillment_todos": fulfillment_todos,
                "republish_alerts": republish_alerts,
            },
        }

    # =========================================================================
    # 三、挑品池与商品素材库（无全局开关，AI回复/自动补货均为商品属性）
    # =========================================================================
    @app.get("/api/candidates/favorites")
    def get_favorite_candidates(
        request: Request,
        sort_by: str = Query("recent", pattern="^(recent|commission|commission_rate)$"),
        min_commission: Optional[float] = Query(None, ge=0),
        min_commission_rate: Optional[float] = Query(None, ge=0),
        min_price: Optional[float] = Query(None, ge=0),
        max_price: Optional[float] = Query(None, ge=0),
        page: int = Query(1, ge=1, le=500),
        page_size: int = Query(20, ge=1, le=100),
        include_off: bool = Query(False),
    ):
        return {
            "status": "success",
            "data": _svc().list_favorite_candidates(
                _uid(request),
                sort_by=sort_by,
                min_commission=min_commission,
                min_commission_rate=min_commission_rate,
                min_price=min_price,
                max_price=max_price,
                page=page,
                page_size=page_size,
                include_off=include_off,
            ),
        }

    @app.get("/api/candidates/evaluations")
    def get_evaluation_candidates(
        request: Request,
        source_type: str = Query("all", pattern="^(all|deal_tip|official)$"),
        sort_by: str = Query("want", pattern="^(want|ratio|commission|commission_rate)$"),
        include_all_winners: bool = Query(False),
        include_off: bool = Query(False),
        min_commission: Optional[float] = Query(None, ge=0),
        min_commission_rate: Optional[float] = Query(None, ge=0),
        min_ratio: Optional[float] = Query(None, ge=0),
        min_price: Optional[float] = Query(None, ge=0),
        max_price: Optional[float] = Query(None, ge=0),
        page: int = Query(1, ge=1, le=500),
        page_size: int = Query(20, ge=1, le=100),
    ):
        return {
            "status": "success",
            "data": _svc().list_evaluation_candidates(
                _uid(request),
                source_type=source_type,
                sort_by=sort_by,
                include_all_winners=include_all_winners,
                include_off=include_off,
                min_commission=min_commission,
                min_commission_rate=min_commission_rate,
                min_ratio=min_ratio,
                min_price=min_price,
                max_price=max_price,
                page=page,
                page_size=page_size,
            ),
        }

    @app.post("/api/candidates/dismiss")
    def dismiss_candidate(req: DismissCandidateRequest, request: Request):
        return {
            "status": "success",
            "data": _svc().dismiss_candidate(
                _uid(request),
                platform=req.platform,
                product_id=req.product_id,
                source_origin=req.source_origin,
            ),
        }

    @app.post("/api/items/draft")
    def create_or_open_draft(req: DraftCreateRequest, request: Request):
        return {
            "status": "success",
            "data": _svc().create_or_open_draft(
                _uid(request),
                platform=req.platform,
                product_id=req.product_id,
                source_origin=req.source_origin,
                auto_generate_copy=req.auto_generate_copy,
            ),
        }

    @app.get("/api/items")
    def list_items(
        request: Request,
        status: str = Query("active", pattern="^(active|ready|draft|dismissed|all)$"),
        q: str = Query("", max_length=64),
        sort_by: str = Query("updated", pattern="^(updated|commission|commission_rate)$"),
        min_commission: Optional[float] = Query(None, ge=0),
        min_commission_rate: Optional[float] = Query(None, ge=0),
        min_price: Optional[float] = Query(None, ge=0),
        max_price: Optional[float] = Query(None, ge=0),
        page: int = Query(1, ge=1, le=500),
        page_size: int = Query(30, ge=1, le=100),
    ):
        return {
            "status": "success",
            "data": _svc().list_items(
                _uid(request),
                status=status,
                q=q,
                sort_by=sort_by,
                min_commission=min_commission,
                min_commission_rate=min_commission_rate,
                min_price=min_price,
                max_price=max_price,
                page=page,
                page_size=page_size,
            ),
        }

    @app.get("/api/items/{listing_id}")
    def get_item_detail(listing_id: str, request: Request):
        return {"status": "success", "data": _svc().get_item_detail(_uid(request), listing_id)}

    @app.get("/api/items/{listing_id}/history")
    def get_item_history(listing_id: str, request: Request):
        return {"status": "success", "data": _shelf().get_listing_history(_uid(request), listing_id)}

    @app.patch("/api/items/{listing_id}")
    def update_item(listing_id: str, req: ItemUpdateRequest, request: Request):
        return {
            "status": "success",
            "data": _svc().update_item(_uid(request), listing_id, req.model_dump(exclude_unset=True)),
        }

    @app.delete("/api/items/{listing_id}")
    def dismiss_item(listing_id: str, request: Request):
        return {"status": "success", "data": _svc().dismiss_item(_uid(request), listing_id)}

    @app.post("/api/items/{listing_id}/generate-copy")
    def generate_copy(listing_id: str, request: Request):
        return {"status": "success", "data": _svc().generate_copy(_uid(request), listing_id)}

    @app.post("/api/items/{listing_id}/failure/clear")
    def clear_item_failure(listing_id: str, request: Request):
        return {"status": "success", "data": _svc().clear_item_failure(_uid(request), listing_id)}

    @app.get("/api/copy-templates")
    def get_copy_templates(request: Request):
        _uid(request)
        return {
            "status": "success",
            "data": {
                "default_template_id": DEFAULT_TEMPLATE_ID,
                "default_template_ids": list(DEFAULT_TEMPLATE_IDS),
                "templates": list_copy_templates(),
            },
        }

    # =========================================================================
    # 四、上下架中心、IM 通道与统一执行流水
    # =========================================================================
    @app.get("/api/channels")
    def list_channels(request: Request):
        return {"status": "success", "data": {"channels": _shelf().list_channels(_uid(request))}}

    @app.post("/api/channels/{channel}/login/start")
    def start_channel_login(channel: str, request: Request):
        username = _uid(request)
        snap = _shelf().start_qr_login(username, channel)
        if snap.get("state") == "success":
            try:
                _im().ensure_account_monitoring(username, channel, force_refresh=True)
            except Exception:
                pass
        return {"status": "success", "data": snap}

    @app.get("/api/channels/{channel}/login/status/{session_id}")
    def get_channel_login_status(channel: str, session_id: str, request: Request):
        username = _uid(request)
        snap = _shelf().get_qr_login_status(username, channel, session_id)
        if snap.get("state") == "success":
            try:
                _im().ensure_account_monitoring(username, channel, force_refresh=True)
            except Exception:
                pass
        return {"status": "success", "data": snap}

    @app.get("/api/channels/{channel}/login/qr/{session_id}")
    def get_channel_login_qr(channel: str, session_id: str, request: Request):
        png = _shelf().get_qr_image_bytes(_uid(request), channel, session_id)
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store, no-cache, must-revalidate"})

    @app.post("/api/channels/{channel}/login/cancel")
    def cancel_channel_login(channel: str, request: Request, req: Optional[CancelQrRequest] = None):
        return {"status": "success", "data": _shelf().cancel_qr_login(_uid(request), channel, req.session_id if req else None)}

    @app.post("/api/channels/{channel}/status")
    def check_channel_status(channel: str, request: Request):
        return {"status": "success", "data": _shelf().check_account_status(_uid(request), channel)}

    @app.post("/api/channels/{channel}/sync", status_code=202)
    def sync_channel_selling(channel: str, request: Request):
        return {"status": "success", "data": {"job": _shelf().submit_sync(_uid(request), channel)}}

    @app.get("/api/channels/{channel}/posts")
    def list_channel_posts(
        channel: str,
        request: Request,
        status: str = Query("all", pattern="^(all|online|sold|downshelf|abnormal)$"),
    ):
        return {"status": "success", "data": _shelf().list_posts(_uid(request), channel, status=status)}

    @app.post("/api/channels/{channel}/posts/{external_item_id}/link")
    def link_channel_post(channel: str, external_item_id: str, req: LinkPostRequest, request: Request):
        return {"status": "success", "data": _shelf().link_post(_uid(request), channel, external_item_id, req.listing_id)}

    @app.post("/api/channels/{channel}/posts/{external_item_id}/retry-republish", status_code=202)
    def retry_post_republish(channel: str, external_item_id: str, request: Request):
        return {"status": "success", "data": _shelf().retry_republish(_uid(request), channel, external_item_id)}

    @app.post("/api/channels/{channel}/posts/{external_item_id}/downshelf-error/clear")
    def clear_post_downshelf_error(channel: str, external_item_id: str, request: Request):
        return {"status": "success", "data": _shelf().clear_post_downshelf_error(_uid(request), channel, external_item_id)}

    @app.post("/api/channels/{channel}/publish", status_code=202)
    def publish_channel_item(channel: str, req: PublishRequest, request: Request):
        return {"status": "success", "data": {"job": _shelf().submit_publish(_uid(request), channel, req.listing_id)}}

    @app.post("/api/channels/{channel}/downshelf", status_code=202)
    def downshelf_channel_item(channel: str, req: DownshelfRequest, request: Request):
        return {"status": "success", "data": {"job": _shelf().submit_downshelf(_uid(request), channel, req.external_item_id)}}

    @app.post("/api/channels/{channel}/reconcile/preview")
    def preview_channel_reconcile(channel: str, request: Request, req: Optional[ReconcilePreviewRequest] = None):
        return {
            "status": "success",
            "data": _shelf().preview_reconcile(
                _uid(request),
                channel,
                refresh=bool(req.refresh) if req is not None else False,
                scan_upstream=bool(req.scan_upstream) if req is not None else True,
            ),
        }

    @app.post("/api/channels/{channel}/reconcile/apply", status_code=202)
    def apply_channel_reconcile(channel: str, req: ReconcileApplyRequest, request: Request):
        job = _shelf().submit_reconcile(
            _uid(request),
            channel,
            publish_listing_ids=req.publish_listing_ids,
            downshelf_item_ids=req.downshelf_item_ids,
        )
        return {"status": "success", "data": {"job": job}}

    @app.get("/api/channels/{channel}/jobs")
    def list_channel_jobs(channel: str, request: Request):
        return {"status": "success", "data": _shelf().list_jobs(_uid(request), channel)}

    @app.get("/api/channels/{channel}/jobs/{job_id}")
    def get_channel_job(channel: str, job_id: str, request: Request):
        return {"status": "success", "data": _shelf().get_job(_uid(request), channel, job_id)}

    @app.post("/api/channels/{channel}/jobs/{job_id}/cancel")
    def cancel_channel_job(channel: str, job_id: str, request: Request):
        return {"status": "success", "data": _shelf().cancel_job(_uid(request), channel, job_id)}

    @app.get("/api/channels/{channel}/im/status")
    def get_channel_im_status(channel: str, request: Request):
        return {"status": "success", "data": _im().get_im_status(_uid(request), channel)}

    @app.post("/api/channels/{channel}/im/reconnect")
    def reconnect_channel_im(channel: str, request: Request, req: Optional[ImReconnectRequest] = None):
        return {
            "status": "success",
            "data": _im().reconnect_account(_uid(request), channel, force_refresh=bool(req.force_refresh) if req else False),
        }

    @app.get("/api/channels/{channel}/conversations")
    def list_channel_conversations(
        channel: str,
        request: Request,
        limit: int = Query(60, ge=1, le=200),
    ):
        owner = _uid(request)
        items = _im().serialize_enriched_conversations(owner, channel, limit=limit)
        return {"status": "success", "data": {"channel": channel, "conversations": items}}

    @app.get("/api/channels/{channel}/posts/{external_item_id}/conversations")
    def get_post_conversations(channel: str, external_item_id: str, request: Request):
        return {"status": "success", "data": _im().get_post_conversations(_uid(request), channel, external_item_id)}

    @app.post("/api/channels/{channel}/conversations/{cid}/order/refresh")
    def refresh_conversation_order(channel: str, cid: str, request: Request):
        owner = _uid(request)
        clean_ch = str(channel or "xianyu").strip().lower()
        clean_cid = str(cid or "").strip()
        conv = _repo().get_conversation(owner, clean_ch, clean_cid)
        if not conv:
            raise HTTPException(status_code=404, detail="未找到对应买家会话")
        ext_id = str(conv.get("external_item_id") or "").strip()
        ok_live, order_doc, msg = _orders().refresh_order_with_status(owner, clean_ch, ext_id, clean_cid)
        if not ok_live:
            raise HTTPException(status_code=409, detail=msg or "实时查单暂不可用，请先确认闲鱼账号和消息通道在线")
        return {"status": "success", "data": {"conversation": serialize_conversation(conv, order_doc), "message": msg}}

    @app.post("/api/channels/{channel}/orders/{cid}/ship")
    def submit_channel_order_tracking(channel: str, cid: str, req: OrderShipSubmitRequest, request: Request):
        owner = _uid(request)
        clean_ch = str(channel or "xianyu").strip().lower()
        clean_cid = str(cid or "").strip()
        try:
            saved, msg, already_shipped = _orders().submit_order_tracking(
                owner,
                clean_ch,
                clean_cid,
                tracking_no=req.tracking_no,
                order_note=req.order_note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not saved:
            raise HTTPException(status_code=404, detail="未找到对应有效订单")
        return {
            "status": "success",
            "data": {
                "order": PddFulfillmentService._serialize(saved),
                "confirmed_shipped": True,
                "already_shipped": already_shipped,
                "message": msg,
            },
        }

    @app.post("/api/channels/{channel}/orders/{cid}/note")
    def update_channel_order_note(channel: str, cid: str, req: OrderNoteUpdateRequest, request: Request):
        owner = _uid(request)
        clean_ch = str(channel or "xianyu").strip().lower()
        clean_cid = str(cid or "").strip()
        saved = _orders().update_order_note(owner, clean_ch, clean_cid, order_note=req.order_note)
        if not saved:
            raise HTTPException(status_code=404, detail="未找到对应有效订单")
        return {"status": "success", "data": {"order": PddFulfillmentService._serialize(saved)}}

    @app.post("/api/channels/{channel}/orders/{cid}/order-confirm")
    def confirm_channel_order_placed(channel: str, cid: str, req: OrderPlacedConfirmRequest, request: Request):
        owner = _uid(request)
        clean_ch = str(channel or "xianyu").strip().lower()
        clean_cid = str(cid or "").strip()
        try:
            saved = _orders().set_seller_ordered(
                owner,
                clean_ch,
                clean_cid,
                ordered=bool(req.ordered),
                upstream_order_no=req.upstream_order_no,
                order_note=req.order_note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not saved:
            raise HTTPException(status_code=404, detail="未找到对应有效订单")

        return {
            "status": "success",
            "data": {
                "order": PddFulfillmentService._serialize(saved),
            },
        }

    @app.post("/api/channels/{channel}/conversations/{cid}/read")
    def mark_conversation_read(channel: str, cid: str, request: Request):
        return {"status": "success", "data": _im().mark_conversation_read(_uid(request), channel, cid)}

    @app.post("/api/channels/{channel}/conversations/{cid}/reply")
    def reply_conversation(channel: str, cid: str, req: ReplyRequest, request: Request):
        return {"status": "success", "data": _im().send_text_reply(_uid(request), channel, cid, req.text)}

    @app.post("/api/channels/{channel}/conversations/{cid}/reply-image")
    def reply_conversation_image(channel: str, cid: str, req: UploadImageRequest, request: Request):
        return {"status": "success", "data": _im().send_image_reply(_uid(request), channel, cid, req.image_base64)}

    @app.get("/api/channels/{channel}/logs")
    def list_execution_logs(
        channel: str,
        request: Request,
        kind: str = Query("all", pattern="^(all|ai_reply|publish|downshelf|republish|ship)$"),
        external_item_id: str = Query("", max_length=64),
        outcome: str = Query("all", max_length=32),
        limit: int = Query(50, ge=1, le=200),
    ):
        rows = _repo().list_logs(
            _uid(request),
            channel,
            kind=kind,
            external_item_id=external_item_id,
            outcome=outcome,
            limit=limit,
        )
        out = [{**r, "created_at": iso_utc(r.get("created_at"))} for r in rows]
        return {"status": "success", "data": {"logs": out}}

    # =========================================================================
    # 五、图片上传与媒体读取
    # =========================================================================
    @app.post("/api/assets/upload")
    def upload_image(req: UploadImageRequest, request: Request):
        _uid(request)
        return {"status": "success", "data": {"url": _svc().save_uploaded_image_base64(req.image_base64)}}

    @app.get("/api/assets/screenshots/{filename}")
    def get_screenshot(filename: str, request: Request):
        _uid(request)
        path = WorkbenchService.resolve_safe_file(cfg.screenshot_dir, filename, _SCREENSHOT_FILE_RE)
        if path is None:
            raise HTTPException(status_code=404, detail="截图不存在")
        return FileResponse(path, media_type="image/jpeg")

    @app.get("/api/assets/uploads/{filename}")
    def get_uploaded_image(filename: str, request: Request):
        _uid(request)
        path = WorkbenchService.resolve_safe_file(cfg.upload_dir, filename, _UPLOAD_FILE_RE)
        if path is None:
            raise HTTPException(status_code=404, detail="图片不存在")
        return FileResponse(path, media_type="image/jpeg")

    @app.get("/api/assets/publish-failures/{filename}")
    def get_publish_failure_screenshot(filename: str, request: Request):
        _uid(request)
        path = WorkbenchService.resolve_safe_file(cfg.publish_fail_dir, filename, _PUBFAIL_FILE_RE)
        if path is None:
            raise HTTPException(status_code=404, detail="失败截图不存在")
        return FileResponse(path, media_type="image/jpeg")

    @app.get("/api/deals/image/{image_id}")
    def get_deal_image(image_id: str, request: Request):
        _uid(request)
        clean = str(image_id or "").strip()
        if not _DEAL_IMAGE_ID_RE.fullmatch(clean):
            raise HTTPException(status_code=404, detail="爆料图不存在")
        base_dir = cfg.deal_image_dir.resolve()
        candidate = (base_dir / f"{clean}.jpg").resolve()
        if candidate.parent != base_dir or not candidate.is_file():
            raise HTTPException(status_code=404, detail="爆料图不存在")
        return FileResponse(candidate, media_type="image/jpeg")

    @app.get("/", response_class=HTMLResponse)
    def workbench_page():
        index_path = STATIC_DIR / "index.html"
        app_js_path = STATIC_DIR / "app.js"
        headers = {"Cache-Control": "no-store, no-cache, must-revalidate"}
        if index_path.is_file():
            html = index_path.read_text(encoding="utf-8")
            if app_js_path.is_file():
                ver = str(int(app_js_path.stat().st_mtime_ns))
                html = re.sub(r'/static/app\.js(?:\?v=[^"\']*)?', f"/static/app.js?v={ver}", html)
            return HTMLResponse(html, headers=headers)
        return HTMLResponse("<h3>选品工作台页面未就绪</h3>", status_code=200, headers=headers)

    return app
