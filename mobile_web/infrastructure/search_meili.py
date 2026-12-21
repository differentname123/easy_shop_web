# -*- coding: utf-8 -*-
"""
Meilisearch 全文搜索引擎客户端基础设施
负责商品数据的毫秒级搜索、高精度拼写容错、分词与分面过滤，
并在服务不可用或被禁用时自动优雅降级，保障业务零中断。
"""
import datetime
import re
import threading
import time
from collections import Counter
from threading import RLock
from typing import Any, Dict, List, Optional, Sequence, Tuple

from infrastructure.http_utils import clean_money
from infrastructure.logging_utils import format_exc_summary, get_app_logger
from infrastructure.settings import get_settings
from models.product import is_product_reliable

logger = get_app_logger("search_meili")

try:
    import meilisearch
    _MEILISEARCH_INSTALLED = True
except ImportError:
    meilisearch = None
    _MEILISEARCH_INSTALLED = False

INDEX_NAME = "products"
_CLIENT_LOCK = RLock()
_CLIENT_INSTANCE: Optional[Any] = None
_INDEX_CONFIGURED = False
_LAST_AVAILABILITY_CHECK = 0.0
_IS_AVAILABLE = False
_AVAILABILITY_CACHE_TTL = 10.0  # 健康检测缓存 10 秒，避免高频 I/O 阻塞主线程

MEILI_SCHEMA_VERSION = 6
DEFAULT_MEILI_SYNC_INTERVAL_SECONDS = 120.0
DEFAULT_MEILI_SYNC_INITIAL_DELAY_SECONDS = 5.0
_ACTIVE_PRODUCTS_QUERY: Dict[str, Any] = {
    "is_off_promotion": {"$ne": True},
    "superseded_by": {"$exists": False},
}
_SYNC_PROJECTION: Dict[str, int] = {
    "_id": 0,
    "platform": 1,
    "product_id": 1,
    "name": 1,
    "updated_at": 1,
    "created_at": 1,
    "format_updated_at": 1,
    "deal_info.updated_at": 1,
    "deal_info.format_updated_at": 1,
}

_INVALID_ID_CHARS_RE = re.compile(r"[^a-zA-Z0-9-_]")
_PURE_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")
_BRAND_MODEL_ATTR_KEYS = ("品牌", "系列", "型号", "机型")
_VARIETY_ATTR_KEYS = ("品种", "米种")
_EXCLUDED_IDENTITY_ATTR_KEYS = (
    "适配", "适用", "兼容", "关联", "可选", "用途", "场景",
    "口味", "风味", "配料", "原料", "馅料", "赠", "非",
)
_IDENTITY_PART_SPLIT_RE = re.compile(r"[/／、,，(（)）]+")
_ASCII_ALNUM_RE = re.compile(r"^[a-z0-9][a-z0-9 ._-]*$")
_QUERY_BOUNDARY_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z]+|[0-9]+(?:\.[0-9]+)?")
_ALNUM_BOUNDARY_RE = re.compile(r"([a-z])(\d)", re.IGNORECASE)
_UNIT_NUM_PREFIX_RE = re.compile(r"\d[a-z]+$")
_FALSE_SUFFIX_COMPOUNDS: Dict[str, Tuple[str, ...]] = {
    "手机": ("洗手机",),
    "奶粉": ("豆奶粉",),
}
_NON_HUMAN_DOMAIN_MARKERS: Tuple[str, ...] = ("宠物", "兽用", "狗用", "猫用", "狗狗", "猫咪", "羊羔", "幼犬", "幼猫")
_NON_HUMAN_QUERY_ALLOW: Tuple[str, ...] = ("宠", "兽", "狗", "犬", "猫", "羊羔")
_TOY_DOMAIN_MARKERS: Tuple[str, ...] = ("玩具", "仿真", "模型")
_SPECIAL_CLEAN_MARKERS: Tuple[str, ...] = ("擦鞋", "洗车", "擦车")
_DISPOSABLE_MARKER = "一次性"


def _extract_deal_search_titles(doc: Any) -> List[str]:
    """提取活跃线报的短标题（严禁纳入长教程/营销文案，避免检索噪音）。"""
    if not isinstance(doc, dict):
        return []
    deal_info = doc.get("deal_info")
    if not isinstance(deal_info, dict) or deal_info.get("is_deal_tip") is not True:
        return []
    titles: List[str] = []
    for key in ("raw_tip_title", "clean_title"):
        val = str(deal_info.get(key) or "").strip()
        if val and val not in titles:
            titles.append(val)
    return titles


def _build_search_alias(doc: Any, name: str) -> str:
    """补充活跃线报短标题与字母/数字粘连切分副本（如 888ml12瓶 -> 888ml 12瓶），仅用于召回不改展示标题。"""
    parts: List[str] = []
    seen: set = set()

    def _add(raw_val: Any, *, skip_exact: str = "") -> None:
        text = str(raw_val or "").strip()
        if not text:
            return
        if text != skip_exact and text not in seen:
            seen.add(text)
            parts.append(text)
        spaced = _ALNUM_BOUNDARY_RE.sub(r"\1 \2", text)
        if spaced != text and spaced != skip_exact and spaced not in seen:
            seen.add(spaced)
            parts.append(spaced)

    _add(name, skip_exact=name)
    for dt in _extract_deal_search_titles(doc):
        _add(dt)
    return " ".join(parts)


def _iter_fmt_entries(fmt: Any) -> List[Dict[str, Any]]:
    """统一兼容单规格字典与多 SKU 映射格式的 format_info 节点遍历。"""
    if not isinstance(fmt, dict):
        return []
    if "core_entities" in fmt or "pricing_basis" in fmt or "decision_keywords" in fmt:
        return [fmt]
    return [v for v in fmt.values() if isinstance(v, dict)]


def _collect_entities_from_fmt(fmt: Any) -> Tuple[List[str], List[str]]:
    """从单个 format_info 节点提取主/次本体名称；任何字段异常均安全忽略。"""
    primary: List[str] = []
    secondary: List[str] = []
    for ent in _iter_fmt_entries(fmt):
        raw_ces = ent.get("core_entities")
        if not isinstance(raw_ces, list):
            continue
        for idx, item in enumerate(raw_ces):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            raw_score = item.get("score")
            try:
                score = (
                    int(raw_score)
                    if raw_score is not None and not isinstance(raw_score, bool)
                    else (10 if idx == 0 else 5)
                )
            except (ValueError, TypeError):
                score = 10 if idx == 0 else 5
            if idx == 0 or score >= 9:
                if name not in primary:
                    primary.append(name)
            else:
                if name not in secondary:
                    secondary.append(name)
    return primary, secondary


def extract_core_entities(doc: Any) -> Tuple[List[str], List[str]]:
    """
    极简可选读取商品本体名 (`core_entities[].name`)：
    - 优先读取顶层官方 `format_info`（完整标题清洗）；
    - `deal_info.format_info` 仅在官方缺失时作为主本体兜底，否则仅补充为次本体别名；
    - 缺失或非预期类型时安全返回 `([], [])`，绝不强依赖或阻塞搜索。
    """
    if not isinstance(doc, dict):
        return [], []
    top_p, top_s = _collect_entities_from_fmt(doc.get("format_info"))
    deal_info = doc.get("deal_info")
    deal_fmt = deal_info.get("format_info") if isinstance(deal_info, dict) else None
    deal_p, deal_s = _collect_entities_from_fmt(deal_fmt)

    if top_p or top_s:
        primary = list(dict.fromkeys(top_p))
        sec_candidates = top_s + deal_p + deal_s
    else:
        primary = list(dict.fromkeys(deal_p))
        sec_candidates = deal_s

    primary_set = set(primary)
    secondary = [s for s in dict.fromkeys(sec_candidates) if s not in primary_set]
    return primary, secondary


