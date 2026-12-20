# -*- coding: utf-8 -*-
"""
纯领域性价比排序模型（高内聚、零外部依赖）：
1. 统一单位等价换算与客观度 3 档划分（精准客观 -> 清晰多件包装 -> 模糊/单装未标量）；
2. 单商品唯一归属最客观底层单位，禁止跨组重复占位；
3. 12 小时内已清洗爆料优先，价格/标题不一致或未清洗商品归入末尾兜底；
4. 前段（1~2 档）首轮主流单位冠军各出 1 格进首屏，后续按客观度加权轮播，后段（3 档）统一排后。
"""
import math
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from bson.decimal128 import Decimal128

from models.deal_constants import get_deal_publish_ts

DEAL_FRESH_WINDOW_SECONDS = 12 * 3600

# 单位客观度三档定义
TIER_PRECISE = 1    # 第 1 档：物理标准量纲、最小消耗计量、天生单件专属单位
TIER_PACKAGING = 2  # 第 2 档：清晰零售多件包装（总数量 <= 1 时自动降入第 3 档）
TIER_VAGUE = 3      # 第 3 档：模糊大包装、通用兜底词、单装未标量及未收录生僻单位

# 首屏主流独立单位门槛（满足其一即防孤品抢占首屏；若全不满足则全量视为主流）
MAJOR_UNIT_MIN_COUNT = 3
MAJOR_UNIT_MIN_RATIO = 0.03

# 第 2 轮及以后的每轮单组最大配额（第 1 档占主力，第 2 档次之，第 3 档自成后段）
ROUND_MAX_QUOTA_BY_TIER: Dict[int, int] = {
    TIER_PRECISE: 3,
    TIER_PACKAGING: 2,
    TIER_VAGUE: 3,
}

# ==============================================================================
# 一、全局单位声明单一真源（SSOT）：物理/标准换算量纲 + 离散等价归并族
# ==============================================================================
SKU_UNIT_BASE_MAPPING: Dict[str, Dict[str, float]] = {
    "质量": {
        "mg": 1.0,
        "g": 1000.0,
        "G": 1000.0,
        "克": 1000.0,
        "两": 50000.0,
        "斤": 500000.0,
        "kg": 1000000.0,
        "Kg": 1000000.0,
        "KG": 1000000.0,
        "千克": 1000000.0,
        "公斤": 1000000.0,
        "磅": 453592.37,
        "lb": 453592.37,
        "LB": 453592.37,
        "吨": 1000000000.0,
    },
    "容积与体积": {
        "ml": 1.0,
        "mL": 1.0,
        "ML": 1.0,
        "毫升": 1.0,
        "L": 1000.0,
        "l": 1000.0,
        "升": 1000.0,
    },
    "长度": {
        "mm": 1.0,
        "毫米": 1.0,
        "cm": 10.0,
        "厘米": 10.0,
        "m": 1000.0,
        "米": 1000.0,
    },
    "时长": {
        "小时": 1.0,
        "天": 24.0,
        "日": 24.0,
        "晚": 24.0,
        "月": 720.0,
        "个月": 720.0,
        "年": 8760.0,
    },
    "数据存储": {
        "GB": 1.0,
        "TB": 1024.0,
    },
    "电池容量": {
        "mAh": 1.0,
        "Ah": 1000.0,
        "AH": 1000.0,
    },
    "功率": {
        "W": 1.0,
        "kW": 1000.0,
    },
    "生物活性成分": {
        "iu": 1.0,
        "IU": 1.0,
    },
    "速率与排量": {
        "L/日": 1.0,
        "升/天": 1.0,
    },
}

