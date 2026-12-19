# -*- coding: utf-8 -*-
"""拼多多多人团互助独立路由模块：上传二维码图片、搜索列表、详情查询、跳转计数与用户共创状态反馈。"""
import asyncio
import base64
from typing import Tuple
from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from auth import extract_viewer_auth_soft
from config import logger
from models.group_help import (
    GROUP_ID_PATH_PATTERN,
    GroupFeedbackRequest,
    GroupHelpAuthRequiredError,
    GroupHelpClaimResolveRequest,
    GroupHelpClaimSubmitRequest,
    GroupHelpClaimUpdateNickRequest,
    GroupHelpInputError,
    GroupHelpMyCenterRequest,
    GroupHelpPermissionError,
    GroupHelpProfileUpdateRequest,
    GroupRewardSetRequest,
    GroupTextSubmitRequest,
    summarize_group_share_for_log,
)
from services.group_help_service import GroupHelpService, GroupHelpWorker

router = APIRouter(prefix="/api/group_help", tags=["拼多多多人团互助"])
group_help_service = GroupHelpService()
group_help_worker = GroupHelpWorker(group_help_service, interval_seconds=8.0)

_UPLOAD_SEMAPHORE = asyncio.Semaphore(4)
_MAX_REQUEST_BODY_BYTES = 15 * 1024 * 1024  # 15MB (兼容 10MB 原图的 Base64/FormData 封装开销)


class _PayloadTooLargeError(ValueError):
    pass


async def _extract_upload_payload(request: Request) -> Tuple[bytes, str, str]:
    """兼容 JSON(image_base64 + 可选 owner_token/share_text)、multipart/form-data(file) 与原始二进制流三种上传方式。"""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > _MAX_REQUEST_BODY_BYTES:
                raise _PayloadTooLargeError("上传请求体积过大，请上传 10MB 以内的图片")
        except ValueError as exc:
            if isinstance(exc, _PayloadTooLargeError):
                raise

    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        raw_body = await request.body()
        if len(raw_body) > _MAX_REQUEST_BODY_BYTES:
            raise _PayloadTooLargeError("上传请求体积过大，请上传 10MB 以内的图片")
        try:
            import json
            body = json.loads(raw_body)
        except Exception as exc:
            raise ValueError("JSON 请求体格式不正确") from exc
        if not isinstance(body, dict):
            raise ValueError("JSON 请求体格式不正确")
        b64_str = str(body.get("image_base64") or body.get("image") or "").strip()
        if not b64_str:
            raise ValueError("请提供二维码图片数据 (image_base64)")
        if "," in b64_str and b64_str.startswith("data:"):
            b64_str = b64_str.split(",", 1)[1]
        owner_token = str(body.get("owner_token") or "").strip()[:64]
        share_text = str(body.get("share_text") or "").strip()[:500]
        try:
            return base64.b64decode(b64_str), owner_token, share_text
        except Exception as exc:
            raise ValueError("图片 Base64 编码格式无效") from exc

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file") or form.get("image")
        if upload is None or not hasattr(upload, "read"):
            raise ValueError("请在表单 file 字段中上传二维码分享图片")
        owner_token = str(form.get("owner_token") or "").strip()[:64]
        share_text = str(form.get("share_text") or "").strip()[:500]
        data = await upload.read(_MAX_REQUEST_BODY_BYTES + 1)
        if len(data) > _MAX_REQUEST_BODY_BYTES:
            raise _PayloadTooLargeError("上传请求体积过大，请上传 10MB 以内的图片")
        return data, owner_token, share_text

    raw = await request.body()
    if not raw:
        raise ValueError("未检测到上传的图片内容")
    if len(raw) > _MAX_REQUEST_BODY_BYTES:
        raise _PayloadTooLargeError("上传请求体积过大，请上传 10MB 以内的图片")
    return raw, "", ""


def _extract_client_ip(request: Request) -> str:
    xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if xff:
        return xff
    xri = (request.headers.get("X-Real-IP") or "").strip()
    if xri:
        return xri
    return request.client.host if request.client else ""


