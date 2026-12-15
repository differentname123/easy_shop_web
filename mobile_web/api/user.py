# -*- coding: utf-8 -*-
"""
用户中心接口路由：推手手机号合规注册/登录、时效凭证验证与多平台渠道备案授权
"""
from typing import Optional
from fastapi import APIRouter, Query, Depends, Header, HTTPException, status
from models.user import PromoterModeDTO, RegisterOrLoginDTO
from services.user_service import UserService
from auth import get_current_uid, verify_access_token

router = APIRouter(prefix="/api/user", tags=["用户与授权"])
user_service = UserService()


@router.post("/register_or_login")
def register_or_login(
    req: RegisterOrLoginDTO,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """
    手机号注册与登录一体化接口
    - 若携带有效未绑手机初始账号凭证且提交新手机号：原地升级绑定，零搬家保留资产；
    - 登录已有手机号时纯净切换账号，不做跨号合并；失效旧凭证不阻断正常登录。
    """
    cur_uid = verify_access_token(authorization) if authorization else None
    res = user_service.register_or_login(
        phone=req.phone,
        password=req.password,
        nickname=req.nickname,
        invite_code=req.invite_code,
        mode=req.mode,
        current_uid=cur_uid,
    )
    if res.get("status") != "success":
        raise HTTPException(status_code=400, detail=res.get("error_msg", "操作失败"))
    return res


@router.get("/info")
def get_user_info(
    current_uid: str = Depends(get_current_uid),
    uid: Optional[str] = Query(None, description="推手唯一UID (兼容参数，服务端严格校验)"),
):
    """
    获取当前登录推手信息及各平台授权状态 (手机号脱敏返回)
    - 必须携带有效 Authorization Bearer 或 Token，严禁任何未授权匿名手机号探针探测。
    """
    if uid and uid.strip() != current_uid:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权查询非本人名下的用户资料")

    res = user_service.get_user_info(uid=current_uid)
    if res.get("status") != "success":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=res.get("error_msg", "用户不存在"))
    return res


@router.post("/promoter_mode")
def update_promoter_mode(
    req: PromoterModeDTO,
    current_uid: str = Depends(get_current_uid),
):
    """显式开启或关闭当前登录用户的推手模式。"""
    res = user_service.set_promoter_mode(uid=current_uid, enabled=req.enabled)
    if res.get("status") != "success":
        code = status.HTTP_404_NOT_FOUND if res.get("error_msg") == "用户不存在" else status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code, detail=res.get("error_msg", "设置失败"))
    return res


@router.get("/auth")
def check_or_get_auth(
    current_uid: str = Depends(get_current_uid),
    uid: Optional[str] = Query(None, description="用户唯一UID (兼容参数)"),
    platform: str = Query("pdd", max_length=32, pattern="^[a-z][a-z0-9_]*$", description="平台代码"),
    force: bool = Query(False, description="主动重新核验，绕过授权状态缓存"),
    check_only: bool = Query(False, description="只核验状态，不生成授权邀请链接"),
):
    """
    查询当前认证推手授权状态；非 check_only 的未授权请求同时获取备案入口。
    """
    if uid and uid.strip() != current_uid:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权操作非本人名下的备案授权")
    return user_service.check_and_get_auth(uid=current_uid, platform=platform, force=force, check_only=check_only)
