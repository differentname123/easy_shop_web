# -*- coding: utf-8 -*-
"""好价线报缓冲池 (`deal_raw_tips`) 与清洗调度器全局常量及时间唯一真源定义。"""
import datetime
import math
import os
import re
import time
from typing import Any, Dict, FrozenSet, Optional, Tuple

# 目录路径计算（单一真源）
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)

DEFAULT_RAW_COLLECTION_NAME = "deal_raw_tips"
DEFAULT_FORMAL_PRODUCTS_COLLECTION = "products"

PROMPT_DIR = os.path.join(PROJECT_ROOT, "prompt")
PROMPT_STAGE1_PATH = os.path.join(PROMPT_DIR, "爆料阶段1_原始拆解与转链提纯.txt")
PROMPT_STAGE2_PATH = os.path.join(PROMPT_DIR, "爆料阶段2_底牌终审与教程评分.txt")
PROMPT_USER_AUDIT_PATH = os.path.join(PROMPT_DIR, "用户爆料审核与择优对比.txt")

DEFAULT_NORMAL_RELIABILITY_SCORE = 10
DEFAULT_RELIABLE_SCORE = 20
RELIABLE_SCORE_THRESHOLD = 20
RELIABILITY_TIER_GAP = 10
DEAL_SAME_TIER_PROTECTION_HOURS = 6.0
# 佣金归因与历史统计保留的 72 小时最大时间窗；正式好价在架有效性已改为基于快照实证（不再按 72 小时盲删）
DEAL_FORMAL_EXPIRY_HOURS = 72.0
DEAL_PRICE_INCREASE_RATIO = 0.05
DEAL_STALE_REFRESH_HOURS = 72.0
DEAL_FRONTPAGE_GUARD_WINDOW = 60
DEAL_FRONTPAGE_STALE_REFRESH_HOURS = 12.0
DEAL_ACTIVE_REFRESH_INTERVAL_SECONDS = 6 * 3600.0
DEAL_ACTIVE_REFRESH_LIMIT_PER_PLATFORM = 20
DEAL_COUPON_RECHECK_COOLDOWN_SECONDS = 6 * 3600.0
DEAL_PRICE_CHEAPER_RATIO = 0.05
DEAL_PRICE_CHEAPER_MIN_DIFF = 1.0
DEAL_RAW_TTL_DAYS = 14
DEAL_MAX_CLEAN_AGE_DAYS = 2
MAX_CLEAN_RETRIES = 3
MAX_ANCHOR_CACHE_SIZE = 8000
MAX_JSONL_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_CLEAN_WINDOW = 200
DEFAULT_AI_TIMEOUT_SECONDS = 90.0

# 站点与频道默认保鲜天数映射（纯领域常量，供仓储与清洗统一读取）
SITE_MAX_AGE_DAYS: Dict[str, float] = {
    "tehuicaicai": 7.0,
    "ithome_lapin": 2.5,
}
CHANNEL_MAX_AGE_DAYS: Dict[str, float] = {
    "特惠采采_首页精选": 7.0,
    "IT之家辣品_好物": 2.5,
}


def resolve_deal_max_age_days(
    channel_name: str = "",
    site_key: str = "",
    default_days: float = DEAL_MAX_CLEAN_AGE_DAYS,
) -> float:
    """根据频道名称或站点标识获取保鲜天数（单一纯领域真源）。"""
    ch = str(channel_name or "").strip()
    if ch and ch in CHANNEL_MAX_AGE_DAYS:
        return float(CHANNEL_MAX_AGE_DAYS[ch])
    sk = str(site_key or "").strip()
    if sk and sk in SITE_MAX_AGE_DAYS:
        return float(SITE_MAX_AGE_DAYS[sk])
    return float(default_days)


def get_default_site_max_age_days_map() -> Dict[str, float]:
    """返回站点级保鲜天数映射副本。"""
    return dict(SITE_MAX_AGE_DAYS)

# 阶段化独立流水线常量 (Stage Pipeline Constants)
CLEAN_STAGE_NEED_AI1 = "need_ai1"
CLEAN_STAGE_NEED_CONVERT = "need_convert"
CLEAN_STAGE_NEED_AI2 = "need_ai2"
CLEAN_STAGE_NEED_USER_AUDIT = "need_user_audit"
CLEAN_STAGE_DONE = "done"

