# -*- coding: utf-8 -*-
r"""
闲鱼高性价比商品探测与比价核心服务（定时任务由 xianyu_workbench/run_discovery.py 调度）。
================================================================================
核心流程：
  1. 【候选商品选拔（双源各最多 20 个，按类别已比价次数升序轮转，1:1 交替，且仅入选可靠商品）】：
     - `official`（正式官方商品）：72h 时效窗口内、满足商品可靠性要求、尚未比价过，并通过官方接口实时校验价格未失效暴涨；
     - `deal_tip`（线报爆料商品）：48h 时效窗口内、满足商品可靠性要求（来源可靠或价格核验可靠）、尚未比价过且清洗价格一致；
  2. 【逐商品一气呵成串行闭环】：
     - 第 1 次大模型调用：判断比价资格并提取主/备搜索关键字；
     - 闲鱼小号搜索概览并按 `item_id` 增量保存至 `xianyu_items`（绝不覆盖已有详情）；
     - 第 2 次大模型调用：从搜索概览中选出可比同款并按预估性价比排序；
     - 仅保留前 N 个商品补充详情（优先复用 `xianyu_items` 7 天内详情缓存，缺失才走无痕 H5 拉取）；
     - 第 3 次大模型调用：校准双方真实规格并与闲鱼完整详情终审比价入库。
================================================================================
"""

import datetime
import gc
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from xianyu_workbench.bridge import ensure_mobile_web_on_path

ensure_mobile_web_on_path()

from pymongo import UpdateOne

from adapters import get_adapter, normalize_platform
from models.product import ProductRef, is_product_reliable, reliable_product_mongo_filter
from infrastructure.ai_api.json_parser import parse_llm_json as string_to_object
from infrastructure.ai_api.model_api import generate_content
from infrastructure.api_governance import api_caller_context
from infrastructure.mongo import gen_db_object
from infrastructure.runtime_io import load_prompt_cached as read_file_to_str
from xianyu_workbench.client import (
    DEFAULT_GUEST_USER_DATA_DIR,
    DEFAULT_SEARCH_USER_DATA_DIR,
    XianyuRoundBrowserPool,
    get_xianyu_item_details_batch,
    search_xianyu_items,
)
from xianyu_workbench.client.market import (
    XIANYU_ITEM_SCHEMA_VERSION,
    normalize_item_detail,
    normalize_search_card,
)
from models.cost_performance import (
    UNIT_TO_CATEGORY,
    UNIT_TO_MULTIPLIER,
)
from models.deal_constants import (
    coerce_unix_timestamp,
    format_timestamp_cn,
    get_deal_publish_ts,
)
from repositories.product_repo import ProductRepository

WORKBENCH_DIR = os.path.dirname(os.path.abspath(__file__))

EVAL_COLLECTION_NAME = "xianyu_deal_evaluations"
XIANYU_ITEMS_COLLECTION_NAME = "xianyu_items"
SOURCE_TYPE_OFFICIAL = "official"
SOURCE_TYPE_DEAL_TIP = "deal_tip"

LOG_DIR = os.path.join(WORKBENCH_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "xianyu_deal_discovery.log")
PROMPT_DIR = os.path.join(WORKBENCH_DIR, "prompts")
KEYWORD_PROMPT_PATH = os.path.join(PROMPT_DIR, "闲鱼搜索关键字生成.txt")
COARSE_FILTER_PROMPT_PATH = os.path.join(PROMPT_DIR, "闲鱼同款商品初筛.txt")
COMPARISON_PROMPT_PATH = os.path.join(PROMPT_DIR, "闲鱼同款比价与性价比计算.txt")

# ==============================================================================
# 默认运行参数（可在 xianyu_workbench/run_discovery.py 顶部统一覆盖）
# ==============================================================================
ENABLE_LOOP = True
LOOP_INTERVAL_HOURS = 0.5
RISK_COOLDOWN_HOURS = 2.0
MAX_CONSECUTIVE_BROWSER_FAILS = 2
ENABLE_OFFICIAL = True
ENABLE_DEAL_TIP = True
SCAN_HOURS_WINDOW = 72
DEAL_SCAN_HOURS_WINDOW = 48
MAX_CATEGORIES_PER_ROUND = 10
MAX_XIANYU_SEARCH_ITEMS = 30
MAX_DETAIL_CHECKS_PER_CATEGORY = 2
MAX_LIVE_H5_DETAILS_PER_ROUND = 16
H5_MIN_INTERVAL_PER_LIVE_ITEM_SEC = 65.0
DEFAULT_STEP1_MAX_WORKERS = 5
DEFAULT_STEP3_MAX_WORKERS = 4
MIN_CANDIDATE_COMMISSION_AMOUNT = 1.0
MIN_CANDIDATE_ACTIVITY_PRICE = 5.0
XIANYU_DETAIL_CACHE_DAYS = 7
DEFAULT_SCREENSHOT_DIR = (
    os.environ.get("XY_SCREENSHOT_DIR")
    or os.path.join(WORKBENCH_DIR, "data", "eval_screenshots")
)
DEBUG_BROWSER = False
SEARCH_USER_DATA_DIR = DEFAULT_SEARCH_USER_DATA_DIR
GUEST_USER_DATA_DIR = DEFAULT_GUEST_USER_DATA_DIR

LLM_MAX_ATTEMPTS = 3
LLM_CALL_TIMEOUT_SEC = 90
LLM_MAX_RETRIES_PER_MODEL = 1
OFFICIAL_PRICE_VERIFY_ATTEMPTS_PER_CAT = 3

_LAST_CYCLE_ABORTED_BY_RISK: bool = False
_CN_TZ = datetime.timezone(datetime.timedelta(hours=8))

PRECISE_PHYSICAL_UNITS = {"g", "kg", "斤", "两", "mg", "ml", "l", "L", "m", "cm", "mm"}
PRECISE_COUNT_UNITS = {"抽", "张", "片", "粒", "颗", "枚", "只", "双", "支", "根", "条", "节", "卷"}
PACK_UNITS = {"包", "袋", "板", "排", "组", "提"}
VAGUE_CONTAINER_UNITS = {"件", "套", "份", "单", "个", "瓶", "盒", "罐", "桶", "箱", "盆", "碗", "杯"}


def _normalize_source_type(source_type: Any) -> str:
    return SOURCE_TYPE_DEAL_TIP if str(source_type or "").strip().lower() == SOURCE_TYPE_DEAL_TIP else SOURCE_TYPE_OFFICIAL


def _source_label(source_type: Any) -> str:
    return "线报爆料" if _normalize_source_type(source_type) == SOURCE_TYPE_DEAL_TIP else "正式官价"


def _unit_priority_score(unit: str) -> int:
    u = str(unit or "").strip()
    if u in PRECISE_PHYSICAL_UNITS:
        return 4
    if u in PRECISE_COUNT_UNITS:
        return 3
    if u in PACK_UNITS:
        return 2
    if u in VAGUE_CONTAINER_UNITS:
        return 0
    return 1


class _ForwardWarningToFileHandler(logging.Handler):
    """将底层 publish_to_xianyu 的 WARNING/ERROR 日志同步写入主任务日志文件。"""

    def __init__(self, target_fh: logging.Handler):
        super().__init__(level=logging.WARNING)
        self._target_fh = target_fh

    def emit(self, record: logging.LogRecord) -> None:
        self._target_fh.handle(record)


def attach_xianyu_warning_forwarder(target_logger: logging.Logger) -> None:
    """将底层 publish_to_xianyu 的 WARNING/ERROR 转发到 target_logger 的文件 Handler（若存在）。"""
    file_handler = next((h for h in target_logger.handlers if isinstance(h, logging.FileHandler)), None)
    if file_handler is None:
        return
    xy_lg = logging.getLogger("publish_to_xianyu")
    for existing in list(xy_lg.handlers):
        if isinstance(existing, _ForwardWarningToFileHandler):
            xy_lg.removeHandler(existing)
    xy_lg.addHandler(_ForwardWarningToFileHandler(file_handler))


def was_last_cycle_aborted_by_risk() -> bool:
    """返回上一轮是否触发了闲鱼限流/掉线/连续失败熔断保护。"""
    return bool(_LAST_CYCLE_ABORTED_BY_RISK)


logger = logging.getLogger("xianyu_deal_discovery")


def _num(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val.to_decimal() if hasattr(val, "to_decimal") else val)
        return f if math.isfinite(f) else default
    except Exception:
        return default


# ==============================================================================
# 统一大模型 JSON 调用与强校验重试工具 + 终端排版辅助
# ==============================================================================
def _call_llm_json(
    base_prompt: str,
    validator_fn: Callable[[Any], Tuple[bool, str, Dict[str, Any]]],
    step_label: str,
    id_hint_msg: str,
) -> Tuple[bool, Dict[str, Any], Dict[str, Any], str]:
    """统一封装大模型调用、JSON 解析与最多 LLM_MAX_ATTEMPTS 次校验修正重试。"""
    last_err = ""
    meta: Dict[str, Any] = {}
    for attempt in range(1, LLM_MAX_ATTEMPTS + 1):
        prompt_to_send = base_prompt
        if last_err:
            prompt_to_send += (
                f"\n\n⚠️【上次返回校验失败修正提示（第 {attempt}/{LLM_MAX_ATTEMPTS} 次尝试）】：\n"
                f"你上一次返回的数据未通过校验，原因：{last_err}。\n"
                f"{id_hint_msg}"
            )

        t0 = time.monotonic()
        res = generate_content(
            prompt=prompt_to_send,
            preset_model_group="medium",
            timeout=LLM_CALL_TIMEOUT_SEC,
            max_retries_per_model=LLM_MAX_RETRIES_PER_MODEL,
        )
        elapsed = time.monotonic() - t0
        content = str(res.get("content") or "").strip()
        model_used = (res.get("metrics") or {}).get("model_used") or "unknown"
        meta = {
            "model_used": model_used,
            "attempt_used": attempt,
            "trace_id": res.get("trace_id"),
            "elapsed_seconds": round(elapsed, 2),
            "raw_text": content,
        }

        if "成功" not in str(res.get("status") or "") or not content:
            last_err = f"模型网关调用失败({res.get('status')})"
            logger.warning(
                f"⚠️ [{step_label}/第{attempt}/{LLM_MAX_ATTEMPTS}次调用失败] 模型={model_used} | 耗时={elapsed:.1f}s | 原因={last_err}"
            )
            continue

        try:
            parsed = string_to_object(content)
        except Exception as exc:
            last_err = f"JSON解析异常: {exc}"
            logger.warning(
                f"⚠️ [{step_label}/第{attempt}/{LLM_MAX_ATTEMPTS}次JSON解析失败] 模型={model_used} | 耗时={elapsed:.1f}s | 原因={last_err}"
            )
            continue

        is_ok, err_reason, clean_dict = validator_fn(parsed)
        if not is_ok:
            last_err = err_reason
            logger.warning(
                f"⚠️ [{step_label}/第{attempt}/{LLM_MAX_ATTEMPTS}次校验未通过] 模型={model_used} | 耗时={elapsed:.1f}s | 原因={err_reason}"
            )
            continue

        meta["parsed_json"] = dict(clean_dict)
        return True, clean_dict, meta, ""

    return False, {}, meta, last_err


def _disp_width(text: str) -> int:
    w = 0
    for ch in str(text or ""):
        cp = ord(ch)
        if cp in (0xFE0E, 0xFE0F, 0x200D) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        if (
            unicodedata.east_asian_width(ch) in ("W", "F")
            or (0x1F300 <= cp <= 0x1FAFF)
            or (0x2600 <= cp <= 0x27BF)
        ):
            w += 2
        else:
            w += 1
    return w


def _pad_col(val: Any, width: int, align: str = "left", truncate: bool = True) -> str:
    s = str(val if val is not None else "").replace("\r", " ").replace("\n", " ").strip()
    cur_w = _disp_width(s)
    if truncate and cur_w > width:
        out_chars: List[str] = []
        acc = 0
        target = max(1, width - 2)
        for ch in s:
            cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            if acc + cw > target:
                break
            out_chars.append(ch)
            acc += cw
        s = "".join(out_chars) + ".."
        cur_w = _disp_width(s)
    pad_len = max(0, width - cur_w)
    return ((" " * pad_len) + s) if align == "right" else (s + (" " * pad_len))


def _fmt_num_clean(v: Any) -> str:
    f = _num(v, 0.0)
    if f <= 0:
        return "0"
    if abs(f - round(f)) < 1e-6:
        return str(int(round(f)))
    if f >= 100:
        return f"{f:.1f}".rstrip("0").rstrip(".")
    if f >= 1:
        return f"{f:.2f}".rstrip("0").rstrip(".")
    return f"{f:.4f}".rstrip("0").rstrip(".")


def _ordered_unit_keys(d: Dict[str, Any], focus_unit: Optional[str] = None) -> List[str]:
    if not isinstance(d, dict):
        return []
    keys = sorted(d.keys(), key=lambda u: _unit_priority_score(u), reverse=True)
    if focus_unit and focus_unit in keys:
        keys.remove(focus_unit)
        keys.insert(0, focus_unit)
    return keys


def _fmt_qty_human(qty_map: Dict[str, float], focus_unit: Optional[str] = None) -> str:
    if not isinstance(qty_map, dict) or not qty_map:
        return "-"
    keys = _ordered_unit_keys(qty_map, focus_unit)
    return " / ".join(f"{_fmt_num_clean(qty_map[u])}{u}" for u in keys[:3])


def _fmt_cp_human(cp_map: Dict[str, float], focus_unit: Optional[str] = None) -> str:
    if not isinstance(cp_map, dict) or not cp_map:
        return "-"
    keys = _ordered_unit_keys(cp_map, focus_unit)
    parts: List[str] = []
    for u in keys[:3]:
        prefix = "★" if (focus_unit and u == focus_unit and len(keys) > 1) else ""
        parts.append(f"{prefix}{_fmt_num_clean(cp_map[u])}{u}/元")
    return " | ".join(parts)


# ==============================================================================
# 候选商品选拔（客观时效过滤 + 类别比价次数轮转排序 + 官方实时验价 + 1:1交替）
# ==============================================================================
def _extract_primary_sku_and_category(doc: Dict[str, Any], activity_price: float) -> Optional[Tuple[str, Dict[str, Any]]]:
    """从商品 `format_info` 中提取主 SKU，并取 `core_entities` 最高分 `name` 作为分类名。"""
    fi = doc.get("format_info")
    if not isinstance(fi, dict) or not fi:
        return None

    valid_skus: List[Tuple[float, Dict[str, Any]]] = []
    for v in fi.values():
        if not isinstance(v, dict) or not isinstance(v.get("core_entities"), list):
            continue
        sku_p = _num(v.get("price"), activity_price)
        if round(sku_p, 2) >= round(activity_price, 2):
            valid_skus.append((abs(sku_p - activity_price), v))

    if not valid_skus:
        for v in fi.values():
            if isinstance(v, dict) and isinstance(v.get("core_entities"), list):
                valid_skus.append((0.0, v))
                break

    if not valid_skus:
        return None

    valid_skus.sort(key=lambda x: x[0])
    primary_sku = valid_skus[0][1]

    ces = [
        c for c in (primary_sku.get("core_entities") or [])
        if isinstance(c, dict) and str(c.get("name") or "").strip()
    ]
    if not ces:
        return None
    ces.sort(key=lambda c: _num(c.get("score"), 0.0), reverse=True)
    return str(ces[0]["name"]).strip(), primary_sku


def _extract_raw_units(sku_fmt: Dict[str, Any]) -> Tuple[str, Dict[str, float]]:
    """从预清洗 `pricing_basis` 提取初步单位数量供类内初排参考（最终规格与比例由第3步大模型校准决定）。"""
    pb = sku_fmt.get("pricing_basis") if isinstance(sku_fmt.get("pricing_basis"), dict) else {}
    raw_structure = pb.get("structure")
    raw_base_unit = str(pb.get("base_unit") or "").strip() or "件"
    total_val = _num(pb.get("total_value"), 0.0)

    extracted: Dict[str, float] = {}
    accum = 1.0
    if isinstance(raw_structure, list) and raw_structure:
        for item in raw_structure:
            if not isinstance(item, dict):
                continue
            u = str(item.get("unit") or "").strip()
            v = _num(item.get("value"), 1.0)
            accum *= v if v > 0 else 1.0
            if u:
                extracted[u] = round(accum, 4)

    if raw_base_unit:
        extracted[raw_base_unit] = round(total_val if total_val > 0 else accum, 4)
    if not extracted:
        extracted["件"] = 1.0
    return raw_base_unit, extracted


def _compute_unit_cp(unit_quantities: Dict[str, float], activity_price: float) -> Dict[str, float]:
    if activity_price <= 0:
        return {}
    return {
        u: round(float(qty) / activity_price, 6)
        for u, qty in unit_quantities.items()
        if float(qty) > 0
    }


_INVALID_BRAND_LABELS = frozenset(
    {"无", "其他", "无品牌", "无品牌/无注册商标", "品牌随机", "未知", "通用", "other", "none"}
)


def _resolve_candidate_brand(doc: Dict[str, Any], sku_fmt: Dict[str, Any]) -> str:
    raw_b = str(doc.get("brand") or "").strip()
    if raw_b and raw_b.lower() not in _INVALID_BRAND_LABELS and not any(w in raw_b for w in ("店", "专营", "旗舰", "超市", "生活馆")):
        return raw_b

    for kw in (sku_fmt.get("decision_keywords") or []):
        if isinstance(kw, dict) and str(kw.get("attribute_name") or "").strip() in ("品牌", "厂家", "厂商", "生产品牌"):
            val = str(kw.get("attribute_value") or "").strip()
            if val and val.lower() not in _INVALID_BRAND_LABELS:
                return val
    return ""


