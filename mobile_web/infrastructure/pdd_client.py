# -*- coding: utf-8 -*-
"""Local PDD runtime subset extracted from app/pdd_utils.py.

Keeps the mobile web gateway/protocol behavior without shared configuration or
logger setup. DNS optimization is installed only by configure_transport().
"""

import hashlib
import json
import time

from infrastructure.api_governance import (
    GLOBAL_QUOTA_PACER,
    GLOBAL_UPSTREAM_HEALTH,
    QuotaPaceBacklogError,
    is_real_requests_session,
)
from infrastructure.logging_utils import logger
from infrastructure.transport import create_http_session
from models.order import build_netted_commission_fields, cents_to_decimal_yuan

# Session/pool construction performs no requests, configuration reads or writes.
_PDD_SESSION = create_http_session(
    pool_connections=30,
    pool_maxsize=100,
    max_retries=1,
    headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json",
    },
)
_PDD_ADAPTER = _PDD_SESSION.adapters["https://"]


def warmup(http_session=None):
    """Best-effort connection-pool warmup, invoked explicitly at startup."""
    try:
        (http_session or _PDD_SESSION).head("https://gw-api.pinduoduo.com", timeout=3.0)
    except Exception as exc:
        logger.debug("【连接池预热】拼多多网关连接池预热未完成，首次请求时将自动重连 | 异常<%s>", type(exc).__name__)


def make_custom_parameters(uid=None, extra_custom=None):
    """
    通用参数序列化：构建拼多多标准 custom_parameters 字符串
    """
    custom_dict = {}
    if uid is not None and str(uid).strip():
        custom_dict["uid"] = str(uid).strip()
    if extra_custom and isinstance(extra_custom, dict):
        custom_dict.update(extra_custom)

    if not custom_dict:
        return None

    return json.dumps(custom_dict, ensure_ascii=False, separators=(',', ':'))

def extract_short_url(response_dict):
    """
    通用提取器：从各类转链/生链返回结果中提取最优短链接
    """
    if not isinstance(response_dict, dict):
        return None
    return (
        response_dict.get("mobile_short_url")
        or response_dict.get("short_url")
        or response_dict.get("url")
    )

class PddApiError(RuntimeError):
    """保留拼多多网关或网络错误码的 RuntimeError 子类。"""

    def __init__(self, message: str, *, error_code: str = "", sub_code: str = ""):
        super().__init__(message)
        self.error_code = str(error_code or "").strip()
        self.sub_code = str(sub_code or "").strip()