DEFAULT_STAGE_POLL_INTERVAL_SECONDS = 3
DEFAULT_STAGE_LEASE_SECONDS_AI = 300
DEFAULT_STAGE_LEASE_SECONDS_CONVERT = 180

# 日志与报告文件路径
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
LOG_FILE_PATH = os.path.join(LOG_DIR, "deal_pool_scheduler.log")
STATS_SNAPSHOT_PATH = os.path.join(LOG_DIR, "deal_pool_stats.json")
LOCAL_FALLBACK_JSONL = os.path.join(LOG_DIR, "deal_raw_tips_fallback.jsonl")
ERROR_LOG_JSONL_PATH = os.path.join(LOG_DIR, "deal_pool_errors.jsonl")
LATEST_OPS_REPORT_PATH = os.path.join(LOG_DIR, "latest_cycle_ops_report.json")
OPS_REPORT_HISTORY_JSONL = os.path.join(LOG_DIR, "cycle_ops_history.jsonl")

DEAL_POOL_RUNTIME_HEALTH_PATH = os.path.join(LOG_DIR, "runtime", "upstream_health_deal_scheduler.json")
DEAL_POOL_LOG_PREFIXES: Tuple[str, ...] = (
    "deal_pool_",
    "deal_raw_tips_fallback",
    "cycle_ops_",
    "latest_cycle_ops_",
    "model_api_deal_pool.log",
)

# 清洗与转链状态与错误码定义（单一真源）
OK_SKIPPED_ALREADY_CLEANED = "OK_SKIPPED_ALREADY_CLEANED"
OK_EXISTING_DEAL_BETTER = "OK_EXISTING_DEAL_BETTER"
UPSTREAM_DISAPPEARED = "UPSTREAM_DISAPPEARED"
ERR_NO_ANCHOR = "ERR_NO_ANCHOR"
ERR_UNSUPPORTED_PLATFORM = "ERR_UNSUPPORTED_PLATFORM"
ERR_TB_NUMERIC_ID = "ERR_TB_NUMERIC_ID"
ERR_PDD_NUMERIC_ID = "ERR_PDD_NUMERIC_ID"
ERR_JD_NUMERIC_SKU = "ERR_JD_NUMERIC_SKU"
ERR_ADAPTER_OFF_PROMOTION = "ERR_ADAPTER_OFF_PROMOTION"
ERR_ADAPTER_CONVERT_FAILED = "ERR_ADAPTER_CONVERT_FAILED"
ERR_ADAPTER_CONFIG_ERROR = "ERR_ADAPTER_CONFIG_ERROR"
ERR_EMPTY_PRODUCT_IDENTITY = "ERR_EMPTY_PRODUCT_IDENTITY"
ERR_AI2_MAIN_DEAD_ONLY_FILLER = "ERR_AI2_MAIN_DEAD_ONLY_FILLER"
ERR_AI2_COUPON_FAILED_OR_DROPPED = "ERR_AI2_COUPON_FAILED_OR_DROPPED"
ERR_AI2_PRODUCT_MISMATCH = "ERR_AI2_PRODUCT_MISMATCH"
ERR_AI2_VIRTUAL_OR_JUNK = "ERR_AI2_VIRTUAL_OR_JUNK"
ERR_AI2_PRICE_INTEGRITY = "ERR_AI2_PRICE_INTEGRITY"
ERR_MULTI_PRODUCT_COLLECTION = "ERR_MULTI_PRODUCT_COLLECTION"
ERR_EXPIRED_OVER_7_DAYS = "ERR_EXPIRED_OVER_7_DAYS"
ERR_AI_TIMEOUT_RETRY = "ERR_AI_TIMEOUT_RETRY"
ERR_AI_MAX_RETRIES_EXCEEDED = "ERR_AI_MAX_RETRIES_EXCEEDED"
ERR_USER_AUDIT_REJECTED = "ERR_USER_AUDIT_REJECTED"

# 多商品合集帖确定性拦截阈值（AI-1 主推商品候选超过 2 个直接拦截，其余由转链真实 goods_id 判定）
MAX_AI1_MAIN_CANDIDATES = 2

