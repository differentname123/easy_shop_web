# -*- coding: utf-8 -*-
"""跨平台客户端与适配器的公共解析、时间转换与折淘客多 Key 容灾工具。"""
import html as html_lib
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

SHANGHAI = timezone(timedelta(hours=8))
_KEY_CURSOR_LOCK = threading.Lock()
ZTK_KEY_COOLDOWN_SECONDS = 60.0


def clean_text(value: Any) -> str:
    """将任意标量安全转换为去首尾空白的字符串，忽略布尔值与空占位。"""
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    return "" if text in ("None", "null") else text


def parse_finite_money(value: Any) -> Optional[float]:
    """将金额或费率字段转换为有限两位小数浮点数（保留正负号以供调用方校验非法负值）。"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
        return round(number, 2) if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def clean_money(value: Any, default: Optional[float] = 0.0) -> Optional[float]:
    """将金额或费率字段安全转换为非负两位小数浮点数。"""
    number = parse_finite_money(value)
    if number is None or number < 0:
        return default
    return number


def clean_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    """将整数标识或状态码安全转换为 int。"""
    if value is None or value == "" or isinstance(value, bool):
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def normalize_http_url(value: Any) -> str:
    """标准化 http/https 链接，支持补全协议相对路径 // 并验证主机名非空。"""
    raw = clean_text(value)
    if raw.startswith("//"):
        raw = "https:" + raw
    if not raw.startswith(("https://", "http://")):
        return ""
    rest = raw.split("://", 1)[1]
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()
    return raw if host else ""


def parse_carousel_images(raw_images: Any, primary_image: str = "") -> List[str]:
    """解析折淘客/通用商品轮播图列表（支持竖线、逗号分隔或列表），自动去重并校验 HTTP URL。"""
    if isinstance(raw_images, str):
        candidates = re.split(r"\||,(?=\s*(?:https?:)?//)", raw_images)
    elif isinstance(raw_images, (list, tuple)):
        candidates = list(raw_images)
    else:
        candidates = []
    images: List[str] = []
    for item in candidates:
        normalized = normalize_http_url(item)
        if normalized and normalized not in images:
            images.append(normalized)
    primary = normalize_http_url(primary_image)
    if primary and primary not in images:
        images.insert(0, primary)
    return images


def extract_ztk_item_fields(
    raw_item: Any,
    *,
    zero_fallback_to_size: bool = False,
    include_primary_in_carousel: bool = False,
    default_mall_name: str = "",
    default_sales_tip: str = "",
) -> Dict[str, Any]:
    """
    统一解析折淘客 (ZTK) 商品字典字段（复用于淘宝/京东搜索、详情及万能转链反查）。
    """
    raw = raw_item if isinstance(raw_item, dict) else {}
    tao_id = clean_text(raw.get("tao_id") or raw.get("skuId") or raw.get("item_id"))
    tao_title = html_lib.unescape(clean_text(raw.get("tao_title")))
    short_title = html_lib.unescape(clean_text(raw.get("title")))
    sku_name = html_lib.unescape(clean_text(raw.get("skuName")))
    # 折淘客淘宝接口将营销短标题放在 title、完整官方长标题放在 tao_title；
    # 与官方 TOP (title 为主标题、short_title 为补充描述) 保持唯一真源对齐。
    title = tao_title or short_title or sku_name
    raw_desc = html_lib.unescape(clean_text(raw.get("jianjie") or raw.get("item_description")))
    desc = (short_title if tao_title and short_title and short_title != tao_title else "") or raw_desc
    image_url = normalize_http_url(
        raw.get("pict_url") or raw.get("pic") or raw.get("imageUrl") or raw.get("white_image")
    )
    carousel_images = parse_carousel_images(
        raw.get("small_images") or raw.get("pcDescContent"),
        primary_image=image_url if include_primary_in_carousel else "",
    )
    size_price = max(0.0, clean_money(raw.get("size"), 0.0) or 0.0)
    raw_quanhou = raw.get("quanhou_jiage")
    if zero_fallback_to_size:
        quanhou = max(0.0, clean_money(raw_quanhou, 0.0) or 0.0)
        price = quanhou if quanhou > 0 else size_price
    else:
        fallback_val = size_price if raw_quanhou is None or clean_text(raw_quanhou) == "" else raw_quanhou
        price = max(0.0, clean_money(fallback_val, 0.0) or 0.0)
    coupon_amount = max(0.0, clean_money(raw.get("coupon_info_money"), 0.0) or 0.0)
    if zero_fallback_to_size:
        original_price = size_price if size_price >= price else round(price + coupon_amount, 2)
    else:
        original_price = max(size_price, price)
    commission_rate = max(0.0, clean_money(raw.get("tkrate3"), 0.0) or 0.0)
    raw_tkfee = max(0.0, clean_money(raw.get("tkfee3"), 0.0) or 0.0)
    if raw_tkfee <= 0 and price > 0 and commission_rate > 0:
        commission_amount = round(price * commission_rate / 100.0, 2)
    elif commission_rate <= 0 and raw_tkfee > 0 and price > 0:
        commission_amount = raw_tkfee
        commission_rate = round(raw_tkfee / price * 100.0, 2)
    else:
        commission_amount = raw_tkfee

    return {
        "tao_id": tao_id,
        "title": title,
        "desc": desc,
        "image_url": image_url,
        "carousel_images": carousel_images,
        "price": price,
        "original_price": original_price,
        "coupon_amount": coupon_amount,
        "has_coupon": coupon_amount > 0,
        "commission_rate": commission_rate,
        "commission_amount": commission_amount,
        "mall_name": html_lib.unescape(clean_text(raw.get("shop_title") or raw.get("nick"))) or default_mall_name,
        "sales_tip": clean_text(raw.get("volume") or raw.get("TKtotalSales")) or default_sales_tip,
        "item_url": normalize_http_url(raw.get("item_url")),
    }