def call_pdd_api(client_id, client_secret, api_type, business_params=None, timeout=(2.5, 4.0), http_session=None):
    """
    拼多多网关核心请求与 MD5 自动签名引擎 (使用连接池加速)
    """
    url = "https://gw-api.pinduoduo.com/api/router"
    business_params = business_params or {}

    # 1. 过滤并组装初始参数
    raw_params = {
        "type": api_type,
        "client_id": client_id,
        "timestamp": str(int(time.time())),
        "data_type": "JSON",
        "version": "V1"
    }
    raw_params.update({k: v for k, v in business_params.items() if v is not None})

    # 2. 参数彻底扁平化/字符串化（防止 Java 网关解析类型歧义）
    params = {}
    for key, val in raw_params.items():
        if isinstance(val, bool):
            params[key] = "true" if val else "false"
        elif isinstance(val, (list, dict)):
            params[key] = json.dumps(val, ensure_ascii=False, separators=(',', ':'))
        else:
            params[key] = str(val)

    # 3. 字典序排列后加盐计算 MD5 签名
    sign_str = client_secret
    for key in sorted(params.keys()):
        sign_str += f"{key}{params[key]}"
    sign_str += client_secret

    params["sign"] = hashlib.md5(sign_str.encode("utf-8")).hexdigest().upper()

    # 4. 发起 HTTP POST 请求 (连接池复用 + 全局配额错峰)
    session = http_session if http_session is not None else _PDD_SESSION
    is_real = is_real_requests_session(session)
    t0 = time.perf_counter()
    try:
        GLOBAL_QUOTA_PACER.pace(
            "pdd_official",
            str(client_id or "default"),
            0.08,
            http_session=session,
            foreground_max_wait=2.0,
            background_max_wait=10.0,
        )
    except QuotaPaceBacklogError:
        GLOBAL_UPSTREAM_HEALTH.record_call(
            "pdd",
            "pdd_official",
            str(api_type),
            outcome="rate_limit",
            latency_ms=0.0,
            error_code="QUOTA_PACE_BACKLOG",
            allow_persist=is_real,
        )
        raise PddApiError("拼多多请求过于频繁，请稍后重试", error_code="QUOTA_PACE_BACKLOG")

    try:
        response = session.post(
            url,
            json=params,
            headers={"Content-Type": "application/json;charset=utf-8"},
            timeout=timeout
        )
        response.raise_for_status()
        result = response.json()
    except Exception as e:
        dt_ms = (time.perf_counter() - t0) * 1000.0
        GLOBAL_UPSTREAM_HEALTH.record_call(
            "pdd",
            "pdd_official",
            str(api_type),
            outcome="error",
            latency_ms=dt_ms,
            error_code="NETWORK_ERROR",
            allow_persist=is_real,
        )
        raise PddApiError(f"拼多多网络请求层崩溃: {str(e)}", error_code="NETWORK_ERROR")

    dt_ms = (time.perf_counter() - t0) * 1000.0
    # 5. 网关级与业务级错误校验拦截
    if "error_response" in result:
        err_resp = result["error_response"]
        error_msg = err_resp.get("error_msg", "未知业务错误")
        sub_msg = err_resp.get("sub_msg", "")
        error_code = err_resp.get("error_code", "")
        sub_code = err_resp.get("sub_code", "")
        full_error = f"[{error_code}:{sub_code}] {error_msg} - {sub_msg}".strip(" -:")
        err_text_lower = f"{error_msg} {sub_msg}".lower()
        is_rate_limit = (
            str(error_code) in ("50002", "70031", "70032")
            or any(kw in err_text_lower for kw in ("频次", "限流", "qps"))
        )
        mapped_code = "RATE_LIMIT" if is_rate_limit else str(error_code or "")
        GLOBAL_UPSTREAM_HEALTH.record_call(
            "pdd",
            "pdd_official",
            str(api_type),
            outcome="rate_limit" if is_rate_limit else "error",
            latency_ms=dt_ms,
            error_code=mapped_code or str(sub_code or "UPSTREAM_ERROR"),
            error_msg=str(error_msg or "")[:120],
            allow_persist=is_real,
        )
        raise PddApiError(
            f"PDD网关拒绝: {full_error}",
            error_code=mapped_code,
            sub_code=str(sub_code or ""),
        )

    GLOBAL_UPSTREAM_HEALTH.record_call(
        "pdd",
        "pdd_official",
        str(api_type),
        outcome="success",
        latency_ms=dt_ms,
        allow_persist=is_real,
    )
    return result