def _collect_identity_attrs_from_fmt(fmt: Any) -> Tuple[List[str], List[str]]:
    """从 format_info 节点提取商品自身的品牌/系列/型号与品种/米种属性（严格排除适配/适用/口味/原料）。"""
    brand_model: List[str] = []
    variety: List[str] = []
    for ent in _iter_fmt_entries(fmt):
        raw_dks = ent.get("decision_keywords")
        if not isinstance(raw_dks, list):
            continue
        for dk in raw_dks:
            if not isinstance(dk, dict):
                continue
            an = str(dk.get("attribute_name") or "").strip()
            av = str(dk.get("attribute_value") or "").strip()
            if not an or not av:
                continue
            if any(ex in an for ex in _EXCLUDED_IDENTITY_ATTR_KEYS):
                continue
            if any(ok in an for ok in _BRAND_MODEL_ATTR_KEYS):
                if av not in brand_model:
                    brand_model.append(av)
            elif any(ok in an for ok in _VARIETY_ATTR_KEYS):
                if av not in variety:
                    variety.append(av)
    return brand_model, variety


def _extract_dk_identity_attributes(doc: Any) -> Tuple[List[str], List[str]]:
    """仅从清洗字段 `decision_keywords` 提取商品自身 `(brand_model, variety)`。"""
    if not isinstance(doc, dict):
        return [], []
    brand_model: List[str] = []
    variety: List[str] = []
    deal_info = doc.get("deal_info")
    deal_fmt = deal_info.get("format_info") if isinstance(deal_info, dict) else None
    for fmt in (doc.get("format_info"), deal_fmt):
        bm_list, var_list = _collect_identity_attrs_from_fmt(fmt)
        for val in bm_list:
            if val not in brand_model:
                brand_model.append(val)
        for val in var_list:
            if val not in variety:
                variety.append(val)
    return brand_model, variety


def extract_identity_attributes(doc: Any) -> Tuple[List[str], List[str]]:
    """提取商品自身身份属性 `(brand_model, variety)`，用于品牌/系列/型号/品种精确召回与防配件串扰。"""
    if not isinstance(doc, dict):
        return [], []
    dk_bm, variety = _extract_dk_identity_attributes(doc)
    brand = str(doc.get("brand") or "").strip()
    if brand and brand not in dk_bm:
        return [brand, *dk_bm], variety
    return dk_bm, variety


def _matches_consensus_entity(entities: Sequence[str], consensus: set) -> bool:
    return any(
        e == ce or (len(ce) >= 2 and e.endswith(ce))
        for e in entities
        for ce in consensus
    )


def _split_identity_parts(vals: Sequence[str]) -> List[str]:
    parts: List[str] = []
    for raw in vals:
        vl = str(raw or "").lower().strip()
        if not vl:
            continue
        if vl not in parts:
            parts.append(vl)
        for seg in _IDENTITY_PART_SPLIT_RE.split(vl):
            clean_seg = seg.strip()
            if clean_seg and clean_seg not in parts:
                parts.append(clean_seg)
    return parts


def _match_single_identity_value(qv: str, part: str) -> bool:
    if part == qv:
        return True
    if len(qv) < 2:
        return False
    if part.endswith(qv):
        return True
    if part.startswith(qv):
        next_ch = part[len(qv)]
        if _ASCII_ALNUM_RE.fullmatch(qv):
            return next_ch in " -_" or next_ch.isalnum()
        if qv[-1].isdigit():
            return next_ch in " -_号代款版" or next_ch.isdigit()
    return False


def _token_in_text(
    tok: str,
    text: str,
    all_tokens: Sequence[str] = (),
) -> bool:
    """按数字/英文/单位前缀边界匹配词元，避免 '15' 误中 '.15'/'15000'/'15%' 或无关 SKU 代码 'pg15'/'p15zm'。"""
    if not tok or not text:
        return False
    if tok.isdigit():
        ascii_tokens = [t for t in all_tokens if t and t.isascii() and t.isalpha()]
        for m in re.finditer(rf"(?<![\d.]){re.escape(tok)}(?![\d.%])", text):
            start = m.start()
            if start > 0 and text[start - 1].isascii() and text[start - 1].isalpha():
                prefix = text[:start]
                if not any(prefix.endswith(at) for at in ascii_tokens) and not _UNIT_NUM_PREFIX_RE.search(prefix):
                    continue
            return True
        return False
    if tok.isascii() and tok.isalpha():
        return bool(re.search(rf"(?<![a-z]){re.escape(tok)}(?![a-z])", text))
    return tok in text


def _matches_identity_list(
    tokens: Sequence[str],
    q_variants: Sequence[str],
    raw_vals: Sequence[str],
) -> bool:
    parts = _split_identity_parts(raw_vals)
    if not parts:
        return False
    if len(tokens) >= 2:
        if any(all(_token_in_text(t, p, tokens) for t in tokens) for p in parts):
            return True
        joined = " ".join(parts)
        return all(_token_in_text(t, joined, tokens) for t in tokens)
    return any(_match_single_identity_value(qv, p) for qv in q_variants for p in parts)


def _expand_cjk_right_suffixes(phrases: Sequence[str]) -> str:
    """仅对短纯中文本体做右中心语后缀展开（如 生鲜牛肉 -> 生鲜牛肉 鲜牛肉 牛肉），排除跨词边界假后缀。"""
    tokens: List[str] = []
    for raw in phrases:
        phrase = str(raw or "").strip()
        if not phrase:
            continue
        if phrase not in tokens:
            tokens.append(phrase)
        if _PURE_CJK_RE.fullmatch(phrase) and 3 <= len(phrase) <= 6:
            for start in range(1, len(phrase) - 1):
                suffix = phrase[start:]
                if len(suffix) < 2 or suffix in tokens:
                    continue
                if any(phrase.endswith(bad) for bad in _FALSE_SUFFIX_COMPOUNDS.get(suffix, ())):
                    continue
                tokens.append(suffix)
    return " ".join(tokens)


def _to_unix_ts(value: Any) -> Optional[int]:
    """将 UTC naive/aware datetime 或时间戳转为秒级整型时间戳，无效返回 None。"""
    if isinstance(value, datetime.datetime):
        dt = value.replace(tzinfo=datetime.timezone.utc) if value.tzinfo is None else value
        return int(dt.timestamp())
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value / 1000) if value > 1e12 else int(value)
    return None


def _extract_doc_sync_ts(doc: Dict[str, Any]) -> int:
    """提取用于差量对账的确定性版本戳（全缺失时固定返回 0，绝不使用当前时钟）。"""
    if not isinstance(doc, dict):
        return 0
    deal_info = doc.get("deal_info")
    candidates = [
        _to_unix_ts(doc.get("updated_at")),
        _to_unix_ts(doc.get("format_updated_at")),
        _to_unix_ts(doc.get("created_at")),
    ]
    if isinstance(deal_info, dict):
        candidates.extend([
            _to_unix_ts(deal_info.get("updated_at")),
            _to_unix_ts(deal_info.get("format_updated_at")),
        ])
    valid = [c for c in candidates if c is not None]
    return max(valid) if valid else 0


def reset_meili_state() -> None:
    """重置 Meilisearch 客户端与健康缓存（供测试或配置重置使用）。"""
    global _CLIENT_INSTANCE, _INDEX_CONFIGURED, _LAST_AVAILABILITY_CHECK, _IS_AVAILABLE
    with _CLIENT_LOCK:
        _CLIENT_INSTANCE = None
        _INDEX_CONFIGURED = False
        _LAST_AVAILABILITY_CHECK = 0.0
        _IS_AVAILABLE = False