def parse_shanghai_timestamp(value: Any, *, precise: bool = False) -> Any:
    """将北京时间字符串或秒级/毫秒级时间戳统一转换为 UTC 秒级时间戳（precise=True 时保留浮点秒）。"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
        if not math.isfinite(number):
            return None
        seconds = number / 1000 if number > 10**11 else number
        return seconds if precise else int(seconds)
    except (TypeError, ValueError, OverflowError):
        try:
            date = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            seconds = (date if date.tzinfo else date.replace(tzinfo=SHANGHAI)).timestamp()
            return seconds if precise else int(seconds)
        except (ValueError, TypeError, OverflowError, OSError):
            return None


def parse_appkey_list(raw: Any, extra_list: Any = None) -> Tuple[str, ...]:
    """
    将单个折淘客 appkey、逗号分隔字符串或字符串列表/元组规范化为去重后的非空 appkey 元组。
    拒绝布尔值、非字符串及包含控制字符的非法输入。
    """
    def _extract(val: Any) -> Optional[List[str]]:
        if val is None:
            return []
        if isinstance(val, bool):
            return None
        if isinstance(val, str):
            return val.split(",")
        if isinstance(val, (list, tuple)):
            items: List[str] = []
            for item in val:
                if not isinstance(item, str) or isinstance(item, bool):
                    return None
                items.extend(item.split(","))
            return items
        return None

    first = _extract(raw)
    second = _extract(extra_list)
    if first is None or second is None:
        return ()
    seen: List[str] = []
    for key in first + second:
        clean = key.strip()
        if not clean:
            continue
        if any(ord(c) < 33 for c in clean):
            return ()
        if clean not in seen:
            seen.append(clean)
    return tuple(seen)


def error_dict(code: str, message: str, **extra: Any) -> Dict[str, Any]:
    """构造统一的错误返回字典。"""
    return {"status": "error", "error_code": code, "error_msg": message, **extra}


def execute_with_key_failover(
    client: Any,
    action: Any,
    *,
    should_ignore_error: Any = None,
    should_stop_early: Any = None,
    round_robin: bool = False,
) -> Dict[str, Any]:
    """
    通用多 AppKey 容灾与健康轮询执行器：
    - `round_robin=False`（默认，如绑定单一账号 `sid` 的淘宝客户端）：从 `client._active_key_index` 粘性主备容灾；
    - `round_robin=True`（如无账号绑定的京东折淘客客户端）：在健康 Key 间线程安全 50/50 轮询分摊配额；
    - 若某 Key 失败而同次请求的备用 Key 成功（确证该 Key 自身限流/异常），将其隔离冷却 60s，期间优先使用健康 Key，到期自动恢复；
    - 遇到非 UPSTREAM_ERROR / NETWORK_ERROR 的确定性错误或 should_stop_early 命中时立即终止返回。
    """
    keys = getattr(client, "appkey_list", ()) or ()
    total = len(keys)
    if total == 0:
        return error_dict("CONFIG_ERROR", "缺少可用 appkey")

    with _KEY_CURSOR_LOCK:
        now = time.monotonic()
        cooldowns: Dict[int, float] = getattr(client, "_key_cooldown_until", None)
        if not isinstance(cooldowns, dict):
            cooldowns = {}
            try:
                client._key_cooldown_until = cooldowns
            except Exception:
                pass

        if round_robin and total > 1:
            rr_idx = getattr(client, "_rr_key_cursor", 0) % total
            try:
                client._rr_key_cursor = (rr_idx + 1) % total
            except Exception:
                pass
            ring = [(rr_idx + offset) % total for offset in range(total)]
            healthy = [i for i in ring if now >= cooldowns.get(i, 0.0)]
            cooling = [i for i in ring if now < cooldowns.get(i, 0.0)]
            candidate_indices = healthy + cooling
        else:
            start_idx = getattr(client, "_active_key_index", 0) % total
            candidate_indices = [(start_idx + offset) % total for offset in range(total)]

    last_result: Optional[Dict[str, Any]] = None
    failed_indices: List[int] = []

    for idx in candidate_indices:
        current_key = keys[idx]
        result = action(current_key)
        if result.get("status") == "success":
            with _KEY_CURSOR_LOCK:
                client._active_key_index = idx
                client.appkey = current_key
                cooldowns.pop(idx, None)
                if failed_indices:
                    until_ts = time.monotonic() + ZTK_KEY_COOLDOWN_SECONDS
                    for f_idx in failed_indices:
                        cooldowns[f_idx] = until_ts
            return result
        failed_indices.append(idx)
        if last_result is not None and callable(should_ignore_error) and should_ignore_error(result, last_result):
            continue
        last_result = result
        if (
            result.get("error_code") not in ("UPSTREAM_ERROR", "NETWORK_ERROR", "RATE_LIMIT", "TIMEOUT", "QUOTA_PACE_BACKLOG")
            or result.get("deterministic_all_keys") is True
        ):
            return result
        if callable(should_stop_early) and should_stop_early(result):
            return result
    return last_result or error_dict("UPSTREAM_ERROR", "请求失败")


_PROVIDER_LEAK_KEYWORDS = [
    "折淘客", "ztk", "appkey", "sid", "40009", "goods_id", "api_", "gateway", "网关拒绝",
    "大淘客", "dataoke", "订单侠", "dingdanxia", "京推推", "jingtuitui", "好单库", "haodanku",
]


def register_sensitive_provider_keywords(*keywords: str) -> None:
    """登记新增第三方供应商关键词，防止内部网关报错文案透传给终端用户。"""
    for kw in keywords:
        clean = clean_text(kw).lower()
        if clean and clean not in _PROVIDER_LEAK_KEYWORDS:
            _PROVIDER_LEAK_KEYWORDS.append(clean)


_USER_FACING_ERROR_CODES = frozenset({
    "AMBIGUOUS_PLATFORM_TEXT",
    "KEYWORD_NOT_LINK",
    "UNSUPPORTED_URL_DOMAIN",
    "PRODUCT_OFF_PROMOTION",
    "INVALID_PDD_URL",
    "INVALID_TAOBAO_URL",
    "INVALID_JD_URL",
    "UNSUPPORTED_TB_PORTAL_PAGE",
    "MISSING_PRODUCT_IDENTITY",
    "INVALID_ARGUMENT",
    "UNRESOLVED_PDD_INPUT",
})


def sanitize_user_error_message(
    error_code: Any,
    raw_msg: Any,
    platform_name: str = "",
    scene: str = "universal",
) -> str:
    """将上游网关或第三方中转原始报错统一清洗为面向普通用户的友好提示。"""
    code = clean_text(error_code).upper()
    msg = clean_text(raw_msg)
    plat = clean_text(platform_name) or "该平台"
    lower = msg.lower()
    if scene == "detail":
        scene_fallback = f"暂未能获取该{plat}商品详情，请确认商品仍在售或返回挑选其他好物"
    elif scene == "convert":
        scene_fallback = f"暂未能生成该{plat}推广链接，请稍后重试"
    else:
        scene_fallback = f"暂未能解析该{plat}链接，请确认商品仍在售且分享链接完整有效，或在「首页」搜索同款商品"

    if code == "UNSUPPORTED_TB_NUMERIC_ID":
        return "手淘普通分享链接（e.tb.cn）暂不支持直接解析，请复制淘口令，或点击下方按钮在「首页」搜索该商品"
    if code == "UNSUPPORTED_PDD_ID_ONLY_URL":
        return "该链接缺少分享参数，请在拼多多 App 点击商品页「分享 → 复制链接」后重新粘贴，或在「首页」搜索商品名称"
    if code == "UNSUPPORTED_JD_NUMERIC_SKU":
        return "暂不支持纯数字京东商品编号直接转链，请粘贴京东 App 分享链接（u.jd.com）或京口令，或在「首页」搜索"
    if code == "AUTH_REQUIRED" or "relationid" in lower or "relation_id" in lower:
        return f"您的{plat}推广渠道尚未完成授权或已失效，请在「我的」页面下方完成渠道授权后再试"
    if code == "INVALID_TKL" or "error tkl" in lower or "商品id解析错误" in lower:
        return f"未能识别该{plat}口令或链接，请确认粘贴的是完整的商品分享口令/短链，或在「首页」搜索商品名称"
    if code in ("RATE_LIMIT", "QUOTA_PACE_BACKLOG"):
        return "当前平台查询较繁忙，请稍后再试"
    if code in ("TIMEOUT", "NETWORK_ERROR"):
        return "平台网络响应较慢，请稍后重试"
    if any(k in lower for k in _PROVIDER_LEAK_KEYWORDS):
        return scene_fallback
    if code in _USER_FACING_ERROR_CODES and msg:
        return msg
    if code in (
        "UPSTREAM_ERROR",
        "PROTOCOL_ERROR",
        "NO_PROVIDER_AVAILABLE",
        "PROVIDER_EXCEPTION",
        "PROMOTION_FAILED",
        "NOT_FOUND",
        "PRODUCT_IDENTITY_MISMATCH",
    ) or code.isdigit():
        return scene_fallback
    return msg or scene_fallback
