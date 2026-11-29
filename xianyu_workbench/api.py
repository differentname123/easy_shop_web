# -*- coding: utf-8 -*-
"""好价帮拍工作台 FastAPI 应用：平台无关核心接口 + 可插拔销售渠道接口。"""
from __future__ import annotations

from contextlib import asynccontextmanager
import re
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import COOKIE_NAME, require_current_username
from .bridge import open_mongo_connection
from .channel_service import ChannelService
from .channels import ChannelRegistry, build_default_channel_registry
from .config import WORKBENCH_DIR, WorkbenchConfig, load_config
from .copy_templates import DEFAULT_TEMPLATE_ID, DEFAULT_TEMPLATE_IDS, list_copy_templates
from .im_service import ChannelIMService
from .job_runner import ChannelJobRunner
from .pdd_buyer import PddBuyerService, PddFulfillmentService, create_pdd_buyer_router
from .repo import WorkbenchRepository
from .service import WorkbenchService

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
    auto_republish_enabled: Optional[bool] = None


class LinkSellingRequest(BaseModel):
    listing_id: str = Field("", max_length=64)


class PublishRequest(BaseModel):
    listing_id: str = Field(..., min_length=1, max_length=64)


class DownshelfRequest(BaseModel):
    external_item_id: str = Field(..., min_length=1, max_length=64)


class ReconcilePreviewRequest(BaseModel):
    refresh: bool = False
    scan_upstream: bool = False


class ReconcileApplyRequest(BaseModel):
    publish_listing_ids: List[str] = Field(default_factory=list)
    downshelf_item_ids: List[str] = Field(default_factory=list)


class CancelQrRequest(BaseModel):
    session_id: Optional[str] = Field(None, max_length=64)


class ImReconnectRequest(BaseModel):
    force_refresh: bool = False


class AutoReplyToggleRequest(BaseModel):
    enabled: bool


class ReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=600)


class UploadImageRequest(BaseModel):
    image_base64: str = Field(..., min_length=8)


