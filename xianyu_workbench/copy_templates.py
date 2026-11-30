# -*- coding: utf-8 -*-
"""闲鱼交易与发货售后模板单一真源（SSOT）、多选有序拼装及第三方电商平台词清洗。"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional

DEFAULT_TEMPLATE_ID = "self_buy_save"
DEFAULT_TEMPLATE_IDS: List[str] = [DEFAULT_TEMPLATE_ID, "direct_fast"]
NONE_TEMPLATE_ID = "none"
_SAVE_DIFF_PLACEHOLDER = "{save_diff_yuan}"

# 精选 11 个全品类全价位通用模板（2 个核心默认 + 按需勾选亮点/规则；短句有力，支持动态计算自拍省差价）
COPY_TEMPLATES: List[Dict[str, str]] = [
    {
        "id": "self_buy_save",
        "group": "attract",
        "group_label": "吸引与服务承诺",
        "name": "自拍看详情省差价",
        "badge": "默认推荐",
        "summary": "融为一体：私聊发链接和教程看全参数评价，自己拍还能再省当前差价",
        "content": "想看详细参数、评价或自己买，私我发你链接和教程，自己拍还能再省{save_diff_yuan}。",
    },
    {
        "id": "direct_fast",
        "group": "attract",
        "group_label": "吸引与服务承诺",
        "name": "现货秒发",
        "badge": "默认推荐",
        "summary": "在架就有货，下单秒发，下单秒发！非偏远包邮、单号立马同步",
        "content": "在架就有货，下单秒发，下单秒发！非偏远包邮，单号立马同步！",
    },
    {
        "id": "buy_options",
        "group": "attract",
        "group_label": "吸引与服务承诺",
        "name": "直拍收货",
        "badge": "按需勾选",
        "summary": "可直接拍下，按买家收货地址直发",
        "content": "可直接在这里拍，按你的收货地址直发。",
    },
    {
        "id": "detail_link",
        "group": "attract",
        "group_label": "吸引与服务承诺",
        "name": "单发详情链接",
        "badge": "按需勾选",
        "summary": "只提示可私聊发商品链接看详细参数与评价",
        "content": "想看详细参数、规格或评价的，直接私我要商品链接，点开就能看全。",
    },
    {
        "id": "brand_auth",
        "group": "attract",
        "group_label": "吸引与服务承诺",
        "name": "官旗查单保真",
        "badge": "透明溯源",
        "summary": "品牌官旗直发全新原封，可提供带收货地址的下单截图",
        "content": "品牌官旗直发，全新原封不经手，拍下可发带地址的下单截图。",
    },
    {
        "id": "spec_note",
        "group": "attract",
        "group_label": "吸引与服务承诺",
        "name": "规格款式任选",
        "badge": "自由搭配",
        "summary": "其他规格或颜色支持拍下备注/私聊选款，未备注发主图款",
        "content": "要其他规格或颜色，拍下备注或私聊我；没备注默认发主图款。",
    },
    {
        "id": "fresh_batch",
        "group": "attract",
        "group_label": "吸引与服务承诺",
        "name": "官方全新批次",
        "badge": "拒绝旧货",
        "summary": "官方仓最新批次直发，全新未拆封非库存旧货",
        "content": "官方仓最新批次直发，全新未拆封，不是库存旧货。",
    },
    {
        "id": "vip_service",
        "group": "attract",
        "group_label": "吸引与服务承诺",
        "name": "其他商品问价",
        "badge": "跨品好价引流",
        "summary": "想买别的商品可发图或发名字私聊，顺手帮忙查底价",
        "content": "平时想买别的东西，发图或发名字私我，能顺手帮你查底价。",
    },
    {
        "id": "no_refund",
        "group": "rules",
        "group_label": "提前说清免纠纷",
        "name": "特价不议不退",
        "badge": "诚意透明",
        "summary": "一口价不议，拍前核对好地址；直发出库快非质量不退换",
        "content": "一口价不议，拍前核对好地址；直发出库快拦不住，非质量问题不退换。",
    },
    {
        "id": "shipping_extra",
        "group": "rules",
        "group_label": "提前说清免纠纷",
        "name": "偏远邮差说明",
        "badge": "运费透明",
        "summary": "新藏蒙青宁甘琼港澳台拍前私聊补运费，其余包邮",
        "content": "偏远地区（新藏蒙青宁甘琼港澳台）拍前私聊补运费，其余包邮。",
    },
    {
        "id": "order_guide",
        "group": "rules",
        "group_label": "提前说清免纠纷",
        "name": "拍前先私聊",
        "badge": "锁库存不跑空",
        "summary": "优惠名额和库存随时会变，拍前私信问一句确认有货再拍",
        "content": "优惠名额和库存随时会变，拍前私信问一句，确认有货再拍。",
    },
]

_TEMPLATE_BY_ID: Dict[str, Dict[str, str]] = {t["id"]: t for t in COPY_TEMPLATES}

# 先匹配复合店铺/自营表达并替换为中性官方表述，再剥离残余第三方电商平台名称
_COMPOUND_PLATFORM_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:京东自营|天猫超市|天猫国际|京东国际|拼多多百亿补贴|淘宝百亿补贴)(?:官方)?旗舰店直发"), "官方旗舰店直发"),
    (re.compile(r"(?:京东自营|天猫超市|天猫国际|京东国际|拼多多百亿补贴|淘宝百亿补贴)(?:官方)?旗舰店"), "官方旗舰店"),
    (re.compile(r"(?:京东|天猫|淘宝|拼多多|抖店|快手)自营官方(?:旗舰)?店"), "官方旗舰店"),
    (re.compile(r"(?:京东|天猫|淘宝|拼多多|抖店|快手)(?:官方)?旗舰店"), "官方旗舰店"),
    (re.compile(r"(?:京东|天猫|淘宝|拼多多)自营(?:官方)?店"), "官方直发店"),
    (re.compile(r"京东指数交易官方店"), "官方直发店"),
    (re.compile(r"(?:京东自营|天猫超市|天猫国际|京东国际)直发"), "官方直发"),
    (re.compile(r"(?:京东|天猫|淘宝|拼多多)官方直发"), "官方直发"),
    (re.compile(r"(?:京东自营|天猫超市|天猫国际|京东国际)"), "官方直发"),
    (re.compile(r"(?:拼多多|多多|淘宝|京东|天猫)「?品牌好货」?(?:店铺)?"), "品牌好货渠道"),
    (re.compile(r"品牌方?天猫|天猫官旗"), "品牌官旗"),
)

_STANDALONE_PLATFORM_RE = re.compile(
    r"(?:拼多多|淘宝网|淘宝|天猫|猫超|京东|抖店|抖音商城|快手小店|1688|阿里巴巴|唯品会|得物|\bPDD\b|\bJD\b)",
    re.IGNORECASE,
)


def list_copy_templates() -> List[Dict[str, Any]]:
    """返回供前端展示与用户多选搭配的精选短模板列表（含默认标记）。"""
    default_set = set(DEFAULT_TEMPLATE_IDS)
    return [
        {
            **tpl,
            "is_default": tpl["id"] in default_set,
        }
        for tpl in COPY_TEMPLATES
    ]


def normalize_template_id(raw: Any, *, default: str = DEFAULT_TEMPLATE_ID) -> str:
    """校验并规范化单个模板 ID；空值/None 自动回落到默认模板 `self_buy_save`。"""
    clean = str(raw or "").strip().lower()
    if not clean:
        return default
    if clean == NONE_TEMPLATE_ID or clean in _TEMPLATE_BY_ID:
        return clean
    raise ValueError(f"不支持的话术模板: {raw}")


def normalize_template_ids(
    raw: Any,
    *,
    default: Optional[List[str]] = None,
) -> List[str]:
    """
    校验并规范化多选模板 ID 列表（严格保留用户选择先后顺序并去重）。
    - `raw is None`: 回落到 `default`（默认 `DEFAULT_TEMPLATE_IDS`）；
    - `raw == []` 或 `["none"]` / `"none"`: 返回空列表 `[]`（表示用户显式关闭所有模板）；
    - 存在未知 ID: 抛出 ValueError。
    """
    if raw is None:
        return list(default if default is not None else DEFAULT_TEMPLATE_IDS)
    if isinstance(raw, str):
        parts = [x.strip().lower() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(x or "").strip().lower() for x in raw]
    else:
        raise ValueError(f"话术模板列表格式无效: {raw}")

    ordered: List[str] = []
    seen = set()
    for item in parts:
        if not item or item == NONE_TEMPLATE_ID:
            continue
        if item not in _TEMPLATE_BY_ID:
            raise ValueError(f"不支持的话术模板: {item}")
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def resolve_listing_template_ids(doc: Optional[Dict[str, Any]]) -> List[str]:
    """
    从商品文档兼容解析最终生效的模板 ID 列表：
    1. 优先读取 `template_ids`（即便是 `[]` 也尊重用户明确取消所有模板的意图）；
    2. 否则向后兼容读取旧字段 `template_id`；都未配置时默认使用 `DEFAULT_TEMPLATE_IDS`。
    """
    src = doc if isinstance(doc, dict) else {}
    if "template_ids" in src and src.get("template_ids") is not None:
        try:
            return normalize_template_ids(src.get("template_ids"))
        except ValueError:
            return list(DEFAULT_TEMPLATE_IDS)
    if "template_id" in src and src.get("template_id") is not None:
        try:
            single = normalize_template_id(src.get("template_id"))
        except ValueError:
            return list(DEFAULT_TEMPLATE_IDS)
        return [] if single == NONE_TEMPLATE_ID else [single]
    return list(DEFAULT_TEMPLATE_IDS)


def _coerce_template_ids(template_ids_or_id: Any) -> List[str]:
    if template_ids_or_id is None:
        return list(DEFAULT_TEMPLATE_IDS)
    if isinstance(template_ids_or_id, (list, tuple, set)):
        return normalize_template_ids(template_ids_or_id)
    single = normalize_template_id(template_ids_or_id)
    return [] if single == NONE_TEMPLATE_ID else [single]


def _to_pos_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val.to_decimal() if hasattr(val, "to_decimal") else val)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) and num > 0 else None


def compute_self_buy_saving(sell_price: Any, upstream_price: Any) -> Optional[float]:
    """计算“自己去拍还能再省多少钱”（严格等于 闲鱼售价 - 上游实价；非正差价返回 None）。"""
    sell_f = _to_pos_float(sell_price)
    up_f = _to_pos_float(upstream_price)
    if sell_f is None or up_f is None:
        return None
    diff = round(sell_f - up_f, 2)
    return diff if diff > 0 else None


def format_saving_amount(amount: float) -> str:
    """格式化差价金额（如 6.0 -> '6', 6.50 -> '6.5', 6.25 -> '6.25'）。"""
    txt = f"{float(amount):.2f}".rstrip("0").rstrip(".")
    return txt or "0"


def render_template_content(
    raw_content: Any,
    *,
    sell_price: Any = None,
    upstream_price: Any = None,
) -> str:
    """将模板正文中的动态价差占位符替换为实时可省金额；无正差价时保守收口为“自己拍更划算”。"""
    txt = str(raw_content or "").strip()
    if _SAVE_DIFF_PLACEHOLDER not in txt:
        return txt
    diff = compute_self_buy_saving(sell_price, upstream_price)
    if diff is not None:
        return txt.replace(_SAVE_DIFF_PLACEHOLDER, f"{format_saving_amount(diff)}元")
    if f"自己拍还能再省{_SAVE_DIFF_PLACEHOLDER}" in txt:
        return txt.replace(f"自己拍还能再省{_SAVE_DIFF_PLACEHOLDER}", "自己拍更划算")
    return txt.replace(f"还能再省{_SAVE_DIFF_PLACEHOLDER}", "更划算").replace(_SAVE_DIFF_PLACEHOLDER, "差价")


def get_template_content(
    template_id: Any,
    *,
    sell_price: Any = None,
    upstream_price: Any = None,
) -> str:
    """读取单个模板正文；`none` 返回空字符串。"""
    norm_id = normalize_template_id(template_id)
    if norm_id == NONE_TEMPLATE_ID:
        return ""
    return render_template_content(
        _TEMPLATE_BY_ID[norm_id]["content"],
        sell_price=sell_price,
        upstream_price=upstream_price,
    )


def get_template_name(template_id: Any) -> str:
    """读取单个模板展示名称。"""
    norm_id = normalize_template_id(template_id)
    if norm_id == NONE_TEMPLATE_ID:
        return "不用模板"
    return _TEMPLATE_BY_ID[norm_id]["name"]


def get_combined_template_content(
    template_ids_or_id: Any,
    *,
    sell_price: Any = None,
    upstream_price: Any = None,
) -> str:
    """按选定顺序将多条模板正文用空行 `\\n\\n` 分段拼接，并注入动态差价，确保排版疏朗好读不密集。"""
    ids = _coerce_template_ids(template_ids_or_id)
    parts = [
        render_template_content(
            _TEMPLATE_BY_ID[tid]["content"],
            sell_price=sell_price,
            upstream_price=upstream_price,
        )
        for tid in ids
        if tid in _TEMPLATE_BY_ID
    ]
    return "\n\n".join(p for p in parts if p)


def get_combined_template_name(template_ids_or_id: Any) -> str:
    """返回多选模板的展示名称摘要（如 `现货速发 + 拍下不退`；空选返回 `不用模板`）。"""
    ids = _coerce_template_ids(template_ids_or_id)
    if not ids:
        return "不用模板"
    return " + ".join(_TEMPLATE_BY_ID[tid]["name"] for tid in ids if tid in _TEMPLATE_BY_ID)


def compose_full_description(
    product_desc: str,
    template_ids_or_id: Any = None,
    *,
    sell_price: Any = None,
    upstream_price: Any = None,
) -> str:
    """将纯商品介绍正文与选定的一组有序交易模板按 `\\n\\n` 拼装成最终发布正文。"""
    body = str(product_desc or "").strip()
    footer = get_combined_template_content(
        template_ids_or_id,
        sell_price=sell_price,
        upstream_price=upstream_price,
    ).strip()
    if not footer:
        return body
    if not body:
        return footer
    if body.endswith(footer):
        return body
    return f"{body}\n\n{footer}"


def strip_platform_names(text: Any) -> str:
    """清除第三方电商平台字样（京/淘/拼/猫超等），保留安全的“官方旗舰店/官方直发”表述。"""
    s = str(text or "")
    if not s:
        return ""
    for pattern, repl in _COMPOUND_PLATFORM_REPLACEMENTS:
        s = pattern.sub(repl, s)
    s = _STANDALONE_PLATFORM_RE.sub("", s)
    # 清理去词后可能遗留的连续空白与孤立括号，保留原有换行段落结构
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in s.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [re.sub(r"[（(\[【]\s*[)）\]】]", "", ln).strip() for ln in lines]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