@router.post("/upload")
async def upload_group_poster(request: Request):
    """
    上传拼多多多人团二维码分享图片：
    立即在受控工作线程解码二维码 -> 免登录核验 307 重定向提取 group_order_id -> 签发团长口令并写入待解析队列。
    """
    client_ip = _extract_client_ip(request)
    try:
        uid, _ = extract_viewer_auth_soft(request)
        image_bytes, owner_token, share_text = await _extract_upload_payload(request)
        async with _UPLOAD_SEMAPHORE:
            return await asyncio.to_thread(
                group_help_service.submit_poster_image,
                image_bytes,
                owner_token=owner_token,
                viewer_uid=uid,
                share_text=share_text,
                client_ip=client_ip,
            )
    except GroupHelpPermissionError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "status": "error",
                "error_code": exc.error_code,
                "error_msg": str(exc),
            },
        )
    except _PayloadTooLargeError as exc:
        return JSONResponse(
            status_code=413,
            content={
                "status": "error",
                "error_code": "payload_too_large",
                "error_msg": str(exc),
            },
        )
    except ValueError as exc:
        err_code = str(getattr(exc, "error_code", "") or "invalid_poster")
        logger.warning(
            "【多人团发团拦截】方式[poster] 客户端[%s] 错误码[%s] 原因<%s>",
            client_ip,
            err_code,
            str(exc)[:180],
        )
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "error_code": err_code,
                "error_msg": str(exc),
            },
        )


@router.post("/submit_text")
async def submit_group_text(request: Request, payload: GroupTextSubmitRequest):
    """无图发团：直接提交拼多多 ⇥...⇤ 口令或官方拼团链接，结构化核验后立即写入大厅展示。"""
    uid, _ = extract_viewer_auth_soft(request)
    client_ip = _extract_client_ip(request)
    try:
        return await asyncio.to_thread(
            group_help_service.submit_text_group,
            share_text=payload.share_text,
            goods_name=payload.goods_name,
            group_price=payload.group_price,
            original_price=payload.original_price,
            total_people=payload.total_people,
            remain_people=payload.remain_people,
            publisher_nick=str(payload.publisher_nick or ""),
            owner_token=str(payload.owner_token or "").strip(),
            viewer_uid=uid,
            client_ip=client_ip,
        )
    except GroupHelpPermissionError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "status": "error",
                "error_code": exc.error_code,
                "error_msg": str(exc),
            },
        )
    except ValueError as exc:
        err_code = str(getattr(exc, "error_code", "") or "invalid_group_text")
        logger.warning(
            "【多人团发团拦截】方式[text] 客户端[%s] 错误码[%s] 输入特征[%s] 商品名长度[%d] 原因<%s>",
            client_ip,
            err_code,
            summarize_group_share_for_log(payload.share_text),
            len(str(payload.goods_name or "")),
            str(exc)[:180],
        )
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "error_code": err_code,
                "error_msg": str(exc),
            },
        )


def _service_unavailable_response(exc: Exception, action: str) -> JSONResponse:
    logger.error("❌ 【多人团服务异常】操作[%s] 异常[%s]", action, str(exc)[:200])
    return JSONResponse(
        status_code=503,
        content={
            "status": "error",
            "error_code": "service_temporarily_unavailable",
            "error_msg": "服务暂时不可用，请稍后重试",
        },
    )


@router.get("/list")
def list_groups(
    request: Request,
    keyword: str = Query("", max_length=120, description="搜索商品名称、关键词或团单号"),
    filter_mode: str = Query("active", pattern="^(active|almost|all)$", description="筛选模式: active|almost|all"),
    offset: int = Query(0, ge=0, le=2000, description="分页偏移量"),
    limit: int = Query(20, ge=1, le=50, description="每页条数"),
):
    """获取多人团列表（仅展示已经过大模型解析出商品信息的团，同时返回当前用户下架权限状态）。"""
    uid, token_expired = extract_viewer_auth_soft(request)
    client_ip = _extract_client_ip(request)
    try:
        data = group_help_service.list_groups(
            keyword=keyword,
            filter_mode=filter_mode,
            offset=offset,
            limit=limit,
            viewer_uid=uid,
            token_expired=token_expired,
            client_ip=client_ip,
        )
    except Exception as exc:
        return _service_unavailable_response(exc, "list_groups")
    return {"status": "success", "data": data}