def create_app(
    config: Optional[WorkbenchConfig] = None,
    *,
    db: Any = None,
    service: Optional[WorkbenchService] = None,
    channel_registry: Optional[ChannelRegistry] = None,
    channel_service: Optional[ChannelService] = None,
    job_runner: Optional[ChannelJobRunner] = None,
    im_service: Optional[ChannelIMService] = None,
    pdd_buyer_service: Optional[PddBuyerService] = None,
    pdd_fulfillment_service: Optional[PddFulfillmentService] = None,
) -> FastAPI:
    cfg = config or load_config()
    registry = channel_registry or build_default_channel_registry(cfg)
    state: Dict[str, Any] = {
        "service": service,
        "channel_service": channel_service,
        "job_runner": job_runner,
        "im_service": im_service,
        "pdd_buyer_service": pdd_buyer_service,
        "pdd_fulfillment_service": pdd_fulfillment_service,
        "repo": None,
        "close_db": None,
    }

    def _wire_runtime_links() -> None:
        cs = state.get("channel_service")
        jr = state.get("job_runner")
        ims = state.get("im_service")
        psvc = state.get("pdd_buyer_service")
        pfs = state.get("pdd_fulfillment_service")
        if cs is not None and jr is not None:
            cs.set_auto_republish_trigger(jr.trigger_auto_republish)
        if ims is not None and jr is not None:
            ims.set_auto_republish_trigger(jr.trigger_auto_republish)
        if pfs is not None and ims is not None:
            pfs.set_channel_hooks(
                get_conv_context_fn=ims.get_conversation_trade_context,
                ship_order_fn=ims.ship_conversation_order,
            )
        if pfs is not None and psvc is not None:
            psvc.add_on_bound_listener(pfs.resume_pdd_offline_for)

    if db is not None:
        repo = WorkbenchRepository(db, site_base_url=cfg.main_site_base_url)
        repo.ensure_indexes()
        repo.backfill_site_links()
        state["repo"] = repo
        if state["service"] is None:
            state["service"] = WorkbenchService(repo, cfg)
        if state["channel_service"] is None:
            state["channel_service"] = ChannelService(repo, registry)
        if state["job_runner"] is None:
            state["job_runner"] = ChannelJobRunner(repo, state["channel_service"])
        if state["im_service"] is None:
            state["im_service"] = ChannelIMService(repo, registry)
        if state["pdd_buyer_service"] is None:
            state["pdd_buyer_service"] = PddBuyerService(db, cfg.data_dir / "pdd_buyer_profiles")
        if state["pdd_fulfillment_service"] is None:
            state["pdd_fulfillment_service"] = PddFulfillmentService(db, state["pdd_buyer_service"])
        _wire_runtime_links()
        state["job_runner"].recover_stale_jobs()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if (
            state["service"] is None
            or state["channel_service"] is None
            or state["job_runner"] is None
            or state["im_service"] is None
            or state["pdd_buyer_service"] is None
            or state["pdd_fulfillment_service"] is None
        ):
            repo = state.get("repo")
            if repo is None:
                mongo_db, close_fn = open_mongo_connection(cfg)
                state["close_db"] = close_fn
                repo = WorkbenchRepository(mongo_db, site_base_url=cfg.main_site_base_url)
                repo.ensure_indexes()
                repo.backfill_site_links()
                state["repo"] = repo
            if state["service"] is None:
                state["service"] = WorkbenchService(repo, cfg)
            if state["channel_service"] is None:
                state["channel_service"] = ChannelService(repo, registry)
            if state["job_runner"] is None:
                state["job_runner"] = ChannelJobRunner(repo, state["channel_service"])
            if state["im_service"] is None:
                state["im_service"] = ChannelIMService(repo, registry)
            if state["pdd_buyer_service"] is None:
                state["pdd_buyer_service"] = PddBuyerService(repo.db, cfg.data_dir / "pdd_buyer_profiles")
            if state["pdd_fulfillment_service"] is None:
                state["pdd_fulfillment_service"] = PddFulfillmentService(repo.db, state["pdd_buyer_service"])
            _wire_runtime_links()
            state["job_runner"].recover_stale_jobs()
        im_obj = state.get("im_service")
        if im_obj is not None:
            try:
                im_obj.start_all_bound_accounts()
            except Exception:
                pass
        pfs_obj = state.get("pdd_fulfillment_service")
        if pfs_obj is not None:
            try:
                pfs_obj.start()
            except Exception:
                pass
        try:
            yield
        finally:
            pfs_end = state.get("pdd_fulfillment_service")
            if pfs_end is not None:
                try:
                    pfs_end.shutdown()
                except Exception:
                    pass
            im_obj_end = state.get("im_service")
            if im_obj_end is not None:
                try:
                    im_obj_end.shutdown()
                except Exception:
                    pass
            jr = state.get("job_runner")
            if jr is not None:
                try:
                    jr.shutdown(wait=True)
                except Exception:
                    pass
            svc_obj = state.get("service")
            if svc_obj is not None:
                try:
                    svc_obj.shutdown(wait=True)
                except Exception:
                    pass
            try:
                registry.shutdown()
            except Exception:
                pass
            pdd_svc = state.get("pdd_buyer_service")
            if pdd_svc is not None:
                try:
                    pdd_svc.shutdown()
                except Exception:
                    pass
            close_fn = state.get("close_db")
            state["close_db"] = None
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    app = FastAPI(title="帮拍选品工作台", lifespan=lifespan)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="workbench_static")

    def _svc() -> WorkbenchService:
        svc = state.get("service")
        if svc is None:
            raise HTTPException(status_code=503, detail="工作台服务尚未就绪")
        return svc

    def _ch_svc() -> ChannelService:
        csvc = state.get("channel_service")
        if csvc is None:
            raise HTTPException(status_code=503, detail="渠道服务尚未就绪")
        return csvc

    def _job_runner() -> ChannelJobRunner:
        jr = state.get("job_runner")
        if jr is None:
            raise HTTPException(status_code=503, detail="后台任务服务尚未就绪")
        return jr

    def _im_svc() -> ChannelIMService:
        ims = state.get("im_service")
        if ims is None:
            raise HTTPException(status_code=503, detail="实时消息服务尚未就绪")
        return ims

    def _pdd_svc() -> PddBuyerService:
        psvc = state.get("pdd_buyer_service")
        if psvc is None:
            raise HTTPException(status_code=503, detail="拼多多账号服务尚未就绪")
        return psvc

    def _pdd_fulfill_svc() -> PddFulfillmentService:
        pfs = state.get("pdd_fulfillment_service")
        if pfs is None:
            raise HTTPException(status_code=503, detail="拼多多自动发货服务尚未就绪")
        return pfs

    def _uid(request: Request) -> str:
        return require_current_username(request, cfg.auth_secret)

    app.include_router(create_pdd_buyer_router(_pdd_svc, _uid, get_fulfillment_service=_pdd_fulfill_svc))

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
        username = _uid(request)
        return {"status": "success", "data": _svc().get_me(username)}

    @app.patch("/api/auth/binding")
    def update_binding(req: BindingUpdateRequest, request: Request):
        username = _uid(request)
        data = _svc().update_binding(username, shop_uid=req.shop_uid, shop_phone=req.shop_phone)
        return {"status": "success", "data": data}

    # =========================================================================
    # 二、挑品候选池（比价好货 & 我的收藏）
    # =========================================================================
    @app.get("/api/candidates/favorites")
    def get_favorite_candidates(
        request: Request,
        page: int = Query(1, ge=1, le=500),
        page_size: int = Query(20, ge=1, le=100),
        include_off: bool = Query(False),
    ):
        username = _uid(request)
        data = _svc().list_favorite_candidates(
            username,
            page=page,
            page_size=page_size,
            include_off=include_off,
        )
        return {"status": "success", "data": data}

    @app.get("/api/candidates/evaluations")
    def get_evaluation_candidates(
        request: Request,
        source_type: str = Query("all", pattern="^(all|deal_tip|official)$"),
        sort_by: str = Query("want", pattern="^(want|ratio)$"),
        include_all_winners: bool = Query(False),
        include_off: bool = Query(False),
        page: int = Query(1, ge=1, le=500),
        page_size: int = Query(20, ge=1, le=100),
    ):
        username = _uid(request)
        data = _svc().list_evaluation_candidates(
            username,
            source_type=source_type,
            sort_by=sort_by,
            include_all_winners=include_all_winners,
            include_off=include_off,
            page=page,
            page_size=page_size,
        )
        return {"status": "success", "data": data}

    @app.post("/api/candidates/dismiss")
    def dismiss_candidate(req: DismissCandidateRequest, request: Request):
        username = _uid(request)
        data = _svc().dismiss_candidate(
            username,
            platform=req.platform,
            product_id=req.product_id,
            source_origin=req.source_origin,
        )
        return {"status": "success", "data": data}

    # =========================================================================
    # 三、通用商品素材库（平台无关）
    # =========================================================================
    @app.post("/api/items/draft")
    def create_or_open_draft(req: DraftCreateRequest, request: Request):
        username = _uid(request)
        data = _svc().create_or_open_draft(
            username,
            platform=req.platform,
            product_id=req.product_id,
            source_origin=req.source_origin,
            auto_generate_copy=req.auto_generate_copy,
        )
        return {"status": "success", "data": data}

    @app.get("/api/items")
    def list_items(
        request: Request,
        status: str = Query("active", pattern="^(active|ready|draft|dismissed|all)$"),
        page: int = Query(1, ge=1, le=500),
        page_size: int = Query(30, ge=1, le=100),
    ):
        username = _uid(request)
        data = _svc().list_items(username, status=status, page=page, page_size=page_size)
        return {"status": "success", "data": data}

    @app.get("/api/items/{listing_id}")
    def get_item_detail(listing_id: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _svc().get_item_detail(username, listing_id)}

    @app.get("/api/items/{listing_id}/history")
    def get_item_history(listing_id: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _ch_svc().get_listing_history(username, listing_id)}

    @app.patch("/api/items/{listing_id}")
    def update_item(listing_id: str, req: ItemUpdateRequest, request: Request):
        username = _uid(request)
        data = _svc().update_item(username, listing_id, req.model_dump(exclude_unset=True))
        return {"status": "success", "data": data}

    @app.delete("/api/items/{listing_id}")
    def dismiss_item(listing_id: str, request: Request):
        username = _uid(request)
        data = _svc().dismiss_item(username, listing_id)
        return {"status": "success", "data": data}

    @app.post("/api/items/{listing_id}/generate-copy")
    def generate_copy(listing_id: str, request: Request):
        username = _uid(request)
        data = _svc().generate_copy(username, listing_id)
        return {"status": "success", "data": data}

    @app.post("/api/items/{listing_id}/failure/clear")
    def clear_item_failure(listing_id: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _svc().clear_item_failure(username, listing_id)}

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
    # 四、可插拔销售渠道（扫码绑定、状态检测、真实在售同步与对账）
    # =========================================================================
    @app.get("/api/channels")
    def list_channels(request: Request):
        username = _uid(request)
        return {"status": "success", "data": {"channels": _ch_svc().list_channels(username)}}

    @app.post("/api/channels/{channel}/login/start")
    def start_channel_login(channel: str, request: Request):
        username = _uid(request)
        snap = _ch_svc().start_qr_login(username, channel)
        if snap.get("state") == "success":
            try:
                _im_svc().ensure_account_monitoring(username, channel, force_refresh=True)
            except Exception:
                pass
        return {"status": "success", "data": snap}

    @app.get("/api/channels/{channel}/login/status/{session_id}")
    def get_channel_login_status(channel: str, session_id: str, request: Request):
        username = _uid(request)
        snap = _ch_svc().get_qr_login_status(username, channel, session_id)
        if snap.get("state") == "success":
            try:
                _im_svc().ensure_account_monitoring(username, channel, force_refresh=True)
            except Exception:
                pass
        return {"status": "success", "data": snap}

    @app.get("/api/channels/{channel}/login/qr/{session_id}")
    def get_channel_login_qr(channel: str, session_id: str, request: Request):
        username = _uid(request)
        png = _ch_svc().get_qr_image_bytes(username, channel, session_id)
        return Response(
            content=png,
            media_type="image/png",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @app.post("/api/channels/{channel}/login/cancel")
    def cancel_channel_login(channel: str, request: Request, req: Optional[CancelQrRequest] = None):
        username = _uid(request)
        sid = req.session_id if req else None
        return {"status": "success", "data": _ch_svc().cancel_qr_login(username, channel, sid)}

    @app.post("/api/channels/{channel}/status")
    def check_channel_status(channel: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _ch_svc().check_account_status(username, channel)}

    @app.post("/api/channels/{channel}/sync", status_code=202)
    def sync_channel_selling(channel: str, request: Request):
        username = _uid(request)
        job = _job_runner().submit_sync(username, channel)
        return {"status": "success", "data": {"job": job}}

    @app.get("/api/channels/{channel}/selling")
    def get_channel_selling(channel: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _ch_svc().get_selling_snapshot(username, channel)}

    @app.get("/api/channels/{channel}/items")
    def list_channel_items(
        channel: str,
        request: Request,
        status: str = Query("all", pattern="^(all|online|sold|downshelf|abnormal)$"),
        page: int = Query(1, ge=1, le=500),
        page_size: int = Query(50, ge=1, le=100),
    ):
        username = _uid(request)
        data = _ch_svc().list_channel_items(
            username,
            channel,
            status=status,
            page=page,
            page_size=page_size,
        )
        return {"status": "success", "data": data}

    @app.get("/api/channels/{channel}/items/{external_item_id}")
    def get_channel_item_detail(channel: str, external_item_id: str, request: Request):
        username = _uid(request)
        data = _ch_svc().get_channel_item_detail(username, channel, external_item_id)
        return {"status": "success", "data": data}

    @app.get("/api/channels/{channel}/im/status")
    def get_channel_im_status(channel: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _im_svc().get_im_status(username, channel)}

    @app.post("/api/channels/{channel}/im/reconnect")
    def reconnect_channel_im(
        channel: str,
        request: Request,
        req: Optional[ImReconnectRequest] = None,
    ):
        username = _uid(request)
        force = bool(req.force_refresh) if req is not None else False
        return {"status": "success", "data": _im_svc().reconnect_account(username, channel, force_refresh=force)}

    @app.get("/api/channels/{channel}/auto-reply")
    def get_channel_auto_reply(channel: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _im_svc().get_auto_reply_settings(username, channel)}

    @app.patch("/api/channels/{channel}/auto-reply")
    def toggle_channel_auto_reply(channel: str, req: AutoReplyToggleRequest, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _im_svc().set_auto_reply_enabled(username, channel, req.enabled)}

    @app.get("/api/channels/{channel}/auto-republish")
    def get_channel_auto_republish(channel: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _ch_svc().get_auto_republish_settings(username, channel)}

    @app.patch("/api/channels/{channel}/auto-republish")
    def toggle_channel_auto_republish(channel: str, req: AutoReplyToggleRequest, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _ch_svc().set_auto_republish_enabled(username, channel, req.enabled)}

    @app.patch("/api/channels/{channel}/items/{external_item_id}/auto-reply")
    def toggle_item_auto_reply(
        channel: str,
        external_item_id: str,
        req: AutoReplyToggleRequest,
        request: Request,
    ):
        username = _uid(request)
        return {
            "status": "success",
            "data": _im_svc().set_item_auto_reply_enabled(username, channel, external_item_id, req.enabled),
        }

    @app.get("/api/channels/{channel}/auto-reply/logs")
    def list_channel_auto_reply_logs(
        channel: str,
        request: Request,
        external_item_id: str = Query("", max_length=64),
        outcome: str = Query("all", pattern="^(all|sent|abstained|ai_failed|blocked_guard|aborted_changed|send_failed)$"),
        limit: int = Query(50, ge=1, le=200),
    ):
        username = _uid(request)
        data = _im_svc().list_auto_reply_logs(
            username,
            channel,
            external_item_id=external_item_id,
            outcome=outcome,
            limit=limit,
        )
        return {"status": "success", "data": data}

    @app.get("/api/channels/{channel}/items/{external_item_id}/conversations")
    def get_channel_item_conversations(channel: str, external_item_id: str, request: Request):
        username = _uid(request)
        data = _im_svc().get_item_conversations(username, channel, external_item_id)
        return {"status": "success", "data": data}

    @app.post("/api/channels/{channel}/items/{external_item_id}/conversations/{cid}/read")
    def mark_channel_item_conversation_read(
        channel: str,
        external_item_id: str,
        cid: str,
        request: Request,
    ):
        username = _uid(request)
        data = _im_svc().mark_conversation_read(username, channel, external_item_id, cid)
        return {"status": "success", "data": data}

    @app.post("/api/channels/{channel}/items/{external_item_id}/conversations/{cid}/reply")
    def reply_channel_item_conversation(
        channel: str,
        external_item_id: str,
        cid: str,
        req: ReplyRequest,
        request: Request,
    ):
        username = _uid(request)
        data = _im_svc().send_item_reply(username, channel, external_item_id, cid, req.text)
        return {"status": "success", "data": data}

    @app.post("/api/channels/{channel}/items/{external_item_id}/conversations/{cid}/reply-image")
    def reply_channel_item_image(
        channel: str,
        external_item_id: str,
        cid: str,
        req: UploadImageRequest,
        request: Request,
    ):
        username = _uid(request)
        data = _im_svc().send_item_image_reply(username, channel, external_item_id, cid, req.image_base64)
        return {"status": "success", "data": data}

    @app.post("/api/channels/{channel}/selling/{external_item_id}/link")
    def link_selling_item(channel: str, external_item_id: str, req: LinkSellingRequest, request: Request):
        username = _uid(request)
        data = _ch_svc().link_selling_item(username, channel, external_item_id, req.listing_id)
        return {"status": "success", "data": data}

    @app.post("/api/channels/{channel}/selling/{external_item_id}/retry-republish", status_code=202)
    def retry_selling_item_republish(channel: str, external_item_id: str, request: Request):
        username = _uid(request)
        data = _job_runner().retry_auto_republish(username, channel, external_item_id)
        return {"status": "success", "data": data}

    @app.post("/api/channels/{channel}/publish", status_code=202)
    def publish_channel_item(channel: str, req: PublishRequest, request: Request):
        username = _uid(request)
        job = _job_runner().submit_publish(username, channel, req.listing_id)
        return {"status": "success", "data": {"job": job}}

    @app.post("/api/channels/{channel}/downshelf", status_code=202)
    def downshelf_channel_item(channel: str, req: DownshelfRequest, request: Request):
        username = _uid(request)
        job = _job_runner().submit_downshelf(username, channel, req.external_item_id)
        return {"status": "success", "data": {"job": job}}

    @app.post("/api/channels/{channel}/reconcile/preview")
    def preview_channel_reconcile(
        channel: str,
        request: Request,
        req: Optional[ReconcilePreviewRequest] = None,
    ):
        username = _uid(request)
        refresh = bool(req.refresh) if req is not None else False
        scan_upstream = bool(req.scan_upstream) if req is not None else False
        return {
            "status": "success",
            "data": _ch_svc().preview_reconcile(
                username,
                channel,
                refresh=refresh,
                scan_upstream=scan_upstream,
            ),
        }

    @app.post("/api/channels/{channel}/reconcile/apply", status_code=202)
    def apply_channel_reconcile(channel: str, req: ReconcileApplyRequest, request: Request):
        username = _uid(request)
        job = _job_runner().submit_reconcile(
            username,
            channel,
            publish_listing_ids=req.publish_listing_ids,
            downshelf_item_ids=req.downshelf_item_ids,
        )
        return {"status": "success", "data": {"job": job}}

    @app.get("/api/channels/{channel}/jobs")
    def list_channel_jobs(channel: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _job_runner().list_jobs(username, channel)}

    @app.get("/api/channels/{channel}/jobs/{job_id}")
    def get_channel_job(channel: str, job_id: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _job_runner().get_job(username, channel, job_id)}

    @app.post("/api/channels/{channel}/jobs/{job_id}/cancel")
    def cancel_channel_job(channel: str, job_id: str, request: Request):
        username = _uid(request)
        return {"status": "success", "data": _job_runner().cancel_job(username, channel, job_id)}

    # =========================================================================
    # 五、图片上传与受保护媒体读取
    # =========================================================================
    @app.post("/api/assets/upload")
    def upload_image(req: UploadImageRequest, request: Request):
        _uid(request)
        url = _svc().save_uploaded_image_base64(req.image_base64)
        return {"status": "success", "data": {"url": url}}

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
        clean_id = str(image_id or "").strip()
        if not _DEAL_IMAGE_ID_RE.fullmatch(clean_id):
            raise HTTPException(status_code=404, detail="爆料图不存在")
        base_dir = cfg.deal_image_dir.resolve()
        candidate = (base_dir / f"{clean_id}.jpg").resolve()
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
