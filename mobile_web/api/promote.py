# -*- coding: utf-8 -*-
"""
转链接口路由：令牌校验本人身份，服务解析数字归因或平台渠道资格。
"""
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from auth import get_optional_uid
from api.home import product_stats_buffer
from api.user import user_service
from pydantic import BaseModel, ConfigDict, Field
from public_boundary import (
    require_coupon_code,
    require_item_code,
    resolve_internal_product_keys,
)
from services.promote_service import PromoteService
from services.product_stats_service import extract_actor_key

router = APIRouter(prefix="/api/promote", tags=["推广生链与归因"])
promote_service = PromoteService(user_service=user_service)


def _resolve_request_promo_uid(req_uid: Optional[str], current_uid: Optional[str]) -> Optional[str]:
    """仅当调用方显式要求本人归因且已开启推手模式时，才启用个人推广身份与渠道备案门禁。"""
    clean_req_uid = req_uid.strip() if isinstance(req_uid, str) and req_uid.strip() else ""
    if clean_req_uid and clean_req_uid != current_uid:
        raise HTTPException(status_code=403, detail="推广归因必须使用本人已验证身份")
    if not current_uid or not clean_req_uid:
        return None
    return current_uid if user_service.is_promoter_mode_enabled(current_uid) else None


class ConvertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_code: Optional[str] = Field(None, min_length=8, max_length=256)
    coupon_code: Optional[str] = Field(None, min_length=8, max_length=256)
    uid: Optional[str] = Field(None, max_length=64)
    title: Optional[str] = Field(None, max_length=200)
    price: Optional[float] = None
    coupon_amount: Optional[float] = None


@router.post("/convert")
def convert_link(request: Request, req: ConvertRequest, current_uid: Optional[str] = Depends(get_optional_uid)):
    """
    个人身份由服务端解析；仅在用户主动开启推手模式且请求个人归因时校验渠道授权，默认走站长公共领券通道。
    """
    promo_uid = _resolve_request_promo_uid(req.uid, current_uid)
    has_item = bool(req.item_code and req.item_code.strip())
    has_coupon = bool(req.coupon_code and req.coupon_code.strip())
    if has_item == has_coupon:
        raise HTTPException(status_code=400, detail="请提供唯一有效的商品编号或优惠券编号")
    if has_coupon:
        plat, cid, dg = require_coupon_code(req.coupon_code)
        return promote_service.redeem_deal_coupon(plat, cid, dg)

    plat, cid = require_item_code(req.item_code)
    plat, gid, gsign = resolve_internal_product_keys(plat, cid)
    goods_key = gsign or gid
    res = promote_service.convert_link(
        platform=plat,
        goods_id_or_sign=goods_key,
        goods_id=gid or None,
        goods_sign=gsign or None,
        product_url=None,
        uid=promo_uid,
        title=req.title,
        price=req.price,
        coupon_amount=req.coupon_amount,
    )
    if isinstance(res, dict) and res.get("status") == "success":
        pid = gid or gsign
        if pid:
            product_stats_buffer.record(plat, pid, "intent", extract_actor_key(request, current_uid))
    return res


class UniversalConvertRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000, description="用户粘贴的商品链接、推广链接、口令或分享文案")
    platform: str = Field("auto", max_length=32, pattern="^[a-z][a-z0-9_]*$")
    uid: Optional[str] = Field(None, max_length=64)


@router.post("/universal")
def universal_convert_link(
    request: Request,
    req: UniversalConvertRequest,
    current_uid: Optional[str] = Depends(get_optional_uid),
):
    """
    万能转链与商品详情反查接口：
    支持智能识别（platform='auto'）或指定平台（'pdd' / 'jd' / 'taobao'），
    将用户自带链接、已有推广短链或淘口令/京口令转换为可用链接；开启推手模式时按本人归因，默认走公共通道免备案。
    """
    promo_uid = _resolve_request_promo_uid(req.uid, current_uid)
    res = promote_service.universal_convert(
        raw_text=req.text,
        platform=req.platform,
        uid=promo_uid,
    )
    if isinstance(res, dict) and res.get("status") == "success" and isinstance(res.get("product"), dict):
        prod = res["product"]
        plat = res.get("platform") or prod.get("platform") or ""
        pid = str(prod.get("product_id") or prod.get("goods_id") or prod.get("goods_sign") or "").strip()
        if plat and pid:
            product_stats_buffer.record(plat, pid, "intent", extract_actor_key(request, current_uid))
    return res


