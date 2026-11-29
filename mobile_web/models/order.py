# -*- coding: utf-8 -*-
"""
订单领域统一口径归一化、礼金成本净佣金算费与协议字段补齐（单一真源）。
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any, Dict, Optional

_ZERO = Decimal("0.00")
_CENT = Decimal("0.01")
_HUNDRED = Decimal("100")


def _parse_non_negative_decimal(value: Any) -> Optional[Decimal]:
    """解析非负有限数值为 Decimal，不合法或负数返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, Decimal):
            d = value
        elif isinstance(value, int):
            d = Decimal(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                return None
            d = Decimal(str(value))
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            d = Decimal(text)
        else:
            to_decimal = getattr(value, "to_decimal", None)
            if callable(to_decimal):
                d = Decimal(str(to_decimal()))
            else:
                return None
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not d.is_finite() or d < _ZERO:
        return None
    return d


def to_decimal_money(value: Any) -> Optional[Decimal]:
    """将金额字段转为 2 位小数 Decimal（四舍五入），非有限数或负数返回 None。"""
    d = _parse_non_negative_decimal(value)
    return None if d is None else d.quantize(_CENT, rounding=ROUND_HALF_UP)


def cents_to_decimal_yuan(cents: Any) -> Optional[Decimal]:
    """将非负“分”金额安全换算为 2 位小数“元” Decimal；非法或负数返回 None。"""
    d = _parse_non_negative_decimal(cents)
    return None if d is None else (d / _HUNDRED).quantize(_CENT, rounding=ROUND_HALF_UP)


def normalize_cash_gift_key(raw: Any) -> str:
    """规范化上游礼金活动标识；缺失或 0 值统一为空字符串。"""
    if raw is None or isinstance(raw, bool):
        return ""
    text = str(raw).strip()
    return "" if text in ("", "0") else text


def compute_net_commission_decimal(
    gross: Optional[Decimal],
    cash_gift: Optional[Decimal] = None,
) -> Decimal:
    """单处计算扣除站方/渠道礼金成本后的净佣金，恒定保底 0.00（绝不为负）。"""
    base = gross if gross is not None else _ZERO
    gift = cash_gift if cash_gift is not None else _ZERO
    net = (base - gift).quantize(_CENT, rounding=ROUND_HALF_UP)
    return net if net > _ZERO else _ZERO


def build_netted_commission_fields(
    gross_commission_yuan: Any,
    cash_gift_key: Any = "",
    cash_gift_amount_yuan: Any = 0.0,
) -> Dict[str, Any]:
    """统一输出毛佣金、礼金成本及净佣金中性字段，保留上游毛佣用于对账与防重复扣减。"""
    gift_key = normalize_cash_gift_key(cash_gift_key)
    gift_dec = to_decimal_money(cash_gift_amount_yuan) or _ZERO
    gross_dec = to_decimal_money(gross_commission_yuan) or _ZERO
    net_dec = compute_net_commission_decimal(gross_dec, gift_dec)
    return {
        "gross_commission_yuan": float(gross_dec),
        "cash_gift_key": gift_key,
        "cash_gift_amount_yuan": float(gift_dec),
        "promotion_amount_yuan": float(net_dec),
    }


def apply_cash_gift_commission_netting(doc: dict) -> dict:
    """幂等补齐并扣减礼金成本：已有 gross_commission_yuan 时绝不二次扣减。"""
    gift_key = normalize_cash_gift_key(doc.get("cash_gift_key"))
    gift_dec = to_decimal_money(doc.get("cash_gift_amount_yuan")) or _ZERO
    if gift_key or gift_dec > _ZERO or "cash_gift_key" in doc or "cash_gift_amount_yuan" in doc:
        doc["cash_gift_key"] = gift_key
        doc["cash_gift_amount_yuan"] = float(gift_dec)

    gross_dec = to_decimal_money(doc.get("gross_commission_yuan"))
    promo_dec = to_decimal_money(doc.get("promotion_amount_yuan"))
    if gross_dec is not None:
        doc["gross_commission_yuan"] = float(gross_dec)
        doc["promotion_amount_yuan"] = float(compute_net_commission_decimal(gross_dec, gift_dec))
    elif gift_dec > _ZERO and promo_dec is not None:
        # 兼容只传 promotion_amount_yuan + cash_gift_amount_yuan 的旧记录/构造用例：冻结毛佣后扣减一次
        doc["gross_commission_yuan"] = float(promo_dec)
        doc["promotion_amount_yuan"] = float(compute_net_commission_decimal(promo_dec, gift_dec))
    return doc


def normalize_order_fields(order: dict, platform: str) -> dict:
    """公共边界补齐旧协议的中性口径与净佣金扣减；绝不以创建时间伪造付款时间。

    真实 0 值保留。新平台应声明自己的口径；没有来源证据时标为 unknown。
    同时供历史明细展示使用，不要求先运行数据迁移才能查询。
    """
    doc = dict(order)
    paid_time = doc.get("order_pay_time")
    if doc.get("order_time") is None:
        doc["order_time"] = paid_time
        if paid_time is not None and doc.get("order_time_basis") in (None, "", "unknown"):
            doc["order_time_basis"] = "paid"
    if not doc.get("order_time_basis"):
        doc["order_time_basis"] = (
            "paid" if paid_time is not None and doc["order_time"] == paid_time else "unknown"
        )
    if not doc.get("order_amount_basis"):
        doc["order_amount_basis"] = "paid" if platform in ("pdd", "taobao") else "unknown"
    return apply_cash_gift_commission_netting(doc)