def clean_goods_item(raw_data, source_type=""):
    """
    通用商品数据清洗：抹平单品详情、全网搜索、智能推荐接口字段差异
    """
    if not raw_data or not isinstance(raw_data, dict):
        return None

    min_group_price = raw_data.get("min_group_price", 0)
    coupon_discount = raw_data.get("coupon_discount", 0)
    promotion_rate = raw_data.get("promotion_rate", 0)
    effective_coupon = 0 if raw_data.get("has_coupon") is False else coupon_discount

    # 计算预估佣金（分），防止券额异常大于拼团价算出负佣金
    estimated_commission = int(max(0, min_group_price - effective_coupon) * promotion_rate / 1000) if promotion_rate > 0 else 0

    return {
        "goods_id": raw_data.get("goods_id", 0),
        "goods_sign": raw_data.get("goods_sign", ""),
        "goods_name": raw_data.get("goods_name", ""),
        "goods_desc": raw_data.get("goods_desc", ""),
        "category_name": raw_data.get("category_name", ""),
        "brand_name": raw_data.get("brand_name", ""),
        "goods_thumbnail_url": raw_data.get("goods_thumbnail_url", ""),
        "goods_image_url": raw_data.get("goods_image_url", ""),
        "min_group_price": min_group_price,  # 拼团最低价(分)
        "min_group_price_yuan": round(min_group_price / 100.0, 2),
        "min_normal_price": raw_data.get("min_normal_price", min_group_price),
        "promotion_rate": promotion_rate,  # 千分比，如 200 代表 20%
        "estimated_commission": estimated_commission,  # 预估佣金(分)
        "estimated_commission_yuan": round(estimated_commission / 100.0, 2),
        "sales_tip": raw_data.get("sales_tip", "0"),
        "unified_tags": raw_data.get("unified_tags", []),
        "mall_name": raw_data.get("mall_name", ""),
        "merchant_type": raw_data.get("merchant_type", 1),
        "desc_txt": raw_data.get("desc_txt", "平"),
        "serv_txt": raw_data.get("serv_txt", "平"),
        "lgst_txt": raw_data.get("lgst_txt", "平"),
        "has_coupon": raw_data.get("has_coupon", False),
        "coupon_discount": coupon_discount,
        "coupon_discount_yuan": round(coupon_discount / 100.0, 2),
        "coupon_min_order_amount": raw_data.get("coupon_min_order_amount", 0),
        "coupon_remain_quantity": raw_data.get("coupon_remain_quantity", 0),
        "coupon_total_quantity": raw_data.get("coupon_total_quantity", 0),
        "coupon_start_time": raw_data.get("coupon_start_time", 0),
        "coupon_end_time": raw_data.get("coupon_end_time", 0),
        "has_mall_coupon": raw_data.get("has_mall_coupon", False),
        "search_id": raw_data.get("search_id", ""),
        "_source_api": source_type,
        "_raw_data": raw_data
    }

def clean_order_item(order):
    """
    通用订单数据清洗：提取推手归属、状态映射、分转元算费
    """
    raw_custom = order.get("custom_parameters", "")
    promoter_uid = None

    if raw_custom:
        try:
            custom_dict = json.loads(raw_custom)
            if isinstance(custom_dict, dict) and "uid" in custom_dict:
                promoter_uid = str(custom_dict["uid"])
            else:
                promoter_uid = str(raw_custom)
        except Exception:
            promoter_uid = str(raw_custom)

    status_code = order.get("order_status")
    status_desc = order.get("order_status_desc", "未知状态")
    order_amount_fen = order.get("order_amount", 0)
    promotion_amount_fen = order.get("promotion_amount", 0)
    goods_price_fen = order.get("goods_price", 0)

    return {
        "order_sn": order.get("order_sn"),
        "goods_id": order.get("goods_id"),
        "goods_name": order.get("goods_name"),
        "goods_thumbnail_url": order.get("goods_thumbnail_url"),
        "goods_quantity": order.get("goods_quantity", 1),
        "goods_price_yuan": round(goods_price_fen / 100.0, 2),
        "order_amount_yuan": round(order_amount_fen / 100.0, 2),
        **build_netted_commission_fields(
            cents_to_decimal_yuan(promotion_amount_fen),
            cash_gift_key=order.get("cash_gift_id"),
            cash_gift_amount_yuan=cents_to_decimal_yuan(order.get("cash_gift_amount")),
        ),
        "promotion_rate": round(order.get("promotion_rate", 0) / 10.0, 2),
        "order_status": status_code,
        "order_status_desc": status_desc,
        "is_refund": (status_code == 4),  # 审核失败/维权退款
        "is_settled": (status_code in [3, 5]),  # 已结算成功
        "promoter_uid": promoter_uid,
        "is_self_operated": not bool(promoter_uid),
        "pid": order.get("p_id"),
        "order_pay_time": order.get("order_pay_time"),
        "order_receive_time": order.get("order_receive_time"),
        "order_settle_time": order.get("order_settle_time"),
        "order_modify_at": order.get("order_modify_at"),
    }