# 离散计数 / 包装等价族声明：(客观度档位, 规范组名, 同义单位元组)
# 注：抽纸“抽”与“张”严禁合并（1 抽通常为 3~5 层即 3~5 张，合并会导致虚标商品得分虚高 3~5 倍）
DISCRETE_UNIT_GROUPS: Tuple[Tuple[int, str, Tuple[str, ...]], ...] = (
    # 第 1 档：最小消耗计量 + 天生独立单件专属单位
    (TIER_PRECISE, "抽", ("抽", "撕")),
    (TIER_PRECISE, "片", ("片", "贴", "帖")),
    (TIER_PRECISE, "粒", ("粒", "颗", "颗粒", "丸", "节", "胶囊")),
    (TIER_PRECISE, "枚", ("枚", "只")),
    (TIER_PRECISE, "张", ("张", "页")),
    (TIER_PRECISE, "台", ("台", "部")),
    (TIER_PRECISE, "双", ("双", "对", "副")),
    (TIER_PRECISE, "本", ("本", "册", "辑")),
    (TIER_PRECISE, "盆", ("盆", "株", "棵", "苗")),
    (TIER_PRECISE, "次", ("次", "期")),
    *(
        (TIER_PRECISE, unit, (unit,))
        for unit in ("辆", "床", "顶", "把", "盏", "口", "架", "扇", "具", "面", "幅", "朵")
    ),
    # 第 2 档：清晰零售包装（仅当总数量 > 1 保留第 2 档，总数量 <= 1 自动降入第 3 档）
    (TIER_PACKAGING, "袋", ("袋", "包", "大包")),
    (TIER_PACKAGING, "桶", ("桶", "碗", "杯", "筒", "坛")),
    (TIER_PACKAGING, "瓶", ("瓶", "罐", "听", "樽", "壶")),
    (TIER_PACKAGING, "支", ("支", "根", "条", "棒", "枝", "管")),
    *(
        (TIER_PACKAGING, unit, (unit,))
        for unit in ("卷", "块", "盒", "盘")
    ),
    # 第 3 档：模糊大包装与通用兜底词
    (TIER_VAGUE, "箱", ("箱", "提", "批", "捆")),
    (TIER_VAGUE, "份", ("份", "人份", "人", "套", "套装", "set", "组", "组合", "礼盒", "礼包", "串", "束")),
    (TIER_VAGUE, "件", ("件", "个")),
)

UNIT_TO_CATEGORY: Dict[str, str] = {}
UNIT_TO_MULTIPLIER: Dict[str, float] = {}
_UNIT_SPEC_LOOKUP: Dict[str, Tuple[int, str, float]] = {}

for _cat, _units in SKU_UNIT_BASE_MAPPING.items():
    for _unit, _mul in _units.items():
        UNIT_TO_CATEGORY[_unit] = _cat
        UNIT_TO_MULTIPLIER[_unit] = _mul
        _UNIT_SPEC_LOOKUP[_unit] = (TIER_PRECISE, _cat, _mul)

for _tier, _canonical, _aliases in DISCRETE_UNIT_GROUPS:
    for _alias in _aliases:
        _UNIT_SPEC_LOOKUP[_alias] = (_tier, _canonical, 1.0)


def resolve_unit_spec(raw_unit: Any, qty: float) -> Tuple[int, str, float]:
    """
    将原始主单位与总数量归一为 `(tier, group_key, normalized_qty)`：
    - 物理标准量纲按精确倍率统一换算，归第 1 档；
    - 离散单位按等价族合并；
    - 第 2 档包装单位若 `qty <= 1`（单装未标量，如“1瓶/1袋/1盒”），自动降入第 3 档并保持独立分组；
    - 未收录生僻单位按原名独立归入第 3 档。
    """
    clean_unit = str(raw_unit or "").strip() or "件"
    safe_qty = float(qty) if (isinstance(qty, (int, float)) and not isinstance(qty, bool) and math.isfinite(qty) and qty > 0) else 1.0
    spec = _UNIT_SPEC_LOOKUP.get(clean_unit)
    if spec is None:
        return (TIER_VAGUE, f"其他:{clean_unit}", safe_qty)
    tier, group_key, multiplier = spec
    if tier == TIER_PACKAGING and safe_qty <= 1.0:
        return (TIER_VAGUE, f"单装:{group_key}", safe_qty)
    return (tier, group_key, safe_qty * multiplier)