# 不支持的非淘京拼外链与源站自身域（Fail-Fast 排除）
_UNSUPPORTED_EXTERNAL_DOMAINS = (
    "vip.com",
    "douyin.com",
    "meituan.com",
    "dpurl.cn",
    "mp.weixin.qq.com",
    "didi.cn",
    "icbc.com.cn",
    "pan.baidu.com",
    "xiaohongshu.com",
    "xhslink.com",
    "b23.tv",
    "bilibili.com",
    "weibo.com",
    "kuaishou.com",
    "guangdiu.com/go.php",
    "0818tuan.com",
    "go.ruanmei.com",
    "ithome.com",
    "zzzdm.com",
    "kiees.com",
    "niuza.com",
    "zdzdm.com",
    "baicaio.com",
    "t.me",
    "xuandan.com",
    "lanpixia.com",
    "dataoke.com",
    "ffquan.cn",
    "guideofshopping.com",
    "fenxianglife.com",
    "xianbao.fun",
    "new.xianbao.fun",
    "zhetaoke.com",
    "manmanbuy.com",
    "xianbao.icu",
    "queshu.com",
    "jingtuitui.com",
    "best.pconline.com.cn",
    "pconline.com.cn",
    "c1s.cn",
    "c1ns.cn",
    "yuque.com",
    "cmbchina.com",
)

CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
_EPOCH_STR_RE = re.compile(r"^(?:\d{10}|\d{13})(?:\.\d+)?$")