def check_member_authority(client_id, client_secret, pid, uid, http_session=None):
    """
    [基础函数] 查询指定推手/渠道是否已在拼多多完成绑定备案
    接口：pdd.ddk.member.authority.query
    """
    custom_params = make_custom_parameters(uid=uid)
    params = {"pid": pid, "custom_parameters": custom_params}

    try:
        res = call_pdd_api(client_id, client_secret, "pdd.ddk.member.authority.query", params, http_session=http_session)
        resp_data = res.get("authority_query_response", {})
        bind = resp_data.get("bind", 0)
        return {
            "status": "success",
            "bind": bind,
            "is_authorized": (bind == 1),
            "request_id": resp_data.get("request_id")
        }
    except Exception as e:
        logger.debug("【拼多多网关】查询推手备案状态返回异常，交由上层服务聚合处理 | 用户[%s] 异常<%s>", uid, str(e))
        return {"status": "error", "bind": 0, "is_authorized": False, "error_msg": str(e)}

def generate_authority_url(client_id, client_secret, pid, uid=None, http_session=None, **kwargs):
    """
    [基础函数] 生成推手/渠道专属授权备案链接 (channel_type=10)
    接口：pdd.ddk.rp.prom.url.generate
    """
    business_params = {
        "p_id_list": [pid],
        "channel_type": 10,
        "generate_we_app": True,
        "generate_short_url": True,
        "generate_mobile": True,
        "custom_parameters": make_custom_parameters(uid=uid)
    }
    business_params.update(kwargs)

    try:
        res = call_pdd_api(client_id, client_secret, "pdd.ddk.rp.prom.url.generate", business_params, http_session=http_session)
        url_list = res.get("rp_promotion_url_generate_response", {}).get("url_list", [])
        if url_list:
            return {"status": "success", "url_info": url_list[0]}
        return {"status": "error", "error_msg": "接口调用成功但未返回可用链接"}
    except Exception as e:
        return {"status": "error", "error_msg": f"生成备案链接失败: {str(e)}"}

def convert_pdd_url(client_id, client_secret, pid, source_url, uid=None, http_session=None, **kwargs):
    """
    [基础函数] 外部/单条拼多多链接清洗转换 (洗出带有自己 PID 的推广链)
    接口：pdd.ddk.goods.zs.unit.url.gen
    """
    params = {
        "pid": pid,
        "source_url": source_url,
        "custom_parameters": make_custom_parameters(uid=uid)
    }
    params.update(kwargs)

    try:
        res = call_pdd_api(client_id, client_secret, "pdd.ddk.goods.zs.unit.url.gen", params, http_session=http_session)
        data = res.get("goods_zs_unit_generate_response", {})
        jump_url = extract_short_url(data)
        if jump_url:
            return {"status": "success", "jump_url": jump_url, "raw_data": data}
        return {"status": "error", "error_code": "PROMOTION_FAILED", "error_msg": "接口返回正常但未包含可用的跳转链接"}
    except Exception as e:
        err_code = str(getattr(e, "error_code", "") or "").strip() or "UPSTREAM_ERROR"
        sub_code = str(getattr(e, "sub_code", "") or "").strip()
        out = {"status": "error", "error_code": err_code, "error_msg": f"转链失败: {str(e)}"}
        if sub_code:
            out["sub_code"] = sub_code
        return out