_NON_STANDARD_TITLE_MARKERS: Tuple[str, ...] = (
    "盲盒",
    "福袋",
    "随机发",
    "款式随机",
    "颜色款式随机",
    "随机发货",
    "私人定制",
    "来图定制",
)
_BRAND_SPLIT_RE = re.compile(r"[/|、（）()·\-]+")
_BRAND_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")


def _is_brand_in_title(brand: str, title: Any) -> bool:
    """判断品牌名（兼容空格与中英文混排别名如 MINISO名创优品 / 多芬（Dove））是否在标题中体现。"""
    b_compact = re.sub(r"\s+", "", str(brand or "")).strip().lower()
    if not b_compact:
        return False
    t_compact = re.sub(r"\s+", "", str(title or "")).lower()
    if not t_compact:
        return False
    for part in _BRAND_SPLIT_RE.split(b_compact):
        if not part:
            continue
        if len(part) >= 2 and part in t_compact:
            return True
        for sub_tok in _BRAND_TOKEN_RE.findall(part):
            if len(sub_tok) >= 2 and sub_tok in t_compact:
                return True
    return False


def _is_non_standard_candidate_title(name: Any) -> bool:
    """仅基于已清洗主标题识别盲盒/随机发/定制类客观无法在闲鱼唯一锁定同款的非标商品。"""
    title = str(name or "")
    return any(marker in title for marker in _NON_STANDARD_TITLE_MARKERS)


def _parse_deal_time_utc(val: Any, default_tz: datetime.timezone = _CN_TZ) -> Optional[datetime.datetime]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        ts = coerce_unix_timestamp(val)
        return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc) if ts is not None else None
    if isinstance(val, datetime.datetime):
        return val.astimezone(datetime.timezone.utc) if val.tzinfo else val.replace(tzinfo=datetime.timezone.utc)
    s = str(val).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.datetime.strptime(s[:19], fmt)
            return dt.replace(tzinfo=default_tz).astimezone(datetime.timezone.utc)
        except Exception:
            continue
    ts = coerce_unix_timestamp(s)
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc) if ts is not None else None


def _build_deal_tip_virtual_doc(doc: Dict[str, Any], cutoff_utc: datetime.datetime) -> Optional[Dict[str, Any]]:
    """校验线报商品有效态、时效性、可靠性与清洗状态，组装统一候选视图文档。"""
    if doc.get("is_off_promotion") is True or doc.get("superseded_by"):
        return None
    di = doc.get("deal_info")
    if not isinstance(di, dict) or not di.get("is_deal_tip"):
        return None
    if not is_product_reliable(doc):
        return None
    if di.get("format_status") != "success" or di.get("need_reformat") is True:
        return None

    deal_price = _num(di.get("deal_price"), 0.0)
    if deal_price <= 0:
        return None
    fmt_deal_price = _num(di.get("format_deal_price"), 0.0)
    if fmt_deal_price > 0 and abs(deal_price - fmt_deal_price) >= 0.01:
        return None

    deal_fmt = di.get("format_info")
    if not isinstance(deal_fmt, dict) or not isinstance(deal_fmt.get("core_entities"), list):
        return None

    pub_ts = get_deal_publish_ts(di)
    pub_utc = (
        datetime.datetime.fromtimestamp(pub_ts, tz=datetime.timezone.utc)
        if pub_ts is not None
        else _parse_deal_time_utc(doc.get("updated_at"), default_tz=datetime.timezone.utc)
    )
    if pub_utc is None or pub_utc < cutoff_utc:
        return None

    outer_name = str(doc.get("name") or "").strip()
    eff_title = str(di.get("clean_title") or outer_name).strip()
    if not eff_title:
        return None

    off_ref_price = _num(doc.get("activity_price") or doc.get("price"), 0.0)
    clean_fmt = {**deal_fmt, "price": round(deal_price, 2)}
    deal_highlight = str(di.get("card_highlight") or deal_fmt.get("card_highlight") or "").strip()
    return {
        **doc,
        "source_type": SOURCE_TYPE_DEAL_TIP,
        "outer_name": outer_name,
        "name": eff_title,
        "official_reference_price": round(off_ref_price, 2) if off_ref_price > 0 else 0.0,
        "activity_price": round(deal_price, 2),
        "price": round(deal_price, 2),
        "format_info": {"deal": clean_fmt},
        "format_status": "success",
        "deal_price_logic": str(di.get("price_logic") or "").strip(),
        "deal_highlight_text": deal_highlight,
        "deal_publish_time": format_timestamp_cn(pub_utc),
    }


_INVALID_ITEM_ERROR_MARKERS = (
    "OFF_PROMOTION",
    "NOT_FOUND",
    "OFF_SHELF",
    "INVALID_ITEM",
    "INVALID_GOODS",
    "DELETED",
)
INVALID_CANDIDATE_SKIP_TTL_SEC = 6 * 3600
INVALID_CANDIDATE_SKIP_MAX_ENTRIES = 2000
_INVALID_CANDIDATE_SKIP_UNTIL: Dict[Tuple[str, str], float] = {}


def _is_item_invalid_error_code(error_code: Any) -> bool:
    code = str(error_code or "").strip().upper()
    if not code:
        return False
    return code == "PRODUCT_OFF_PROMOTION" or any(marker in code for marker in _INVALID_ITEM_ERROR_MARKERS)


def _mark_invalid_candidate_skip(
    platform: str,
    product_id: str,
    ttl_sec: float = INVALID_CANDIDATE_SKIP_TTL_SEC,
) -> None:
    """仅在当前进程内存记录已确认下架/涨价失效候选，严禁写回正式 products 集合。"""
    plat = normalize_platform(platform)
    pid = str(product_id or "").strip()
    if not pid:
        return
    now_mono = time.monotonic()
    expired = [k for k, exp in _INVALID_CANDIDATE_SKIP_UNTIL.items() if exp <= now_mono]
    for k in expired:
        _INVALID_CANDIDATE_SKIP_UNTIL.pop(k, None)
    if len(_INVALID_CANDIDATE_SKIP_UNTIL) >= INVALID_CANDIDATE_SKIP_MAX_ENTRIES:
        oldest_key = min(_INVALID_CANDIDATE_SKIP_UNTIL, key=_INVALID_CANDIDATE_SKIP_UNTIL.__getitem__)
        _INVALID_CANDIDATE_SKIP_UNTIL.pop(oldest_key, None)
    _INVALID_CANDIDATE_SKIP_UNTIL[(plat, pid)] = now_mono + max(60.0, float(ttl_sec))


def _is_invalid_candidate_skipped(platform: str, product_id: str) -> bool:
    """检查候选是否在进程内存冷却期（下架/涨价失效缓存），过期自动清理。"""
    plat = normalize_platform(platform)
    pid = str(product_id or "").strip()
    if not pid:
        return False
    key = (plat, pid)
    exp = _INVALID_CANDIDATE_SKIP_UNTIL.get(key)
    if exp is None:
        return False
    if exp <= time.monotonic():
        _INVALID_CANDIDATE_SKIP_UNTIL.pop(key, None)
        return False
    return True


def _verify_live_activity_price(
    platform: str,
    product_id: str,
    goods_sign: str,
    fallback_price: float,
) -> Optional[float]:
    """调用官方 Adapter 验证商品实时价格（下架/明确失效淘汰返回 None 并记入内存跳过表，瞬态网络波动沿用入库价）。"""
    plat = normalize_platform(platform)
    try:
        adapter = get_adapter(plat)
        with api_caller_context("background"):
            res = adapter.get_goods_detail(
                goods_id_or_sign=goods_sign or product_id,
                goods_id=product_id,
                goods_sign=goods_sign or None,
            )
        if isinstance(res, dict):
            err_code = str(res.get("error_code") or "").strip().upper()
            if err_code == "PRODUCT_OFF_PROMOTION":
                logger.warning(f"🚫 [官方验价淘汰] [{plat.upper()}:{product_id}] 商品已下架或取消推广，跳过该候选")
                _mark_invalid_candidate_skip(plat, product_id)
                return None
            if res.get("status") != "success" and _is_item_invalid_error_code(err_code):
                logger.warning(f"🚫 [官方验价失效] [{plat.upper()}:{product_id}] error_code={err_code}，跳过该候选")
                _mark_invalid_candidate_skip(plat, product_id)
                return None
            if res.get("status") == "success" and isinstance(res.get("data"), dict):
                live_p = _num(res["data"].get("activity_price") or res["data"].get("price"), 0.0)
                if live_p > 0:
                    return round(live_p, 2)
    except Exception as exc:
        logger.warning(f"⚠️ [官方验价异常] [{plat.upper()}:{product_id}] 沿用入库价=¥{fallback_price} | 异常={exc}")
    return round(fallback_price, 2) if fallback_price > 0 else None


def _rank_category_candidates(
    raw_items: List[Tuple[Dict[str, Any], Dict[str, Any], float]],
) -> Tuple[str, List[Dict[str, Any]]]:
    """同度量衡换算对齐后，按初步单位性价比选出类内候选顺序。"""
    dim_counts: Dict[str, Dict[str, int]] = {}
    parsed_entries = []
    for doc, sku_fmt, act_price in raw_items:
        _, extracted_units = _extract_raw_units(sku_fmt)
        parsed_entries.append((doc, sku_fmt, act_price, extracted_units))
        for u in extracted_units:
            dim = UNIT_TO_CATEGORY.get(u)
            if dim:
                dim_counts.setdefault(dim, {})
                dim_counts[dim][u] = dim_counts[dim].get(u, 0) + 1

    dim_target_unit = {dim: max(cnts.items(), key=lambda x: x[1])[0] for dim, cnts in dim_counts.items()}
    cat_candidates: List[Dict[str, Any]] = []
    unit_groups: Dict[str, List[Tuple[float, int]]] = defaultdict(list)

    for idx, (doc, sku_fmt, act_price, extracted_units) in enumerate(parsed_entries):
        unit_quantities: Dict[str, float] = {}
        for u, val in extracted_units.items():
            unit_quantities[u] = round(float(val), 4)
            dim = UNIT_TO_CATEGORY.get(u)
            if dim and dim in dim_target_unit:
                tgt_u = dim_target_unit[dim]
                if tgt_u != u:
                    conv_val = float(val) * (UNIT_TO_MULTIPLIER[u] / UNIT_TO_MULTIPLIER[tgt_u])
                    unit_quantities[tgt_u] = round(conv_val, 4)

        unit_cp = _compute_unit_cp(unit_quantities, act_price)
        cat_candidates.append({
            "doc": doc,
            "sku_fmt": sku_fmt,
            "db_activity_price": round(act_price, 2),
            "unit_quantities": unit_quantities,
            "unit_cost_performance": unit_cp,
        })
        for u, cp_val in unit_cp.items():
            unit_groups[u].append((cp_val, idx))

    if not cat_candidates:
        return "件", []

    for grp in unit_groups.values():
        grp.sort(key=lambda x: x[0], reverse=True)

    ordered_units = sorted(
        unit_groups.keys(),
        key=lambda u: (
            2 if _unit_priority_score(u) >= 3 else (1 if _unit_priority_score(u) == 2 else 0),
            len(unit_groups[u]),
            _unit_priority_score(u),
            unit_groups[u][0][0],
        ),
        reverse=True,
    )
    top_unit = ordered_units[0]

    def _cand_rank_key(c: Dict[str, Any]) -> Tuple[Any, ...]:
        doc, sku_fmt = c["doc"], c["sku_fmt"]
        brand = _resolve_candidate_brand(doc, sku_fmt)
        has_brand = 1 if brand else 0
        title_text = f"{doc.get('name') or ''} {doc.get('outer_name') or ''}"
        brand_in_title = 1 if (brand and _is_brand_in_title(brand, title_text)) else 0
        has_precise_u = 1 if any(_unit_priority_score(u) >= 3 for u in c["unit_quantities"]) else 0
        is_not_inferred = 0 if (sku_fmt.get("pricing_basis") or {}).get("is_inferred") else 1
        has_good_comm = 1 if _num(doc.get("commission_amount"), 0.0) >= 2.0 else 0
        top_cp = c["unit_cost_performance"].get(top_unit, 0.0)
        max_cp = max(c["unit_cost_performance"].values() or [0.0])
        return (brand_in_title, has_brand, has_precise_u, is_not_inferred, has_good_comm, top_cp, max_cp)

    ranked = sorted(cat_candidates, key=_cand_rank_key, reverse=True)
    return top_unit, ranked


def _batch_verify_live_activity_prices(
    items: Sequence[Tuple[str, str, str, float]],
) -> Dict[Tuple[str, str], Optional[float]]:
    """按平台合并每批 <=20 条调用 adapter.batch_get_goods_details 批量官方验价，单条坏/下架不影响同批正常项。"""
    results: Dict[Tuple[str, str], Optional[float]] = {}
    if not items:
        return results
    grouped: Dict[str, List[Tuple[str, str, str, float, ProductRef]]] = defaultdict(list)
    seen: Set[Tuple[str, str]] = set()
    for platform, product_id, goods_sign, fallback_price in items:
        plat = normalize_platform(platform)
        pid = str(product_id or "").strip()
        gsign = str(goods_sign or "").strip()
        key = (plat, pid)
        if not pid or key in seen:
            continue
        seen.add(key)
        ref = ProductRef(plat, pid, gsign or None)
        grouped[plat].append((pid, gsign, ref.key, float(fallback_price or 0.0), ref))

    for plat, entries in grouped.items():
        try:
            adapter = get_adapter(plat)
            batch_fn = getattr(adapter, "batch_get_goods_details", None)
        except Exception as exc:
            logger.warning(f"⚠️ [官方批量验价获取适配器异常] [{plat.upper()}] 沿用入库价 | 异常={exc}")
            for pid, _gs, _rk, fb_p, _ref in entries:
                results[(plat, pid)] = round(fb_p, 2) if fb_p > 0 else None
            continue

        if not callable(batch_fn):
            for pid, gs, _rk, fb_p, _ref in entries:
                results[(plat, pid)] = _verify_live_activity_price(plat, pid, gs, fb_p)
            continue

        for idx in range(0, len(entries), 20):
            chunk = entries[idx:idx + 20]
            try:
                with api_caller_context("background"):
                    batch_map = batch_fn([e[4] for e in chunk]) or {}
            except Exception as exc:
                logger.warning(f"⚠️ [官方批量验价异常] [{plat.upper()}] 沿用入库价 | 异常={exc}")
                for pid, _gs, _rk, fb_p, _ref in chunk:
                    results[(plat, pid)] = round(fb_p, 2) if fb_p > 0 else None
                continue

            for pid, _gs, ref_key, fb_p, _ref in chunk:
                res = batch_map.get(ref_key) or batch_map.get(pid)
                if isinstance(res, dict):
                    err_code = str(res.get("error_code") or "").strip().upper()
                    if err_code == "PRODUCT_OFF_PROMOTION":
                        logger.warning(f"🚫 [官方验价淘汰] [{plat.upper()}:{pid}] 商品已下架或取消推广，跳过该候选")
                        _mark_invalid_candidate_skip(plat, pid)
                        results[(plat, pid)] = None
                        continue
                    if res.get("status") != "success" and _is_item_invalid_error_code(err_code):
                        logger.warning(f"🚫 [官方验价失效] [{plat.upper()}:{pid}] error_code={err_code}，跳过该候选")
                        _mark_invalid_candidate_skip(plat, pid)
                        results[(plat, pid)] = None
                        continue
                    if res.get("status") == "success" and isinstance(res.get("data"), dict):
                        live_p = _num(res["data"].get("activity_price") or res["data"].get("price"), 0.0)
                        if live_p > 0:
                            results[(plat, pid)] = round(live_p, 2)
                            continue
                results[(plat, pid)] = round(fb_p, 2) if fb_p > 0 else None
    return results