@router.get("/detail/{group_order_id}")
def get_group_detail(
    request: Request,
    group_order_id: str = Path(..., min_length=10, max_length=36, pattern=GROUP_ID_PATH_PATTERN),
):
    """获取单个多人团完整详情（已登录时顺带返回个人帮拼领卡状态）。"""
    uid, _ = extract_viewer_auth_soft(request)
    client_ip = _extract_client_ip(request)
    try:
        detail = group_help_service.get_group_detail(group_order_id, viewer_uid=uid, client_ip=client_ip)
        if not detail:
            return JSONResponse(
                status_code=404,
                content={"status": "error", "error_code": "not_found", "error_msg": "未找到该拼团记录"},
            )
        my_claim = group_help_service.get_my_claim_for_group(group_order_id, viewer_uid=uid)
    except Exception as exc:
        return _service_unavailable_response(exc, "get_group_detail")
    return {"status": "success", "data": detail, "my_claim": my_claim}


@router.post("/click/{group_order_id}")
def record_group_click(
    request: Request,
    group_order_id: str = Path(..., min_length=10, max_length=36, pattern=GROUP_ID_PATH_PATTERN),
):
    """记录用户点击一键跳转去参团（已登录时同步登记点击时间戳供领卡核验）。"""
    uid, _ = extract_viewer_auth_soft(request)
    client_ip = _extract_client_ip(request)
    try:
        detail = group_help_service.record_jump_click(group_order_id, viewer_uid=uid, client_ip=client_ip)
    except Exception as exc:
        return _service_unavailable_response(exc, "record_group_click")
    if not detail:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "error_code": "not_found", "error_msg": "未找到该拼团记录"},
        )
    return {"status": "success", "data": detail}


def _handle_group_help_error(exc: Exception, *, uid=None, token_expired: bool = False) -> JSONResponse:
    if isinstance(exc, GroupHelpAuthRequiredError):
        return JSONResponse(
            status_code=401,
            content={
                "status": "error",
                "error_code": exc.error_code,
                "token_expired": token_expired,
                "error_msg": str(exc),
            },
        )
    if isinstance(exc, GroupHelpPermissionError):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "status": "error",
                "error_code": exc.error_code,
                "error_msg": str(exc),
                "viewer_guard": group_help_service.get_viewer_guard(
                    viewer_uid=uid, token_expired=token_expired
                ),
            },
        )
    err_code = str(getattr(exc, "error_code", "") or "invalid_request")
    return JSONResponse(
        status_code=400,
        content={"status": "error", "error_code": err_code, "error_msg": str(exc)},
    )


@router.post("/profile/pdd_nick")
def update_pdd_nick(request: Request, payload: GroupHelpProfileUpdateRequest):
    """更新当前用户的拼多多账号名称（未带凭证时自动分配初始账号）。"""
    uid, token_expired = extract_viewer_auth_soft(request)
    client_ip = _extract_client_ip(request)
    try:
        res = group_help_service.update_user_pdd_nick(uid, payload.pdd_nick, client_ip=client_ip)
    except (GroupHelpAuthRequiredError, GroupHelpPermissionError, GroupHelpInputError, ValueError) as exc:
        return _handle_group_help_error(exc, uid=uid, token_expired=token_expired)
    resp = {"status": "success", "message": "拼多多账号名称已保存", "viewer_guard": res["viewer_guard"]}
    if res.get("auth_token"):
        resp["auth_token"] = res["auth_token"]
    return resp


