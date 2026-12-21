# -*- coding: utf-8 -*-
"""
好价线报统一门禁层（单一真源）：
1. 【100% 确定非淘/京/拼平台过滤】：仅当百分百确认属于拼多多/京东/淘宝之外的平台时才过滤，绝不误杀；
2. 【宁缺毋滥 · 拒绝空壳单品】：没有完整详情、没有实质性教程说明或没有可操作外部电商锚点的空壳，绝不入库。
"""
from __future__ import annotations

import html as html_lib
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from models.deal_constants import _UNSUPPORTED_EXTERNAL_DOMAINS
from models.product import detect_platform_signal

SUPPORTED_PLATFORMS: Tuple[str, ...] = ("jd", "taobao", "pdd")

_SUPPORTED_MALL_KEYWORDS: Tuple[str, ...] = (
    "京东",
    "京喜",
    "淘宝",
    "天猫",
    "聚划算",
    "淘特",
    "拼多多",
)

# 仅包含 100% 确定不属于淘宝/京东/拼多多的独立平台或线下餐饮/网盘/软件渠道
CONFIRMED_UNSUPPORTED_MALLS: frozenset = frozenset({
    "唯品会",
    "美团",
    "美团外卖",
    "饿了么",
    "抖音",
    "抖音电商",
    "快手",
    "小红书",
    "亚马逊",
    "亚马逊中国",
    "亚马逊海外购",
    "海外购",
    "考拉海购",
    "网易严选",
    "严选",
    "苏宁",
    "苏宁易购",
    "小米有品",
    "当当",
    "当当网",
    "1688",
    "阿里巴巴",
    "得物",
    "毒",
    "闲鱼",
    "转转",
    "叮咚买菜",
    "朴朴",
    "盒马",
    "山姆",
    "沃尔玛",
    "永辉",
    "永辉生活",
    "多点",
    "顺丰优选",
    "屈臣氏官网",
    "肯德基",
    "麦当劳",
    "星巴克",
    "瑞幸",
    "霸王茶姬",
    "奈雪",
    "蜜雪冰城",
    "喜茶",
    "汉堡王",
    "必胜客",
    "滴滴",
    "携程",
    "飞猪",
    "去哪儿",
    "同程",
    "百度网盘",
    "阿里云盘",
    "夸克网盘",
    "苹果官网",
    "apple官网",
    "华为商城",
    "小米商城",
})

# 所有采集源站自身域名（不可视为商品电商跳转锚点）
SOURCE_SELF_HOSTS: frozenset = frozenset({
    "guangdiu.com",
    "iguangdiu.com",
    "xhhcds.cn",
    "haodanku.com",
    "xuandan.com",
    "0818tuan.com",
    "zzzdm.com",
    "m.zzzdm.com",
    "t.me",
    "ithome.com",
    "digi.ithome.com",
    "lapin.ithome.com",
    "go.ruanmei.com",
    "kiees.com",
    "niuza.com",
    "zdzdm.com",
    "baicaio.com",
    "lanpixia.com",
    "dataoke.com",
    "ffquan.cn",
    "guideofshopping.com",
    "fenxianglife.com",
    "xianbao.fun",
    "new.xianbao.fun",
})

CONFIRMED_UNSUPPORTED_HOSTS: Tuple[str, ...] = tuple(
    dict.fromkeys(
        [
            d
            for d in _UNSUPPORTED_EXTERNAL_DOMAINS
            if "/" not in d and d not in SOURCE_SELF_HOSTS
        ]
        + [
            "amazon.cn",
            "amazon.com",
            "suning.com",
            "kaola.com",
            "you.163.com",
            "xiaomiyoupin.com",
            "dangdang.com",
            "1688.com",
            "dewu.com",
            "poizon.com",
            "ele.me",
            "ctrip.com",
            "fliggy.com",
            "qunar.com",
            "apple.com",
            "apps.apple.com",
            "play.google.com",
            "vmall.com",
            "mi.com",
            "alipan.com",
            "aliyundrive.com",
            "pan.quark.cn",
            "pan.xunlei.com",
            "123pan.com",
            "lanzoui.com",
            "lanzoux.com",
            "lanzoup.com",
            "github.com",
            "store.steampowered.com",
            "epicgames.com",
            "iesdouyin.com",
            "mcdonalds.com.cn",
            "kfc.com.cn",
            "starbucks.com.cn",
        ]
    )
)

_IMAGE_EXTENSIONS: Tuple[str, ...] = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".svg",
)