def generate_goods_promotion_url(client_id, client_secret, pid, goods_sign, uid=None, search_id=None, http_session=None, **kwargs):
    """
    [基础函数] 使用官方标准接口直接将 goods_sign 生成推广短链
    接口：pdd.ddk.goods.promotion.url.generate
    """
    params = {
        "p_id": pid,
        "goods_sign_list": [goods_sign],
        "generate_short_url": True,
        "generate_mobile": True,
        "generate_schema_url": True,
        "generate_we_app": True,
        "custom_parameters": make_custom_parameters(uid=uid),
        "search_id": search_id
    }
    params.update(kwargs)

    try:
        res = call_pdd_api(client_id, client_secret, "pdd.ddk.goods.promotion.url.generate", params, http_session=http_session)
        url_list = res.get("goods_promotion_url_generate_response", {}).get("goods_promotion_url_list", [])
        if url_list:
            return {"status": "success", "data": url_list[0]}
        return {"status": "error", "error_msg": "未能生成推广链接"}
    except Exception as e:
        if _is_pdd_off_promotion_error(e):
            return {"status": "error", "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "该商品已下架或无推广计划"}
        err_code = str(getattr(e, "error_code", "") or "").strip() or "UPSTREAM_ERROR"
        sub_code = str(getattr(e, "sub_code", "") or "").strip()
        out = {"status": "error", "error_code": err_code, "error_msg": f"生成商品推广链接异常: {str(e)}"}
        if sub_code:
            out["sub_code"] = sub_code
        return out

def _is_pdd_off_promotion_error(exc: Exception) -> bool:
    """确认拼多多网关明确返回商品下架或退出多多进宝推广。"""
    sub_code = str(getattr(exc, "sub_code", "") or "").strip()
    msg = str(exc)
    return sub_code in ("40001", "40002") or any(
        k in msg for k in ("商品非多多客商品", "商品已下架", "非多多进宝商品", "不在推广", "商品不存在")
    )


def generate_smart_promotion_url(client_id, client_secret, pid, goods_sign, cash_gift_id=None, uid=None, http_session=None, **kwargs):
    """
    [复合应用函数] 终极智能降级生链：礼金 > 官方超级红包(Channel 23) > 普通推广链接
    """
    custom_params = make_custom_parameters(uid=uid)
    strategy_errors = []

    # 策略 1：如果传入了礼金活动 ID，尝试生成礼金秒杀单
    if cash_gift_id:
        try:
            params = {
                "p_id": pid,
                "goods_sign_list": [goods_sign],
                "cash_gift_id": int(cash_gift_id),
                "generate_short_url": True,
                "custom_parameters": custom_params
            }
            params.update(kwargs)
            res = call_pdd_api(client_id, client_secret, "pdd.ddk.goods.promotion.url.generate", params, http_session=http_session)
            url_list = res.get("goods_promotion_url_generate_response", {}).get("goods_promotion_url_list", [])
            if url_list:
                return {"status": "success", "link_type": "多多礼金秒杀", "data": url_list[0]}
        except Exception as exc:
            if _is_pdd_off_promotion_error(exc):
                return {"status": "error", "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "该商品已下架或无推广计划"}
            strategy_errors.append(str(exc))  # 继续降级，但失败时保留明确的授权错误证据

    # 策略 2：尝试获取官方超级红包卡券池链接（启用小程序卡片与 schema 唤醒参数）
    try:
        hb_params = {
            "p_id_list": [pid],
            "channel_type": 23,
            "generate_short_url": True,
            "generate_we_app": True,
            "generate_schema_url": True,
            "diy_sp_red_packet_param": {"goods_sign": goods_sign},
            "custom_parameters": custom_params
        }
        hb_res = call_pdd_api(client_id, client_secret, "pdd.ddk.rp.prom.url.generate", hb_params, http_session=http_session)
        hb_url_list = hb_res.get("rp_promotion_url_generate_response", {}).get("url_list", [])
        if hb_url_list:
            return {"status": "success", "link_type": "官方超级红包", "data": hb_url_list[0]}
    except Exception as exc:
        if _is_pdd_off_promotion_error(exc):
            return {"status": "error", "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "该商品已下架或无推广计划"}
        strategy_errors.append(str(exc))

    # 策略 3：标准兜底推广
    fallback_res = generate_goods_promotion_url(
        client_id, client_secret, pid, goods_sign, uid=uid, http_session=http_session, **kwargs
    )
    if fallback_res.get("status") == "success":
        fallback_res["link_type"] = "常规推广"
    elif strategy_errors:
        fallback_res["strategy_errors"] = strategy_errors
    return fallback_res


def _get_goods_detail_by_sign(client_id, client_secret, pid, goods_sign, custom_params, extra_kwargs, http_session=None):
    try:
        params = {
            "goods_sign": goods_sign,
            "pid": pid,
            "custom_parameters": custom_params,
        }
        params.update(extra_kwargs)
        try:
            res = call_pdd_api(client_id, client_secret, "pdd.ddk.goods.detail", params, http_session=http_session)
        except Exception as first_err:
            if custom_params is not None and ("60001" in str(first_err) or "授权备案" in str(first_err)):
                params.pop("custom_parameters", None)
                res = call_pdd_api(client_id, client_secret, "pdd.ddk.goods.detail", params, http_session=http_session)
            else:
                raise
        detail_resp = res.get("goods_detail_response")
        if not isinstance(detail_resp, dict):
            return {"status": "error", "error_code": "PROTOCOL_ERROR", "error_msg": "Detail 接口响应缺少 goods_detail_response"}
        goods_list = detail_resp.get("goods_details", [])
        if not isinstance(goods_list, list):
            return {"status": "error", "error_code": "PROTOCOL_ERROR", "error_msg": "Detail 接口 goods_details 字段无效"}
        if goods_list:
            cleaned = clean_goods_item(goods_list[0], source_type="detail_api")
            return {"status": "success", "data": cleaned}
        return {"status": "error", "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "该商品已下架或无推广计划"}
    except Exception as e:
        if _is_pdd_off_promotion_error(e):
            return {"status": "error", "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "该商品已下架或无推广计划"}
        err_code = str(getattr(e, "error_code", "") or "").strip() or "UPSTREAM_ERROR"
        return {"status": "error", "error_code": err_code, "error_msg": f"Detail 查询失败: {str(e)}"}


def _get_goods_detail_by_numeric_id(client_id, client_secret, pid, goods_id, uid, custom_params, http_session=None):
    clean_gid = str(goods_id or "").strip()
    if not clean_gid.isdigit():
        return {"status": "error", "error_code": "INVALID_ARGUMENT", "error_msg": "商品参数无效或已失效，请返回挑选其他好物"}
    try:
        source_url = f"https://mobile.pinduoduo.com/goods.html?goods_id={clean_gid}"
        zs_res = convert_pdd_url(client_id, client_secret, pid=pid, source_url=source_url, uid=uid, http_session=http_session)
        short_url = zs_res.get("jump_url")
        if not short_url:
            return {
                "status": "error",
                "error_code": str(zs_res.get("error_code") or "UPSTREAM_ERROR"),
                "error_msg": zs_res.get("error_msg") or "通过 goods_id 生成探针短链失败",
            }

        search_res = call_pdd_api(client_id, client_secret, "pdd.ddk.goods.search", {
            "keyword": short_url,
            "pid": pid,
            "custom_parameters": custom_params,
            "page": 1,
            "page_size": 10
        }, http_session=http_session)
        goods_list = search_res.get("goods_search_response", {}).get("goods_list", [])
        if goods_list:
            cleaned = clean_goods_item(goods_list[0], source_type="search_api_probe")
            return {"status": "success", "data": cleaned}
        return {"status": "error", "error_code": "PROMOTION_FAILED", "error_msg": "探针短链搜索未命中，商品可能不可推广"}
    except Exception as e:
        err_code = str(getattr(e, "error_code", "") or "").strip() or "UPSTREAM_ERROR"
        return {"status": "error", "error_code": err_code, "error_msg": f"goods_id 反查中断: {str(e)}"}


def get_goods_detail(client_id, client_secret, pid=None, goods_sign=None, goods_id=None, uid=None, http_session=None, **kwargs):
    """
    [基础函数] 统一单品详情查询器：
    - 优先根据 goods_sign 直连官方 Detail 接口（剔除适配器内部标记如 allow_fallback，避免污染官方参数）；
    - 仅有 goods_id 时，自动执行 “转短链 -> 关键词截胡搜索” 的双跨策略。
    """
    if not goods_sign and not goods_id:
        return {"status": "error", "error_code": "INVALID_ARGUMENT", "error_msg": "必须提供 goods_sign 或 goods_id 其中之一"}

    custom_params = make_custom_parameters(uid=uid)
    extra_kwargs = dict(kwargs)
    for internal_key in ("allow_fallback", "trusted_product_url", "promoter_id", "coupon_url"):
        extra_kwargs.pop(internal_key, None)

    if goods_sign:
        return _get_goods_detail_by_sign(
            client_id, client_secret, pid, goods_sign, custom_params, extra_kwargs, http_session=http_session
        )
    return _get_goods_detail_by_numeric_id(
        client_id, client_secret, pid, goods_id, uid, custom_params, http_session=http_session
    )


def search_goods_by_sign_list(client_id, client_secret, pid, goods_sign_list, *, uid=None, http_session=None):
    """
    [备用详情] 当 pdd.ddk.goods.detail 触发限流时，使用 pdd.ddk.goods.search 的 goods_sign_list 参数批量反查单品信息。
    """
    signs = [str(s).strip() for s in (goods_sign_list or []) if isinstance(s, str) and str(s).strip()]
    if not signs:
        return {"status": "error", "error_code": "INVALID_ARGUMENT", "error_msg": "goods_sign_list 不能为空"}
    params = {
        "pid": pid,
        "goods_sign_list": signs[:20],
        "page": 1,
        "page_size": max(10, min(100, len(signs))),
        "custom_parameters": make_custom_parameters(uid=uid) if uid else None,
    }
    try:
        try:
            res = call_pdd_api(
                client_id,
                client_secret,
                "pdd.ddk.goods.search",
                params,
                http_session=http_session,
            )
        except Exception as first_exc:
            is_unauth = str(getattr(first_exc, "sub_code", "") or "") == "60001" or "60001" in str(first_exc)
            if uid and is_unauth:
                params["custom_parameters"] = None
                res = call_pdd_api(
                    client_id,
                    client_secret,
                    "pdd.ddk.goods.search",
                    params,
                    http_session=http_session,
                )
            else:
                raise
        goods_list = (res.get("goods_search_response") or {}).get("goods_list") or []
        cleaned = [
            item for raw_item in goods_list
            for item in (clean_goods_item(raw_item, source_type="search_sign_list"),)
            if item is not None
        ]
        return {"status": "success", "data": cleaned}
    except Exception as exc:
        if _is_pdd_off_promotion_error(exc):
            return {"status": "error", "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "该商品已下架或无推广计划"}
        err_code = str(getattr(exc, "error_code", "") or "").strip() or "UPSTREAM_ERROR"
        return {"status": "error", "error_code": err_code, "error_msg": f"Sign 列表反查失败: {exc}"}

def query_increment_orders(client_id, client_secret, start_time, end_time, page=1, page_size=50, http_session=None, **kwargs):
    """
    [订单同步] 按订单更新时间增量同步（用于佣金核算、处理退款与订单变更）
    接口：pdd.ddk.order.list.increment.get
    """
    params = {
        "start_update_time": int(start_time),
        "end_update_time": int(end_time),
        "page": int(page),
        "page_size": int(page_size),
        "return_count": True
    }
    params.update(kwargs)

    try:
        res = call_pdd_api(client_id, client_secret, "pdd.ddk.order.list.increment.get", params, http_session=http_session)
        resp_data = res.get("order_list_get_response", {})
        raw_orders = resp_data.get("order_list", [])
        total_count = resp_data.get("total_count", 0)

        cleaned_orders = [clean_order_item(item) for item in raw_orders]
        return {
            "status": "success",
            "total_count": total_count,
            "order_list": cleaned_orders
        }
    except Exception as e:
        return {"status": "error", "error_msg": f"增量订单查询失败: {str(e)}", "order_list": []}