@router.post("/reward/{group_order_id}")
def set_group_reward(
    request: Request,
    payload: GroupRewardSetRequest,
    group_order_id: str = Path(..., min_length=10, max_length=36, pattern=GROUP_ID_PATH_PATTERN),
):
    """团长在【我的团】按固定档位（每人 1/2/3 张）设置或追加帮拼卡。"""
    uid, token_expired = extract_viewer_auth_soft(request)
    try:
        res = group_help_service.set_group_reward(
            group_order_id=group_order_id,
            reward_per_helper=payload.reward_per_helper,
            viewer_uid=uid,
            owner_token=str(payload.owner_token or "").strip(),
        )
    except (GroupHelpAuthRequiredError, GroupHelpPermissionError, GroupHelpInputError, ValueError) as exc:
        return _handle_group_help_error(exc, uid=uid, token_expired=token_expired)
    if not res:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "error_code": "not_found", "error_msg": "未找到该拼团记录"},
        )
    return {
        "status": "success",
        "message": f"已放必成卡置顶！每人拼成得 {res['data']['reward_per_helper']} 张必成卡",
        "frozen_delta": res["frozen_delta"],
        "bonus_cards": res.get("bonus_cards", 0),
        "viewer_guard": res["viewer_guard"],
        "data": res["data"],
    }


@router.post("/claims/{group_order_id}")
def submit_help_claim(
    request: Request,
    payload: GroupHelpClaimSubmitRequest,
    group_order_id: str = Path(..., min_length=10, max_length=36, pattern=GROUP_ID_PATH_PATTERN),
):
    """帮拼用户点击「我已帮拼，领帮拼卡」登记帮拼信息与拼多多昵称，等待团长核对。"""
    uid, token_expired = extract_viewer_auth_soft(request)
    client_ip = _extract_client_ip(request)
    try:
        res = group_help_service.submit_help_claim(
            group_order_id=group_order_id,
            viewer_uid=uid,
            pdd_nick=str(payload.pdd_nick or ""),
            client_ip=client_ip,
            clicked_at=payload.clicked_at,
        )
    except (GroupHelpAuthRequiredError, GroupHelpPermissionError, GroupHelpInputError, ValueError) as exc:
        return _handle_group_help_error(exc, uid=uid, token_expired=token_expired)
    if not res:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "error_code": "not_found", "error_msg": "未找到该拼团记录"},
        )
    resp = {
        "status": "success",
        "message": "已提交登记，等待团长核对发卡",
        "claim": res["claim"],
        "viewer_guard": res["viewer_guard"],
        "data": res["data"],
    }
    if res.get("auth_token"):
        resp["auth_token"] = res["auth_token"]
    return resp


@router.post("/claims/{claim_id}/update_nick")
def update_pending_claim_nick(
    request: Request,
    payload: GroupHelpClaimUpdateNickRequest,
    claim_id: str = Path(..., min_length=8, max_length=32, pattern=r"^ghc_[A-Za-z0-9]+$"),
):
    """帮拼用户待核对期间自助修正拼多多账号名称。"""
    uid, token_expired = extract_viewer_auth_soft(request)
    try:
        res = group_help_service.update_pending_claim_nick(
            claim_id=claim_id,
            viewer_uid=uid,
            pdd_nick=payload.pdd_nick,
        )
    except (GroupHelpAuthRequiredError, GroupHelpPermissionError, GroupHelpInputError, ValueError) as exc:
        return _handle_group_help_error(exc, uid=uid, token_expired=token_expired)
    if not res:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "error_code": "not_found", "error_msg": "未找到该帮拼登记记录"},
        )
    return {
        "status": "success",
        "message": "拼多多名字已更新，正在重新核对拼单",
        "claim": res["claim"],
        "viewer_guard": res["viewer_guard"],
    }