def normalize_explicit_platform_code(raw_code: Any) -> str:
    s = str(raw_code or "").strip().lower()
    if not s or s in ("unknown", "other", "all", "none"):
        return ""
    if s in ("tb", "tmall", "taobao"):
        return "taobao"
    if s in ("jd", "jingdong"):
        return "jd"
    if s in ("pdd", "pinduoduo", "yangkeduo"):
        return "pdd"
    return s


def unwrap_known_redirect_url(url_str: str) -> str:
    """提取已知内部跳转链（如 guangdiu/iguangdiu to.php?u=...）中的真实目标 URL。"""
    s = html_lib.unescape(str(url_str or "")).strip()
    if not s:
        return ""
    try:
        parts = urlsplit(s)
        host = (parts.hostname or "").lower()
        if "guangdiu.com" in host and parts.path.endswith("to.php"):
            qs = parse_qs(parts.query)
            if qs.get("u"):
                inner = unquote(str(qs["u"][0] or "")).strip()
                if inner.startswith(("http://", "https://")):
                    return inner
    except Exception:
        pass
    return s


def is_host_match(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def is_confirmed_unsupported_deal(
    *,
    platform_code: str = "",
    mall_name: str = "",
    links: Optional[List[Dict[str, Any]]] = None,
    tokens: Optional[List[str]] = None,
) -> bool:
    """
    【100% 确定非淘/京/拼平台过滤器 · 防误杀铁律】：
    仅当平台信号【百分百确定】属于拼多多/京东/淘宝之外的平台时返回 True；
    凡存在任何淘京拼正面信号（口令或受支持电商外链），或平台归属尚不明确，一律返回 False 放行。
    """
    norm_code = normalize_explicit_platform_code(platform_code)
    if norm_code and norm_code not in SUPPORTED_PLATFORMS:
        return True

    if tokens and any(str(t or "").strip() for t in tokens):
        for tk in tokens:
            if detect_platform_signal(tk) in SUPPORTED_PLATFORMS:
                return False

    dest_hosts: List[str] = []
    for lk in links or []:
        if not isinstance(lk, dict):
            continue
        raw_u = str(lk.get("url") or "").strip()
        if not raw_u.startswith(("http://", "https://")):
            continue
        u = unwrap_known_redirect_url(raw_u)
        try:
            parts = urlsplit(u)
            host = (parts.hostname or "").strip().lower()
            path_low = (parts.path or "").lower()
        except Exception:
            continue
        if not host or path_low.endswith(_IMAGE_EXTENSIONS):
            continue
        if any(is_host_match(host, self_h) for self_h in SOURCE_SELF_HOSTS):
            continue
        if detect_platform_signal(u) in SUPPORTED_PLATFORMS:
            return False
        dest_hosts.append(host)

    clean_mall = re.sub(r"\s+", "", str(mall_name or "")).strip()
    if clean_mall:
        if any(kw in clean_mall for kw in _SUPPORTED_MALL_KEYWORDS):
            return False
        mall_low = clean_mall.lower()
        if mall_low in CONFIRMED_UNSUPPORTED_MALLS or clean_mall in CONFIRMED_UNSUPPORTED_MALLS:
            return True
        first_seg = re.split(r"[·•\-|/]+", clean_mall)[0].strip()
        if first_seg and (
            first_seg in CONFIRMED_UNSUPPORTED_MALLS
            or first_seg.lower() in CONFIRMED_UNSUPPORTED_MALLS
        ):
            return True

    if norm_code in SUPPORTED_PLATFORMS:
        return False

    if dest_hosts and all(
        any(is_host_match(host, bad) for bad in CONFIRMED_UNSUPPORTED_HOSTS)
        for host in dest_hosts
    ):
        return True

    return False


def is_record_confirmed_unsupported(record: Dict[str, Any]) -> bool:
    """对标准化线报记录执行统一的非淘京拼平台确定性过滤检查。"""
    if not isinstance(record, dict):
        return True
    return is_confirmed_unsupported_deal(
        platform_code=str(record.get("platform") or ""),
        mall_name=str(record.get("mall_name") or ""),
        links=record.get("extracted_links") or [],
        tokens=record.get("extracted_tokens") or [],
    )


def _has_external_actionable_link(links: List[Dict[str, Any]]) -> bool:
    for lk in links:
        if not isinstance(lk, dict):
            continue
        if str(lk.get("item_id") or "").strip():
            return True
        raw_u = str(lk.get("url") or "").strip()
        if not raw_u:
            continue
        if not raw_u.startswith(("http://", "https://")):
            # 非 HTTP 剪贴板口令等可直接作为锚点
            return True
        try:
            parts = urlsplit(raw_u)
            host = (parts.hostname or "").strip().lower()
            path_low = (parts.path or "").lower()
        except Exception:
            continue
        if not host or path_low.endswith(_IMAGE_EXTENSIONS):
            continue
        if any(is_host_match(host, self_h) for self_h in SOURCE_SELF_HOSTS):
            continue
        return True
    return False


def has_valid_detail_and_tutorial(record: Dict[str, Any], min_text_chars: int = 4) -> bool:
    """
    【宁缺毋滥 · 拒绝空壳单品门禁】：
    验证线报记录既已拿到完整详情 (`has_full_detail=True`)，又包含实质性的爆料教程/方案文本与可操作外部购买锚点。
    """
    if not isinstance(record, dict) or not record.get("has_full_detail"):
        return False

    links = [lk for lk in (record.get("extracted_links") or []) if isinstance(lk, dict) and (lk.get("url") or lk.get("item_id"))]
    tokens = [str(tk).strip() for tk in (record.get("extracted_tokens") or []) if str(tk or "").strip()]
    if not (_has_external_actionable_link(links) or tokens):
        return False

    tut = str(record.get("tutorial_text") or "").strip()
    if not tut or "[详情拉取异常" in tut:
        return False

    stripped = re.sub(r"\[(?:群聊晒单/教程图片|教程图片):[^\]]*\]", " ", tut)
    stripped = re.sub(r"https?://\S+", " ", stripped)
    stripped = re.sub(r"\s+", "", stripped)
    if len(stripped) >= min_text_chars:
        return True

    hot = record.get("hot_metrics") if isinstance(record.get("hot_metrics"), dict) else {}
    return bool(hot.get("video_tutorial_url"))


# ==============================================================================
# 统一高有效密度预过滤门禁（单一真源 · 供混合社区/微信群/TG适配器复用）
# ==============================================================================
_STANDALONE_FILLER_RE = re.compile(
    r"(?:^\s*(?:☝|👆|⬆️?|【?凑单|2[、.．\s]*凑\s*\d*件|\d+[、.．\s]*凑单)"
    r"|楼上.{0,12}凑单(?:参考)?"
    r"|凑\s*\d+\s*件[，,\s]*(?:可退|退掉|退了|拍完后退)"
    r"|仅凑单|防身凑单)",
    re.I | re.M,
)

_EXPLICIT_PRICE_HINT_RE = re.compile(
    r"(?:💰|到手|折合?|仅需|神价|礼金|拍\d件)\s*\d+(?:\.\d+)?"
    r"|\d+(?:\.\d+)?\s*(?:元|亓|块|r\b)",
    re.I,
)

_COUPON_OR_FILLER_BLOCK_RE = re.compile(
    r"(?:凑单|可退|拍完后退|退了|楼上|凑\d+件|领\d+-\d+|领券|消费券|加补券|补贴券|礼金券|秒杀入口|会场)",
    re.I,
)

_UNIT_PRICE_HINT_RE = re.compile(
    r"💰\s*\d+|\d+(?:\.\d+)?\s*(?:亓|元|块)/(?:件|袋|包|瓶|箱|支|斤|盒|提|罐)",
    re.I,
)

_MULTI_EXPLICIT_COMBO_RE = re.compile(
    r"(?:各自拍\s*1|这(?:两|三|几)款一起拍|方案汇总|买\s*3\s*免\s*1\s*方案汇总)",
    re.I,
)

_SCHEDULED_TRAILER_RE = re.compile(
    r"(?:(?:^|[\s【\[])(?:今晚|明晚|明天|今日|明日)?\s*\d{1,2}\s*点(?:\d{2})?(?:[\s】\]/]|开抢|准时|双倍|前\d+单|抢|秒杀|豪车|伯希和|骆驼|波司登|u先|京东|pdd|拼团)"
    r"|(?:10点|18点|20点)\s*/\s*(?:18点|20点)"
    r"|(?:明晚|明天|今晚)\s*\d{1,2}\s*点)",
    re.I,
)

_ANCHOR_URL_RE = re.compile(r"https?://[^\s<>\"'\]）】]+", re.I)


def has_strong_ecommerce_anchor(
    links: Optional[List[Dict[str, Any]]] = None,
    tokens: Optional[List[str]] = None,
    *,
    allow_coupon_only: bool = False,
) -> bool:
    """
    【通用强链门禁 U2 · 单一真源】：
    要求记录至少包含一个明确归属淘宝/京东/拼多多的商品链接或有效口令；
    默认拒绝仅包含 `coupon.m.jd.com` 领券页而无具体商品链/口令的纯防身领券广播，
    彻底拦截银行红包、支付宝、微信私域小程序 (`c1s.cn`/`mp://`) 与无链水帖进入 AI。
    """
    for tk in tokens or []:
        t = str(tk or "").strip()
        if t and detect_platform_signal(t) in SUPPORTED_PLATFORMS:
            return True

    has_supported_url = False
    has_non_coupon_supported_url = False
    for lk in links or []:
        if not isinstance(lk, dict):
            continue
        raw_u = str(lk.get("url") or "").strip()
        if not raw_u:
            continue
        u = unwrap_known_redirect_url(raw_u)
        if not u.startswith(("http://", "https://")):
            if detect_platform_signal(u) in SUPPORTED_PLATFORMS:
                return True
            continue
        try:
            parts = urlsplit(u)
            host = (parts.hostname or "").strip().lower()
            path_low = (parts.path or "").lower()
        except Exception:
            continue
        if not host or path_low.endswith(_IMAGE_EXTENSIONS):
            continue
        if any(is_host_match(host, self_h) for self_h in SOURCE_SELF_HOSTS):
            continue
        if detect_platform_signal(u) in SUPPORTED_PLATFORMS:
            has_supported_url = True
            if "coupon.m.jd.com" not in host:
                has_non_coupon_supported_url = True

    if has_non_coupon_supported_url:
        return True
    return bool(allow_coupon_only and has_supported_url)


def is_standalone_filler_text(
    text_segments: Optional[List[str]] = None,
    full_text: str = "",
) -> bool:
    """识别独立发布的纯凑单/可退参考件（避免送进 AI 后触发 ERR_AI2_MAIN_DEAD_ONLY_FILLER）。"""
    segs = [str(s or "").strip() for s in (text_segments or []) if str(s or "").strip()]
    txt = str(full_text or "").strip() or "\n".join(segs).strip()
    if not txt:
        return False
    if segs:
        non_filler = [s for s in segs if not (_STANDALONE_FILLER_RE.search(s) and len(s) < 90)]
        if not non_filler:
            return True
        if len(segs) == 1 and _STANDALONE_FILLER_RE.search(segs[0]) and not _EXPLICIT_PRICE_HINT_RE.search(segs[0]):
            return True
        return False
    return bool(_STANDALONE_FILLER_RE.search(txt) and len(txt) < 90 and not _EXPLICIT_PRICE_HINT_RE.search(txt))


def is_multi_product_bundle_text(
    text_segments: Optional[List[str]] = None,
    full_text: str = "",
    *,
    max_text_segments: int = 6,
) -> bool:
    """
    识别单帖混排多款独立主品的合集/群聊合包帖（避免白耗 AI-1 后触发 ERR_MULTI_PRODUCT_COLLECTION）。
    保留合法的「1 主品 + 1 领券链 + 1 凑单件」结构，绝不误杀常规凑单攻略。
    """
    from models.product import extract_all_tokens

    segs = [str(s or "").strip() for s in (text_segments or []) if str(s or "").strip()]
    txt = str(full_text or "").strip() or "\n".join(segs).strip()
    if not txt:
        return False
    if max_text_segments > 0 and len(segs) >= max_text_segments:
        return True
    if _MULTI_EXPLICIT_COMBO_RE.search(txt):
        return True

    blocks_to_scan = segs if segs else [txt]
    non_cf_anchors = 0
    priced_blocks = 0
    for seg in blocks_to_scan:
        for blk in re.split(r"\n\s*(?=[-\—•·]|(?:\d|[①②③④⑤⑥⑦⑧⑨⑩❶❷❸❹❺])[、.．\s]|【)", seg):
            b = blk.strip()
            if not b:
                continue
            b_tks = set(extract_all_tokens(b))
            b_urls = {
                m.group(0).rstrip(".,;，。；!！…")
                for m in _ANCHOR_URL_RE.finditer(b)
                if detect_platform_signal(m.group(0)) in SUPPORTED_PLATFORMS
                and "coupon.m.jd.com" not in m.group(0).lower()
            }
            anc_cnt = len(b_tks) + len(b_urls)
            if anc_cnt == 0:
                continue
            is_cf = bool(_COUPON_OR_FILLER_BLOCK_RE.search(b)) and not bool(_UNIT_PRICE_HINT_RE.search(b))
            if not is_cf:
                non_cf_anchors += anc_cnt
                if _EXPLICIT_PRICE_HINT_RE.search(b):
                    priced_blocks += 1

    return non_cf_anchors >= 2 or priced_blocks >= 2


def is_scheduled_trailer_text(title: str = "", text: str = "") -> bool:
    """识别明确的未来整点蹲抢/开抢预告帖（显式按频道开启，避免占用 AI 清洗当下买不到的预告）。"""
    head = f"{str(title or '').strip()}\n{str(text or '').strip()[:80]}".strip()
    if not head:
        return False
    return bool(_SCHEDULED_TRAILER_RE.search(head))