def coerce_unix_timestamp(val: Any) -> Optional[float]:
    """严格将已入库时间戳（float/int/datetime/绝对时间字符串）归一化为秒级 Unix 时间戳；不猜测相对文案。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        ts = float(val)
        if not math.isfinite(ts) or ts <= 0:
            return None
        return ts / 1000.0 if ts > 1e12 else ts
    if isinstance(val, datetime.datetime):
        dt = val.replace(tzinfo=datetime.timezone.utc) if val.tzinfo is None else val
        return dt.timestamp()
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if _EPOCH_STR_RE.fullmatch(s):
            ts = float(s)
            return ts / 1000.0 if ts > 1e12 else ts
        iso_cand = re.sub(r"(\.\d{6})\d+", r"\1", s)
        if iso_cand.endswith(("Z", "z")):
            iso_cand = iso_cand[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(iso_cand)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CN_TZ)
            return dt.timestamp()
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
            try:
                return datetime.datetime.strptime(s, fmt).replace(tzinfo=CN_TZ).timestamp()
            except ValueError:
                continue
    return None


def parse_publish_time_epoch(val: Any) -> Optional[float]:
    """采集入口唯一真源：将任意站点发布时间（数字/datetime/绝对时间/相对文案/HH:MM）归一为 UTC epoch 秒。"""
    exact = coerce_unix_timestamp(val)
    if exact is not None:
        return exact
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None

    now_cn = datetime.datetime.now(CN_TZ)
    if s == "刚刚":
        return now_cn.timestamp()

    m_hm_rel = re.search(r"(\d+)\s*小时\s*(\d+)\s*分钟前", s)
    if m_hm_rel:
        hrs = int(m_hm_rel.group(1))
        mins = int(m_hm_rel.group(2))
        return (now_cn - datetime.timedelta(hours=hrs, minutes=mins)).timestamp()

    m_rel = re.search(r"(\d+)\s*(秒|分钟|小时|天)前", s)
    if m_rel:
        num = int(m_rel.group(1))
        unit = m_rel.group(2)
        if unit == "秒":
            return (now_cn - datetime.timedelta(seconds=num)).timestamp()
        if unit == "分钟":
            return (now_cn - datetime.timedelta(minutes=num)).timestamp()
        if unit == "小时":
            return (now_cn - datetime.timedelta(hours=num)).timestamp()
        if unit == "天":
            return (now_cn - datetime.timedelta(days=num)).timestamp()

    m_day_hm = re.match(r"^(今天|昨天)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
    if m_day_hm:
        day_delta = 0 if m_day_hm.group(1) == "今天" else 1
        base_dt = (now_cn - datetime.timedelta(days=day_delta)).replace(
            hour=int(m_day_hm.group(2)),
            minute=int(m_day_hm.group(3)),
            second=int(m_day_hm.group(4) or 0),
            microsecond=0,
        )
        return base_dt.timestamp()

    m_bare_hm = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
    if m_bare_hm:
        cand_dt = now_cn.replace(
            hour=int(m_bare_hm.group(1)),
            minute=int(m_bare_hm.group(2)),
            second=int(m_bare_hm.group(3) or 0),
            microsecond=0,
        )
        if cand_dt > now_cn + datetime.timedelta(minutes=5):
            cand_dt -= datetime.timedelta(days=1)
        return cand_dt.timestamp()

    try:
        parsed = datetime.datetime.strptime(s, "%m-%d %H:%M").replace(year=now_cn.year, tzinfo=CN_TZ)
        return parsed.timestamp()
    except ValueError:
        return None


def get_deal_publish_ts(deal_info: Any) -> Optional[float]:
    """统一读取线报发布时间戳（优先读取规范数值 `publish_ts`，兼容历史未迁移记录 `publish_time`）。"""
    if not isinstance(deal_info, dict):
        return None
    ts = coerce_unix_timestamp(deal_info.get("publish_ts"))
    if ts is not None:
        return ts
    return coerce_unix_timestamp(deal_info.get("publish_time"))


def format_timestamp_cn(val: Any, *, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """将任意有效时间戳/绝对时间在展示边界转换为北京时间本地字符串，无效返回空串。"""
    ts = coerce_unix_timestamp(val)
    if ts is None:
        return ""
    return datetime.datetime.fromtimestamp(ts, tz=CN_TZ).strftime(fmt)


USER_SUBMIT_SITE = "user_submit"


def resolve_reliability_score(raw_val: Any, *, default: int = DEFAULT_NORMAL_RELIABILITY_SCORE) -> int:
    """将任意原始可靠分输入安全规整为整数；非法/布尔/空值回退到 default。"""
    if raw_val is None or isinstance(raw_val, bool):
        return int(default)
    if isinstance(raw_val, (int, float)):
        num = float(raw_val)
        return int(round(num)) if math.isfinite(num) else int(default)
    if isinstance(raw_val, str):
        text = raw_val.strip()
        if not text:
            return int(default)
        try:
            num = float(text)
            return int(round(num)) if math.isfinite(num) else int(default)
        except ValueError:
            return int(default)
    return int(default)


def is_substantially_cheaper(new_price: Any, existing_price: Any) -> bool:
    """判断新价是否较旧价实质降价（同时满足 >= 5% 且 >= 1 元）。"""
    if new_price is None or existing_price is None or isinstance(new_price, bool) or isinstance(existing_price, bool):
        return False
    try:
        n_val = float(new_price)
        ex_val = float(existing_price)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(n_val) and math.isfinite(ex_val)) or n_val <= 0 or ex_val <= 0:
        return False
    diff = ex_val - n_val
    return diff + 1e-9 >= DEAL_PRICE_CHEAPER_MIN_DIFF and (diff / ex_val) + 1e-9 >= DEAL_PRICE_CHEAPER_RATIO


def evaluate_deal_replacement(
    *,
    existing_active: bool,
    existing_reliability_score: int,
    new_reliability_score: int,
    existing_price: Optional[float] = None,
    new_price: Optional[float] = None,
    existing_age_hours: Optional[float] = None,
    allow_higher_price_replace: bool = False,
    price_relation: Optional[str] = None,
) -> Tuple[bool, str]:
    """全仓唯一的好价替换仲裁真源（支持跨级压制与同级 6 小时保护）。"""
    if not existing_active:
        return True, "当前无有效在架好价，直接发布"

    ex_s = int(existing_reliability_score)
    new_s = int(new_reliability_score)
    diff = new_s - ex_s
    if diff >= RELIABILITY_TIER_GAP:
        return True, f"新爆料可靠分({new_s})高于现有({ex_s})，跨级直接替换"
    if diff <= -RELIABILITY_TIER_GAP:
        return False, f"现有好价可靠分({ex_s})高于新爆料({new_s})，有效期内受保护"

    raw_rel = str(price_relation or "").strip().lower()
    if raw_rel in ("cheaper", "same", "higher"):
        rel = raw_rel
    else:
        rel = "cheaper" if is_substantially_cheaper(new_price, existing_price) else "same"

    if rel == "cheaper":
        return True, "新爆料同级价格明显更低，立即替换"
    if rel == "higher" and allow_higher_price_replace:
        if existing_age_hours is not None and existing_age_hours >= DEAL_SAME_TIER_PROTECTION_HOURS:
            return True, "原同级好价已满6小时保护期，新实证价格已替换"
        return False, "当前商品已有同级别好价在6小时保护期内，更高价暂未替换"
    return False, "当前商品已有同级别同价或更低价好价在架，本次暂未替换"


def _coerce_float_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _coerce_positive_float(val: Any) -> Optional[float]:
    num = _coerce_float_or_none(val)
    return num if num is not None and num > 0 else None


def _coerce_non_negative_float(val: Any) -> Optional[float]:
    num = _coerce_float_or_none(val)
    return num if num is not None and num >= 0 else None


def _coerce_int_or_none(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def first_positive_price(*values: Any) -> Optional[float]:
    """按优先级提取首个正数价格（用于统一官方实价与快照对齐口径）。"""
    for val in values:
        num = _coerce_positive_float(val)
        if num is not None:
            return num
    return None


def build_deal_official_snapshot(
    *,
    official_price: Any = None,
    activity_price: Any = None,
    original_price: Any = None,
    coupon_amount: Any = 0.0,
    has_coupon: Optional[bool] = None,
    coupon_info: Optional[Dict[str, Any]] = None,
    coupon_url: Any = None,
    has_coupon_links: bool = False,
    captured_at: Any = None,
) -> Dict[str, Any]:
    """构建好价入库瞬间的官方客观基准快照（SSOT），供后台裁判唯一比对使用。"""
    eff_price = first_positive_price(activity_price, official_price) or 0.0
    orig_price = first_positive_price(original_price, official_price, eff_price) or eff_price
    cpn_amt = _coerce_non_negative_float(coupon_amount)
    safe_cpn = round(cpn_amt, 2) if cpn_amt is not None else 0.0
    has_cpn = bool(has_coupon) if isinstance(has_coupon, bool) else (safe_cpn > 0)

    cpn_dict = coupon_info if isinstance(coupon_info, dict) else {}
    end_ts = coerce_unix_timestamp(cpn_dict.get("coupon_end_time"))
    clean_end_ts = int(end_ts) if end_ts and end_ts > 0 else None
    clean_cpn_url = str(coupon_url or "").strip() or None

    cap_ts = coerce_unix_timestamp(captured_at)
    safe_cap_ts = int(cap_ts) if cap_ts and cap_ts > 0 else int(time.time())

    return {
        "official_price": round(eff_price, 2),
        "original_price": round(orig_price, 2),
        "coupon_amount": safe_cpn,
        "has_coupon": has_cpn,
        "coupon_end_ts": clean_end_ts,
        "coupon_url": clean_cpn_url,
        "has_coupon_links": bool(has_coupon_links),
        "captured_at": safe_cap_ts,
    }


def extract_current_official_state(product_doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """从正式表商品文档提取当前最新的官方实价、优惠券金额及券库存/有效期状态。"""
    if not isinstance(product_doc, dict):
        return {
            "official_price": None,
            "original_price": None,
            "coupon_amount": None,
            "has_coupon": None,
            "coupon_end_ts": None,
            "coupon_total_quantity": None,
            "coupon_remain_quantity": None,
            "is_off_promotion": False,
        }

    eff_price = first_positive_price(product_doc.get("activity_price"), product_doc.get("price"))
    orig_price = first_positive_price(product_doc.get("original_price"), product_doc.get("price"), eff_price)
    cpn_amt = _coerce_non_negative_float(product_doc.get("coupon_amount"))
    if cpn_amt is None:
        cpn_amt = _coerce_non_negative_float(product_doc.get("saved_price"))

    raw_has_coupon = product_doc.get("has_coupon")
    if isinstance(raw_has_coupon, bool):
        has_cpn: Optional[bool] = raw_has_coupon
    elif cpn_amt is not None:
        has_cpn = cpn_amt > 0
    else:
        has_cpn = None

    cpn_info = product_doc.get("coupon_info") if isinstance(product_doc.get("coupon_info"), dict) else {}
    raw_end_ts = coerce_unix_timestamp(cpn_info.get("coupon_end_time"))
    end_ts = int(raw_end_ts) if raw_end_ts and raw_end_ts > 0 else None

    return {
        "official_price": round(eff_price, 2) if eff_price is not None else None,
        "original_price": round(orig_price, 2) if orig_price is not None else None,
        "coupon_amount": round(cpn_amt, 2) if cpn_amt is not None else None,
        "has_coupon": has_cpn,
        "coupon_end_ts": end_ts,
        "coupon_total_quantity": _coerce_int_or_none(cpn_info.get("coupon_total_quantity")),
        "coupon_remain_quantity": _coerce_int_or_none(cpn_info.get("coupon_remain_quantity")),
        "is_off_promotion": product_doc.get("is_off_promotion") is True,
    }


def evaluate_deal_validity_against_snapshot(
    product_doc: Optional[Dict[str, Any]],
    *,
    now_ts: Optional[float] = None,
    dead_coupon: bool = False,
    price_increase_ratio: float = DEAL_PRICE_INCREASE_RATIO,
) -> Tuple[bool, str]:
    """
    基于事实快照仲裁单条在架好价是否仍有效（唯一裁判规则真源）：
    - 不以 72h 等固定时间盲删；
    - 历史未记录 `official_snapshot` 的旧数据仅检查明确下架/外链死券（不重构兼容包袱）；
    - 拥有 `official_snapshot` 时：商品下架、外链券失效、官方券过期/领光/消失/缩水，
      或官方实价涨幅严格超过 5% 即判失效，其余（含降价/<=5%小幅波动）继续保鲜。
    """
    if not isinstance(product_doc, dict):
        return True, "no_doc"
    if product_doc.get("is_off_promotion") is True:
        return False, "off_promotion"
    if dead_coupon:
        return False, "external_coupon_dead"

    deal_info = product_doc.get("deal_info") if isinstance(product_doc.get("deal_info"), dict) else {}
    snap = deal_info.get("official_snapshot") if isinstance(deal_info.get("official_snapshot"), dict) else None
    if not snap:
        return True, "no_snapshot"

    curr = extract_current_official_state(product_doc)
    ref_now = float(now_ts if now_ts is not None else time.time())

    snap_has_cpn = bool(snap.get("has_coupon"))
    snap_cpn_amt = _coerce_non_negative_float(snap.get("coupon_amount")) or 0.0
    snap_end_ts = coerce_unix_timestamp(snap.get("coupon_end_ts"))

    curr_end_ts = curr.get("coupon_end_ts")
    if curr_end_ts and curr_end_ts > 0 and curr_end_ts < ref_now:
        return False, "coupon_expired"
    if (
        (curr_end_ts is None or curr_end_ts <= 0)
        and (snap_has_cpn or snap_cpn_amt > 0)
        and snap_end_ts
        and snap_end_ts > 0
        and snap_end_ts < ref_now
    ):
        return False, "coupon_expired"

    # 拼多多无官方券商品常见 remain=0 且 total=0；仅当 total>0 时 remain<=0 才代表已领完
    curr_total = curr.get("coupon_total_quantity")
    curr_remain = curr.get("coupon_remain_quantity")
    if curr_total is not None and curr_total > 0 and curr_remain is not None and curr_remain <= 0:
        return False, "coupon_exhausted"

    snap_price = _coerce_positive_float(snap.get("official_price"))
    curr_price = _coerce_positive_float(curr.get("official_price"))
    # 三平台 official_price/activity_price 均为扣除自带官方券后的净实价：
    # 若商家把“高原价+大券”改为“低标价+小券/直接立减”，或折淘客与官方接口对券额拆解口径不同，
    # 只要最新官方净实价持平或更低 (<= snap_price + 0.01)，绝不可仅因 coupon_amount 变小/归零误杀好价。
    price_held_or_dropped = (
        snap_price is not None
        and curr_price is not None
        and curr_price <= snap_price + 0.01
    )

    if (snap_has_cpn or snap_cpn_amt > 0) and not price_held_or_dropped:
        snap_orig_price = _coerce_positive_float(snap.get("original_price"))
        # 当优惠券面额大于单件原价（如“满199减100”的高门槛店铺券）且未计入单件实价时，
        # 淘宝官方详情接口可能仅返回单件券(0)而实价保持不变；仅单件可用券校验券消失/缩水。
        is_single_item_coupon = snap_orig_price is None or snap_cpn_amt <= snap_orig_price + 0.01
        if is_single_item_coupon:
            curr_cpn_amt = curr.get("coupon_amount")
            curr_has_cpn = curr.get("has_coupon")
            if curr_cpn_amt is not None:
                if curr_cpn_amt <= 0:
                    return False, "coupon_disappeared"
                if snap_cpn_amt > 0 and curr_cpn_amt + 0.01 < snap_cpn_amt:
                    return False, "coupon_shrunk"
            elif curr_has_cpn is False:
                return False, "coupon_disappeared"

    if snap_price is not None and curr_price is not None:
        max_allowed = snap_price * (1.0 + max(0.0, float(price_increase_ratio)))
        if curr_price > max_allowed + 1e-6:
            return False, "price_increased"

    return True, "valid"