@router.post("/claims/{claim_id}/resolve")
def resolve_help_claim(
    request: Request,
    payload: GroupHelpClaimResolveRequest,
    claim_id: str = Path(..., min_length=8, max_length=32, pattern=r"^ghc_[A-Za-z0-9]+$"),
):
    """团长在【我的团】核对拼多多后确认发卡或驳回。"""
    uid, token_expired = extract_viewer_auth_soft(request)
    try:
        res = group_help_service.resolve_help_claim(
            claim_id=claim_id,
            decision=payload.decision,
            viewer_uid=uid,
            owner_token=str(payload.owner_token or "").strip(),
        )
    except (GroupHelpAuthRequiredError, GroupHelpPermissionError, GroupHelpInputError, ValueError) as exc:
        return _handle_group_help_error(exc, uid=uid, token_expired=token_expired)
    if not res:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "error_code": "not_found", "error_msg": "未找到该帮拼登记记录"},
        )
    if payload.decision == "confirm":
        if res["claim"].get("is_starter_bonus"):
            msg = f"已确认拼成，平台已向「{res['claim']['helper_pdd_nick']}」送出 1 张必成卡（不扣你的卡）"
        else:
            msg = f"已确认拼成，已向「{res['claim']['helper_pdd_nick']}」发放必成卡"
    else:
        msg = "已标记未核对到，本次未发卡"
    return {
        "status": "success",
        "message": msg,
        "claim": res["claim"],
        "granted_cards": res["granted_cards"],
        "viewer_guard": res["viewer_guard"],
        "data": res["data"],
    }


@router.post("/my_center")
def get_my_help_center(request: Request, payload: GroupHelpMyCenterRequest):
    """获取【我的团】中心数据：帮拼卡余额、昵称、待核对红点申请及个人帮拼记录。"""
    uid, token_expired = extract_viewer_auth_soft(request)
    try:
        data = group_help_service.get_my_help_center(
            viewer_uid=uid,
            owner_tokens=payload.owner_tokens,
            token_expired=token_expired,
        )
    except Exception as exc:
        return _service_unavailable_response(exc, "get_my_help_center")
    return {"status": "success", "data": data}


@router.post("/feedback/{group_order_id}")
def submit_group_feedback(
    request: Request,
    payload: GroupFeedbackRequest,
    group_order_id: str = Path(..., min_length=10, max_length=36, pattern=GROUP_ID_PATH_PATTERN),
):
    """
    用户共创维护多人团状态（极简防恶意下架）：
    - mark_full / mark_expired / 差1人时 joined_one: 非团长自动分配初始账号并受下架权限管控
    - 差>=2人时 joined_one: 免登录可用，被禁下架权限用户仍可使用
    - 团长本人恢复上架 set_remain>=1: 自动对错误下架该团的非团长账号计数 +1（满 2 次停用下架权限）
    """
    uid, token_expired = extract_viewer_auth_soft(request)
    client_ip = _extract_client_ip(request)
    try:
        res = group_help_service.submit_feedback_detailed(
            group_order_id=group_order_id,
            action=payload.action,
            remain_people=payload.remain_people,
            viewer_uid=uid,
            owner_token=str(payload.owner_token or "").strip(),
            client_ip=client_ip,
        )
    except (GroupHelpAuthRequiredError, GroupHelpPermissionError, GroupHelpInputError, ValueError) as exc:
        if isinstance(exc, ValueError) and not getattr(exc, "error_code", ""):
            return JSONResponse(
                status_code=400,
                content={"status": "error", "error_code": "invalid_feedback", "error_msg": str(exc)},
            )
        return _handle_group_help_error(exc, uid=uid, token_expired=token_expired)

    if not res:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "error_code": "not_found", "error_msg": "未找到该拼团记录"},
        )
    msg = (
        "已恢复上架大厅！系统已记录对方的误标行为"
        if res.get("penalized_saboteur")
        else "状态已更新，谢谢提醒大家！"
    )
    resp = {
        "status": "success",
        "message": msg,
        "penalized_saboteur": bool(res.get("penalized_saboteur")),
        "refunded_cards": int(res.get("refunded_cards") or 0),
        "pending_refund_cards": int(res.get("pending_refund_cards") or 0),
        "viewer_guard": res.get("viewer_guard"),
        "data": res["data"],
    }
    if res.get("auth_token"):
        resp["auth_token"] = res["auth_token"]
    return resp


@router.get("/poster/{group_order_id}")
def get_group_poster(
    group_order_id: str = Path(..., min_length=10, max_length=36, pattern=GROUP_ID_PATH_PATTERN),
):
    """获取多人团分享海报图片。"""
    path = group_help_service.get_poster_file_path(group_order_id)
    if not path:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "error_code": "poster_not_found", "error_msg": "未找到海报图片"},
            headers={"Cache-Control": "no-store"},
        )
    return FileResponse(str(path), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