# ==============================================================================
# 二、商品有效规格与价格校验提取（输入边界严守，脏数据自动进兜底组）
# ==============================================================================
def _first_present(data: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    """缺失或为 None 时回退；0、False、空字符串/集合视作已知值。"""
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _amount_float(value: Any) -> float:
    """兼容数值、数值字符串及 BSON Decimal128 金额。"""
    return float(value.to_decimal() if isinstance(value, Decimal128) else value)


def is_valid_sku_price(
    price_val: Any,
    min_limit_price: Optional[float],
    *,
    exact_match: bool = True,
) -> bool:
    """校验规格价格：大于 0 有限数字，且与外层当前活动价一致。"""
    if isinstance(price_val, bool) or not isinstance(price_val, (int, float, Decimal128)):
        return False
    try:
        p_float = _amount_float(price_val)
    except (ValueError, TypeError, OverflowError):
        return False
    if not math.isfinite(p_float) or p_float <= 0:
        return False
    if min_limit_price is not None:
        if exact_match:
            if abs(round(p_float, 2) - round(float(min_limit_price), 2)) > 0.01:
                return False
        elif round(p_float, 2) < round(float(min_limit_price), 2):
            return False
    return True


def parse_pricing_basis_entry(
    sku_price: float,
    sku_fmt: Dict[str, Any],
) -> Tuple[float, str, Dict[str, float]]:
    """将单条清洗后的规格 format_info 转换为 (sku_price, raw_base_unit, extracted_units)。"""
    pricing_basis = sku_fmt.get("pricing_basis") or {}
    raw_structure = pricing_basis.get("structure")
    raw_base_unit = str(pricing_basis.get("base_unit") or "").strip() or "件"
    raw_total_val = pricing_basis.get("total_value")

    total_val_float = None
    if raw_total_val is not None and not isinstance(raw_total_val, bool):
        try:
            tv = float(raw_total_val)
            if math.isfinite(tv) and tv > 0:
                total_val_float = tv
        except (ValueError, TypeError):
            total_val_float = None

    extracted_units: Dict[str, float] = {}
    current_accum = 1.0
    if isinstance(raw_structure, list) and raw_structure:
        for struct_item in raw_structure:
            if not isinstance(struct_item, dict):
                continue
            unit = str(struct_item.get("unit") or "").strip()
            raw_v = struct_item.get("value")
            val_float = 1.0
            if raw_v is not None and not isinstance(raw_v, bool):
                try:
                    vf = float(raw_v)
                    if math.isfinite(vf) and vf > 0:
                        val_float = vf
                except (ValueError, TypeError):
                    val_float = 1.0
            current_accum *= val_float
            if unit:
                extracted_units[unit] = current_accum

    if raw_base_unit:
        final_val = total_val_float if total_val_float is not None else current_accum
        extracted_units[raw_base_unit] = final_val

    if not extracted_units:
        extracted_units["件"] = 1.0

    return (sku_price, raw_base_unit, extracted_units)


def extract_sku_unit_entries(doc: Dict[str, Any]) -> List[Tuple[float, str, Dict[str, float]]]:
    """
    从商品官方 format_info 中提取合法的 `(sku_price, raw_base_unit, extracted_units)`。
    尚未清洗、标记待重洗、或外层价格/标题已变尚未重洗的商品返回空列表（归入末尾兜底组）。
    """
    if doc.get("need_reformat") is True:
        return []
    if "format_status" in doc and doc.get("format_status") not in (None, "success"):
        return []
    raw_format_info = doc.get("format_info")
    if not isinstance(raw_format_info, dict) or not raw_format_info:
        return []

    raw_act = _first_present(doc, "activity_price", "price")
    min_act_price = None
    if raw_act is not None and not isinstance(raw_act, bool):
        try:
            act_f = _amount_float(raw_act)
            if math.isfinite(act_f) and act_f > 0:
                min_act_price = float(act_f)
        except (ValueError, TypeError, OverflowError):
            min_act_price = None

    raw_fmt_act = doc.get("format_activity_price")
    if min_act_price is not None and raw_fmt_act is not None and not isinstance(raw_fmt_act, bool):
        try:
            fmt_act_f = _amount_float(raw_fmt_act)
        except (ValueError, TypeError, OverflowError):
            return []
        if not math.isfinite(fmt_act_f) or fmt_act_f <= 0 or abs(min_act_price - fmt_act_f) > 0.01:
            return []

    raw_fmt_name = doc.get("format_name")
    raw_name = doc.get("name")
    if (
        isinstance(raw_fmt_name, str)
        and raw_fmt_name.strip()
        and isinstance(raw_name, str)
        and raw_name.strip()
        and raw_name.strip() != raw_fmt_name.strip()
    ):
        return []

    raw_sku_list: List[Tuple[float, Dict[str, Any]]] = []
    if isinstance(raw_format_info.get("pricing_basis"), dict):
        sku_price = raw_format_info.get("price")
        if is_valid_sku_price(sku_price, min_act_price, exact_match=True):
            raw_sku_list.append((_amount_float(sku_price), raw_format_info))
    else:
        for sku_fmt in raw_format_info.values():
            if isinstance(sku_fmt, dict) and isinstance(sku_fmt.get("pricing_basis"), dict):
                sku_price = sku_fmt.get("price")
                if is_valid_sku_price(sku_price, min_act_price, exact_match=True):
                    raw_sku_list.append((_amount_float(sku_price), sku_fmt))

    return [parse_pricing_basis_entry(sku_price, sku_fmt) for sku_price, sku_fmt in raw_sku_list]


def extract_fresh_deal_unit_entries(
    doc: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
) -> List[Tuple[float, str, Dict[str, float]]]:
    """
    若商品附带 12 小时内发布的有效爆料且线报已完成结构化清洗，
    采用爆料清洗结构与爆料到手价计算性价比；否则返回空列表回退官方数据。
    """
    deal_info = doc.get("deal_info")
    if not isinstance(deal_info, dict) or deal_info.get("is_deal_tip") is not True:
        return []
    if deal_info.get("need_reformat") is True or deal_info.get("format_status") != "success":
        return []
    deal_fmt = deal_info.get("format_info")
    if not isinstance(deal_fmt, dict) or not isinstance(deal_fmt.get("pricing_basis"), dict):
        return []

    pub_ts = get_deal_publish_ts(deal_info)
    cur_ts = float(now_ts) if now_ts is not None else time.time()
    if pub_ts is None or (cur_ts - pub_ts) > DEAL_FRESH_WINDOW_SECONDS or (pub_ts - cur_ts) > 300.0:
        return []

    raw_dp = deal_info.get("deal_price")
    if raw_dp is None or isinstance(raw_dp, bool):
        return []
    try:
        deal_price = _amount_float(raw_dp)
    except (ValueError, TypeError, OverflowError):
        return []
    if not math.isfinite(deal_price) or deal_price <= 0:
        return []

    for snap_val in (deal_info.get("format_deal_price"), deal_fmt.get("price")):
        if snap_val is not None:
            if isinstance(snap_val, bool):
                return []
            try:
                snap_f = _amount_float(snap_val)
            except (ValueError, TypeError, OverflowError):
                return []
            if not math.isfinite(snap_f) or snap_f <= 0 or abs(round(deal_price, 2) - round(snap_f, 2)) > 0.01:
                return []

    return [parse_pricing_basis_entry(deal_price, deal_fmt)]


# ==============================================================================
# 三、单商品唯一归属选择 + 客观度分段与首屏冠军轮播引擎
# ==============================================================================
def _select_best_unit_placement(
    sku_entries: Sequence[Tuple[float, str, Dict[str, float]]],
) -> Optional[Tuple[int, str, float]]:
    """
    从商品的有效规格条目中选出唯一归属的 `(tier, group_key, score)`：
    - 每条规格只取最底层主计价单位（不跨包装层级重复参赛）；
    - 多规格并存时优先客观度更高（tier 更小），同档取性价比得分更高者。
    """
    best: Optional[Tuple[int, str, float]] = None
    for sku_price, raw_base_unit, extracted_units in sku_entries:
        if not (isinstance(sku_price, (int, float)) and math.isfinite(sku_price) and sku_price > 0):
            continue
        raw_qty = extracted_units.get(raw_base_unit)
        if raw_qty is None:
            raw_qty = next(iter(extracted_units.values()), 1.0)
        tier, group_key, norm_qty = resolve_unit_spec(raw_base_unit, raw_qty)
        score = norm_qty / float(sku_price)
        if best is None or (-tier, score) > (-best[0], best[2]):
            best = (tier, group_key, score)
    return best


def _sort_group_keys(
    groups: Dict[Tuple[int, str], List[Tuple[float, int, int]]],
) -> List[Tuple[int, str]]:
    """单位组出场优先级：客观度档位升序 -> 组内商品数降序 -> 组内最高得分降序 -> 组名升序。"""
    return sorted(
        groups.keys(),
        key=lambda k: (k[0], -len(groups[k]), -groups[k][0][0], k[1]),
    )


def _partition_major_minor(
    ordered_keys: Sequence[Tuple[int, str]],
    groups: Dict[Tuple[int, str], List[Tuple[float, int, int]]],
) -> Tuple[List[Tuple[int, str]], List[Tuple[int, str]]]:
    """区分首屏主流单位（>=3件且>=3%）与零星孤品单位；若全不达标则全部视为主流以防空轮。"""
    total = sum(len(groups[k]) for k in ordered_keys)
    if total <= 0:
        return [], []
    major = [
        k for k in ordered_keys
        if len(groups[k]) >= MAJOR_UNIT_MIN_COUNT and (len(groups[k]) / total) >= MAJOR_UNIT_MIN_RATIO
    ]
    if not major:
        return list(ordered_keys), []
    major_set = set(major)
    minor = [k for k in ordered_keys if k not in major_set]
    return major, minor


def _interleave_groups(
    groups: Dict[Tuple[int, str], List[Tuple[float, int, int]]],
    *,
    apply_major_filter: bool,
) -> List[int]:
    """
    统一轮播引擎（前段 1~2 档与后段 3 档共用）：
    - 第 1 轮：每个主流单位先各出 1 名冠军，保证首屏不被单一单位霸占；
    - 第 2 轮起：主流单位按「客观度上限 × 数量占比」出 1~cap 个，零星单位每轮出 1 个，直至全部出完。
    """
    if not groups:
        return []

    for items in groups.values():
        items.sort(key=lambda x: (x[0], x[1]), reverse=True)

    ordered_keys = _sort_group_keys(groups)
    if apply_major_filter:
        major_keys, minor_keys = _partition_major_minor(ordered_keys, groups)
    else:
        major_keys, minor_keys = ordered_keys, []

    cursors = {k: 0 for k in ordered_keys}
    emitted: List[int] = []

    # 第 1 轮：主流独立单位各出第 1 名冠军
    for k in major_keys:
        if cursors[k] < len(groups[k]):
            emitted.append(groups[k][cursors[k]][2])
            cursors[k] += 1

    # 计算第 2 轮及以后的各组每轮配额
    max_major_count = max((len(groups[k]) for k in major_keys), default=1)
    quotas: Dict[Tuple[int, str], int] = {}
    for k in major_keys:
        cap = ROUND_MAX_QUOTA_BY_TIER.get(k[0], 1)
        ratio = len(groups[k]) / max_major_count
        quotas[k] = max(1, min(cap, int(ratio * cap + 0.5)))
    for k in minor_keys:
        quotas[k] = 1

    cycle_keys = [*major_keys, *minor_keys]
    while True:
        progressed = False
        for k in cycle_keys:
            group = groups[k]
            cur = cursors[k]
            if cur >= len(group):
                continue
            end = min(len(group), cur + quotas[k])
            for idx in range(cur, end):
                emitted.append(group[idx][2])
            cursors[k] = end
            progressed = True
        if not progressed:
            break

    return emitted


def rank_products_by_cost_performance(
    docs: Sequence[Dict[str, Any]],
    *,
    normalize_summary: Callable[[Dict[str, Any]], Dict[str, Any]],
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    按客观度分层与性价比对候选商品文档列表进行排序并输出规范化摘要列表：
    1. 前段（第 1 档精准客观 + 第 2 档清晰多件包装）：首轮主流单位各出第 1 名，后续按客观度加权轮播；
    2. 后段（第 3 档模糊大包装 + 单装未标量）：排在前段全部商品之后，若前段为空自动顶上；
    3. 尾段（未清洗或改价/改标题待重洗）：按召回原顺序排在最后兜底。
    """
    cur_ts = float(now_ts) if now_ts is not None else time.time()
    summaries: List[Dict[str, Any]] = []
    clear_groups: Dict[Tuple[int, str], List[Tuple[float, int, int]]] = {}
    vague_groups: Dict[Tuple[int, str], List[Tuple[float, int, int]]] = {}
    unformatted_items: List[Dict[str, Any]] = []

    for doc in docs:
        summary = normalize_summary(doc)
        sku_entries = (
            extract_fresh_deal_unit_entries(doc, now_ts=cur_ts)
            or extract_sku_unit_entries(doc)
        )
        placement = _select_best_unit_placement(sku_entries) if sku_entries else None
        if placement is None:
            unformatted_items.append(summary)
            continue

        tier, group_key, score = placement
        cand_idx = len(summaries)
        summaries.append(summary)
        target_groups = clear_groups if tier in (TIER_PRECISE, TIER_PACKAGING) else vague_groups
        target_groups.setdefault((tier, group_key), []).append((score, -cand_idx, cand_idx))

    ordered_indices = (
        _interleave_groups(clear_groups, apply_major_filter=True)
        + _interleave_groups(vague_groups, apply_major_filter=False)
    )
    sorted_items = [summaries[i] for i in ordered_indices]
    sorted_items.extend(unformatted_items)
    return sorted_items
