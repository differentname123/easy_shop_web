# -*- coding: utf-8 -*-
"""移动端服务装配入口：HTTP 基础设施、路由与静态页面。"""
if __name__ == "__main__":
    from run import main
    raise SystemExit(main())

import asyncio
import os
import re
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from services.seo_ssr import (
    has_topic_slug,
    render_deal_topic_html,
    render_deals_index_html,
    render_group_help_page_html,
    render_home_page_html,
    render_sitemap_xml,
)
from infrastructure.api_governance import GLOBAL_UPSTREAM_HEALTH, set_process_role
from infrastructure.logging_utils import configure_logging, format_exc_summary
from infrastructure.mongo import close_shared_db
from infrastructure.search_meili import MeiliSyncWorker
from infrastructure.transport import configure_transport
from services.detail_prefetch import DetailPrefetcher
from services.deal_submit_worker import DealSubmitWorker
from services.order_service import OrderSyncWorker

from config import logger, settings
from adapters import get_adapter, get_all_platforms, PlatformUnavailableError
from api.home import router as home_router
from api.goods import router as goods_router
from api.user import router as user_router
from api.promote import router as promote_router
from api.order import router as order_router, order_service
from api.group_help import router as group_help_router, group_help_worker
from api.favorite import router as favorite_router
from api.deal_submit import router as deal_submit_router
from public_boundary import PublicBoundaryMiddleware

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
GROUP_HELP_ENABLED = True  # 多人团互助独立模块总开关，置为 False 即可一键下线
_ALLOWED_CORS_ORIGINS = (
    "https://www.shop.easyeverything.cn",
    "https://shop.easyeverything.cn",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8001",
    "http://localhost:8000",
    "http://localhost:8001",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    set_process_role("web")
    configure_logging(settings)
    configure_transport(dns_mode=settings.pdd_dns_mode, trust_env=settings.pdd_trust_env)

    from api.home import product_service, product_stats_buffer
    from api.goods import product_service as goods_service

    services = tuple(dict.fromkeys((product_service, goods_service)))
    for service in services:
        start_writes = getattr(service, "start_background_writes", None)
        if callable(start_writes):
            start_writes()
    prefetcher = None
    warmup_thread = None
    order_sync_worker = None
    meili_sync_worker = None
    deal_submit_worker = None
    gh_worker_started = False
    warmup_stop = threading.Event()
    app.state.detail_prefetcher = None
    app.state.order_sync_worker = None
    app.state.meili_sync_worker = None
    app.state.deal_submit_worker = None

    def warm_connections():
        # 预取关闭时保留旧的首榜预热，但线程及其摘要写入必须随 lifespan 回收。
        for platform in get_all_platforms():
            if warmup_stop.is_set():
                return
            if not platform["active"]:
                continue
            adapter = None
            try:
                adapter = get_adapter(platform["code"])
                adapter.warmup()
            except Exception as exc:
                logger.debug(
                    "【系统预热】平台[%s] 预热连接与索引未就绪 | 异常<%s> 排查方向<请检查MongoDB或上游网关连通性>",
                    platform["code"], format_exc_summary(exc),
                )
            if adapter is None:
                continue
            if warmup_stop.is_set():
                return
            if platform.get("capabilities", {}).get("recommend", True):
                try:
                    if adapter.channels:
                        product_service.get_home_recommendations(
                            platform=platform["code"], channel_type=adapter.channels[0]["channel_type"],
                            offset=0, limit=20,
                        )
                except Exception as exc:
                    logger.warning(
                        "❌ 【系统预热异常】正在预热平台首页推荐流时发生异常 | 平台[%s] 异常<%s> 排查方向<请检查平台配置、上游接口连通性或数据库状态>",
                        platform["code"], format_exc_summary(exc),
                    )

    try:
        if settings.detail_prefetch_enabled:
            prefetcher = DetailPrefetcher(
                product_service, seed_enabled=settings.warmup_enabled,
                interval_seconds=settings.detail_prefetch_interval_seconds,
                platform_provider=get_all_platforms, adapter_provider=get_adapter,
            )
            for service in services:
                service.prefetcher = prefetcher
            app.state.detail_prefetcher = prefetcher
            prefetcher.start()
        elif settings.warmup_enabled:
            warmup_thread = threading.Thread(target=warm_connections, name="platform-warmup", daemon=False)
            warmup_thread.start()
        gh_flag = getattr(settings, "group_help_worker_enabled", None)
        order_flag = getattr(settings, "order_sync_worker_enabled", None)
        gh_worker_on = GROUP_HELP_ENABLED and (
            gh_flag if gh_flag is not None else (settings.detail_prefetch_enabled or settings.warmup_enabled)
        )
        order_worker_on = (
            order_flag if order_flag is not None else (settings.detail_prefetch_enabled or settings.warmup_enabled)
        )
        if gh_worker_on:
            group_help_worker.start()
            gh_worker_started = True
        if order_worker_on:
            order_sync_worker = OrderSyncWorker(order_service)
            app.state.order_sync_worker = order_sync_worker
            order_sync_worker.start()
        meili_worker_on = bool(getattr(settings, "meilisearch_enabled", True)) and (
            settings.detail_prefetch_enabled or settings.warmup_enabled
        )
        if meili_worker_on:
            meili_sync_worker = MeiliSyncWorker(lambda: getattr(product_service, "repo", None))
            app.state.meili_sync_worker = meili_sync_worker
            meili_sync_worker.start()
        ds_flag = getattr(settings, "deal_submit_worker_enabled", None)
        deal_submit_worker_on = (
            ds_flag if ds_flag is not None else (settings.detail_prefetch_enabled or settings.warmup_enabled)
        )
        if deal_submit_worker_on:
            from api.deal_submit import deal_submit_service

            deal_submit_worker = DealSubmitWorker(
                submit_service=deal_submit_service,
                on_formal_updated=(meili_sync_worker.wake if meili_sync_worker is not None else None),
            )
            app.state.deal_submit_worker = deal_submit_worker
            deal_submit_worker.start()
        product_stats_buffer.start()
        yield
    finally:
        warmup_stop.set()
        await asyncio.to_thread(product_stats_buffer.stop)
        if deal_submit_worker is not None:
            await asyncio.to_thread(deal_submit_worker.stop)
            app.state.deal_submit_worker = None
        if meili_sync_worker is not None:
            await asyncio.to_thread(meili_sync_worker.stop)
            app.state.meili_sync_worker = None
        if order_sync_worker is not None:
            await asyncio.to_thread(order_sync_worker.stop)
            app.state.order_sync_worker = None
        await asyncio.to_thread(order_service.wait_for_sync_threads)
        if gh_worker_started:
            await asyncio.to_thread(group_help_worker.stop)
        from services.group_help_service import close_pdd_link_session
        close_pdd_link_session()
        if prefetcher is not None:
            # stop 先封 admission/set Event/丢排队项，再完整 join；同步 I/O 由自身超时返回。
            await asyncio.to_thread(prefetcher.stop)
        if warmup_thread is not None:
            await asyncio.to_thread(warmup_thread.join)
        for service in services:
            await asyncio.to_thread(service.wait_for_background_writes)
        # 在 worker 和兼容摘要线程真正退出之前，不得解除绑定导致请求回退到旧线程路径。
        if prefetcher is not None:
            for service in services:
                if service.prefetcher is prefetcher:
                    service.prefetcher = None
        app.state.detail_prefetcher = None
        await asyncio.to_thread(close_shared_db)


def _request_path(request) -> str:
    """保留中文查询日志可读性，但不记录兼容查询参数中的认证凭据。"""
    sensitive = {"token", "auth_token", "access_token", "password", "authorization"}
    pairs = urllib.parse.parse_qsl(request.url.query, keep_blank_values=True)
    query = "&".join(f"{key}={'[REDACTED]' if key.lower() in sensitive else value}" for key, value in pairs)
    return (request.url.path + ("?" + query if query else "")).replace("\n", "\\n").replace("\r", "\\r")


def _html_page(filename: str, fallback: str):
    path = os.path.join(STATIC_DIR, filename)
    if os.path.isfile(path):
        return FileResponse(path, media_type="text/html", headers={"Cache-Control": "no-cache"})
    return HTMLResponse(f"<h2>{fallback}</h2>")


_TEMPLATE_CACHE_LOCK = threading.Lock()
_TEMPLATE_CACHE = {}


def _read_static_text_cached(filename: str):
    path = os.path.join(STATIC_DIR, filename)
    if not os.path.isfile(path):
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    with _TEMPLATE_CACHE_LOCK:
        cached = _TEMPLATE_CACHE.get(filename)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        _TEMPLATE_CACHE[filename] = (mtime, text)
        return text


_SAFE_GUIDE_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\.(?:html|css)$")
_SAFE_DEAL_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\.html$")


def create_app() -> FastAPI:
    enable_docs = str(getattr(settings, "log_level", "INFO") or "INFO").strip().upper() == "DEBUG"
    application = FastAPI(
        title="好价商品 · 隐藏大券与实时捡漏爆料",
        description="隐藏内部券筛选、真实单价对比、手把手领券买法与实时爆料",
        version="2.0.0",
        lifespan=lifespan,
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )
    application.add_middleware(PublicBoundaryMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(_ALLOWED_CORS_ORIGINS),
        allow_credentials=False,
        allow_methods=["GET", "POST", "HEAD", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    application.add_middleware(GZipMiddleware, minimum_size=500)

    @application.exception_handler(PlatformUnavailableError)
    async def unavailable_platform(request, exc):
        return JSONResponse(status_code=400, content={
            "status": "error", "error_code": "platform_unavailable", "error_msg": str(exc),
        })

    @application.middleware("http")
    async def request_log_middleware(request, call_next):
        started = time.perf_counter()
        forwarded = request.headers.get("x-forwarded-for")
        client = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "127.0.0.1")
        req_path = _request_path(request)
        path_only = request.url.path
        is_noisy_asset = path_only.startswith("/static/") or path_only in (
            "/favicon.ico", "/apple-touch-icon.png", "/manifest.json", "/health", "/api/system/upstream-health",
        )
        try:
            response = await call_next(request)
        except Exception as exc:
            duration = (time.perf_counter() - started) * 1000
            logger.error(
                "❌ 【HTTP请求异常】处理客户端请求时发生未捕获异常 | 客户端[%s] 接口[%s %s] 耗时[%.1fms] 异常<%s> 排查方向<请结合上方业务日志排查对应接口或下游依赖>",
                client, request.method, req_path, duration, format_exc_summary(exc),
            )
            raise
        duration = (time.perf_counter() - started) * 1000
        status_code = response.status_code
        if status_code >= 500:
            logger.error(
                "❌ 【HTTP请求异常】接口返回服务端错误 | 客户端[%s] 接口[%s %s] 状态[%d] 耗时[%.1fms] 排查方向<请检查服务端异常日志或下游依赖状态>",
                client, request.method, req_path, status_code, duration,
            )
        elif status_code == 404 and not path_only.startswith("/api/"):
            logger.debug(
                "【未命中路径】客户端[%s] 接口[%s %s] 状态[%d] 耗时[%.1fms]",
                client, request.method, req_path, status_code, duration,
            )
        elif status_code >= 400:
            logger.warning(
                "【HTTP请求告警】接口返回客户端或鉴权错误 | 客户端[%s] 接口[%s %s] 状态[%d] 耗时[%.1fms] 排查方向<请检查请求参数、登录Token或访问路径>",
                client, request.method, req_path, status_code, duration,
            )
        elif is_noisy_asset and duration < 1000:
            logger.debug(
                "【静态资源】客户端[%s] 接口[%s %s] 状态[%d] 耗时[%.1fms]",
                client, request.method, req_path, status_code, duration,
            )
        elif duration >= 3000:
            logger.warning(
                "【HTTP慢请求】接口响应耗时过长 | 客户端[%s] 接口[%s %s] 状态[%d] 耗时[%.1fms] 排查方向<可能发生上游网关慢响应或重试，请结合业务日志排查>",
                client, request.method, req_path, status_code, duration,
            )
        else:
            logger.info(
                "【HTTP请求】客户端[%s] 接口[%s %s] 状态[%d] 耗时[%.1fms]",
                client, request.method, req_path, status_code, duration,
            )
        return response

    for router in (home_router, goods_router, user_router, promote_router, order_router, favorite_router, deal_submit_router):
        application.include_router(router)
    if GROUP_HELP_ENABLED:
        application.include_router(group_help_router)
    if os.path.isdir(STATIC_DIR):
        application.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @application.get("/favicon.ico")
    def favicon():
        icon_path = os.path.join(STATIC_DIR, "icons", "icon-192.png")
        if os.path.isfile(icon_path):
            return FileResponse(icon_path, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})
        return Response(content=b"", media_type="image/x-icon")

    @application.get("/apple-touch-icon.png")
    def apple_touch_icon():
        icon_path = os.path.join(STATIC_DIR, "icons", "apple-touch-icon.png")
        if os.path.isfile(icon_path):
            return FileResponse(icon_path, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})
        return Response(content=b"", media_type="image/png")

    @application.get("/manifest.json")
    def web_manifest():
        manifest_path = os.path.join(STATIC_DIR, "manifest.json")
        if os.path.isfile(manifest_path):
            return FileResponse(manifest_path, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})
        return JSONResponse(content={})

    @application.api_route("/sitemap.xml", methods=["GET", "HEAD"])
    def sitemap_xml():
        return Response(
            content=render_sitemap_xml(),
            media_type="application/xml; charset=utf-8",
            headers={"Cache-Control": "public, max-age=1800"},
        )

    @application.api_route("/guide/{filename}", methods=["GET", "HEAD"])
    def guide_static_page(filename: str):
        if not _SAFE_GUIDE_FILE_RE.fullmatch(filename or ""):
            return Response(status_code=404)
        file_path = os.path.join(STATIC_DIR, "guide", filename)
        if not os.path.isfile(file_path):
            return Response(status_code=404)
        media = "text/css; charset=utf-8" if filename.endswith(".css") else "text/html; charset=utf-8"
        return FileResponse(file_path, media_type=media, headers={"Cache-Control": "public, max-age=3600"})

    @application.api_route("/deals", methods=["GET", "HEAD"], response_class=HTMLResponse)
    @application.api_route("/deals/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def deals_index_page():
        return HTMLResponse(
            content=render_deals_index_html(),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "public, max-age=1800"},
        )

    @application.api_route("/deals/{filename}", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def deals_hub_page(filename: str):
        if not _SAFE_DEAL_FILE_RE.fullmatch(filename or ""):
            return Response(status_code=404)
        slug = filename[:-5]
        if not has_topic_slug(slug):
            return Response(status_code=404)
        rendered = render_deal_topic_html(slug)
        if rendered is None:
            return Response(status_code=404)
        return HTMLResponse(
            content=rendered,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "public, max-age=1800"},
        )

    @application.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def index_page():
        base_html = _read_static_text_cached("index.html")
        if base_html is None:
            return HTMLResponse("<h2>移动端页面正在构建中...</h2>")
        return HTMLResponse(
            content=render_home_page_html(base_html),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    @application.api_route("/detail", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def detail_page():
        return _html_page("detail.html", "商品详情页构建中...")

    @application.api_route("/favorites", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def favorites_page():
        return _html_page("favorites.html", "我的收藏页面正在构建中...")

    @application.api_route("/submit_deal", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def submit_deal_page():
        return _html_page("submit_deal.html", "好价爆料页面正在构建中...")

    if GROUP_HELP_ENABLED:
        @application.api_route("/group_help", methods=["GET", "HEAD"], response_class=HTMLResponse)
        def group_help_page():
            base_html = _read_static_text_cached("group_help.html")
            if base_html is None:
                return HTMLResponse("<h2>多人团互助页面正在构建中...</h2>")
            return HTMLResponse(
                content=render_group_help_page_html(base_html),
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "no-cache"},
            )

    @application.api_route("/health", methods=["GET", "HEAD"])
    def health_check():
        return {"status": "ok", "service": "mobile_web_service"}

    @application.get("/api/system/upstream-health")
    def upstream_health_check():
        return GLOBAL_UPSTREAM_HEALTH.get_combined_health_report()

    return application


app = create_app()