def make_meili_doc_id(platform: str, product_id: str) -> str:
    """生成合法的 Meilisearch primary key (仅含 a-zA-Z0-9-_)"""
    raw_id = f"{platform}_{product_id}"
    return _INVALID_ID_CHARS_RE.sub("_", raw_id)


def format_meili_doc(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """将 MongoDB products 文档安全转换为极简 Meilisearch 索引文档结构"""
    if not isinstance(doc, dict):
        return None

    product_id = str(doc.get("product_id") or "").strip()
    if not product_id:
        return None

    name = str(doc.get("name") or "").strip()
    if not name:
        return None

    platform = str(doc.get("platform") or "other").strip().lower()
    doc_id = make_meili_doc_id(platform, product_id)

    price = clean_money(doc.get("price"), 0.0) or 0.0
    activity_price = clean_money(doc.get("activity_price"), price)
    if activity_price is None:
        activity_price = price
    saved_price = clean_money(doc.get("saved_price"), 0.0) or 0.0
    if saved_price <= 0 and price > activity_price > 0:
        saved_price = round(price - activity_price, 2)

    sync_ts = _extract_doc_sync_ts(doc)
    ts = _to_unix_ts(doc.get("updated_at"))
    if ts is None:
        ts = sync_ts

    deal_info = doc.get("deal_info") or {}
    is_deal_tip = bool(isinstance(deal_info, dict) and deal_info.get("is_deal_tip"))
    channel_type = doc.get("channel_type")
    if channel_type is not None and not isinstance(channel_type, int):
        try:
            channel_type = int(channel_type)
        except (ValueError, TypeError):
            channel_type = None

    primary_ents, secondary_ents = extract_core_entities(doc)
    search_alias = _build_search_alias(doc, name)

    return {
        "id": doc_id,
        "product_id": product_id,
        "platform": platform,
        "name": name,
        "search_alias": search_alias,
        "brand": str(doc.get("brand") or "").strip(),
        "mall_name": str(doc.get("mall_name") or "").strip(),
        "category": str(doc.get("category") or "").strip(),
        "core_entity": _expand_cjk_right_suffixes(primary_ents),
        "core_entity_alias": _expand_cjk_right_suffixes(secondary_ents),
        "core_entities_raw": primary_ents,
        "core_entities_alias_raw": secondary_ents,
        "price": price,
        "activity_price": activity_price,
        "saved_price": saved_price,
        "is_off_promotion": bool(doc.get("is_off_promotion") is True or doc.get("superseded_by")),
        "is_deal_tip": is_deal_tip,
        "is_user_collected": bool(doc.get("is_user_collected") is True),
        "is_reliable": is_product_reliable(doc),
        "channel_type": channel_type,
        "image_url": str(doc.get("image_url") or "").strip(),
        "updated_at": ts,
        "sync_ts": sync_ts,
        "schema_ver": MEILI_SCHEMA_VERSION,
    }


def get_meili_client() -> Optional[Any]:
    """获取单例 Meilisearch Client（支持线程安全懒加载与禁用判定）"""
    global _CLIENT_INSTANCE
    if not _MEILISEARCH_INSTALLED:
        return None

    settings = get_settings()
    if not getattr(settings, "meilisearch_enabled", True):
        return None

    if _CLIENT_INSTANCE is not None:
        return _CLIENT_INSTANCE

    with _CLIENT_LOCK:
        if _CLIENT_INSTANCE is not None:
            return _CLIENT_INSTANCE
        url = getattr(settings, "meilisearch_url", "http://localhost:7700")
        key = getattr(settings, "meilisearch_key", "")
        try:
            client = meilisearch.Client(url, key)
            _CLIENT_INSTANCE = client
            return _CLIENT_INSTANCE
        except Exception as e:
            logger.warning("❌ 【Meilisearch初始化异常】创建客户端失败: %s", format_exc_summary(e))
            return None


def _mark_unavailable() -> None:
    global _IS_AVAILABLE, _LAST_AVAILABILITY_CHECK, _INDEX_CONFIGURED
    with _CLIENT_LOCK:
        _IS_AVAILABLE = False
        _INDEX_CONFIGURED = False
        _LAST_AVAILABILITY_CHECK = time.monotonic()


def is_meili_available(force_check: bool = False) -> bool:
    """带单调时钟 TTL 缓存的健康状态检测，避免服务宕机时阻塞主干流程"""
    global _LAST_AVAILABILITY_CHECK, _IS_AVAILABLE
    if not _MEILISEARCH_INSTALLED:
        return False

    client = get_meili_client()
    if client is None:
        return False

    now = time.monotonic()
    if not force_check and _LAST_AVAILABILITY_CHECK > 0.0 and (now - _LAST_AVAILABILITY_CHECK) < _AVAILABILITY_CACHE_TTL:
        return _IS_AVAILABLE

    with _CLIENT_LOCK:
        now = time.monotonic()
        if not force_check and _LAST_AVAILABILITY_CHECK > 0.0 and (now - _LAST_AVAILABILITY_CHECK) < _AVAILABILITY_CACHE_TTL:
            return _IS_AVAILABLE
        try:
            health = client.health()
            _IS_AVAILABLE = bool(health and health.get("status") == "available")
            _LAST_AVAILABILITY_CHECK = time.monotonic()
            return _IS_AVAILABLE
        except Exception as e:
            _IS_AVAILABLE = False
            _LAST_AVAILABILITY_CHECK = time.monotonic()
            logger.debug("⚠️ 【Meilisearch健康检测失败】服务当前不可用，将自动降级: %s", format_exc_summary(e))
            return False


# 电商高频严格等价同义词（保持精准对应，避免跨形态泛化导致降维污染）
DEFAULT_SYNONYMS: Dict[str, List[str]] = {
    "可乐": ["可口可乐", "百事可乐"],
    "鲜牛肉": ["生鲜牛肉", "原切牛肉"],
    "生鲜牛肉": ["鲜牛肉", "原切牛肉"],
    "纯牛奶": ["纯奶"],
    "抽纸": ["抽纸巾"],
    "抽纸巾": ["抽纸"],
    "卷纸": ["卷筒纸"],
    "卷筒纸": ["卷纸"],
    "卫生纸": ["卷纸", "卷筒纸"],
    "湿巾": ["湿纸巾"],
    "湿纸巾": ["湿巾"],
    "酸奶": ["发酵乳", "风味发酵乳"],
    "咖啡": ["美式咖啡", "拿铁咖啡", "速溶咖啡"],
    "洗洁精": ["洗洁剂", "餐具洗涤剂"],
    "洗发水": ["洗发露"],
    "洗发露": ["洗发水"],
    "沐浴露": ["沐浴乳", "沐浴液"],
    "沐浴乳": ["沐浴露", "沐浴液"],
    "沐浴液": ["沐浴露", "沐浴乳"],
    "牙膏": ["洁齿膏"],
    "方便面": ["泡面"],
    "泡面": ["方便面"],
    "充电宝": ["移动电源"],
    "移动电源": ["充电宝"],
    "数据线": ["充电线", "快充线"],
    "充电线": ["数据线", "快充线"],
    "快充线": ["数据线", "充电线"],
    "耳机": ["蓝牙耳机", "无线耳机"],
    "蓝牙耳机": ["无线耳机"],
    "无线耳机": ["蓝牙耳机"],
    "手机": ["智能手机"],
    "智能手机": ["手机"],
    "苹果手机": ["iPhone"],
}


def ensure_index_configured(force: bool = False) -> bool:
    """确保 products 索引及中文分词、关闭中文容错、极简检索字段配置已就绪。"""
    global _INDEX_CONFIGURED
    if _INDEX_CONFIGURED and not force:
        return True

    client = get_meili_client()
    if not client or not is_meili_available():
        return False

    with _CLIENT_LOCK:
        if _INDEX_CONFIGURED and not force:
            return True
        try:
            index = client.index(INDEX_NAME)
            try:
                index.get_raw_info()
            except Exception:
                task = client.create_index(INDEX_NAME, {"primaryKey": "id"})
                uid = task.get("taskUid") if isinstance(task, dict) else getattr(task, "task_uid", None)
                if isinstance(uid, int) and callable(getattr(client, "wait_for_task", None)):
                    try:
                        client.wait_for_task(uid, timeout_in_ms=5000)
                    except Exception:
                        pass
                index = client.index(INDEX_NAME)

            index.update_settings({
                "searchableAttributes": ["core_entity", "core_entity_alias", "brand", "name", "search_alias"],
                "filterableAttributes": ["platform", "category", "is_off_promotion", "is_deal_tip", "is_user_collected", "is_reliable", "channel_type"],
                "sortableAttributes": ["is_reliable", "updated_at", "activity_price", "price", "saved_price"],
                "rankingRules": ["words", "typo", "proximity", "attribute", "sort", "exactness"],
                "typoTolerance": {"enabled": False},
                "localizedAttributes": [{"attributePatterns": ["*"], "locales": ["cmn"]}],
                "synonyms": DEFAULT_SYNONYMS,
            })
            _INDEX_CONFIGURED = True
            logger.info("✅ 【Meilisearch索引就绪】products 极简中文索引配置已完成")
            return True
        except Exception as e:
            logger.warning("❌ 【Meilisearch配置索引异常】: %s", format_exc_summary(e))
            return False


def _escape_filter_val(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"')


def search_products(
    keyword: str,
    platform: str = "all",
    category: Optional[str] = None,
    sort_by: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    only_active_boom: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """
    通过 Meilisearch 执行无容错污染的精准中文分词搜索（matchingStrategy="all"）。
    :return: 命中商品列表；如果 Meilisearch 不可用则返回 None（触发上游回退 Mongo）
    """
    if not keyword or not keyword.strip():
        return None

    if not is_meili_available():
        return None

    client = get_meili_client()
    if not client:
        return None

    try:
        if not _INDEX_CONFIGURED:
            ensure_index_configured()
        index = client.index(INDEX_NAME)

        filter_exprs = ["NOT is_off_promotion = true"]
        if platform and platform.lower() != "all":
            filter_exprs.append(f'platform = "{_escape_filter_val(platform.lower())}"')
        if category and category.strip() and category.strip() != "全部":
            filter_exprs.append(f'category = "{_escape_filter_val(category.strip())}"')
        if only_active_boom:
            filter_exprs.append("(channel_type IS NOT NULL OR is_deal_tip = true OR is_user_collected = true)")

        sort_mapping = {
            "latest": ["is_reliable:desc", "updated_at:desc"],
            "price_asc": ["is_reliable:desc", "activity_price:asc"],
            "price_desc": ["is_reliable:desc", "activity_price:desc"],
            "save_desc": ["is_reliable:desc", "saved_price:desc"],
        }
        sort_rule = sort_mapping.get(sort_by) or ["is_reliable:desc", "updated_at:desc"]

        search_params: Dict[str, Any] = {
            "limit": max(1, min(1000, limit)),
            "offset": max(0, offset),
            "filter": " AND ".join(filter_exprs) if filter_exprs else None,
            "matchingStrategy": "all",
        }
        if sort_rule:
            search_params["sort"] = sort_rule

        search_params = {k: v for k, v in search_params.items() if v is not None}

        result = index.search(keyword.strip(), search_params)
        return result.get("hits") or []
    except Exception as e:
        _mark_unavailable()
        logger.warning(
            "❌ 【Meilisearch检索失败】关键词[%s] 平台[%s] 异常<%s>，自动回退到数据库查询",
            keyword, platform, format_exc_summary(e),
        )
        return None


def sync_single_product(doc: Dict[str, Any]) -> bool:
    """将单条新增/更新商品尽力实时推送到 Meilisearch；失败不影响业务且由定时差量兜底。"""
    if not is_meili_available():
        return False
    meili_doc = format_meili_doc(doc)
    if meili_doc is None:
        return False
    client = get_meili_client()
    if not client:
        return False
    try:
        if not _INDEX_CONFIGURED:
            ensure_index_configured()
        client.index(INDEX_NAME).add_documents([meili_doc])
        return True
    except Exception as exc:
        logger.debug("⚠️ 【Meilisearch单条推送跳过】商品[%s] 异常<%s>", meili_doc.get("id"), format_exc_summary(exc))
        return False


def expand_token_variants(token: str) -> List[str]:
    """展开单个查询词元的严格等价同义词（小写去重保序）。"""
    t = str(token or "").strip().lower()
    if not t:
        return []
    syns = [str(s).strip().lower() for s in DEFAULT_SYNONYMS.get(t, []) if str(s or "").strip()]
    return list(dict.fromkeys([t] + syns))


def extract_query_tokens(keyword: Any) -> List[str]:
    """提取查询词元：按空白与中英/数字边界自然切分，纯符号查询保持原词。"""
    ql = str(keyword or "").strip().lower()
    if not ql:
        return []
    ws_tokens = [t for t in ql.split() if t]
    if len(ws_tokens) == 1:
        boundary_tokens = [t for t in _QUERY_BOUNDARY_TOKEN_RE.findall(ql) if t]
        return boundary_tokens if len(boundary_tokens) >= 2 else ws_tokens
    expanded: List[str] = []
    for tok in ws_tokens:
        sub = [t for t in _QUERY_BOUNDARY_TOKEN_RE.findall(tok) if t]
        expanded.extend(sub if sub else [tok])
    return expanded


def _extract_item_search_fields(item: Dict[str, Any]) -> Tuple[str, str, List[str], List[str], str]:
    name = str(item.get("name") or "").strip()
    brand = str(item.get("brand") or "").strip()
    if "core_entities_raw" in item or "core_entities_alias_raw" in item:
        raw_p = item.get("core_entities_raw")
        raw_s = item.get("core_entities_alias_raw")
        primary = [str(x).strip() for x in (raw_p if isinstance(raw_p, list) else ()) if str(x or "").strip()]
        secondary = [str(x).strip() for x in (raw_s if isinstance(raw_s, list) else ()) if str(x or "").strip()]
    else:
        primary, secondary = extract_core_entities(item)
    title_parts: List[str] = []
    for raw_t in [name, *_extract_deal_search_titles(item), str(item.get("search_alias") or "").strip()]:
        tl = str(raw_t or "").lower().strip()
        if tl and tl not in title_parts:
            title_parts.append(tl)
    return name, brand, primary, secondary, " ".join(title_parts)


def _is_false_suffix_match(entity: str, target: str) -> bool:
    """判断 entity 是否命中了跨词边界假后缀（如 自动洗手机 vs 手机、豆奶粉 vs 奶粉）。"""
    return any(entity.endswith(bad) for bad in _FALSE_SUFFIX_COMPOUNDS.get(target, ()))


def _entity_matches_head(entity: str, target: str) -> bool:
    """检查本体名是否精确匹配或以 target 为右中心语结尾（排除跨词边界假后缀）。"""
    if not entity or not target:
        return False
    if entity == target:
        return True
    if entity.endswith(target):
        return not _is_false_suffix_match(entity, target)
    return False


def _is_domain_mismatch_e0(e0: str, ql: str, q_variants: Sequence[str]) -> bool:
    """检查第一主本体是否属于非人用/玩具/擦鞋擦车专用场景（仅当用户查询未显式提及时返回 True）。"""
    if not e0 or any(e0 == qv for qv in q_variants):
        return False
    if any(m in e0 for m in _NON_HUMAN_DOMAIN_MARKERS) and not any(a in ql for a in _NON_HUMAN_QUERY_ALLOW):
        return True
    if any(m in e0 for m in _TOY_DOMAIN_MARKERS) and not any(m in ql for m in _TOY_DOMAIN_MARKERS):
        return True
    if any(m in e0 for m in _SPECIAL_CLEAN_MARKERS) and not any(m in ql for m in ("鞋", "车")):
        return True
    return False


def _match_modifier_head(
    q_variants: Sequence[str],
    entities_lower: Sequence[str],
    mod_haystack: str,
) -> Optional[str]:
    """检查 '修饰词(>=2字)+核心本体(>=2字)' 拆分（如 苹果+手机、伊利+纯牛奶、生鲜+牛肉、整箱+泡面）是否命中并返回核心本体词。"""
    if not entities_lower:
        return None
    for qv in q_variants:
        if len(qv) < 4:
            continue
        for split_i in range(2, len(qv) - 1):
            mod = qv[:split_i]
            head = qv[split_i:]
            if len(head) >= 2:
                head_vars = expand_token_variants(head)
                if any(_entity_matches_head(e, hv) for hv in head_vars for e in entities_lower):
                    if any(mv in mod_haystack for mv in expand_token_variants(mod)):
                        return head
    return None


def _normalize_query_for_partition(
    raw_q: str,
    ql: str,
    tokens: List[str],
    items: Sequence[Dict[str, Any]],
) -> Tuple[List[str], List[List[str]]]:
    """
    基于候选商品主本体共识做词序与无空格反序复合词归一（零外部词典、纯候选实证）：
    1. 多词查询（如 "方便面 康师傅" / "泡面 整箱"）：默认保持中文右中心语（末词）；
       仅当末词几乎不命中主本体、而前面某词具有压倒性主本体命中时，将该词移至末尾作为中心语。
    2. 无空格纯中文长词（>=4字，如 "方便面康师傅" / "泡面整箱" / "抽纸维达"）：
       若整词已在同义词表或直接命中主本体（如 "手机支架" / "手机保护壳" / "牛奶巧克力"），绝不拆分；
       仅当「左本体 + 右修饰」压倒性胜过整词与右中心语时，拆为 `[右修饰, 左本体]` 参与统一多词匹配。
    """
    if not tokens or not items:
        return tokens, [expand_token_variants(t) for t in tokens]

    e0_list: List[str] = []
    blobs: List[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        _name, brand, primary, secondary, title_haystack = _extract_item_search_fields(item)
        if not primary and not secondary:
            continue
        dk_bm, var = _extract_dk_identity_attributes(item)
        e0 = primary[0].lower() if primary else ""
        all_e = [x.lower() for x in (*primary, *secondary)]
        own_l = [str(v).lower() for v in (*dk_bm, *var)]
        e0_list.append(e0)
        blobs.append(f"{title_haystack} {brand.lower()} {' '.join(all_e)} {' '.join(own_l)}")

    if not e0_list:
        return tokens, [expand_token_variants(t) for t in tokens]

    def _count_e0(tok: str) -> int:
        tvs = expand_token_variants(tok)
        return sum(1 for e0 in e0_list if e0 and any(_entity_matches_head(e0, tv) for tv in tvs))

    def _count_split_pair(head_tok: str, mod_tok: str) -> int:
        h_vars = expand_token_variants(head_tok)
        m_vars = expand_token_variants(mod_tok)
        pair_tokens = (head_tok, mod_tok)
        cnt = 0
        for e0, blob in zip(e0_list, blobs):
            if e0 and any(_entity_matches_head(e0, hv) for hv in h_vars):
                if any(_token_in_text(mv, blob, pair_tokens) for mv in m_vars):
                    cnt += 1
        return cnt

    # 场景 1：多词查询自动识别前置中心语（如 "方便面 康师傅" -> ["康师傅", "方便面"]）
    if len(tokens) >= 2:
        counts = [_count_e0(t) for t in tokens]
        last_cnt = counts[-1]
        best_idx = max(range(len(tokens) - 1), key=lambda idx: counts[idx])
        best_other_cnt = counts[best_idx]
        min_other = 1 if len(e0_list) == 1 else 2
        if (last_cnt == 0 and best_other_cnt >= min_other) or best_other_cnt >= max(3, last_cnt * 3):
            reordered = [t for idx, t in enumerate(tokens) if idx != best_idx] + [tokens[best_idx]]
            return reordered, [expand_token_variants(t) for t in reordered]
        return tokens, [expand_token_variants(t) for t in tokens]

    # 场景 2：无空格纯中文长词（>=4字），仅当「本体在前 + 修饰在后」具有压倒性共识时才切分重排
    if (
        len(ql) >= 4
        and _PURE_CJK_RE.fullmatch(ql)
        and raw_q not in DEFAULT_SYNONYMS
        and ql not in DEFAULT_SYNONYMS
    ):
        whole_hits = _count_e0(ql)
        best_right_hits = 0
        best_left = (0, 0, "", "")  # (hits, head_len, head, mod)
        for split_i in range(2, len(ql) - 1):
            left, right = ql[:split_i], ql[split_i:]
            r_hits = _count_split_pair(right, left)
            if r_hits > best_right_hits:
                best_right_hits = r_hits
            l_hits = _count_split_pair(left, right)
            if (l_hits, len(left)) > (best_left[0], best_left[1]):
                best_left = (l_hits, len(left), left, right)

        min_left_hits = 1 if len(e0_list) <= 2 else 2
        if (
            best_left[0] >= min_left_hits
            and best_left[0] >= whole_hits * 3
            and best_left[0] >= best_right_hits * 3
        ):
            reordered = [best_left[3], best_left[2]]
            return reordered, [expand_token_variants(t) for t in reordered]

    return tokens, [expand_token_variants(t) for t in tokens]


def _matches_brand_identity(
    tokens: Sequence[str],
    ql: str,
    raw_vals: Sequence[str],
    *,
    allow_cjk_prefix: bool = False,
) -> bool:
    """严格品牌/系列/型号匹配：仅使用原始查询词，仅在纯品牌词场景允许中文前缀（如 瑞幸 -> 瑞幸咖啡）。"""
    parts = _split_identity_parts(raw_vals)
    if not parts:
        return False
    if len(tokens) >= 2:
        if any(all(_token_in_text(t, p, tokens) for t in tokens) for p in parts):
            return True
        joined = " ".join(parts)
        return all(_token_in_text(t, joined, tokens) for t in tokens)
    for part in parts:
        if part == ql:
            return True
        if len(ql) >= 2 and part.startswith(ql):
            next_ch = part[len(ql)]
            if _ASCII_ALNUM_RE.fullmatch(ql):
                if next_ch in " -_" or next_ch.isalnum():
                    return True
            elif ql[-1].isdigit():
                if next_ch in " -_号代款版" or next_ch.isdigit():
                    return True
            elif allow_cjk_prefix:
                return True
    return False


def partition_search_candidates(
    keyword: str,
    items: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    相关性三层分桶（SSOT）：在性价比/时间排序前净化候选集，绝不把低相关/跨品类噪音放进 L1 参与比价。
    - L1 (strict_items): 第一主本体直击 / 修饰词+第一主本体 / 严格品牌·系列·型号·品种命中 / 高共识同品类免杀
    - L2 (secondary_items): 伴生主本体（非上位词时）/ 次本体 / 衍生品 / 跨场景专用品降级 / 充足L1下的未清洗品
    - L3 (fallback_items): 仅标题蹭词且本体无关（如挂面、狗粮、手机壳、猫砂）
    """
    raw_q = str(keyword or "").strip()
    if not raw_q or not items:
        return list(items), [], []

    ql = raw_q.lower()
    raw_tokens = extract_query_tokens(ql)
    tokens, token_variants_list = _normalize_query_for_partition(raw_q, ql, raw_tokens, items)
    syn_list = [
        str(s).strip().lower()
        for s in DEFAULT_SYNONYMS.get(raw_q, DEFAULT_SYNONYMS.get(ql, []))
        if str(s or "").strip()
    ]
    q_variants = list(dict.fromkeys([ql] + syn_list))

    # (item, tier, name_brand_ok, title_ok, literal_title_ok, e0, p_l, bm_prefix_hit, var_hit)
    tagged: List[Tuple[Dict[str, Any], int, bool, bool, bool, str, List[str], bool, bool]] = []
    unformatted_items: List[Tuple[Dict[str, Any], bool]] = []
    e0_direct_hits = 0
    e0_mod_hits = 0
    p_rest_hits = 0
    head_entity_hits = 0
    dk_identity_hits = 0
    bm_hits = 0
    var_hits = 0
    bm_e0s: Counter = Counter()
    var_e0s: Counter = Counter()

    for item in items:
        if not isinstance(item, dict):
            continue
        name, brand, primary, secondary, title_haystack = _extract_item_search_fields(item)
        dk_bm_vals, var_vals = _extract_dk_identity_attributes(item)
        bm_vals = ([brand] if brand and brand not in dk_bm_vals else []) + dk_bm_vals
        if not name and not brand and not primary and not secondary and not bm_vals and not var_vals and not title_haystack:
            tagged.append((item, 1, True, True, True, "", [], False, False))
            continue

        brand_l = brand.lower()
        p_l = [p.lower() for p in primary]
        s_l = [s.lower() for s in secondary]
        all_e = p_l + s_l
        e0 = p_l[0] if p_l else ""
        p_rest = p_l[1:] if len(p_l) > 1 else []
        own_all_l = [v.lower() for v in (bm_vals + var_vals)]

        if len(tokens) >= 2:
            literal_title_ok = all(
                _token_in_text(t, title_haystack, tokens)
                for t in tokens
            )
            title_ok = all(
                any(_token_in_text(tv, title_haystack, tokens) for tv in t_vars)
                for t_vars in token_variants_list
            )
            name_brand_ok = all(
                any(
                    _token_in_text(tv, title_haystack, tokens)
                    or _token_in_text(tv, brand_l, tokens)
                    for tv in t_vars
                )
                for t_vars in token_variants_list
            )
        else:
            literal_title_ok = ql in title_haystack
            title_ok = any(qv in title_haystack for qv in q_variants)
            name_brand_ok = title_ok or any(qv in brand_l for qv in q_variants)

        # Case A: 尚无清洗数据的商品单独暂存，避免冲毁已清洗商品的首屏排序
        if not all_e:
            unformatted_items.append((item, name_brand_ok))
            continue

        dk_bm_hit = _matches_brand_identity(tokens, ql, dk_bm_vals, allow_cjk_prefix=False)
        brand_field_hit = bool(brand_l) and _matches_brand_identity(tokens, ql, [brand], allow_cjk_prefix=False)
        bm_hit = dk_bm_hit or brand_field_hit
        bm_prefix_hit = (not bm_hit) and _matches_brand_identity(tokens, ql, bm_vals, allow_cjk_prefix=True)
        var_hit = _matches_identity_list(tokens, [ql], var_vals)

        tier = 3
        is_d_e0 = False
        is_mod_e0 = False
        is_pr = False
        is_head_ent = False

        # Case B: 多词或中英数混写边界查询（如 "伊利 纯牛奶"、"iPhone 17"、"可乐888"）
        if len(tokens) >= 2:
            searchable_blob = f"{title_haystack} {brand_l} {' '.join(all_e)} {' '.join(own_all_l)}"
            if not all(
                any(_token_in_text(tv, searchable_blob, tokens) for tv in t_vars)
                for t_vars in token_variants_list
            ):
                tagged.append((item, 3, name_brand_ok, title_ok, literal_title_ok, e0, p_l, False, False))
                continue
            head_vars = token_variants_list[-1]
            if any(_entity_matches_head(e0, hv) for hv in head_vars):
                tier = 1
                is_d_e0 = True
                is_head_ent = True
            elif any(_entity_matches_head(e, hv) for hv in head_vars for e in p_rest):
                if any(e0.startswith(hv) for hv in head_vars):
                    tier = 1
                    is_d_e0 = True
                else:
                    tier = 15
                    is_pr = True
                is_head_ent = True
            elif bm_hit:
                tier = 1
            elif any(_entity_matches_head(e, hv) for hv in head_vars for e in s_l):
                tier = 2
                is_head_ent = True
            elif any(hv in e and not _is_false_suffix_match(e, hv) for hv in head_vars for e in all_e):
                tier = 2
        else:
            # Case C: 单词查询
            mod_haystack = f"{brand_l} {title_haystack} {' '.join(all_e)} {' '.join(own_all_l)}"
            if any(_entity_matches_head(e0, qv) for qv in q_variants):
                tier = 1
                is_d_e0 = True
                is_head_ent = True
            elif _match_modifier_head(q_variants, [e0], mod_haystack):
                tier = 1
                is_mod_e0 = True
                is_head_ent = True
            else:
                pr_direct = any(_entity_matches_head(e, qv) for qv in q_variants for e in p_rest)
                pr_mod_head = None if pr_direct else _match_modifier_head(q_variants, p_rest, mod_haystack)
                if pr_direct or pr_mod_head:
                    match_heads = q_variants if pr_direct else expand_token_variants(pr_mod_head)  # type: ignore[arg-type]
                    if any(e0.startswith(mh) for mh in match_heads):
                        tier = 1
                        is_d_e0 = True
                    else:
                        tier = 15
                        is_pr = True
                    is_head_ent = True
                elif bm_hit:
                    tier = 1
                elif (
                    any(_entity_matches_head(e, qv) for qv in q_variants for e in s_l)
                    or _match_modifier_head(q_variants, s_l, mod_haystack)
                ):
                    tier = 2
                    is_head_ent = True
                elif any(qv in e and not _is_false_suffix_match(e, qv) for qv in q_variants for e in all_e):
                    tier = 2

        if is_d_e0:
            e0_direct_hits += 1
        if is_mod_e0:
            e0_mod_hits += 1
        if is_pr:
            p_rest_hits += 1
        if is_head_ent:
            head_entity_hits += 1
        if dk_bm_hit or var_hit:
            dk_identity_hits += 1
        if bm_hit:
            bm_hits += 1
            if e0:
                bm_e0s[e0] += 1
        if var_hit:
            var_hits += 1
            if e0:
                var_e0s[e0] += 1
        tagged.append((item, tier, name_brand_ok, title_ok, literal_title_ok, e0, p_l, bm_prefix_hit, var_hit))

    allow_cjk_brand_prefix = head_entity_hits == 0
    promote_p_rest = p_rest_hits > (e0_direct_hits + e0_mod_hits)
    promote_brand_or_model = head_entity_hits == 0 and dk_identity_hits == 0
    variety_allowed = var_hits > 0 and var_hits >= head_entity_hits
    active_identity_hits = bm_hits + (var_hits if variety_allowed else 0)
    is_identity_dominant = active_identity_hits > 0 and active_identity_hits >= head_entity_hits
    consensus_entities = set(bm_e0s.keys())
    if variety_allowed:
        consensus_entities.update(var_e0s.keys())

    pre_strict: List[Tuple[Dict[str, Any], str]] = []
    secondary_items: List[Dict[str, Any]] = []
    fallback_candidates: List[Tuple[Dict[str, Any], bool, bool, str]] = []
    l1_e0_counts: Counter = Counter()
    l1_pl_counts: Counter = Counter()

    for item, tier, name_brand_ok, title_ok, literal_title_ok, e0, p_l, bm_prefix_hit, var_hit in tagged:
        in_l1 = (
            tier == 1
            or (tier == 15 and promote_p_rest)
            or (allow_cjk_brand_prefix and bm_prefix_hit)
            or (promote_brand_or_model and name_brand_ok)
            or (variety_allowed and var_hit)
            or (
                is_identity_dominant
                and name_brand_ok
                and consensus_entities
                and _matches_consensus_entity([e0] if e0 else [], consensus_entities)
            )
        )
        if in_l1:
            if _is_domain_mismatch_e0(e0, ql, q_variants):
                secondary_items.append(item)
            else:
                pre_strict.append((item, e0))
                if e0:
                    l1_e0_counts[e0] += 1
                for pe in p_l:
                    l1_pl_counts[pe] += 1
        elif tier == 15 or tier == 2:
            secondary_items.append(item)
        else:
            fallback_candidates.append((item, title_ok, literal_title_ok, e0))

    strict_items: List[Dict[str, Any]] = []
    if _DISPOSABLE_MARKER not in ql and pre_strict:
        disp_count = sum(1 for _, e0 in pre_strict if _DISPOSABLE_MARKER in e0)
        demote_disposable = 0 < disp_count and (disp_count / len(pre_strict)) < 0.30
    else:
        demote_disposable = False

    for item, e0 in pre_strict:
        if demote_disposable and _DISPOSABLE_MARKER in e0:
            secondary_items.append(item)
        else:
            strict_items.append(item)

    l1_total = len(strict_items)
    min_consensus = 1 if l1_total <= 3 else max(2, int(l1_total * 0.25))
    entity_source_counts = l1_e0_counts if e0_direct_hits > 0 else l1_pl_counts
    rescue_entities = {e for e, c in entity_source_counts.items() if c >= min_consensus}

    # 细分风味/变体词（如 红烧牛肉面 -> 多数真实商品 e0 为 方便面）：若字面命中标题且共享末字品类词的候选中，
    # 存在数量不少于当前 L1（且 >=2）的高占比真实本体，则纳入救援集合以免高占比主力被单个长尾实体卡死。
    head_tok = tokens[-1] if tokens else ql
    if len(head_tok) >= 3 and _PURE_CJK_RE.fullmatch(head_tok):
        fb_literal_e0_counts: Counter = Counter()
        for _fb_item, _title_ok, fb_literal_ok, fb_e0 in fallback_candidates:
            if (
                fb_literal_ok
                and fb_e0
                and len(fb_e0) >= 2
                and fb_e0[-1] == head_tok[-1]
                and not _is_domain_mismatch_e0(fb_e0, ql, q_variants)
            ):
                fb_literal_e0_counts[fb_e0] += 1
        dominant_floor = max(2, l1_total)
        for fb_e0, cnt in fb_literal_e0_counts.items():
            if cnt >= dominant_floor:
                rescue_entities.add(fb_e0)

    fallback_items: List[Dict[str, Any]] = []
    for item, title_ok, literal_title_ok, e0 in fallback_candidates:
        rescue_title_ok = title_ok if (len(tokens) >= 2 or e0_direct_hits == 0) else literal_title_ok
        if (
            rescue_entities
            and rescue_title_ok
            and e0
            and e0 in rescue_entities
            and not _is_domain_mismatch_e0(e0, ql, q_variants)
        ):
            if demote_disposable and _DISPOSABLE_MARKER in e0:
                secondary_items.append(item)
            else:
                strict_items.append(item)
        else:
            fallback_items.append(item)

    put_unformatted_in_l1 = len(strict_items) <= 2
    for item, nb_ok in unformatted_items:
        if nb_ok:
            if put_unformatted_in_l1:
                strict_items.append(item)
            else:
                secondary_items.append(item)
        else:
            fallback_items.append(item)

    return strict_items, secondary_items, fallback_items


def select_relevant_candidates(
    keyword: str,
    items: Sequence[Dict[str, Any]],
    *,
    min_primary: int = 5,
) -> List[List[Dict[str, Any]]]:
    """返回参与排序的分层候选桶列表：高相关 (L1+L2) 充足时屏蔽 L3 噪音；不足时附带 L3 兜底。"""
    strict_items, secondary_items, fallback_items = partition_search_candidates(keyword, items)
    buckets: List[List[Dict[str, Any]]] = []
    if strict_items:
        buckets.append(strict_items)
    if secondary_items:
        buckets.append(secondary_items)
    if (len(strict_items) + len(secondary_items)) < min_primary and fallback_items:
        buckets.append(fallback_items)
    return buckets


def _resolve_products_collection(mongo_db):
    if mongo_db is None:
        return None
    if hasattr(mongo_db, "col") and not hasattr(mongo_db, "find"):
        return mongo_db.col
    if hasattr(mongo_db, "find") and not hasattr(mongo_db, "get_collection"):
        return mongo_db
    if hasattr(mongo_db, "get_collection"):
        return mongo_db.get_collection("products")
    if hasattr(mongo_db, "db") and getattr(mongo_db, "db", None) is not None:
        return _resolve_products_collection(mongo_db.db)
    return mongo_db["products"]


def _fetch_meili_sync_map(
    index,
    *,
    page_size: int = 2000,
    max_pages: int = 1000,
) -> Tuple[Dict[str, Tuple[Optional[int], Optional[int]]], bool]:
    """分页拉取 Meilisearch 全部文档的 (id -> (sync_ts, schema_ver))，并返回是否完整扫描完。"""
    step = max(1, int(page_size))
    meili_map: Dict[str, Tuple[Optional[int], Optional[int]]] = {}
    offset = 0
    complete = False
    for _ in range(max_pages):
        res = index.get_documents({"fields": ["id", "sync_ts", "schema_ver"], "limit": step, "offset": offset})
        results = res.get("results") if isinstance(res, dict) else getattr(res, "results", None)
        if not results:
            complete = True
            break
        for item in results:
            if isinstance(item, dict):
                doc_id = item.get("id")
                raw_ts = item.get("sync_ts")
                raw_ver = item.get("schema_ver")
            else:
                doc_id = getattr(item, "id", None)
                raw_ts = getattr(item, "sync_ts", None)
                raw_ver = getattr(item, "schema_ver", None)
            clean_id = str(doc_id or "").strip()
            if not clean_id:
                continue
            sync_ts = (
                int(raw_ts)
                if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool)
                else None
            )
            schema_ver = (
                int(raw_ver)
                if isinstance(raw_ver, (int, float)) and not isinstance(raw_ver, bool)
                else None
            )
            meili_map[clean_id] = (sync_ts, schema_ver)
        offset += len(results)
        total = res.get("total") if isinstance(res, dict) else getattr(res, "total", None)
        if len(results) < step or (isinstance(total, int) and offset >= total):
            complete = True
            break
    return meili_map, complete


def sync_products_diff(
    mongo_db,
    *,
    page_size: int = 2000,
    batch_size: int = 1000,
    delete_batch_size: int = 1000,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, int]:
    """以 MongoDB `products` 为唯一真源执行 Fail-Closed 双向差量同步（新增/更新/删除与建索引自愈）。"""
    empty = {"upserted": 0, "deleted": 0, "skipped": 0}
    if mongo_db is None or not is_meili_available():
        return empty
    client = get_meili_client()
    if not client:
        return empty
    col = _resolve_products_collection(mongo_db)
    if col is None:
        return empty
    if not ensure_index_configured():
        return empty

    started = time.monotonic()
    try:
        cursor = col.find(_ACTIVE_PRODUCTS_QUERY, _SYNC_PROJECTION)
        mongo_meta: Dict[str, Tuple[Any, Any, int]] = {}
        for doc in cursor:
            if not isinstance(doc, dict):
                continue
            raw_pid = doc.get("product_id")
            clean_pid = str(raw_pid or "").strip()
            name = str(doc.get("name") or "").strip()
            if not clean_pid or not name:
                continue
            raw_platform = doc.get("platform")
            norm_platform = str(raw_platform or "other").strip().lower()
            doc_id = make_meili_doc_id(norm_platform, clean_pid)
            mongo_meta[doc_id] = (raw_platform, raw_pid, _extract_doc_sync_ts(doc))
    except Exception as exc:
        logger.warning("⚠️ 【Meilisearch对账跳过】读取 MongoDB 商品摘要失败: %s", format_exc_summary(exc))
        return empty

    index = client.index(INDEX_NAME)
    try:
        meili_map, complete = _fetch_meili_sync_map(index, page_size=page_size)
    except Exception as exc:
        if "index_not_found" in str(exc).lower():
            if not ensure_index_configured(force=True):
                return empty
            index = client.index(INDEX_NAME)
            meili_map, complete = {}, True
        else:
            _mark_unavailable()
            logger.warning("❌ 【Meilisearch对账拉取失败】: %s", format_exc_summary(exc))
            return empty

    if not complete:
        logger.warning("⚠️ 【Meilisearch对账中止】索引扫描未完成（超出分页上限），为防误删已跳过本轮同步")
        return empty

    stale_ids = [doc_id for doc_id in meili_map if doc_id not in mongo_meta]
    upsert_ids = [
        doc_id
        for doc_id, (_, _, m_ts) in mongo_meta.items()
        if meili_map.get(doc_id) != (m_ts, MEILI_SCHEMA_VERSION)
    ]
    skipped = len(mongo_meta) - len(upsert_ids)

    del_step = max(1, int(delete_batch_size))
    add_step = max(1, int(batch_size))
    deleted = 0
    upserted = 0

    try:
        for i in range(0, len(stale_ids), del_step):
            if stop_event is not None and stop_event.is_set():
                return {"upserted": upserted, "deleted": deleted, "skipped": skipped}
            chunk = stale_ids[i : i + del_step]
            index.delete_documents(chunk)
            deleted += len(chunk)

        by_platform: Dict[Any, List[Any]] = {}
        for doc_id in upsert_ids:
            raw_platform, raw_pid, _ = mongo_meta[doc_id]
            by_platform.setdefault(raw_platform, []).append(raw_pid)

        batch: List[Dict[str, Any]] = []

        def _flush_batch() -> None:
            nonlocal upserted, batch
            if not batch:
                return
            index.add_documents(batch)
            upserted += len(batch)
            batch = []

        stopped = False
        for raw_platform, pids in by_platform.items():
            for i in range(0, len(pids), 500):
                if stop_event is not None and stop_event.is_set():
                    stopped = True
                    break
                pid_chunk = pids[i : i + 500]
                docs_cursor = col.find(
                    {"platform": raw_platform, "product_id": {"$in": pid_chunk}, **_ACTIVE_PRODUCTS_QUERY}
                )
                for doc in docs_cursor:
                    if stop_event is not None and stop_event.is_set():
                        stopped = True
                        break
                    item = format_meili_doc(doc)
                    if item:
                        batch.append(item)
                        if len(batch) >= add_step:
                            _flush_batch()
                if stopped:
                    break
            if stopped:
                break

        if batch and not (stop_event is not None and stop_event.is_set()):
            _flush_batch()
    except Exception as exc:
        _mark_unavailable()
        logger.warning("❌ 【Meilisearch差量同步异常】: %s", format_exc_summary(exc))
        return {"upserted": upserted, "deleted": deleted, "skipped": skipped}

    elapsed = time.monotonic() - started
    if upserted > 0 or deleted > 0:
        logger.info(
            "🔄 【Meilisearch定时同步】新增/更新 %d 条，清理幽灵/下架 %d 条，已一致跳过 %d 条（耗时 %.2fs）",
            upserted, deleted, skipped, elapsed,
        )
    else:
        logger.debug("【Meilisearch定时同步】索引与数据库完全一致（跳过 %d 条，耗时 %.2fs）", skipped, elapsed)

    return {"upserted": upserted, "deleted": deleted, "skipped": skipped}


def sync_all_products(mongo_db, batch_size: int = 2000, progress_cb=None) -> int:
    """全量将 MongoDB products 集合同步到 Meilisearch"""
    client = get_meili_client()
    if not client or not is_meili_available():
        raise RuntimeError("Meilisearch 服务未就绪，无法执行全量同步")

    ensure_index_configured()
    index = client.index(INDEX_NAME)
    col = _resolve_products_collection(mongo_db)

    query = _ACTIVE_PRODUCTS_QUERY
    total = col.count_documents(query)
    logger.info("🚀 【Meilisearch全量同步开始】MongoDB待同步商品总数: %d 条", total)

    cursor = col.find(query).batch_size(batch_size)
    batch = []
    valid_ids = set()
    synced = 0

    for doc in cursor:
        item = format_meili_doc(doc)
        if item:
            valid_ids.add(item["id"])
            batch.append(item)

        if len(batch) >= batch_size:
            index.add_documents(batch)
            synced += len(batch)
            if progress_cb:
                progress_cb(synced, total)
            logger.info("📦 【Meilisearch同步中】已推送 %d / %d 条商品数据", synced, total)
            batch = []

    if batch:
        index.add_documents(batch)
        synced += len(batch)
        if progress_cb:
            progress_cb(synced, total)
        logger.info("📦 【Meilisearch同步中】已推送 %d / %d 条商品数据", synced, total)

    meili_map, complete = _fetch_meili_sync_map(index, page_size=max(2000, batch_size))
    if complete:
        stale_ids = [did for did in meili_map if did not in valid_ids]
        for idx in range(0, len(stale_ids), 1000):
            index.delete_documents(stale_ids[idx : idx + 1000])
        if stale_ids:
            logger.info("🧹 【Meilisearch全量同步清理】已移除 %d 条幽灵/已下架索引文档", len(stale_ids))

    logger.info("🎉 【Meilisearch全量同步完成】累计同步成功 %d 条商品", synced)
    return synced


class MeiliSyncWorker:
    """唯一后台定时双向同步守护线程：以 MongoDB `products` 为真源周期性对齐 Meilisearch。"""

    def __init__(
        self,
        target_provider,
        *,
        interval_seconds: float = DEFAULT_MEILI_SYNC_INTERVAL_SECONDS,
        initial_delay_seconds: float = DEFAULT_MEILI_SYNC_INITIAL_DELAY_SECONDS,
    ) -> None:
        self._target_provider = target_provider
        self.interval_seconds = max(0.05, float(interval_seconds))
        self.initial_delay_seconds = max(0.0, float(initial_delay_seconds))
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def wake(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="meili-sync-worker",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "【Meilisearch定时同步】后台双向同步守护线程已启动 (首轮延迟 %.0fs, 同步周期 %.0fs)",
            self.initial_delay_seconds,
            self.interval_seconds,
        )

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._thread = None

    def _run_loop(self) -> None:
        if self.initial_delay_seconds > 0 and self._stop_event.wait(timeout=self.initial_delay_seconds):
            return
        while not self._stop_event.is_set():
            try:
                target = self._target_provider() if callable(self._target_provider) else self._target_provider
                if target is not None:
                    sync_products_diff(target, stop_event=self._stop_event)
            except Exception as exc:
                logger.warning("【Meilisearch定时同步】后台同步巡检异常 | 异常<%s>", format_exc_summary(exc))
            self._wake_event.wait(timeout=self.interval_seconds)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