def _pick_verified_candidate_from_category(
    cat_name: str,
    raw_items: List[Tuple[Dict[str, Any], Dict[str, Any], float]],
    source_type: str = SOURCE_TYPE_OFFICIAL,
    prefetched_prices: Optional[Dict[Tuple[str, str], Optional[float]]] = None,
    ranked_override: Optional[Tuple[str, List[Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    """从单个类别选出 1 个通过官方在售与价格核验（正式源与线报底价均核验）的待比价候选商品。"""
    src_type = _normalize_source_type(source_type)
    top_unit, ranked = ranked_override if ranked_override is not None else _rank_category_candidates(raw_items)
    if not ranked:
        return None

    chosen: Optional[Dict[str, Any]] = None
    max_try = min(len(ranked), OFFICIAL_PRICE_VERIFY_ATTEMPTS_PER_CAT)
    for cand in ranked[:max_try]:
        doc = cand["doc"]
        plat = normalize_platform(doc.get("platform") or "pdd")
        pid = str(doc.get("product_id") or doc.get("goods_id") or "").strip()
        gsign = str(doc.get("goods_sign") or "").strip()
        ref_fb_price = (
            _num(doc.get("official_reference_price") or cand["db_activity_price"], 0.0)
            if src_type == SOURCE_TYPE_DEAL_TIP
            else cand["db_activity_price"]
        )
        if prefetched_prices is not None and (plat, pid) in prefetched_prices:
            live_price = prefetched_prices[(plat, pid)]
        else:
            live_price = _verify_live_activity_price(plat, pid, gsign, ref_fb_price)
        if live_price is None or live_price <= 0:
            _mark_invalid_candidate_skip(plat, pid)
            continue

        if src_type == SOURCE_TYPE_DEAL_TIP:
            off_ref = _num(doc.get("official_reference_price"), 0.0)
            if off_ref > 0 and live_price > off_ref * 1.30:
                logger.warning(
                    f"🚫 [线报底价失效] [{plat.upper()}:{pid}] 官方实时价¥{live_price} 较底价¥{off_ref} 涨幅超30%，线报已过期，跳过该商品"
                )
                _mark_invalid_candidate_skip(plat, pid)
                continue
            cand["verified_activity_price"] = cand["db_activity_price"]
            chosen = cand
            break

        if live_price > cand["db_activity_price"] * 1.30:
            logger.warning(
                f"🚫 [官方验价优惠失效] [{plat.upper()}:{pid}] 实时价¥{live_price} 较入库价¥{cand['db_activity_price']} 涨幅超30%，优惠已失效，跳过该商品"
            )
            _mark_invalid_candidate_skip(plat, pid)
            continue
        cand["verified_activity_price"] = live_price
        cand["unit_cost_performance"] = _compute_unit_cp(cand["unit_quantities"], live_price)
        chosen = cand
        break

    if chosen is None:
        return None

    w_doc, w_sku = chosen["doc"], chosen["sku_fmt"]
    best_primary_unit = top_unit
    if best_primary_unit not in chosen["unit_cost_performance"] or _unit_priority_score(best_primary_unit) == 0:
        sorted_cand_units = _ordered_unit_keys(chosen["unit_cost_performance"])
        if sorted_cand_units:
            best_primary_unit = sorted_cand_units[0]

    kws_list = [
        f"{k.get('attribute_name')}:{k.get('attribute_value')}"
        for k in (w_sku.get("decision_keywords") or [])
        if isinstance(k, dict) and k.get("attribute_value")
    ]
    orig_p = _num(w_doc.get("official_reference_price") or w_doc.get("original_price"), 0.0)
    raw_comm_amt = w_doc.get("commission_amount")
    raw_comm_rate = w_doc.get("commission_rate")
    comm_amt = round(_num(raw_comm_amt, -1.0), 2) if raw_comm_amt is not None else None
    comm_rate = round(_num(raw_comm_rate, -1.0), 2) if raw_comm_rate is not None else None
    return {
        "source_type": src_type,
        "platform": normalize_platform(w_doc.get("platform") or "pdd"),
        "product_id": str(w_doc.get("product_id") or w_doc.get("goods_id") or "").strip(),
        "goods_sign": str(w_doc.get("goods_sign") or "").strip(),
        "channel_type": w_doc.get("channel_type"),
        "category_name": cat_name,
        "category_item_count": len(raw_items),
        "name": str(w_doc.get("name") or "").strip(),
        "outer_name": str(w_doc.get("outer_name") or "").strip(),
        "brand": _resolve_candidate_brand(w_doc, w_sku),
        "db_activity_price": chosen["db_activity_price"],
        "activity_price": chosen["verified_activity_price"],
        "original_price": round(orig_p, 2) if orig_p > 0 else None,
        "commission_amount": comm_amt if (comm_amt is not None and comm_amt >= 0) else None,
        "commission_rate": comm_rate if (comm_rate is not None and comm_rate >= 0) else None,
        "primary_unit": best_primary_unit,
        "unit_quantities": chosen["unit_quantities"],
        "unit_cost_performance": chosen["unit_cost_performance"],
        "decision_keywords_summary": " | ".join(kws_list),
        "pricing_basis": w_sku.get("pricing_basis") or {},
        "search_keyword": "",
        "backup_search_keyword": "",
        "selection_reason": "",
        "llm_keyword_output": {},
        "product_url": str(w_doc.get("product_url") or ""),
        "image_url": str(w_doc.get("image_url") or ""),
        "updated_at": str(w_doc.get("updated_at") or ""),
        "deal_price_logic": str(w_doc.get("deal_price_logic") or ""),
        "deal_highlight_text": str(w_doc.get("deal_highlight_text") or ""),
        "deal_publish_time": str(w_doc.get("deal_publish_time") or ""),
    }


def select_round_candidates_for_source(
    db: Any,
    hours_window: int = 72,
    max_categories: int = 20,
    source_type: str = SOURCE_TYPE_OFFICIAL,
) -> List[Dict[str, Any]]:
    """
    按类别已出现比价的次数升序排列，经时效过滤与官方价格变化过滤后，选出本轮该数据源最多 max_categories 个待比价候选商品。
    """
    src_type = _normalize_source_type(source_type)
    src_label = _source_label(src_type)
    repo = ProductRepository(db_instance=db)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_utc = now_utc - datetime.timedelta(hours=hours_window)
    cutoff_dt = cutoff_utc.replace(tzinfo=None)
    cutoff_str = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")

    if src_type == SOURCE_TYPE_DEAL_TIP:
        query = {
            "$and": [
                {"deal_info.is_deal_tip": True},
                {"is_off_promotion": {"$ne": True}},
                {"superseded_by": {"$exists": False}},
                reliable_product_mongo_filter(),
                {"deal_info.format_status": "success"},
                {"deal_info.need_reformat": {"$ne": True}},
                {"deal_info.deal_price": {"$type": "number", "$gt": 0}},
                {"$or": [{"updated_at": {"$gte": cutoff_dt}}, {"updated_at": {"$gte": cutoff_str}}]},
            ]
        }
        projection = {
            **repo._SUMMARY_PROJECTION,
            "channel_type": 1,
            "is_off_promotion": 1,
            "superseded_by": 1,
            "deal_info.is_deal_tip": 1,
            "deal_info.reliability_score": 1,
            "deal_info.price_is_reliable": 1,
            "deal_info.clean_title": 1,
            "deal_info.deal_price": 1,
            "deal_info.format_deal_price": 1,
            "deal_info.card_highlight": 1,
            "deal_info.format_status": 1,
            "deal_info.need_reformat": 1,
            "deal_info.format_info": 1,
            "deal_info.price_logic": 1,
            "deal_info.publish_ts": 1,
            "deal_info.publish_time": 1,
        }
        raw_docs = [
            vdoc
            for d in repo.col.find(query, projection).sort([("updated_at", -1)])
            if (vdoc := _build_deal_tip_virtual_doc(d, cutoff_utc=cutoff_utc)) is not None
        ]
    else:
        query = {
            "$and": [
                repo._boom_content_filter(),
                reliable_product_mongo_filter(),
                {
                    "format_status": "success",
                    "need_reformat": {"$ne": True},
                    "$or": [{"updated_at": {"$gte": cutoff_dt}}, {"updated_at": {"$gte": cutoff_str}}],
                },
            ]
        }
        projection = {
            **repo._COST_PERFORMANCE_PROJECTION,
            "channel_type": 1,
            "deal_info.is_deal_tip": 1,
            "deal_info.reliability_score": 1,
            "deal_info.price_is_reliable": 1,
        }
        raw_docs = [
            {**d, "source_type": SOURCE_TYPE_OFFICIAL}
            for d in repo.col.find(query, projection).sort([("updated_at", -1)])
            if is_product_reliable(d)
        ]

    eval_col = db.get_collection(EVAL_COLLECTION_NAME)
    cat_eval_counts: Dict[str, int] = defaultdict(int)
    global_cat_eval_counts: Dict[str, int] = defaultdict(int)
    for row in eval_col.aggregate([
        {
            "$group": {
                "_id": {"category_name": "$category_name", "source_type": "$source_type"},
                "count": {"$sum": 1},
            }
        }
    ]):
        gid = row.get("_id") or {}
        cname = str(gid.get("category_name") or "").strip()
        cnt = int(row.get("count") or 0)
        if not cname or cnt <= 0:
            continue
        global_cat_eval_counts[cname] += cnt
        if _normalize_source_type(gid.get("source_type")) == src_type:
            cat_eval_counts[cname] += cnt

    candidate_pids = list({
        str(d.get("product_id") or d.get("goods_id") or "").strip()
        for d in raw_docs
        if str(d.get("product_id") or d.get("goods_id") or "").strip()
    })
    evaluated_keys = set()
    if candidate_pids:
        for d in eval_col.find(
            {"product_id": {"$in": candidate_pids}},
            {"platform": 1, "product_id": 1, "source_type": 1},
        ):
            if _normalize_source_type(d.get("source_type")) == src_type and d.get("product_id"):
                evaluated_keys.add(
                    (normalize_platform(d.get("platform") or "pdd"), str(d.get("product_id") or "").strip())
                )

    by_cat: Dict[str, List[Tuple[Dict[str, Any], Dict[str, Any], float]]] = defaultdict(list)
    skipped_evaluated_cnt = 0
    skipped_low_commission_cnt = 0
    skipped_low_price_or_nonstd_cnt = 0
    for doc in raw_docs:
        pid = str(doc.get("product_id") or doc.get("goods_id") or "").strip()
        if not pid:
            continue
        plat = normalize_platform(doc.get("platform") or "pdd")
        if (plat, pid) in evaluated_keys or _is_invalid_candidate_skipped(plat, pid):
            skipped_evaluated_cnt += 1
            continue
        act_price = _num(doc.get("activity_price") or doc.get("price"), 0.0)
        if act_price < MIN_CANDIDATE_ACTIVITY_PRICE:
            if act_price > 0:
                skipped_low_price_or_nonstd_cnt += 1
            continue
        # 准入门槛：佣金低于 ¥1.00 的商品无比价价值，直接跳过，不写入评估记录
        commission_amount = _num(doc.get("commission_amount"), 0.0)
        if commission_amount < MIN_CANDIDATE_COMMISSION_AMOUNT:
            skipped_low_commission_cnt += 1
            continue
        if _is_non_standard_candidate_title(doc.get("name")):
            skipped_low_price_or_nonstd_cnt += 1
            continue
        cat_and_sku = _extract_primary_sku_and_category(doc, act_price)
        if not cat_and_sku:
            continue
        raw_brand_lower = str(doc.get("brand") or "").strip().lower()
        resolved_brand = _resolve_candidate_brand(doc, cat_and_sku[1])
        # 线报源常见缺失结构化 brand 字段但 clean_title 含知名品牌，故仅明确标记“无品牌”或正式源完全无品牌时跳过
        if raw_brand_lower in _INVALID_BRAND_LABELS or (src_type == SOURCE_TYPE_OFFICIAL and not resolved_brand):
            skipped_low_price_or_nonstd_cnt += 1
            continue
        by_cat[cat_and_sku[0]].append((doc, cat_and_sku[1], act_price))

    # 严格按每个类别历史出现比价的次数升序排序（防止某一类一直被重复比价）
    sorted_cats = sorted(
        by_cat.items(),
        key=lambda kv: (cat_eval_counts.get(kv[0], 0), global_cat_eval_counts.get(kv[0], 0), -len(kv[1])),
    )
    top_preview = ", ".join(f"{k}({len(v)}款/已比{cat_eval_counts.get(k, 0)}次)" for k, v in sorted_cats[:12])
    target_desc = "全部" if max_categories <= 0 else str(max_categories)

    preranked_by_cat: Dict[str, Tuple[str, List[Dict[str, Any]]]] = {}
    prefetched_prices: Optional[Dict[Tuple[str, str], Optional[float]]] = None
    if sorted_cats:
        batch_scan_limit = min(len(sorted_cats), max_categories * 2) if max_categories > 0 else len(sorted_cats)
        verify_items: List[Tuple[str, str, str, float]] = []
        for cat_name, raw_items in sorted_cats[:batch_scan_limit]:
            top_unit, ranked = _rank_category_candidates(raw_items)
            preranked_by_cat[cat_name] = (top_unit, ranked)
            if ranked:
                doc0 = ranked[0]["doc"]
                plat0 = normalize_platform(doc0.get("platform") or "pdd")
                pid0 = str(doc0.get("product_id") or doc0.get("goods_id") or "").strip()
                gsign0 = str(doc0.get("goods_sign") or "").strip()
                if pid0:
                    fb_p0 = (
                        _num(doc0.get("official_reference_price") or ranked[0]["db_activity_price"], 0.0)
                        if src_type == SOURCE_TYPE_DEAL_TIP
                        else ranked[0]["db_activity_price"]
                    )
                    verify_items.append((plat0, pid0, gsign0, fb_p0))
        if verify_items:
            prefetched_prices = _batch_verify_live_activity_prices(verify_items)

    candidates: List[Dict[str, Any]] = []
    for cat_name, raw_items in sorted_cats:
        if max_categories > 0 and len(candidates) >= max_categories:
            break
        picked = _pick_verified_candidate_from_category(
            cat_name,
            raw_items,
            source_type=src_type,
            prefetched_prices=prefetched_prices,
            ranked_override=preranked_by_cat.get(cat_name),
        )
        if picked is not None:
            candidates.append(picked)

    logger.info(
        f"📊 [候选商品选拔][{src_label}/{hours_window}h] 时效内商品={len(raw_docs)} | 已比价跳过={skipped_evaluated_cnt} | "
        f"佣金不足¥{MIN_CANDIDATE_COMMISSION_AMOUNT:g}跳过={skipped_low_commission_cnt} | "
        f"低于¥{MIN_CANDIDATE_ACTIVITY_PRICE:g}/无品牌/非标随机跳过={skipped_low_price_or_nonstd_cnt} | "
        f"可选类别={len(sorted_cats)} -> 本轮入选={len(candidates)}/{target_desc} | 轮转优先类别=[{top_preview}]"
    )
    return candidates


def interleave_candidates_one_to_one(
    official_candidates: List[Dict[str, Any]],
    deal_candidates: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """将正式官方候选与线报候选按 1:1 交替编排。"""
    out: List[Dict[str, Any]] = []
    max_len = max(len(official_candidates), len(deal_candidates))
    for i in range(max_len):
        if i < len(official_candidates):
            out.append(official_candidates[i])
        if i < len(deal_candidates):
            out.append(deal_candidates[i])
    return out


# ==============================================================================
# 大模型第 1 步（单商品比价资格判断 + 搜索关键字生成）
# ==============================================================================
def _validate_step1_eligibility_response(parsed: Any) -> Tuple[bool, str, Dict[str, Any]]:
    if not isinstance(parsed, dict):
        return False, f"返回结构不是JSON对象(dict)，实际为 {type(parsed).__name__}", {}

    is_elig = parsed.get("is_eligible")
    if not isinstance(is_elig, bool):
        return False, "缺少布尔字段 is_eligible", {}

    main_kw = str(parsed.get("search_keyword") or "").strip()
    backup_kw = str(parsed.get("backup_search_keyword") or "").strip()
    reason = str(parsed.get("reason") or "").strip()

    if is_elig and not main_kw:
        return False, "is_eligible=true 时 search_keyword 不能为空", {}
    if not is_elig:
        main_kw, backup_kw = "", ""
    elif not backup_kw:
        backup_kw = main_kw

    return True, "ok", {
        "is_eligible": is_elig,
        "search_keyword": main_kw,
        "backup_search_keyword": backup_kw,
        "reason": reason,
    }


def evaluate_candidate_eligibility_and_keywords(
    candidate: Dict[str, Any],
) -> Tuple[bool, str, str, str, Dict[str, Any]]:
    """【大模型第 1 次调用】：判断当前单个候选商品是否有资格进行闲鱼比价，并生成主/备搜索关键字。"""
    prompt_template = read_file_to_str(KEYWORD_PROMPT_PATH)
    payload: Dict[str, Any] = {
        "category_name": candidate.get("category_name"),
        "source_type": candidate.get("source_type"),
        "platform": candidate.get("platform"),
        "product_id": candidate.get("product_id"),
        "name": candidate.get("name"),
        "brand": candidate.get("brand"),
        "activity_price": candidate.get("activity_price"),
        "decision_keywords": candidate.get("decision_keywords_summary"),
        "pricing_basis": candidate.get("pricing_basis") or {},
    }
    if candidate.get("outer_name") and candidate.get("outer_name") != candidate.get("name"):
        payload["outer_name"] = candidate.get("outer_name")
    if candidate.get("original_price"):
        payload["original_price"] = candidate.get("original_price")
    if candidate.get("deal_price_logic"):
        payload["deal_price_logic"] = candidate.get("deal_price_logic")
    if candidate.get("deal_highlight_text"):
        payload["card_highlight"] = candidate.get("deal_highlight_text")

    base_prompt = (
        f"{prompt_template}\n"
        f"<candidate_product_input>\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n</candidate_product_input>"
    )
    ok, clean_dict, meta, last_err = _call_llm_json(
        base_prompt=base_prompt,
        validator_fn=_validate_step1_eligibility_response,
        step_label=f"步骤1/AI资格审查({candidate.get('category_name')})",
        id_hint_msg="请严格按要求输出包含布尔字段 `is_eligible`、`search_keyword`、`backup_search_keyword`、`reason` 的合法 JSON 对象！",
    )
    if not ok:
        fail_reason = f"AI资格审查校验失败: {last_err}"
        meta["llm_failed"] = True
        meta["parsed_json"] = {"is_eligible": False, "reason": fail_reason}
        return False, "", "", fail_reason, meta

    is_elig = bool(clean_dict["is_eligible"])
    main_kw = clean_dict["search_keyword"]
    backup_kw = clean_dict["backup_search_keyword"]
    reason = clean_dict["reason"]
    if is_elig:
        logger.info(
            f"🎯 [步骤1/AI资格通过] 分类=【{candidate.get('category_name')}】 | [{str(candidate.get('platform')).upper()}:{candidate.get('product_id')}] | "
            f"价格=¥{candidate.get('activity_price')} | 搜索词=【{main_kw}】(备用=【{backup_kw}】) | 模型={meta.get('model_used')} | 理由={reason}"
        )
    else:
        logger.info(
            f"⏭️ [步骤1/AI判定无资格跳过] 分类=【{candidate.get('category_name')}】 | [{str(candidate.get('platform')).upper()}:{candidate.get('product_id')}] | "
            f"模型={meta.get('model_used')} | 原因={reason} | 标题={str(candidate.get('name') or '')[:36]}"
        )
    return is_elig, main_kw, backup_kw, reason, meta


# ==============================================================================
# 大模型第 2 步（搜索概览可比性初筛） & 第 3 步（详情终审与最终性价比比例判定）
# ==============================================================================
def _prepare_coarse_items_for_llm(
    raw_items: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Set[str]]:
    coarse_items_for_llm: List[Dict[str, Any]] = []
    raw_card_map: Dict[str, Dict[str, Any]] = {}
    valid_coarse_ids: Set[str] = set()
    for x in raw_items:
        iid = str(x.get("item_id") or "").strip()
        if not iid or iid in valid_coarse_ids:
            continue
        valid_coarse_ids.add(iid)
        raw_card_map[iid] = x
        coarse_items_for_llm.append({
            "item_id": iid,
            "title": x.get("title"),
            "display_price": x.get("price"),
            "want_cnt": x.get("want_cnt"),
            "is_free_shipping": x.get("is_free_shipping"),
            "area": x.get("area"),
        })
    return coarse_items_for_llm, raw_card_map, valid_coarse_ids


def _validate_step2_coarse_filter_response(
    parsed: Any,
    valid_xianyu_ids: Set[str],
) -> Tuple[bool, str, Dict[str, Any]]:
    if not isinstance(parsed, dict):
        return False, f"返回结构不是JSON对象(dict)，实际为 {type(parsed).__name__}", {}

    has_cand = parsed.get("has_comparable_candidates")
    if not isinstance(has_cand, bool):
        return False, "缺少布尔字段 has_comparable_candidates", {}

    raw_ids = parsed.get("comparable_item_ids")
    if not isinstance(raw_ids, list):
        return False, "comparable_item_ids 必须是列表(list)", {}

    clean_ids: List[str] = []
    invalid_ids: List[str] = []
    for x in raw_ids:
        sid = str(x or "").strip()
        if not sid:
            continue
        if sid in valid_xianyu_ids:
            if sid not in clean_ids:
                clean_ids.append(sid)
        else:
            invalid_ids.append(sid)

    if invalid_ids:
        return False, f"comparable_item_ids 中包含不在本次搜索结果列表中的非法ID: {invalid_ids}", {}
    if has_cand and not clean_ids:
        return False, "has_comparable_candidates=true 时 comparable_item_ids 不能为空列表", {}
    if not has_cand:
        clean_ids = []

    return True, "ok", {**parsed, "has_comparable_candidates": bool(clean_ids), "comparable_item_ids": clean_ids}


def _filter_comparable_xianyu_items_by_llm(
    my_candidate_for_llm: Dict[str, Any],
    coarse_items_for_llm: List[Dict[str, Any]],
    valid_xianyu_ids: Set[str],
) -> Tuple[List[str], Dict[str, Any], str]:
    """【大模型第 2 次调用】：筛选真正具有可比性的闲鱼商品 ID 列表并按预估性价比排序。"""
    prompt_template = read_file_to_str(COARSE_FILTER_PROMPT_PATH)
    payload = {
        "current_date": datetime.datetime.now(_CN_TZ).strftime("%Y-%m-%d"),
        "my_candidate_product": my_candidate_for_llm,
        "xianyu_search_items": coarse_items_for_llm,
    }
    base_prompt = (
        f"{prompt_template}\n"
        f"<coarse_filter_input>\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n</coarse_filter_input>"
    )

    ok, clean_dict, llm_meta, last_err = _call_llm_json(
        base_prompt=base_prompt,
        validator_fn=lambda p: _validate_step2_coarse_filter_response(p, valid_xianyu_ids),
        step_label="步骤2/AI同款初筛",
        id_hint_msg=f"请务必确保 `comparable_item_ids` 中的每个 ID 均严格取自给定的闲鱼列表 ID 集合：{sorted(valid_xianyu_ids)}，并严格输出合法 JSON！",
    )
    if not ok:
        llm_meta["llm_failed"] = True
        return [], llm_meta, f"AI同款初筛校验失败: {last_err}"

    comp_ids = clean_dict.get("comparable_item_ids") or []
    filter_reason = str(clean_dict.get("filter_reason") or "").strip()
    logger.info(
        f"🔎 [步骤2/AI同款初筛完成] 模型={llm_meta.get('model_used')} | 尝试={llm_meta.get('attempt_used')}/{LLM_MAX_ATTEMPTS} | "
        f"耗时={llm_meta.get('elapsed_seconds', 0):.1f}s | 初筛可比数={len(comp_ids)}/{len(coarse_items_for_llm)} | "
        f"IDs={comp_ids} | 理由={filter_reason}"
    )
    return comp_ids, llm_meta, filter_reason


def _validate_llm_comparison_response(
    parsed: Any,
    valid_xianyu_ids: Set[str],
) -> Tuple[bool, str, Dict[str, Any]]:
    """校验第 3 次大模型输出的最终性价比比例与胜负结果。"""
    if not isinstance(parsed, dict):
        return False, f"返回结构不是JSON对象(dict)，实际为 {type(parsed).__name__}", {}

    has_comp = parsed.get("has_comparable_item")
    if not isinstance(has_comp, bool):
        return False, "缺少布尔字段 has_comparable_item", {}

    llm_winner = str(parsed.get("llm_winner") or "").strip()
    valid_winners = {"my_product", "xianyu_product", "tie", "no_comparable"}
    if llm_winner not in valid_winners:
        return False, f"llm_winner='{llm_winner}' 非法，必须为 {valid_winners} 之一", {}

    out = dict(parsed)
    if has_comp:
        if llm_winner == "no_comparable":
            return False, "has_comparable_item=true 时 llm_winner 不能为 no_comparable", {}
        best_id = str(parsed.get("best_xianyu_item_id") or "").strip()
        if not best_id:
            return False, "has_comparable_item=true 时 best_xianyu_item_id 不能为空", {}
        if best_id not in valid_xianyu_ids:
            return False, f"best_xianyu_item_id='{best_id}' 不在已提供详情的闲鱼ID集合 {sorted(valid_xianyu_ids)} 中", {}
        best_price = _num(parsed.get("best_xianyu_price"), 0.0)
        if best_price <= 0:
            return False, f"best_xianyu_price={parsed.get('best_xianyu_price')} 必须大于 0", {}

        matched_u = str(parsed.get("matched_unit") or "").strip()
        my_qty = _num(parsed.get("my_unit_quantity"), 0.0)
        my_cp = _num(parsed.get("my_unit_cost_performance"), 0.0)
        xy_qty = _num(parsed.get("xianyu_unit_quantity"), 0.0)
        xy_cp = _num(parsed.get("xianyu_unit_cost_performance"), 0.0)
        cp_ratio = _num(parsed.get("cost_performance_ratio"), 0.0)

        if cp_ratio <= 0 and my_cp > 0 and xy_cp > 0:
            cp_ratio = round(my_cp / xy_cp, 4)

        if cp_ratio <= 0:
            return False, "has_comparable_item=true 时必须给出大于 0 的 cost_performance_ratio（以及 my_unit_cost_performance / xianyu_unit_cost_performance）", {}

        if my_cp > 0 and xy_cp > 0:
            expected_ratio = my_cp / xy_cp
            if abs(cp_ratio - expected_ratio) / expected_ratio > 0.15:
                return (
                    False,
                    f"cost_performance_ratio={cp_ratio} 与 my_unit_cost_performance/xianyu_unit_cost_performance={expected_ratio:.4f} 偏差过大，请重新核对算式",
                    {},
                )

        if llm_winner == "my_product" and cp_ratio < 1.0:
            return False, f"llm_winner='my_product' 与 cost_performance_ratio={cp_ratio} (<1.0) 矛盾", {}
        if llm_winner == "xianyu_product" and cp_ratio > 1.0:
            return False, f"llm_winner='xianyu_product' 与 cost_performance_ratio={cp_ratio} (>1.0) 矛盾", {}
        if llm_winner == "tie" and abs(cp_ratio - 1.0) > 0.05:
            return False, f"llm_winner='tie' 与 cost_performance_ratio={cp_ratio} 偏离 1.0 过大", {}

        out["matched_unit"] = matched_u
        out["my_unit_quantity"] = round(my_qty, 4) if my_qty > 0 else 0.0
        out["my_unit_cost_performance"] = round(my_cp, 6) if my_cp > 0 else 0.0
        out["xianyu_unit_quantity"] = round(xy_qty, 4) if xy_qty > 0 else 0.0
        out["xianyu_unit_cost_performance"] = round(xy_cp, 6) if xy_cp > 0 else 0.0
        out["cost_performance_ratio"] = round(cp_ratio, 4)
    else:
        out["llm_winner"] = "no_comparable"
        out["best_xianyu_item_id"] = ""
        out["comparable_item_ids"] = []
        out["matched_unit"] = ""
        out["cost_performance_ratio"] = None

    return True, "ok", out


# ==============================================================================
# 闲鱼商品表（xianyu_items）Schema v2 标准入库、详情优先保护与 7 天详情缓存复用
# ==============================================================================
SNAPSHOT_MAX_ITEMS = 30
SNAPSHOT_MIN_INTERVAL_SEC = 3600


def _should_append_snapshot(
    prev_snap: Optional[Dict[str, Any]],
    new_snap: Dict[str, Any],
    min_interval_sec: int = SNAPSHOT_MIN_INTERVAL_SEC,
) -> bool:
    """判断本次观测是否需要追加快照：首条、搜索升级详情、间隔>=1h 或关键数值变化才追加。"""
    if not isinstance(prev_snap, dict):
        return True
    prev_src = prev_snap.get("source")
    new_src = new_snap.get("source")
    if prev_src == "search" and new_src == "detail":
        return True

    prev_at = _parse_deal_time_utc(prev_snap.get("at"), default_tz=datetime.timezone.utc)
    new_at = new_snap.get("at")
    if prev_at is None or not isinstance(new_at, datetime.datetime):
        return True
    if (new_at - prev_at).total_seconds() >= float(min_interval_sec):
        return True

    tracked_keys = ("price", "want_cnt")
    if new_src == "detail":
        tracked_keys = ("price", "want_cnt", "browse_cnt", "collect_cnt", "quantity")
    return any(prev_snap.get(k) != new_snap.get(k) for k in tracked_keys)


def _save_xianyu_search_items(
    items_col: Optional[Any],
    raw_items: List[Dict[str, Any]],
    search_keyword: str = "",
) -> int:
    """将搜索返回的闲鱼商品概览按唯一标识 item_id 入库（Schema v2：详情优先保护 + 智能去重有界快照）。"""
    if items_col is None or not raw_items:
        return 0

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fallback_kw = str(search_keyword or "").strip()

    dedup_cards: Dict[str, Dict[str, Any]] = {}
    for item in raw_items:
        clean_card = normalize_search_card(item, search_keyword=fallback_kw)
        if clean_card is not None and clean_card["item_id"] not in dedup_cards:
            dedup_cards[clean_card["item_id"]] = clean_card

    if not dedup_cards:
        return 0

    existing_map: Dict[str, Dict[str, Any]] = {}
    try:
        cursor = items_col.find(
            {"item_id": {"$in": list(dedup_cards.keys())}},
            {"_id": 0, "item_id": 1, "has_detail": 1, "publish_at_source": 1, "snapshots": {"$slice": -1}},
        )
        for doc in cursor or []:
            if isinstance(doc, dict) and doc.get("item_id"):
                existing_map[str(doc["item_id"]).strip()] = doc
    except Exception as exc:
        logger.warning(f"⚠️ [闲鱼商品表/预查询已有状态异常] count={len(dedup_cards)} | 异常={exc}")

    ops: List[UpdateOne] = []
    for iid, clean_card in dedup_cards.items():
        existing = existing_map.get(iid)
        snaps = (existing or {}).get("snapshots") or []
        prev_snap = snaps[-1] if isinstance(snaps, list) and snaps else None
        snap = {
            "at": now_utc,
            "source": "search",
            "price": clean_card["price"],
            "want_cnt": clean_card["want_cnt"],
            "rank": clean_card["search_rank"],
            "keyword": clean_card["search_keyword"],
        }

        if existing is None:
            set_doc: Dict[str, Any] = {
                "schema_version": XIANYU_ITEM_SCHEMA_VERSION,
                "item_id": iid,
                "item_url": clean_card["item_url"],
                "title": clean_card["title"],
                "price": clean_card["price"],
                "original_price": clean_card["original_price"],
                "is_free_shipping": clean_card["is_free_shipping"],
                "has_video": clean_card["is_video"],
                "is_ad": clean_card["is_ad"],
                "is_fish_shop": clean_card["is_fish_shop"],
                "coin_discount": clean_card["coin_discount"],
                "search_card": clean_card,
                "metrics": {
                    "want_cnt": clean_card["want_cnt"],
                    "browse_cnt": None,
                    "collect_cnt": None,
                    "quantity": None,
                    "want_rate": None,
                },
                "search_updated_at": now_utc,
                "updated_at": now_utc,
            }
            if clean_card["publish_at"] is not None:
                set_doc["publish_at"] = clean_card["publish_at"]
                set_doc["publish_at_source"] = "search"
            update_doc: Dict[str, Any] = {
                "$set": set_doc,
                "$setOnInsert": {
                    "first_seen_at": now_utc,
                    "has_detail": False,
                    "transport_fee": None,
                    "has_multi_sku": None,
                    "seller_id": None,
                    "detail_updated_at": None,
                },
            }
        elif not existing.get("has_detail"):
            set_doc = {
                "schema_version": XIANYU_ITEM_SCHEMA_VERSION,
                "item_id": iid,
                "item_url": clean_card["item_url"],
                "title": clean_card["title"],
                "price": clean_card["price"],
                "original_price": clean_card["original_price"],
                "is_free_shipping": clean_card["is_free_shipping"],
                "has_video": clean_card["is_video"],
                "is_ad": clean_card["is_ad"],
                "is_fish_shop": clean_card["is_fish_shop"],
                "coin_discount": clean_card["coin_discount"],
                "search_card": clean_card,
                "metrics.want_cnt": clean_card["want_cnt"],
                "search_updated_at": now_utc,
                "updated_at": now_utc,
            }
            if existing.get("publish_at_source") != "detail" and clean_card["publish_at"] is not None:
                set_doc["publish_at"] = clean_card["publish_at"]
                set_doc["publish_at_source"] = "search"
            update_doc = {"$set": set_doc}
        else:
            # 详情优先保护：已采集完整详情的商品仅刷新搜索卡位与推广标记，绝不覆盖详情态主字段与 metrics
            set_doc = {
                "schema_version": XIANYU_ITEM_SCHEMA_VERSION,
                "search_card": clean_card,
                "is_ad": clean_card["is_ad"],
                "is_fish_shop": clean_card["is_fish_shop"],
                "coin_discount": clean_card["coin_discount"],
                "search_updated_at": now_utc,
                "updated_at": now_utc,
            }
            if existing.get("publish_at_source") != "detail" and clean_card["publish_at"] is not None:
                set_doc["publish_at"] = clean_card["publish_at"]
                set_doc["publish_at_source"] = "search"
            update_doc = {"$set": set_doc}

        if _should_append_snapshot(prev_snap, snap):
            update_doc["$push"] = {
                "snapshots": {"$each": [snap], "$slice": -SNAPSHOT_MAX_ITEMS},
            }

        ops.append(UpdateOne({"item_id": iid}, update_doc, upsert=(existing is None)))

    try:
        items_col.bulk_write(ops, ordered=False)
        return len(ops)
    except Exception as exc:
        logger.warning(f"⚠️ [闲鱼商品表/搜索概览入库异常] count={len(ops)} | 异常={exc}")
        return 0


def _load_cached_xianyu_details(
    items_col: Optional[Any],
    item_ids: List[str],
    cache_days: int = XIANYU_DETAIL_CACHE_DAYS,
) -> Dict[str, Dict[str, Any]]:
    """查询 xianyu_items 表复用有效期内（默认 7 天）已有的完整详情。"""
    if items_col is None or not item_ids or cache_days <= 0:
        return {}

    clean_ids = list(dict.fromkeys(str(x).strip() for x in item_ids if str(x).strip()))
    if not clean_ids:
        return {}

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_utc = now_utc - datetime.timedelta(days=float(cache_days))
    cached_by_id: Dict[str, Dict[str, Any]] = {}

    try:
        cursor = items_col.find({"item_id": {"$in": clean_ids}, "has_detail": True})
        for doc in cursor or []:
            if not isinstance(doc, dict):
                continue
            iid = str(doc.get("item_id") or "").strip()
            if not iid:
                continue
            det_utc = _parse_deal_time_utc(doc.get("detail_updated_at"), default_tz=datetime.timezone.utc)
            if det_utc is None or det_utc < cutoff_utc:
                continue
            det = doc.get("detail")
            if not isinstance(det, dict) or not det.get("ok"):
                continue
            det_copy = dict(det)
            det_copy["ok"] = True
            det_copy["item_id"] = iid
            det_copy["_from_db_cache"] = True
            det_copy["_detail_updated_at"] = det_utc
            cached_by_id[iid] = det_copy
    except Exception as exc:
        logger.warning(f"⚠️ [闲鱼商品表/读取7天缓存详情异常] IDs={clean_ids} | 异常={exc}")
        return {}

    return cached_by_id


def _save_xianyu_item_details(
    items_col: Optional[Any],
    details_by_id: Dict[str, Dict[str, Any]],
) -> int:
    """将成功拉取的闲鱼商品详情写入 xianyu_items 表（Schema v2，权威覆盖详情域并智能追加有界快照）。"""
    if items_col is None or not details_by_id:
        return 0

    valid_details: Dict[str, Dict[str, Any]] = {}
    for raw_id, det in details_by_id.items():
        if not isinstance(det, dict) or not det.get("ok"):
            continue
        payload = dict(det)
        if not payload.get("item_id"):
            payload["item_id"] = str(raw_id or "").strip()
        clean_det = normalize_item_detail(payload)
        if clean_det is not None:
            valid_details[clean_det["item_id"]] = clean_det

    if not valid_details:
        return 0

    existing_map: Dict[str, Dict[str, Any]] = {}
    try:
        cursor = items_col.find(
            {"item_id": {"$in": list(valid_details.keys())}},
            {"_id": 0, "item_id": 1, "snapshots": {"$slice": -1}},
        )
        for doc in cursor or []:
            if isinstance(doc, dict) and doc.get("item_id"):
                existing_map[str(doc["item_id"]).strip()] = doc
    except Exception as exc:
        logger.warning(f"⚠️ [闲鱼商品表/预查询快照异常] count={len(valid_details)} | 异常={exc}")

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    ops: List[UpdateOne] = []

    for iid, clean_det in valid_details.items():
        want_cnt = clean_det["want_cnt"]
        browse_cnt = clean_det["browse_cnt"]
        want_rate = (
            round(want_cnt / browse_cnt, 4)
            if (want_cnt is not None and browse_cnt is not None and browse_cnt > 0)
            else None
        )
        seller_id = clean_det["seller"]["seller_id"] or None

        set_doc: Dict[str, Any] = {
            "schema_version": XIANYU_ITEM_SCHEMA_VERSION,
            "item_id": iid,
            "item_url": clean_det["item_url"],
            "title": clean_det["title"],
            "price": clean_det["price"],
            "original_price": clean_det["original_price"],
            "transport_fee": clean_det["transport_fee"],
            "is_free_shipping": clean_det["is_free_shipping"],
            "has_multi_sku": clean_det["has_multi_sku"],
            "has_video": clean_det["has_video"],
            "has_detail": True,
            "metrics": {
                "want_cnt": want_cnt,
                "browse_cnt": browse_cnt,
                "collect_cnt": clean_det["collect_cnt"],
                "quantity": clean_det["quantity"],
                "want_rate": want_rate,
            },
            "seller_id": seller_id,
            "detail": clean_det,
            "detail_updated_at": now_utc,
            "updated_at": now_utc,
        }
        if clean_det["publish_at"] is not None:
            set_doc["publish_at"] = clean_det["publish_at"]
            set_doc["publish_at_source"] = "detail"
        shot_file = str(clean_det.get("screenshot_file") or "").strip()
        if shot_file:
            set_doc["screenshot_file"] = shot_file

        existing = existing_map.get(iid)
        snaps = (existing or {}).get("snapshots") or []
        prev_snap = snaps[-1] if isinstance(snaps, list) and snaps else None
        snap = {
            "at": now_utc,
            "source": "detail",
            "price": clean_det["price"],
            "want_cnt": want_cnt,
            "browse_cnt": browse_cnt,
            "collect_cnt": clean_det["collect_cnt"],
            "quantity": clean_det["quantity"],
        }

        update_doc: Dict[str, Any] = {
            "$set": set_doc,
            "$setOnInsert": {
                "first_seen_at": now_utc,
                "search_updated_at": None,
                "is_ad": None,
                "is_fish_shop": None,
                "coin_discount": None,
            },
        }
        if _should_append_snapshot(prev_snap, snap):
            update_doc["$push"] = {
                "snapshots": {"$each": [snap], "$slice": -SNAPSHOT_MAX_ITEMS},
            }

        ops.append(UpdateOne({"item_id": iid}, update_doc, upsert=True))

    if not ops:
        return 0

    try:
        items_col.bulk_write(ops, ordered=False)
        return len(ops)
    except Exception as exc:
        logger.warning(f"⚠️ [闲鱼商品表/商品详情入库异常] count={len(ops)} | 异常={exc}")
        return 0


# ==============================================================================
# 单商品完整闭环执行（步骤1资格与关键字 -> 搜索 -> 步骤2初筛 -> 前2详情 -> 步骤3终审）
# ==============================================================================
def _prepare_candidate_step1(candidate: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """执行候选商品第 1 步资格审查与搜索词生成；若不具备资格或网关失败则返回提前终止记录。"""
    cand = dict(candidate)
    if str(cand.get("search_keyword") or "").strip():
        return cand, None

    is_elig, main_kw, backup_kw, elig_reason, step1_meta = evaluate_candidate_eligibility_and_keywords(cand)
    cand["search_keyword"] = main_kw
    cand["backup_search_keyword"] = backup_kw
    cand["selection_reason"] = elig_reason
    cand["llm_keyword_output"] = step1_meta
    if is_elig:
        return cand, None

    step1_llm_failed = bool(step1_meta.get("llm_failed"))
    early_record = _build_final_record(
        candidate=cand,
        used_keyword="",
        search_res={"ok": True},
        coarse_items_for_llm=[],
        step2_comparable_ids=[],
        step2_llm_meta={},
        xianyu_items_for_llm=[],
        llm_data={
            "has_comparable_item": False,
            "comparable_item_ids": [],
            "best_xianyu_item_id": "",
            "llm_winner": "llm_error" if step1_llm_failed else "ineligible",
            "llm_reason": elig_reason if step1_llm_failed else f"[不具备比价资格] {elig_reason}",
        },
        llm_call_meta={},
        browser_aborted=False,
        debug_browser=False,
        ineligible=not step1_llm_failed,
        llm_aborted=step1_llm_failed,
    )
    return cand, early_record


def _collect_xianyu_evidence_for_candidate(
    candidate: Dict[str, Any],
    search_user_data_dir: str = SEARCH_USER_DATA_DIR,
    guest_user_data_dir: str = GUEST_USER_DATA_DIR,
    max_search_items: int = MAX_XIANYU_SEARCH_ITEMS,
    max_detail_checks: int = MAX_DETAIL_CHECKS_PER_CATEGORY,
    debug_browser: bool = False,
    items_col: Optional[Any] = None,
    detail_cache_days: int = XIANYU_DETAIL_CACHE_DAYS,
    browser_pool: Optional[XianyuRoundBrowserPool] = None,
    screenshot_dir: Optional[str] = DEFAULT_SCREENSHOT_DIR,
    prepared_step1: Optional[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = None,
    before_live_h5: Optional[Callable[[int], None]] = None,
    after_live_h5: Optional[Callable[[int], None]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """执行第 1~2 步及详情采集；直接终止返回 `(record, None)`，待第 3 步终审则返回 `(None, step3_ctx)`。"""
    cand, early_rec = prepared_step1 if prepared_step1 is not None else _prepare_candidate_step1(candidate)
    if early_rec is not None:
        early_rec["xianyu_audit_trail"]["browser_mode"] = "headless" if not debug_browser else "headed"
        return early_rec, None

    cat_name = str(cand.get("category_name") or "").strip()
    kw = str(cand["search_keyword"]).strip()
    backup_kw = str(cand.get("backup_search_keyword") or "").strip()

    my_candidate_for_llm: Dict[str, Any] = {
        "product_id": cand["product_id"],
        "platform": cand["platform"],
        "category_name": cat_name,
        "name": cand["name"],
        "brand": cand["brand"],
        "decision_keywords": cand.get("decision_keywords_summary") or "",
        "activity_price": cand["activity_price"],
        "pre_cleaned_reference": {
            "note": "预清洗规格仅供参考，可能存在解析误差，请以原始标题与价格说明核实的真实数量为准",
            "pricing_basis": cand.get("pricing_basis") or {},
            "unit_quantities": cand.get("unit_quantities") or {},
            "unit_cost_performance": cand.get("unit_cost_performance") or {},
        },
    }
    if cand.get("outer_name") and cand.get("outer_name") != cand.get("name"):
        my_candidate_for_llm["outer_name"] = cand["outer_name"]
    if cand.get("deal_price_logic"):
        my_candidate_for_llm["deal_price_logic"] = cand["deal_price_logic"]
    if cand.get("deal_highlight_text"):
        my_candidate_for_llm["card_highlight"] = cand["deal_highlight_text"]

    # Step 2 仅按标题与品牌做同款初筛，不参与单价算式核算，剔除 pre_cleaned_reference 减少干扰与上下文体积
    my_candidate_for_step2 = {k: v for k, v in my_candidate_for_llm.items() if k != "pre_cleaned_reference"}
    pool_kw = {"browser_pool": browser_pool} if browser_pool is not None else {}

    def _run_search(target_kw: str, label: str) -> Dict[str, Any]:
        res = search_xianyu_items(
            keyword=target_kw,
            max_items=max_search_items,
            user_data_dir=search_user_data_dir,
            debug=debug_browser,
            **pool_kw,
        )
        if not res.get("ok"):
            logger.error(
                f"❌ [步骤2/{label}失败] 分类=【{cat_name}】 | 搜索词=【{target_kw}】 | "
                f"错误码={res.get('error_code')} | 目录={res.get('user_data_dir')} | 原因={res.get('message')}"
            )
        elif res.get("items"):
            _save_xianyu_search_items(items_col, res.get("items") or [], search_keyword=target_kw)
        return res

    def _build_search_aborted_record(failed_kw: str, failed_res: Dict[str, Any]) -> Dict[str, Any]:
        err_msg = f"[闲鱼搜索异常:{failed_res.get('error_code') or 'UNKNOWN'}] {failed_res.get('message') or '未知检索异常'}"
        return _build_final_record(
            candidate=cand,
            used_keyword=failed_kw,
            search_res=failed_res,
            coarse_items_for_llm=[],
            step2_comparable_ids=[],
            step2_llm_meta={},
            xianyu_items_for_llm=[],
            llm_data={},
            llm_call_meta={},
            fallback_error=err_msg,
            browser_aborted=True,
            debug_browser=debug_browser,
        )

    logger.info(
        f"🔍 [步骤2/闲鱼小号搜索] 分类=【{cat_name}】 | 标品=【{cand['name'][:32]}】 | "
        f"我方价=¥{cand['activity_price']} | 搜索词=【{kw}】"
    )
    search_res = _run_search(kw, "闲鱼小号搜索")
    if not search_res.get("ok"):
        return _build_search_aborted_record(kw, search_res), None

    raw_items = search_res.get("items") or []
    used_backup = False

    # 主搜索结果过少（<6条）时用备用词扩召回一次
    if len(raw_items) < 6 and backup_kw and backup_kw != kw:
        used_backup = True
        logger.info(f"🔄 [步骤2/搜索词扩召回] 分类=【{cat_name}】 | 主词【{kw}】仅返回 {len(raw_items)} 条，切换备用词【{backup_kw}】重搜...")
        retry_res = _run_search(backup_kw, "备用词搜索")
        if not retry_res.get("ok"):
            return _build_search_aborted_record(backup_kw, retry_res), None
        if len(retry_res.get("items") or []) > len(raw_items):
            search_res, raw_items, kw = retry_res, retry_res.get("items") or [], backup_kw

    if not raw_items:
        logger.info(f"⚪ [步骤2/闲鱼搜索无结果] 分类=【{cat_name}】 | 搜索词=【{kw}】 | 闲鱼返回 0 条商品")
        return _build_final_record(
            candidate=cand,
            used_keyword=kw,
            search_res=search_res,
            coarse_items_for_llm=[],
            step2_comparable_ids=[],
            step2_llm_meta={},
            xianyu_items_for_llm=[],
            llm_data={},
            llm_call_meta={},
            fallback_error="闲鱼搜索正常返回 0 条商品",
            browser_aborted=False,
            debug_browser=debug_browser,
        ), None

    # 第 2 次大模型调用：从概览选出真正可比的同款商品 ID
    coarse_items_for_llm, raw_card_map, valid_coarse_ids = _prepare_coarse_items_for_llm(raw_items)
    step2_comp_ids, step2_llm_meta, step2_reason = _filter_comparable_xianyu_items_by_llm(
        my_candidate_for_step2, coarse_items_for_llm, valid_coarse_ids
    )

    if not step2_comp_ids and not step2_llm_meta.get("llm_failed") and not used_backup and backup_kw and backup_kw != kw:
        logger.info(f"🔄 [步骤2/初筛0同款触发备用词重搜] 分类=【{cat_name}】 | 主词【{kw}】初筛同款为0，切换备用词【{backup_kw}】重搜...")
        retry_res = _run_search(backup_kw, "初筛后备用词搜索")
        if not retry_res.get("ok"):
            return _build_search_aborted_record(backup_kw, retry_res), None
        retry_items = retry_res.get("items") or []
        if retry_items:
            search_res, raw_items, kw = retry_res, retry_items, backup_kw
            coarse_items_for_llm, raw_card_map, valid_coarse_ids = _prepare_coarse_items_for_llm(raw_items)
            step2_comp_ids, step2_llm_meta, step2_reason = _filter_comparable_xianyu_items_by_llm(
                my_candidate_for_step2, coarse_items_for_llm, valid_coarse_ids
            )

    if not step2_comp_ids:
        step2_llm_failed = bool(step2_llm_meta.get("llm_failed"))
        logger.info(f"⚪ [步骤2/初筛无同款可比商品] 分类=【{cat_name}】 | 搜索词=【{kw}】 | 原因={step2_reason}")
        return _build_final_record(
            candidate=cand,
            used_keyword=kw,
            search_res=search_res,
            coarse_items_for_llm=coarse_items_for_llm,
            step2_comparable_ids=[],
            step2_llm_meta=step2_llm_meta,
            xianyu_items_for_llm=[],
            llm_data={
                "has_comparable_item": False,
                "comparable_item_ids": [],
                "best_xianyu_item_id": "",
                "llm_winner": "llm_error" if step2_llm_failed else "no_comparable",
                "llm_reason": step2_reason if step2_llm_failed else f"[AI初筛无同款可比商品] {step2_reason}",
            },
            llm_call_meta={},
            browser_aborted=False,
            debug_browser=debug_browser,
            llm_aborted=step2_llm_failed,
        ), None

    # 仅保留前 max_detail_checks（默认前 2 个）可比商品补充详情：7天内库里有详情直接复用，缺失才拉取
    ids_to_fetch = step2_comp_ids[:max_detail_checks] if max_detail_checks > 0 else step2_comp_ids
    cached_details_by_id = _load_cached_xianyu_details(
        items_col=items_col,
        item_ids=ids_to_fetch,
        cache_days=detail_cache_days,
    )
    missing_ids = [iid for iid in ids_to_fetch if iid not in cached_details_by_id]
    detail_cache_hit_count = len(cached_details_by_id)
    detail_live_fetched_count = 0

    if not missing_ids:
        logger.info(
            f"⚡ [步骤3/闲鱼详情库缓存全命中] 分类=【{cat_name}】 | 前 {len(ids_to_fetch)} 款同款在 {detail_cache_days} 天内均有完整详情，"
            f"直接复用数据库详情（0 次 H5 详情页请求）！"
        )
        batch_det_res: Dict[str, Any] = {
            "ok": True,
            "is_offline": False,
            "is_risk_blocked": False,
            "user_data_dir": guest_user_data_dir,
            "details_by_id": dict(cached_details_by_id),
        }
    else:
        if detail_cache_hit_count > 0:
            logger.info(
                f"📦 [步骤3/详情缓存复用+无痕H5按需补拉] 分类=【{cat_name}】 | 保留前 {len(ids_to_fetch)} 款 "
                f"(库内{detail_cache_days}天缓存复用={detail_cache_hit_count}款，仅需补拉={len(missing_ids)}款)..."
            )
        else:
            logger.info(
                f"📦 [步骤3/无痕H5免登录拉取详情] 分类=【{cat_name}】 | AI初筛同款={len(step2_comp_ids)}款 -> "
                f"仅保留前 {len(ids_to_fetch)} 款拉取详情..."
            )
        if callable(before_live_h5):
            before_live_h5(len(missing_ids))
        det_kwargs: Dict[str, Any] = {
            "item_ids": missing_ids,
            "user_data_dir": guest_user_data_dir,
            "debug": debug_browser,
            **pool_kw,
        }
        if screenshot_dir:
            det_kwargs["screenshot_dir"] = screenshot_dir
        batch_det_res = get_xianyu_item_details_batch(**det_kwargs)
        live_details_map = batch_det_res.get("details_by_id") or {}
        detail_live_fetched_count = sum(1 for v in live_details_map.values() if isinstance(v, dict) and v.get("ok"))
        if callable(after_live_h5):
            after_live_h5(max(detail_live_fetched_count, len(live_details_map) or len(missing_ids)))
        if detail_live_fetched_count > 0:
            _save_xianyu_item_details(items_col, live_details_map)

        if not batch_det_res.get("ok") or batch_det_res.get("is_risk_blocked"):
            logger.error(
                f"❌ [步骤3/批量详情会话异常中断] 分类=【{cat_name}】 | 错误码={batch_det_res.get('error_code')} | "
                f"已完成={len(live_details_map)}/{len(missing_ids)} | 原因={batch_det_res.get('message')}"
            )

    details_by_id = {**cached_details_by_id, **(batch_det_res.get("details_by_id") or {})}
    detailed_items_for_llm: List[Dict[str, Any]] = []
    valid_detailed_ids: Set[str] = set()
    detail_failed_count = 0
    first_detail_err_msg = ""
    unfetched_due_to_abort_ids: List[str] = []
    batch_aborted_early = not bool(batch_det_res.get("ok", True))

    for idx, iid in enumerate(ids_to_fetch, 1):
        det = details_by_id.get(iid) or {}
        raw_card = raw_card_map.get(iid) or {}
        if not det.get("ok"):
            detail_failed_count += 1
            item_err_code = det.get("error_code") or batch_det_res.get("error_code") or "UNKNOWN"
            item_err_msg = det.get("message") or batch_det_res.get("message") or "批量会话提前中断未拉取"
            if not first_detail_err_msg:
                first_detail_err_msg = f"[{item_err_code}] {item_err_msg}"
            if not det and batch_aborted_early:
                unfetched_due_to_abort_ids.append(iid)
            else:
                logger.warning(
                    f"⚠️ [步骤3/详情拉取失败剔除] ({idx}/{len(ids_to_fetch)}) 分类=【{cat_name}】 | item_id={iid} | "
                    f"错误码={item_err_code} | 原因={item_err_msg}"
                )
            continue

        sku_list_clean = [
            {"spec_text": s.get("spec_text"), "price": s.get("price"), "quantity": s.get("quantity")}
            for s in (det.get("sku_list") or [])[:30]
        ]
        valid_detailed_ids.add(iid)
        detailed_items_for_llm.append({
            "item_id": iid,
            "title": det.get("title") or raw_card.get("title"),
            "display_price": raw_card.get("price") or det.get("price"),
            "want_cnt": det.get("want_cnt") if det.get("want_cnt") is not None else raw_card.get("want_cnt"),
            "is_free_shipping": det.get("is_free_shipping"),
            "detail_verified_info": {
                "desc": det.get("desc"),
                "detail_price": det.get("price"),
                "original_price": det.get("original_price"),
                "transport_fee": det.get("transport_fee"),
                "is_free_shipping": det.get("is_free_shipping"),
                "has_multi_sku": det.get("has_multi_sku"),
                "min_sku_price": det.get("min_price"),
                "max_sku_price": det.get("max_price"),
                "sku_list": sku_list_clean,
                "cpv_labels": det.get("cpv_labels") or [],
            },
        })
        cached_at = det.get("_detail_updated_at")
        cached_at_str = cached_at.astimezone(_CN_TZ).strftime("%Y-%m-%d %H:%M:%S") if isinstance(cached_at, datetime.datetime) else ""
        src_badge = f"库缓存:{cached_at_str}" if det.get("_from_db_cache") else "H5新拉"
        logger.info(
            f"   ├─ ✅ ({idx}/{len(ids_to_fetch)}) 详情就绪 [XY:{iid}][{src_badge}] | "
            f"详情价=¥{det.get('price')} (区间:¥{det.get('min_price')}~¥{det.get('max_price')}) | "
            f"运费=¥{det.get('transport_fee')}({'包邮' if det.get('is_free_shipping') else '非包邮'}) | "
            f"多规格={det.get('has_multi_sku')}({len(sku_list_clean)}个SKU) | 标题={str(det.get('title') or raw_card.get('title') or '')[:32]}"
        )

    if unfetched_due_to_abort_ids:
        logger.warning(
            f"⚠️ [步骤3/会话熔断跳过剩余详情] 分类=【{cat_name}】 | 其余 {len(unfetched_due_to_abort_ids)} 款因会话提前中止未继续请求: {unfetched_due_to_abort_ids}"
        )

    if not detailed_items_for_llm:
        is_session_abort = not batch_det_res.get("ok", True) or bool(batch_det_res.get("is_risk_blocked"))
        abort_err = (
            f"[闲鱼详情异常:{batch_det_res.get('error_code') or 'DETAIL_ALL_FAILED'}] "
            f"{batch_det_res.get('message') or first_detail_err_msg or '同款候选拉取详情全部失败'}"
        )
        return _build_final_record(
            candidate=cand,
            used_keyword=kw,
            search_res=search_res,
            coarse_items_for_llm=coarse_items_for_llm,
            step2_comparable_ids=step2_comp_ids,
            step2_llm_meta=step2_llm_meta,
            xianyu_items_for_llm=[],
            llm_data={
                "has_comparable_item": False,
                "comparable_item_ids": [],
                "best_xianyu_item_id": "",
                "llm_winner": "no_comparable",
                "llm_reason": abort_err,
            },
            llm_call_meta={},
            fallback_error=abort_err,
            batch_det_res=batch_det_res,
            detail_failed_count=detail_failed_count,
            detail_cache_hit_count=detail_cache_hit_count,
            detail_live_fetched_count=detail_live_fetched_count,
            browser_aborted=is_session_abort,
            debug_browser=debug_browser,
        ), None

    return None, {
        "cand": cand,
        "cat_name": cat_name,
        "kw": kw,
        "search_res": search_res,
        "coarse_items_for_llm": coarse_items_for_llm,
        "step2_comp_ids": step2_comp_ids,
        "step2_llm_meta": step2_llm_meta,
        "my_candidate_for_llm": my_candidate_for_llm,
        "detailed_items_for_llm": detailed_items_for_llm,
        "valid_detailed_ids": valid_detailed_ids,
        "batch_det_res": batch_det_res,
        "detail_failed_count": detail_failed_count,
        "detail_cache_hit_count": detail_cache_hit_count,
        "detail_live_fetched_count": detail_live_fetched_count,
        "debug_browser": debug_browser,
        "details_by_id": details_by_id,
    }


def _finalize_step3_comparison(step3_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """【大模型第 3 次调用】：结合完整详情校准双方真实规格，生成最终性价比比较与入库记录。"""
    prompt_template = read_file_to_str(COMPARISON_PROMPT_PATH)
    cat_name = step3_ctx["cat_name"]
    valid_detailed_ids = step3_ctx["valid_detailed_ids"]
    comparison_payload = {
        "current_date": datetime.datetime.now(_CN_TZ).strftime("%Y-%m-%d"),
        "my_candidate_product": step3_ctx["my_candidate_for_llm"],
        "xianyu_detailed_items": step3_ctx["detailed_items_for_llm"],
    }
    base_prompt = (
        f"{prompt_template}\n"
        f"<comparison_input>\n{json.dumps(comparison_payload, ensure_ascii=False, indent=2)}\n</comparison_input>"
    )

    ok, validated_llm_data, llm_call_meta, last_error_msg = _call_llm_json(
        base_prompt=base_prompt,
        validator_fn=lambda p: _validate_llm_comparison_response(p, valid_detailed_ids),
        step_label=f"步骤3/AI终审比价({cat_name})",
        id_hint_msg=f"请务必确保 `best_xianyu_item_id` 严格取自给定详情列表 ID 集合：{sorted(valid_detailed_ids)}，且 `cost_performance_ratio` 与 `llm_winner` 自洽，严格输出合法 JSON！",
    )
    if ok:
        logger.info(
            f"🤖 [步骤3/AI终审比价完成] 分类=【{cat_name}】 | 模型={llm_call_meta.get('model_used')} | "
            f"尝试={llm_call_meta.get('attempt_used')}/{LLM_MAX_ATTEMPTS} | 耗时={llm_call_meta.get('elapsed_seconds', 0):.1f}s | "
            f"最佳闲鱼ID={validated_llm_data.get('best_xianyu_item_id')} | 含邮总价=¥{validated_llm_data.get('best_xianyu_price')} | "
            f"比值={validated_llm_data.get('cost_performance_ratio')} | 胜负={validated_llm_data.get('llm_winner')}"
        )

    return _build_final_record(
        candidate=step3_ctx["cand"],
        used_keyword=step3_ctx["kw"],
        search_res=step3_ctx["search_res"],
        coarse_items_for_llm=step3_ctx["coarse_items_for_llm"],
        step2_comparable_ids=step3_ctx["step2_comp_ids"],
        step2_llm_meta=step3_ctx["step2_llm_meta"],
        xianyu_items_for_llm=step3_ctx["detailed_items_for_llm"],
        llm_data=validated_llm_data,
        llm_call_meta=llm_call_meta,
        fallback_error="" if ok else last_error_msg,
        batch_det_res=step3_ctx["batch_det_res"],
        detail_failed_count=step3_ctx["detail_failed_count"],
        detail_cache_hit_count=step3_ctx["detail_cache_hit_count"],
        detail_live_fetched_count=step3_ctx["detail_live_fetched_count"],
        browser_aborted=False,
        debug_browser=step3_ctx["debug_browser"],
        llm_aborted=not ok,
        details_by_id=step3_ctx["details_by_id"],
    )


def compare_candidate_with_xianyu(
    candidate: Dict[str, Any],
    search_user_data_dir: str = SEARCH_USER_DATA_DIR,
    guest_user_data_dir: str = GUEST_USER_DATA_DIR,
    max_search_items: int = MAX_XIANYU_SEARCH_ITEMS,
    max_detail_checks: int = MAX_DETAIL_CHECKS_PER_CATEGORY,
    debug_browser: bool = False,
    items_col: Optional[Any] = None,
    detail_cache_days: int = XIANYU_DETAIL_CACHE_DAYS,
    browser_pool: Optional[XianyuRoundBrowserPool] = None,
    screenshot_dir: Optional[str] = DEFAULT_SCREENSHOT_DIR,
) -> Dict[str, Any]:
    """对单个候选商品跑完：资格审查与搜词 -> 闲鱼搜索 -> 同款初筛 -> 前2款详情补齐 -> 大模型终审比价。"""
    early_rec, step3_ctx = _collect_xianyu_evidence_for_candidate(
        candidate=candidate,
        search_user_data_dir=search_user_data_dir,
        guest_user_data_dir=guest_user_data_dir,
        max_search_items=max_search_items,
        max_detail_checks=max_detail_checks,
        debug_browser=debug_browser,
        items_col=items_col,
        detail_cache_days=detail_cache_days,
        browser_pool=browser_pool,
        screenshot_dir=screenshot_dir,
    )
    if early_rec is not None:
        return early_rec
    assert step3_ctx is not None
    return _finalize_step3_comparison(step3_ctx)


_DEFAULT_COMPARE_CANDIDATE_WITH_XIANYU = compare_candidate_with_xianyu


def _build_final_record(
    candidate: Dict[str, Any],
    used_keyword: str,
    search_res: Dict[str, Any],
    coarse_items_for_llm: List[Dict[str, Any]],
    step2_comparable_ids: List[str],
    step2_llm_meta: Dict[str, Any],
    xianyu_items_for_llm: List[Dict[str, Any]],
    llm_data: Dict[str, Any],
    llm_call_meta: Dict[str, Any],
    fallback_error: str = "",
    batch_det_res: Optional[Dict[str, Any]] = None,
    detail_failed_count: int = 0,
    detail_cache_hit_count: int = 0,
    detail_live_fetched_count: int = 0,
    browser_aborted: bool = False,
    debug_browser: bool = False,
    ineligible: bool = False,
    llm_aborted: bool = False,
    details_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """直接以第 3 次大模型最终判定的性价比比例与胜负结果构建入库文档（避免受预清洗误差干扰）。"""
    has_comp = bool(llm_data.get("has_comparable_item"))
    best_xy_id = str(llm_data.get("best_xianyu_item_id") or "").strip()
    best_xy_price = round(_num(llm_data.get("best_xianyu_price"), 0.0), 2)
    default_winner = "llm_error" if llm_aborted else ("ineligible" if ineligible else "no_comparable")
    llm_winner = str(llm_data.get("llm_winner") or default_winner).strip()
    llm_reason = str(llm_data.get("llm_reason") or fallback_error or "未找到可比商品").strip()

    matched_u = str(llm_data.get("matched_unit") or "").strip() or None
    my_u_qty = _num(llm_data.get("my_unit_quantity"), 0.0)
    my_u_cp = _num(llm_data.get("my_unit_cost_performance"), 0.0)
    xy_u_qty = _num(llm_data.get("xianyu_unit_quantity"), 0.0)
    xy_u_cp = _num(llm_data.get("xianyu_unit_cost_performance"), 0.0)
    raw_ratio = _num(llm_data.get("cost_performance_ratio"), 0.0)

    my_qty_map: Dict[str, float] = dict(candidate.get("unit_quantities") or {})
    my_cp_map: Dict[str, float] = dict(candidate.get("unit_cost_performance") or {})
    xy_qty_clean: Dict[str, float] = {}
    xy_cp_clean: Dict[str, float] = {}

    if has_comp and matched_u:
        if my_u_qty > 0:
            my_qty_map = {matched_u: round(my_u_qty, 4)}
        if my_u_cp > 0:
            my_cp_map = {matched_u: round(my_u_cp, 6)}
        elif my_u_qty > 0 and _num(candidate.get("activity_price"), 0.0) > 0:
            my_cp_map = {matched_u: round(my_u_qty / float(candidate["activity_price"]), 6)}

        if xy_u_qty > 0:
            xy_qty_clean[matched_u] = round(xy_u_qty, 4)
        if xy_u_cp > 0:
            xy_cp_clean[matched_u] = round(xy_u_cp, 6)
        elif xy_u_qty > 0 and best_xy_price > 0:
            xy_cp_clean[matched_u] = round(xy_u_qty / best_xy_price, 6)

    if browser_aborted:
        comparison_basis = "browser_error"
        final_winner = "browser_error"
        cp_ratio = None
        matched_u = None
    elif llm_aborted:
        comparison_basis = "llm_error"
        final_winner = "llm_error"
        cp_ratio = None
        matched_u = None
    elif ineligible:
        comparison_basis = "ineligible"
        final_winner = "ineligible"
        cp_ratio = None
        matched_u = None
    elif has_comp:
        comparison_basis = "llm_final_judgment"
        final_winner = llm_winner
        cp_ratio = round(raw_ratio, 4) if raw_ratio > 0 else None
    else:
        comparison_basis = "no_comparable"
        final_winner = "no_comparable"
        cp_ratio = None
        matched_u = None

    is_my_better = final_winner == "my_product"
    raw_xy_card = next((x for x in xianyu_items_for_llm if x.get("item_id") == best_xy_id), {})
    best_det_info = raw_xy_card.get("detail_verified_info") if isinstance(raw_xy_card.get("detail_verified_info"), dict) else {}
    best_raw_det = (
        (details_by_id or {}).get(best_xy_id)
        or ((batch_det_res or {}).get("details_by_id") or {}).get(best_xy_id)
        or {}
    )
    if not isinstance(best_raw_det, dict):
        best_raw_det = {}
    best_images = [
        str(u).strip()
        for u in (best_raw_det.get("images") or [])
        if isinstance(u, str) and str(u).strip()
    ][:5]

    best_xianyu_product = {
        "item_id": best_xy_id,
        "item_url": f"https://www.goofish.com/item?id={best_xy_id}" if best_xy_id else "",
        "title": str(raw_xy_card.get("title") or ""),
        "display_price": raw_xy_card.get("display_price"),
        "comparable_price": best_xy_price,
        "transport_fee": best_det_info.get("transport_fee"),
        "is_free_shipping": best_det_info.get("is_free_shipping", raw_xy_card.get("is_free_shipping")),
        "has_multi_sku": best_det_info.get("has_multi_sku"),
        "sku_list": best_det_info.get("sku_list") or [],
        "desc": best_det_info.get("desc") or "",
        "spec_description": str(llm_data.get("best_xianyu_spec") or ""),
        "want_cnt": raw_xy_card.get("want_cnt"),
        "screenshot_file": str(best_raw_det.get("screenshot_file") or ""),
        "images": best_images,
        "unit_quantities": xy_qty_clean,
        "unit_cost_performance": xy_cp_clean,
    }

    comparison_result = {
        "has_comparable_item": has_comp,
        "comparison_basis": comparison_basis,
        "matched_unit": matched_u,
        "cost_performance_ratio": cp_ratio,
        "my_unit_quantities": my_qty_map,
        "my_unit_cost_performance": my_cp_map,
        "xianyu_unit_quantities": xy_qty_clean,
        "xianyu_unit_cost_performance": xy_cp_clean,
        "llm_winner": llm_winner,
        "final_winner": final_winner,
        "is_my_product_better": is_my_better,
        "llm_reason": llm_reason,
        "model_used": llm_call_meta.get("model_used"),
        "attempt_used": llm_call_meta.get("attempt_used"),
    }

    src_type = _normalize_source_type(candidate.get("source_type"))
    now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    step3_parsed_json = llm_call_meta.get("parsed_json") if llm_call_meta else None
    return {
        "source_type": src_type,
        "platform": candidate["platform"],
        "product_id": candidate["product_id"],
        "channel_type": candidate.get("channel_type"),
        "category_name": candidate["category_name"],
        "name": candidate["name"],
        "activity_price": candidate["activity_price"],
        "evaluated_at": now_s,
        "updated_at": now_s,
        "comparison_basis": comparison_basis,
        "cost_performance_ratio": cp_ratio,
        "llm_winner": llm_winner,
        "final_winner": final_winner,
        "is_my_product_better": is_my_better,
        "candidate_product": candidate,
        "best_xianyu_product": best_xianyu_product,
        "comparison_result": comparison_result,
        "llm_raw_output": {
            "step1_selection_llm": candidate.get("llm_keyword_output") or {},
            "step2_coarse_filter_llm": step2_llm_meta,
            "step3_comparison_llm": {
                "model_used": llm_call_meta.get("model_used"),
                "attempt_used": llm_call_meta.get("attempt_used"),
                "trace_id": llm_call_meta.get("trace_id"),
                "elapsed_seconds": llm_call_meta.get("elapsed_seconds"),
                "parsed_json": step3_parsed_json,
                "raw_text": llm_call_meta.get("raw_text") or "",
            },
        },
        "xianyu_audit_trail": {
            "browser_mode": "headless" if not debug_browser else "headed",
            "browser_aborted": bool(browser_aborted),
            "llm_aborted": bool(llm_aborted),
            "ineligible": bool(ineligible),
            "is_risk_blocked": bool(search_res.get("is_risk_blocked") or (batch_det_res or {}).get("is_risk_blocked")),
            "is_account_offline": bool(
                search_res.get("error_code") == "ACCOUNT_OFFLINE"
                or (search_res.get("is_offline") and not search_res.get("is_risk_blocked"))
            ),
            "search_keyword": used_keyword,
            "search_ok": bool(search_res.get("ok", True)),
            "search_error_code": str(search_res.get("error_code") or ""),
            "search_error_message": str(search_res.get("message") or "") if not search_res.get("ok", True) else "",
            "raw_search_count": len(coarse_items_for_llm),
            "step2_comparable_item_ids": step2_comparable_ids,
            "batch_detail_ok": bool((batch_det_res or {}).get("ok", True)),
            "batch_detail_error_code": str((batch_det_res or {}).get("error_code") or ""),
            "step3_detail_fetched_count": len(xianyu_items_for_llm),
            "step3_detail_cache_hit_count": int(detail_cache_hit_count),
            "step3_detail_live_fetched_count": int(detail_live_fetched_count),
            "step3_detail_failed_count": int(detail_failed_count),
            "comparable_item_ids": llm_data.get("comparable_item_ids") or [],
            "xianyu_coarse_items": coarse_items_for_llm,
            "xianyu_items_fed_to_llm": xianyu_items_for_llm,
        },
    }


# ==============================================================================
# 日志报表输出与数据库索引初始化
# ==============================================================================
def _build_verdict_summary(record: Dict[str, Any]) -> Tuple[str, str, str]:
    cr = record.get("comparison_result") or {}
    bxy = record.get("best_xianyu_product") or {}
    audit = record.get("xianyu_audit_trail") or {}
    final_winner = str(record.get("final_winner") or "no_comparable")
    matched_u = cr.get("matched_unit")
    cp_ratio = cr.get("cost_performance_ratio")
    my_qty_map = cr.get("my_unit_quantities") or {}
    my_cp_map = cr.get("my_unit_cost_performance") or {}
    xy_qty_map = cr.get("xianyu_unit_quantities") or {}
    xy_cp_map = cr.get("xianyu_unit_cost_performance") or {}

    if audit.get("browser_aborted") or final_winner == "browser_error":
        return (
            "🚨 检索异常",
            "ERR",
            f"闲鱼浏览器检索异常中断：{cr.get('llm_reason') or '请搜索上方 ❌ 错误日志定位原因'}",
        )

    if audit.get("llm_aborted") or final_winner == "llm_error":
        return (
            "⚠️ AI异常跳过",
            "ERR",
            f"大模型网关调用或校验异常中断（暂不落库，保留重试）：{cr.get('llm_reason') or '-'}",
        )

    if audit.get("ineligible") or final_winner == "ineligible":
        return "⏭️ 无资格跳过", "-", str(cr.get("llm_reason") or "AI判定不具备闲鱼同款比价资格")

    if not cr.get("has_comparable_item") or final_winner == "no_comparable":
        return "⚪ 无可比款", "N/A", str(cr.get("llm_reason") or "闲鱼未找到具备可比性的同款商品")

    ratio_str = f"{cp_ratio:.2f}x ({matched_u})" if (cp_ratio is not None and matched_u) else (f"{cp_ratio:.2f}x" if cp_ratio is not None else "AI判定")
    if cp_ratio is not None and matched_u:
        my_u_cp = _fmt_num_clean(my_cp_map.get(matched_u, 0.0))
        xy_u_cp = _fmt_num_clean(xy_cp_map.get(matched_u, 0.0))
        my_u_qty = _fmt_num_clean(my_qty_map.get(matched_u, 0.0))
        xy_u_qty = _fmt_num_clean(xy_qty_map.get(matched_u, 0.0))
        if final_winner == "my_product":
            pct = (cp_ratio - 1.0) * 100.0
            return (
                "🏆 我方胜出",
                ratio_str,
                f"按[{matched_u}]对齐：我方 ¥{record['activity_price']:.2f} 买 {my_u_qty}{matched_u}({my_u_cp}{matched_u}/元) vs "
                f"闲鱼含邮 ¥{bxy.get('comparable_price', 0):.2f} 买 {xy_u_qty}{matched_u}({xy_u_cp}{matched_u}/元) -> 我方为闲鱼的 {cp_ratio:.2f} 倍(+{pct:.1f}%)",
            )
        if final_winner == "xianyu_product":
            pct = (1.0 - cp_ratio) * 100.0
            return (
                "🏳️ 闲鱼更优",
                ratio_str,
                f"按[{matched_u}]对齐：我方 ¥{record['activity_price']:.2f} 买 {my_u_qty}{matched_u}({my_u_cp}{matched_u}/元) vs "
                f"闲鱼含邮 ¥{bxy.get('comparable_price', 0):.2f} 买 {xy_u_qty}{matched_u}({xy_u_cp}{matched_u}/元) -> 我方为闲鱼的 {cp_ratio:.2f} 倍(-{pct:.1f}%)",
            )
        return "🤝 双方持平", ratio_str, f"按[{matched_u}]对齐，双方性价比持平 (比值 {cp_ratio:.2f}x)"

    if final_winner == "my_product":
        return "🏆 我方胜出", ratio_str, str(cr.get("llm_reason") or "AI终审判定我方性价比更高")
    if final_winner == "xianyu_product":
        return "🏳️ 闲鱼更优", ratio_str, str(cr.get("llm_reason") or "AI终审判定闲鱼性价比更高")
    return "🤝 双方持平", ratio_str, str(cr.get("llm_reason") or "AI终审判定双方性价比持平")


def _format_single_comparison_card(idx: int, total: int, record: Dict[str, Any]) -> str:
    cand = record.get("candidate_product") or {}
    bxy = record.get("best_xianyu_product") or {}
    cr = record.get("comparison_result") or {}
    audit = record.get("xianyu_audit_trail") or {}
    src_type = _normalize_source_type(record.get("source_type") or cand.get("source_type"))
    src_lbl = _source_label(src_type)

    badge, ratio_str, quant_explain = _build_verdict_summary(record)
    focus_u = cr.get("matched_unit") or cand.get("primary_unit")

    my_plat_id = f"{str(record['platform']).upper()}:{record['product_id']}"
    my_price = f"¥{record['activity_price']:.2f}"
    my_qty = _fmt_qty_human(cr.get("my_unit_quantities") or cand.get("unit_quantities") or {}, focus_u)
    my_cp = _fmt_cp_human(cr.get("my_unit_cost_performance") or cand.get("unit_cost_performance") or {}, focus_u)
    my_desc = f"【规格属性: {cand.get('decision_keywords_summary') or '默认规格'}】 标题: {record['name']}"

    if cr.get("has_comparable_item") and bxy.get("item_id"):
        xy_plat_id = f"XY :{bxy['item_id']}"
        xy_price = f"¥{_num(bxy.get('comparable_price'), 0.0):.2f}"
        xy_qty = _fmt_qty_human(bxy.get("unit_quantities") or {}, focus_u)
        xy_cp = _fmt_cp_human(cr.get("xianyu_unit_cost_performance") or {}, focus_u)
        xy_spec = str(bxy.get("spec_description") or "").strip()
        tfee = bxy.get("transport_fee")
        fee_tag = f"运费¥{tfee}" if tfee is not None else ("包邮" if bxy.get("is_free_shipping") else "运费见详情")
        xy_desc = f"【提取规格({fee_tag}): {xy_spec or '见标题'}】 标题: {bxy.get('title') or ''}"
    elif audit.get("browser_aborted"):
        xy_plat_id, xy_price, xy_qty, xy_cp = "XY :检索异常中断", "-", "-", "-"
        xy_desc = cr.get("llm_reason") or "闲鱼无头浏览器检索异常中断"
    elif audit.get("llm_aborted"):
        xy_plat_id, xy_price, xy_qty, xy_cp = "XY :AI异常中断", "-", "-", "-"
        xy_desc = cr.get("llm_reason") or "大模型调用或输出校验异常中断，保留下轮重试"
    elif audit.get("ineligible"):
        xy_plat_id, xy_price, xy_qty, xy_cp = "XY :未发起检索", "-", "-", "-"
        xy_desc = cr.get("llm_reason") or "AI判定当前商品不具备比价资格，未消耗闲鱼配额"
    else:
        xy_plat_id, xy_price, xy_qty, xy_cp = "XY :无可比商品", "-", "-", "-"
        xy_desc = cr.get("llm_reason") or "未在闲鱼搜索结果中找到具备可比性的同款商品"

    det_ok = audit.get("step3_detail_fetched_count", 0)
    det_cache = audit.get("step3_detail_cache_hit_count", 0)
    det_fail = audit.get("step3_detail_failed_count", 0)
    cache_tag = f"[缓存复用{det_cache}]" if det_cache > 0 else ""
    det_stat_str = (
        f"详情{det_ok}款{cache_tag}"
        if det_fail == 0
        else f"详情{det_ok}款{cache_tag}(失败{det_fail}款)"
    )

    border_eq = "=" * 140
    border_dash = "-" * 140
    header_line = (
        f"🏁 【单品比价结论 #{idx}/{total}】[{src_lbl}] "
        f"分类: 【{record['category_name']}】(库内{cand.get('category_item_count', '-')}款)  |  "
        f"结论: {badge}  |  性价比比值(我方/闲鱼): {ratio_str}  |  "
        f"闲鱼搜索: \"{audit.get('search_keyword', '')}\"(初搜{audit.get('raw_search_count', 0)}->"
        f"AI初筛{len(audit.get('step2_comparable_item_ids') or [])}->{det_stat_str})"
    )
    col_header = (
        f"{_pad_col('对比角色', 10)} | {_pad_col('平台与商品编号', 19)} | {_pad_col('含邮总价', 10)} | "
        f"{_pad_col('核定规格数量', 18)} | {_pad_col('单位性价比 (每1元可得)', 26)} | 核心规格与商品标题描述"
    )
    my_row = (
        f"{_pad_col(f'[{src_lbl}]', 10)} | {_pad_col(my_plat_id, 19)} | {_pad_col(my_price, 10)} | "
        f"{_pad_col(my_qty, 18)} | {_pad_col(my_cp, 26)} | {my_desc}"
    )
    xy_row = (
        f"{_pad_col('[闲鱼最优]', 10)} | {_pad_col(xy_plat_id, 19)} | {_pad_col(xy_price, 10)} | "
        f"{_pad_col(xy_qty, 18)} | {_pad_col(xy_cp, 26)} | {xy_desc}"
    )

    lines = ["", border_eq, header_line, border_dash, col_header, border_dash, my_row, xy_row, border_dash]
    if src_type == SOURCE_TYPE_DEAL_TIP and cand.get("deal_price_logic"):
        lines.append(f"💡 线报优惠方案 : {cand['deal_price_logic']}")
    lines.extend([
        f"⚖️  胜负关键点 : {quant_explain}",
        f"📝 AI详细理由 : {cr.get('llm_reason') or '-'}",
        border_eq,
    ])
    return "\n".join(lines)


def _format_batch_summary_report(batch_id: str, elapsed: float, records: List[Dict[str, Any]]) -> str:
    def _count_group(sub_recs: List[Dict[str, Any]]) -> Tuple[int, int, int, int, int, int]:
        w = sum(1 for r in sub_recs if r.get("final_winner") == "my_product")
        l = sum(1 for r in sub_recs if r.get("final_winner") == "xianyu_product")
        t = sum(1 for r in sub_recs if r.get("final_winner") == "tie")
        inel = sum(1 for r in sub_recs if r.get("final_winner") == "ineligible")
        e = sum(
            1
            for r in sub_recs
            if (r.get("xianyu_audit_trail") or {}).get("browser_aborted")
            or (r.get("xianyu_audit_trail") or {}).get("llm_aborted")
        )
        n = sum(
            1
            for r in sub_recs
            if r.get("final_winner") not in ("my_product", "xianyu_product", "tie", "ineligible")
            and not (r.get("xianyu_audit_trail") or {}).get("browser_aborted")
            and not (r.get("xianyu_audit_trail") or {}).get("llm_aborted")
        )
        return w, l, t, n, inel, e

    win_cnt, lose_cnt, tie_cnt, none_cnt, inel_cnt, err_cnt = _count_group(records)
    off_recs = [r for r in records if _normalize_source_type(r.get("source_type")) == SOURCE_TYPE_OFFICIAL]
    deal_recs = [r for r in records if _normalize_source_type(r.get("source_type")) == SOURCE_TYPE_DEAL_TIP]
    ow, ol, ot, on, oin, oe = _count_group(off_recs)
    dw, dl, dt_, dn, din, de = _count_group(deal_recs)

    search_err_cnt = sum(1 for r in records if not (r.get("xianyu_audit_trail") or {}).get("search_ok", True))
    risk_block_cnt = sum(1 for r in records if (r.get("xianyu_audit_trail") or {}).get("is_risk_blocked"))
    batch_abort_cnt = sum(1 for r in records if not (r.get("xianyu_audit_trail") or {}).get("batch_detail_ok", True))
    item_det_fail_cnt = sum(int((r.get("xianyu_audit_trail") or {}).get("step3_detail_failed_count") or 0) for r in records)
    item_det_ok_cnt = sum(int((r.get("xianyu_audit_trail") or {}).get("step3_detail_fetched_count") or 0) for r in records)
    item_det_cache_cnt = sum(int((r.get("xianyu_audit_trail") or {}).get("step3_detail_cache_hit_count") or 0) for r in records)
    item_det_live_cnt = sum(int((r.get("xianyu_audit_trail") or {}).get("step3_detail_live_fetched_count") or 0) for r in records)

    if search_err_cnt == 0 and risk_block_cnt == 0 and batch_abort_cnt == 0:
        health_status = (
            f"✅ 浏览器检索健康 (初搜失败=0 | 风控滑块=0 | 会话中断=0 | "
            f"详情成功={item_det_ok_cnt}个[7天缓存复用={item_det_cache_cnt}/无痕H5新拉={item_det_live_cnt}], 单品未捕获={item_det_fail_cnt}个)"
        )
    else:
        health_status = (
            f"🚨 检测到浏览器检索异常！(初搜失败={search_err_cnt} | 风控滑块={risk_block_cnt} | "
            f"批量详情中断={batch_abort_cnt} | 详情成功={item_det_ok_cnt}个[缓存复用={item_det_cache_cnt}/无痕H5新拉={item_det_live_cnt}], 失败={item_det_fail_cnt}个)"
        )

    eq_line = "=" * 144
    dash_line = "-" * 144
    lines = [
        "",
        eq_line,
        (
            f"📊 【闲鱼比价探测 · 本轮全局总结报告】 "
            f"批次: {batch_id}  |  总耗时: {elapsed:.1f}s  |  处理总计: {len(records)} 个  |  "
            f"🏆 我方胜出: {win_cnt}  |  🏳️ 闲鱼更优: {lose_cnt}  |  🤝 持平: {tie_cnt}  |  "
            f"⚪ 无可比: {none_cnt}  |  ⏭️ 无资格跳过: {inel_cnt}  |  🚨 检索异常: {err_cnt}"
        ),
        (
            f"📌 分源统计: "
            f"【正式官价】{len(off_recs)} (🏆胜{ow}/🏳️负{ol}/🤝平{ot}/⚪无{on}/⏭️跳{oin}/🚨异{oe})   ||   "
            f"【线报爆料】{len(deal_recs)} (🏆胜{dw}/🏳️负{dl}/🤝平{dt_}/⚪无{dn}/⏭️跳{din}/🚨异{de})"
        ),
        f"🌐 浏览器检索健康度: {health_status}",
        eq_line,
        (
            f"{_pad_col('序号', 4)} | {_pad_col('来源/分类(库内)', 18)} | {_pad_col('胜负结论', 13)} | "
            f"{_pad_col('比值(我/闲)', 14)} | {_pad_col('我方价格', 9)} | {_pad_col('闲鱼含邮价', 10)} | "
            f"{_pad_col('我方性价比(每1元)', 22)} | {_pad_col('闲鱼性价比(每1元)', 22)} | 胜负核心摘要"
        ),
        dash_line,
    ]

    for idx, r in enumerate(records, 1):
        cand = r.get("candidate_product") or {}
        bxy = r.get("best_xianyu_product") or {}
        cr = r.get("comparison_result") or {}
        badge, ratio_str, quant_explain = _build_verdict_summary(r)
        focus_u = cr.get("matched_unit") or cand.get("primary_unit")
        short_tag = "[报]" if _normalize_source_type(r.get("source_type")) == SOURCE_TYPE_DEAL_TIP else "[官]"

        cat_col = f"{short_tag}{r['category_name']}({cand.get('category_item_count', '-')})"
        my_p_col = f"¥{r['activity_price']:.2f}"
        xy_p_col = f"¥{_num(bxy.get('comparable_price'), 0.0):.2f}" if cr.get("has_comparable_item") else "-"
        my_cp_col = _fmt_cp_human(cr.get("my_unit_cost_performance") or cand.get("unit_cost_performance") or {}, focus_u)
        xy_cp_col = _fmt_cp_human(cr.get("xianyu_unit_cost_performance") or {}, focus_u) if cr.get("has_comparable_item") else "-"

        lines.append(
            f"{_pad_col(f'#{idx}', 4)} | {_pad_col(cat_col, 18)} | {_pad_col(badge, 13)} | "
            f"{_pad_col(ratio_str, 14)} | {_pad_col(my_p_col, 9)} | {_pad_col(xy_p_col, 10)} | "
            f"{_pad_col(my_cp_col, 22)} | {_pad_col(xy_cp_col, 22)} | {quant_explain}"
        )

    lines.append(eq_line)
    return "\n".join(lines)


def _ensure_eval_indexes(eval_col: Any) -> None:
    eval_col.create_index(
        [("platform", 1), ("product_id", 1), ("source_type", 1)],
        unique=True,
        background=True,
    )
    eval_col.create_index(
        [("source_type", 1), ("is_my_product_better", -1), ("cost_performance_ratio", -1), ("evaluated_at", -1)],
        background=True,
    )
    eval_col.create_index(
        [("is_my_product_better", -1), ("cost_performance_ratio", -1), ("evaluated_at", -1)],
        background=True,
    )
    eval_col.create_index(
        [("is_my_product_better", -1), ("candidate_product.commission_amount", -1), ("evaluated_at", -1)],
        background=True,
    )


def _ensure_xianyu_items_indexes(items_col: Any) -> None:
    if items_col is None:
        return
    items_col.create_index([("item_id", 1)], unique=True, background=True)
    items_col.create_index([("has_detail", 1), ("detail_updated_at", -1)], background=True)
    items_col.create_index([("publish_at", -1)], background=True)
    items_col.create_index([("seller_id", 1)], background=True)
    items_col.create_index([("updated_at", -1)], background=True)


def _cleanup_old_screenshots(
    screenshot_dir: Optional[str],
    max_age_days: int = 30,
    max_files: int = 2000,
) -> int:
    """有界清理过期的闲鱼 H5 截图，避免运行盘无界膨胀。"""
    clean_dir = str(screenshot_dir or "").strip()
    if not clean_dir or not os.path.isdir(clean_dir):
        return 0
    removed = 0
    try:
        entries = []
        with os.scandir(clean_dir) as it:
            for entry in it:
                if entry.is_file() and entry.name.lower().endswith(".jpg") and not entry.name.startswith("."):
                    try:
                        entries.append((entry.path, entry.stat().st_mtime))
                    except OSError:
                        continue
        cutoff = time.time() - max(1, int(max_age_days)) * 86400
        survivors: List[Tuple[str, float]] = []
        for path_str, mtime in entries:
            if mtime < cutoff:
                try:
                    os.unlink(path_str)
                    removed += 1
                except OSError:
                    pass
            else:
                survivors.append((path_str, mtime))
        if max_files > 0 and len(survivors) > max_files:
            survivors.sort(key=lambda item: item[1])
            for path_str, _ in survivors[: len(survivors) - max_files]:
                try:
                    os.unlink(path_str)
                    removed += 1
                except OSError:
                    pass
    except Exception as exc:
        logger.warning(f"⚠️ [闲鱼截图目录清理异常] dir={clean_dir} | 异常={exc}")
    return removed


# ==============================================================================
# 主流程：选出本轮候选商品（1:1交替） -> 逐商品一气呵成跑完全流程
# ==============================================================================
def run_discovery_cycle(
    hours_window: int = SCAN_HOURS_WINDOW,
    deal_hours_window: int = DEAL_SCAN_HOURS_WINDOW,
    enable_official: bool = ENABLE_OFFICIAL,
    enable_deal_tip: bool = ENABLE_DEAL_TIP,
    max_categories: int = MAX_CATEGORIES_PER_ROUND,
    max_search_items: int = MAX_XIANYU_SEARCH_ITEMS,
    max_detail_checks: int = MAX_DETAIL_CHECKS_PER_CATEGORY,
    detail_cache_days: int = XIANYU_DETAIL_CACHE_DAYS,
    search_user_data_dir: str = SEARCH_USER_DATA_DIR,
    guest_user_data_dir: str = GUEST_USER_DATA_DIR,
    debug_browser: bool = DEBUG_BROWSER,
    max_consecutive_browser_fails: int = MAX_CONSECUTIVE_BROWSER_FAILS,
    max_live_h5_details: Optional[int] = None,
    screenshot_dir: Optional[str] = DEFAULT_SCREENSHOT_DIR,
    h5_pacing_sec: float = H5_MIN_INTERVAL_PER_LIVE_ITEM_SEC,
    step1_max_workers: int = DEFAULT_STEP1_MAX_WORKERS,
    step3_max_workers: int = DEFAULT_STEP3_MAX_WORKERS,
) -> List[Dict[str, Any]]:
    global _LAST_CYCLE_ABORTED_BY_RISK
    _LAST_CYCLE_ABORTED_BY_RISK = False

    if not enable_official and not enable_deal_tip:
        logger.warning("⚠️ [未启用任何商品源] ENABLE_OFFICIAL 与 ENABLE_DEAL_TIP 均为 False，本轮直接退出。")
        return []

    t0 = time.monotonic()
    batch_id = datetime.datetime.now().strftime("disc_%Y%m%d_%H%M%S")
    max_fails = max(1, int(max_consecutive_browser_fails or 2))
    effective_max_live_h5 = (
        int(MAX_LIVE_H5_DETAILS_PER_ROUND)
        if max_live_h5_details is None
        else int(max_live_h5_details)
    )
    eff_h5_pacing_sec = max(0.0, float(h5_pacing_sec or 0.0))
    eff_step1_workers = max(1, int(step1_max_workers or 1))
    eff_step3_workers = max(1, int(step3_max_workers or 1))
    detail_cap_desc = f"前{max_detail_checks}款" if max_detail_checks > 0 else "全部"
    browser_mode_desc = "无头静默(headless)" if not debug_browser else "有头窗口(headed)"
    enabled_desc_parts = []
    if enable_official:
        enabled_desc_parts.append(f"正式官价({hours_window}h)")
    if enable_deal_tip:
        enabled_desc_parts.append(f"线报爆料({deal_hours_window}h)")
    enabled_desc = " + ".join(enabled_desc_parts)

    logger.info(
        f"\n{'=' * 96}\n"
        f"🚀 [闲鱼高性价比商品探测与比价任务/启动] 批次={batch_id} | 启用商品源=[{enabled_desc}] (1:1交替) | "
        f"单源类别上限={max_categories if max_categories > 0 else '全部'} | "
        f"执行模式=(单线程浏览器+Step1/Step3并发[{eff_step1_workers}/{eff_step3_workers}], 补充详情上限={detail_cap_desc}, 详情缓存={detail_cache_days}天) | "
        f"浏览器模式={browser_mode_desc} | 搜索小号=<{search_user_data_dir}> | 详情模式=纯内存无痕H5\n"
        f"{'=' * 96}"
    )

    db = gen_db_object()
    try:
        eval_col = db.get_collection(EVAL_COLLECTION_NAME)
        _ensure_eval_indexes(eval_col)
        items_col = db.get_collection(XIANYU_ITEMS_COLLECTION_NAME)
        _ensure_xianyu_items_indexes(items_col)

        official_candidates = (
            select_round_candidates_for_source(
                db=db,
                hours_window=hours_window,
                max_categories=max_categories,
                source_type=SOURCE_TYPE_OFFICIAL,
            )
            if enable_official
            else []
        )
        deal_candidates = (
            select_round_candidates_for_source(
                db=db,
                hours_window=deal_hours_window,
                max_categories=max_categories,
                source_type=SOURCE_TYPE_DEAL_TIP,
            )
            if enable_deal_tip
            else []
        )
        candidates = interleave_candidates_one_to_one(official_candidates, deal_candidates)
        if not candidates:
            logger.warning("⚠️ [本轮结束] 启用的商品源均无满足时效与价格条件的未比价候选商品。")
            return []

        total_candidates = len(candidates)
        use_pipeline = compare_candidate_with_xianyu is _DEFAULT_COMPARE_CANDIDATE_WITH_XIANYU

        prepared_step1_map: Dict[int, Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = {}
        if use_pipeline and eff_step1_workers > 1:
            need_step1 = [
                (idx, cand)
                for idx, cand in enumerate(candidates, 1)
                if not str(cand.get("search_keyword") or "").strip()
            ]
            if len(need_step1) > 1:
                workers_1 = min(eff_step1_workers, len(need_step1))
                logger.info(
                    f"⚡ [步骤1/并发预审] 正在以 {workers_1} 并发对 {len(need_step1)} 个候选执行独立单品资格与搜索词提取..."
                )
                with ThreadPoolExecutor(max_workers=workers_1) as step1_pool:
                    futs_1 = {
                        idx: step1_pool.submit(_prepare_candidate_step1, dict(cand))
                        for idx, cand in need_step1
                    }
                    for idx, fut in futs_1.items():
                        prepared_step1_map[idx] = fut.result()

        records_by_idx: Dict[int, Dict[str, Any]] = {}
        pending_step3: Dict[int, Future] = {}
        consecutive_fails = 0
        round_live_h5_fetched = 0
        last_live_h5_done_ts = 0.0
        last_live_h5_count = 0

        def _before_live_h5(_need_count: int) -> None:
            if eff_h5_pacing_sec > 0 and last_live_h5_done_ts > 0.0 and last_live_h5_count > 0:
                earliest_next = last_live_h5_done_ts + last_live_h5_count * eff_h5_pacing_sec
                wait_sec = earliest_next - time.monotonic()
                if wait_sec > 0:
                    logger.info(
                        f"⏳ [H5防风控节流] 上轮已实时拉取 {last_live_h5_count} 款，"
                        f"平滑等待 {wait_sec:.1f}s（控制 <= {60.0 / eff_h5_pacing_sec:.2f} 次/分钟）..."
                    )
                    time.sleep(wait_sec)

        def _after_live_h5(done_count: int) -> None:
            nonlocal last_live_h5_done_ts, last_live_h5_count
            last_live_h5_done_ts = time.monotonic()
            last_live_h5_count = max(1, int(done_count))

        def _finalize_and_persist_record(idx: int, rec: Dict[str, Any]) -> Tuple[bool, bool, bool]:
            rec["batch_id"] = batch_id
            rec_src_type = _normalize_source_type(rec.get("source_type"))
            rec["source_type"] = rec_src_type
            records_by_idx[idx] = rec

            audit = rec.get("xianyu_audit_trail") or {}
            src_lbl = _source_label(rec_src_type)
            is_hard_stop = bool(audit.get("is_risk_blocked") or audit.get("is_account_offline"))
            if audit.get("browser_aborted"):
                logger.warning(
                    f"⚠️ [跳过入库][{src_lbl}] 分类=【{rec['category_name']}】 | 商品=[{rec['platform'].upper()}:{rec['product_id']}] "
                    f"因闲鱼浏览器检索异常中断，暂不写入比价记录库，保留后续轮次重试机会"
                )
                logger.info(_format_single_comparison_card(idx, total_candidates, rec))
                return True, False, is_hard_stop
            if audit.get("llm_aborted"):
                logger.warning(
                    f"⚠️ [跳过入库][{src_lbl}] 分类=【{rec['category_name']}】 | 商品=[{rec['platform'].upper()}:{rec['product_id']}] "
                    f"因大模型网关调用或输出校验异常，暂不写入比价记录库，保留后续轮次重试机会"
                )
                logger.info(_format_single_comparison_card(idx, total_candidates, rec))
                return False, True, is_hard_stop

            eval_col.update_one(
                {"platform": rec["platform"], "product_id": rec["product_id"], "source_type": rec_src_type},
                {"$set": rec},
                upsert=True,
            )
            logger.info(_format_single_comparison_card(idx, total_candidates, rec))
            return False, False, is_hard_stop

        def _apply_record_and_check_abort(idx: int, rec: Dict[str, Any]) -> bool:
            """汇总完成记录的 H5 计数、落库日志与熔断状态；若需立即中断本轮返回 True。"""
            global _LAST_CYCLE_ABORTED_BY_RISK
            nonlocal consecutive_fails, round_live_h5_fetched
            round_live_h5_fetched += int(
                (rec.get("xianyu_audit_trail") or {}).get("step3_detail_live_fetched_count") or 0
            )
            is_b_abort, is_l_abort, is_hard_stop = _finalize_and_persist_record(idx, rec)
            if is_b_abort:
                consecutive_fails += 1
                if is_hard_stop or consecutive_fails >= max_fails:
                    _LAST_CYCLE_ABORTED_BY_RISK = True
                    remaining = total_candidates - idx
                    logger.error(
                        f"\n{'!' * 96}\n"
                        f"🛑 [整轮熔断保护已触发] 分类=【{rec['category_name']}】检测到风控/掉线或连续失败({consecutive_fails}次)！\n"
                        f"   └── 已立即停止本轮剩余 {remaining}/{total_candidates} 个候选商品的后续处理，进入静默冷却保护！\n"
                        f"{'!' * 96}"
                    )
                    return True
                return False

            if not is_l_abort:
                consecutive_fails = 0
            if is_hard_stop:
                _LAST_CYCLE_ABORTED_BY_RISK = True
                remaining = total_candidates - idx
                logger.error(
                    f"\n{'!' * 96}\n"
                    f"🛑 [详情风控熔断保护已触发] 分类=【{rec['category_name']}】详情拉取期间检测到闲鱼风控拦截！\n"
                    f"   └── {'立即停止' if is_l_abort else '当前已比价结果已保存，立即停止'}本轮剩余 {remaining}/{total_candidates} 个候选商品处理，进入静默冷却保护！\n"
                    f"{'!' * 96}"
                )
                return True
            return False

        def _drain_step3(wait_all: bool = False) -> None:
            for p_idx in list(pending_step3.keys()):
                fut = pending_step3[p_idx]
                if not wait_all and not fut.done():
                    continue
                pending_step3.pop(p_idx, None)
                try:
                    rec = fut.result()
                except Exception as exc:
                    c_fallback = candidates[p_idx - 1]
                    logger.exception(f"⚠️ [步骤3/并发终审未捕获异常] 分类=【{c_fallback.get('category_name')}】 | 异常={exc}")
                    rec = _build_final_record(
                        candidate=c_fallback,
                        used_keyword=str(c_fallback.get("search_keyword") or ""),
                        search_res={"ok": True},
                        coarse_items_for_llm=[],
                        step2_comparable_ids=[],
                        step2_llm_meta={},
                        xianyu_items_for_llm=[],
                        llm_data={
                            "has_comparable_item": False,
                            "comparable_item_ids": [],
                            "best_xianyu_item_id": "",
                            "llm_winner": "llm_error",
                            "llm_reason": f"步骤3并发终审异常: {exc}",
                        },
                        llm_call_meta={},
                        fallback_error=str(exc),
                        browser_aborted=False,
                        debug_browser=debug_browser,
                        llm_aborted=True,
                    )
                _finalize_and_persist_record(p_idx, rec)

        h5_ctx_limit = max(20, effective_max_live_h5) if effective_max_live_h5 > 0 else 20
        step3_pool: Optional[ThreadPoolExecutor] = (
            ThreadPoolExecutor(max_workers=eff_step3_workers)
            if (use_pipeline and eff_step3_workers > 1)
            else None
        )
        try:
            with XianyuRoundBrowserPool(max_h5_items_per_context=h5_ctx_limit) as browser_pool:
                for idx, cand in enumerate(candidates, 1):
                    _drain_step3(wait_all=False)
                    src_lbl = _source_label(cand.get("source_type"))
                    logger.info(
                        f"\n>>> ▶️ [开始处理第 {idx}/{total_candidates} 个候选商品][{src_lbl}] "
                        f"分类=【{cand['category_name']}】(库内{cand.get('category_item_count', '-')}款) | "
                        f"候选商品=【{cand['name'][:40]}】(¥{cand['activity_price']:.2f})"
                    )

                    if not use_pipeline:
                        rec = compare_candidate_with_xianyu(
                            candidate=cand,
                            search_user_data_dir=search_user_data_dir,
                            guest_user_data_dir=guest_user_data_dir,
                            max_search_items=max_search_items,
                            max_detail_checks=max_detail_checks,
                            debug_browser=debug_browser,
                            items_col=items_col,
                            detail_cache_days=detail_cache_days,
                            browser_pool=browser_pool,
                            screenshot_dir=screenshot_dir,
                        )
                        if _apply_record_and_check_abort(idx, rec):
                            break
                    else:
                        early_rec, step3_ctx = _collect_xianyu_evidence_for_candidate(
                            candidate=cand,
                            search_user_data_dir=search_user_data_dir,
                            guest_user_data_dir=guest_user_data_dir,
                            max_search_items=max_search_items,
                            max_detail_checks=max_detail_checks,
                            debug_browser=debug_browser,
                            items_col=items_col,
                            detail_cache_days=detail_cache_days,
                            browser_pool=browser_pool,
                            screenshot_dir=screenshot_dir,
                            prepared_step1=prepared_step1_map.get(idx),
                            before_live_h5=_before_live_h5,
                            after_live_h5=_after_live_h5,
                        )
                        if early_rec is not None:
                            if _apply_record_and_check_abort(idx, early_rec):
                                break
                        else:
                            assert step3_ctx is not None
                            consecutive_fails = 0
                            round_live_h5_fetched += int(step3_ctx.get("detail_live_fetched_count") or 0)
                            s_res = step3_ctx["search_res"]
                            b_res = step3_ctx.get("batch_det_res") or {}
                            is_hard_stop = bool(
                                s_res.get("is_risk_blocked")
                                or b_res.get("is_risk_blocked")
                                or s_res.get("error_code") == "ACCOUNT_OFFLINE"
                                or (s_res.get("is_offline") and not s_res.get("is_risk_blocked"))
                            )
                            if step3_pool is not None:
                                pending_step3[idx] = step3_pool.submit(_finalize_step3_comparison, step3_ctx)
                            else:
                                rec = _finalize_step3_comparison(step3_ctx)
                                _finalize_and_persist_record(idx, rec)

                            if is_hard_stop:
                                _LAST_CYCLE_ABORTED_BY_RISK = True
                                remaining = total_candidates - idx
                                logger.error(
                                    f"\n{'!' * 96}\n"
                                    f"🛑 [详情风控熔断保护已触发] 分类=【{step3_ctx['cat_name']}】详情拉取期间检测到闲鱼风控拦截！\n"
                                    f"   └── 当前已比价结果已保存，立即停止本轮剩余 {remaining}/{total_candidates} 个候选商品处理，进入静默冷却保护！\n"
                                    f"{'!' * 96}"
                                )
                                break

                    if (
                        effective_max_live_h5 > 0
                        and round_live_h5_fetched >= effective_max_live_h5
                        and idx < total_candidates
                    ):
                        logger.info(
                            f"🛡️ [单轮H5配额温和收尾] 本轮已实时新拉 {round_live_h5_fetched} 款闲鱼H5详情（达温和预算 {effective_max_live_h5} 款），"
                            f"主动收尾保护出口IP，剩余 {total_candidates - idx} 个候选留待下一轮继续。"
                        )
                        break

            # 浏览器池已退出并释放串行锁，再等待仍在运行的第 3 步并发终审完成落库
            _drain_step3(wait_all=True)
        finally:
            if step3_pool is not None:
                step3_pool.shutdown(wait=True)

        records = [records_by_idx[i] for i in sorted(records_by_idx)]
        elapsed = time.monotonic() - t0
        if records:
            logger.info(_format_batch_summary_report(batch_id, elapsed, records))
        _cleanup_old_screenshots(screenshot_dir)
        return records
    finally:
        if callable(getattr(db, "close", None)):
            try:
                db.close()
            except Exception:
                pass
        gc.collect()
