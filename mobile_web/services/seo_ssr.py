# -*- coding: utf-8 -*-
"""列表驱动的动态 SSR 好价榜、/group_help 折叠文本速览与动态 Sitemap（纯只读）。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import html
import json
import os
import re
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, Hashable, Iterator, List, Optional, Sequence, Tuple

from cache_utils import ThreadSafeTTLCache
from config import logger
from infrastructure.logging_utils import format_exc_summary

SITE_HOST = "www.shop.easyeverything.cn"
SITE_ORIGIN = f"https://{SITE_HOST}"
OG_IMAGE_URL = f"{SITE_ORIGIN}/static/icons/icon-512.png?v=20261111-1"
ICON_192_PATH = "/static/icons/icon-192.png?v=20261111-1"
ICP_RECORD = "蜀ICP备2026073570号-1"
ICP_URL = "https://beian.miit.gov.cn/"
MPS_RECORD = "川公网安备51010002000104号"
MPS_URL = "https://beian.mps.gov.cn/#/query/webSearch?code=51010002000104"
MPS_ICON_PATH = "/static/icons/mps-beian.png?v=20261111-1"
BRAND_NAME = "好价商品"
MAX_TABLE_ITEMS = 15
MAX_GROUP_HELP_ITEMS = 15
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")

GROUP_ORDER: Tuple[str, ...] = ("纸品清洁", "乳饮粮油", "个护母婴宠物", "高搜大牌")
GROUP_ANCHORS: Dict[str, str] = {
    "纸品清洁": "cat-clean",
    "乳饮粮油": "cat-food",
    "个护母婴宠物": "cat-care",
    "高搜大牌": "cat-brand",
}

STATIC_GUIDE_FILES: Tuple[Tuple[str, str, str], ...] = (
    ("pdd-duorentuan.html", "weekly", "0.8"),
    ("hidden-coupon.html", "weekly", "0.8"),
    ("unit-price-guide.html", "monthly", "0.8"),
    ("chouzhi-jisuanqi.html", "monthly", "0.8"),
    ("niunai-jisuanqi.html", "monthly", "0.8"),
    ("xiyiye-jisuanqi.html", "monthly", "0.8"),
    ("zhiniaoku-jisuanqi.html", "monthly", "0.8"),
    ("manjian-coudan.html", "monthly", "0.8"),
    ("extension-privacy.html", "monthly", "0.4"),
)

CALCULATOR_TOOL_LINKS: Tuple[Tuple[str, str], ...] = (
    ("/guide/chouzhi-jisuanqi.html", "抽纸每100抽计算器"),
    ("/guide/niunai-jisuanqi.html", "纯牛奶每升计算器"),
    ("/guide/xiyiye-jisuanqi.html", "洗衣液每斤计算器"),
    ("/guide/zhiniaoku-jisuanqi.html", "纸尿裤单片计算器"),
    ("/guide/manjian-coudan.html", "满减凑单退款计算器"),
    ("/guide/unit-price-guide.html", "日用品通用单价计算器"),
)

_TOPIC_CALCULATOR_MAP: Dict[str, Tuple[str, str]] = {
    "chouzhi": ("/guide/chouzhi-jisuanqi.html", "抽纸每100抽单价计算器"),
    "weida": ("/guide/chouzhi-jisuanqi.html", "抽纸每100抽单价计算器"),
    "qingfeng": ("/guide/chouzhi-jisuanqi.html", "抽纸每100抽单价计算器"),
    "chunniunai": ("/guide/niunai-jisuanqi.html", "纯牛奶每升单价计算器"),
    "telunsu": ("/guide/niunai-jisuanqi.html", "纯牛奶每升单价计算器"),
    "jindian": ("/guide/niunai-jisuanqi.html", "纯牛奶每升单价计算器"),
    "yinyongshui": ("/guide/niunai-jisuanqi.html", "牛奶饮品每升单价计算器"),
    "xiyiye": ("/guide/xiyiye-jisuanqi.html", "洗衣液每斤单价计算器"),
    "lanyueliang": ("/guide/xiyiye-jisuanqi.html", "洗衣液每斤单价计算器"),
    "zhiniaoku": ("/guide/zhiniaoku-jisuanqi.html", "纸尿裤单片价格计算器"),
}

_STATIC_GUIDE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "guide")


@dataclass(frozen=True)
class SeoTopic:
    slug: str
    keyword: str
    group: str
    unit_hint: str
    custom_tip: str
    sub_terms: Tuple[str, ...]


# 24 个全手工校对的高搜高库存词条（零程序乱拼垃圾词，扩词只需按格式加一行）
_RAW_TOPICS: Tuple[Tuple[str, str, str, str, str, Tuple[str, ...]], ...] = (
    ("chouzhi", "抽纸", "纸品清洁", "元/100抽", "抽纸别按「张数」比价（100抽3层常标成300张），统一折算每100抽实价并看清S/M/L纸幅。", ("抽纸整箱", "婴儿抽纸", "加厚抽纸", "抽纸隐藏券")),
    ("juanzhi", "卷纸", "纸品清洁", "元/斤", "有芯卷纸与无芯卷纸单卷克重差别大，先看整提总克重再折算每斤多少钱。", ("无芯卷纸", "有芯卷纸", "家用卷纸", "卷纸优惠券")),
    ("shicezhi", "湿厕纸", "纸品清洁", "元/10抽", "湿厕纸留意单包40抽或80抽规格与可冲散材质，家庭装搭配隐藏券更省。", ("可冲散湿厕纸", "家用湿厕纸", "便携湿厕纸", "湿厕纸优惠券")),
    ("xiyiye", "洗衣液", "纸品清洁", "元/斤", "大瓶+补充装往往是性价比主力，先算总斤数再对比淘宝/京东/拼多多隐藏券。", ("洗衣液大桶装", "除菌洗衣液", "洗衣液补充装", "洗衣液隐藏券")),
    ("xiyiningzhu", "洗衣凝珠", "纸品清洁", "元/颗", "洗衣凝珠按单颗克重（如8g与12g多腔）和总颗数算单价，盒装补充袋常有隐形差价。", ("三腔洗衣凝珠", "留香洗衣凝珠", "除螨洗衣凝珠", "洗衣凝珠优惠券")),
    ("lajidai", "垃圾袋", "纸品清洁", "元/10只", "别只看卷数或只数，重点对比加厚丝数（如1.2丝/1.5丝）与平底承重尺寸。", ("加厚抽绳垃圾袋", "家用手提垃圾袋", "大号垃圾袋", "垃圾袋优惠券")),
    ("xilianjin", "洗脸巾", "纸品清洁", "元/包", "对比珍珠纹与平纹克重厚度，大卷抽取装配合拍多件满减往往单包更省。", ("加厚洗脸巾", "抽取式洗脸巾", "珍珠纹洗脸巾", "洗脸巾优惠券")),
    ("xijiejing", "洗洁精", "纸品清洁", "元/斤", "认准食品级洗洁精大桶+补充瓶组合，算清每斤实价后再领店铺暗券下单。", ("食品级洗洁精", "大桶洗洁精", "洗洁精补充装", "洗洁精优惠券")),
    ("xifashui", "洗发水", "纸品清洁", "元/100ml", "旗舰店正装常送小样或叠加两件折，按总毫升数折算单价才不被赠品字面绕晕。", ("控油去屑洗发水", "无硅油洗发水", "洗发水官方旗舰店", "洗发水优惠券")),
    ("chunniunai", "纯牛奶", "乳饮粮油", "元/升(L)", "注意单盒200ml与250ml区别，用「总升数」算清每升多少钱，并核对近效期与新日期。", ("250ml纯牛奶", "全脂纯牛奶", "纯牛奶官方旗舰店", "纯牛奶百亿补贴")),
    ("suannai", "酸奶", "乳饮粮油", "元/斤", "常温酸奶与低温鲜酸奶保质期不同，看清净含量克重与无蔗糖配料表。", ("无蔗糖酸奶", "常温老酸奶", "低温酸奶", "酸奶百亿补贴")),
    ("yinyongshui", "饮用水", "乳饮粮油", "元/升(L)", "区分350ml、550ml与5L大桶装，按每升单价对比整箱包邮券后价更清晰。", ("矿泉水整箱", "550ml饮用水", "5L桶装水", "饮用水优惠券")),
    ("dami", "大米", "乳饮粮油", "元/斤", "重点核对执行标准（如GB/T 19266五常米）与5kg/10kg净重，认准旗舰店当年新米。", ("五常大米10斤", "长粒香大米", "真空装大米", "大米百亿补贴")),
    ("shiyongyou", "食用油", "乳饮粮油", "元/升(L)", "区分4L与5L桶装，优先看一级物理压榨与非转基因标识，算清每升再凑满减。", ("花生油5L", "非转基因菜籽油", "物理压榨玉米油", "食用油隐藏券")),
    ("kafei", "咖啡", "乳饮粮油", "元/杯", "冻干咖啡与挂耳咖啡按单杯（或单条2g/3g）折算，整盒装常有店铺隐藏满减券。", ("黑咖啡0脂", "冻干黑咖啡", "挂耳黑咖啡", "黑咖啡优惠券")),
    ("weishengjin", "卫生巾", "个护母婴宠物", "元/片", "别看整包数量，把日用/夜用/护垫分开按单价核算，官方旗舰店组合装常暗藏大券。", ("纯棉卫生巾", "日夜组合卫生巾", "安睡裤", "卫生巾官方旗舰店")),
    ("zhiniaoku", "纸尿裤", "个护母婴宠物", "元/片", "同品牌NB/S/M/L/XL码单包片数不同，先按码数算清每片多少钱再对比试用装。", ("超薄透气纸尿裤", "拉拉裤大包装", "婴儿纸尿裤试用装", "纸尿裤优惠券")),
    ("yagao", "牙膏", "个护母婴宠物", "元/100g", "看清单支克重与是否含氟及抗敏成分，多支家庭囤货装领券往往折合一半以下。", ("抗敏感牙膏", "清新口气牙膏", "儿童含氟牙膏", "牙膏优惠券")),
    ("maoliang", "猫粮", "个护母婴宠物", "元/斤", "按净重公斤数算清每斤单价，重点对比粗蛋白占比与旗舰店溯源授权，百亿补贴多人团常降价。", ("全价成猫粮", "幼猫粮试吃装", "无谷猫粮", "猫粮百亿补贴")),
    ("weida", "维达抽纸", "高搜大牌", "元/100抽", "维达超韧、细韧与棉韧纸幅和克重不同，按每100抽比三平台暗券更不容易买贵。", ("维达超韧抽纸", "维达棉韧抽纸", "维达抽纸100抽", "维达官方旗舰店")),
    ("qingfeng", "清风抽纸", "高搜大牌", "元/100抽", "清风原木纯品与花萃系列抽数差异大，S码与M码分清后再比每100抽实价。", ("清风原木抽纸", "清风黑金抽纸", "清风抽纸整箱", "清风官方旗舰店")),
    ("telunsu", "特仑苏纯牛奶", "高搜大牌", "元/升(L)", "特仑苏梦幻盖（250ml）与利乐苗条装口感和蛋白含量不同，认准250ml×16盒等标准箱折算每升。", ("特仑苏梦幻盖", "特仑苏有机纯牛奶", "特仑苏250ml", "特仑苏百亿补贴")),
    ("jindian", "金典纯牛奶", "高搜大牌", "元/升(L)", "金典纯牛奶、有机奶与娟姗系列价格梯度明显，看清盒数（12盒/16盒/24盒）比总升数最稳。", ("金典有机纯牛奶", "金典梦幻盖", "金典娟姗纯牛奶", "金典百亿补贴")),
    ("lanyueliang", "蓝月亮洗衣液", "高搜大牌", "元/斤", "蓝月亮深层洁净与至尊浓缩配方用量不同，普通型按斤算价、浓缩型按可洗次数对比。", ("蓝月亮深层洁净", "蓝月亮至尊浓缩", "蓝月亮补充装", "蓝月亮官方旗舰店")),
)


def _build_topics() -> Tuple[SeoTopic, ...]:
    items: List[SeoTopic] = []
    seen = set()
    for slug, kw, grp, unit, tip, subs in _RAW_TOPICS:
        if not _SAFE_SLUG_RE.fullmatch(slug) or slug in seen or grp not in GROUP_ANCHORS:
            raise ValueError(f"SEO 词条配置非法: {slug!r}")
        seen.add(slug)
        items.append(SeoTopic(slug=slug, keyword=kw, group=grp, unit_hint=unit, custom_tip=tip, sub_terms=subs))
    return tuple(items)


SEO_TOPICS: Tuple[SeoTopic, ...] = _build_topics()
_TOPIC_BY_SLUG: Dict[str, SeoTopic] = {t.slug: t for t in SEO_TOPICS}
_TOPICS_BY_GROUP: Dict[str, Tuple[SeoTopic, ...]] = {
    grp: tuple(t for t in SEO_TOPICS if t.group == grp) for grp in GROUP_ORDER
}


def has_topic_slug(slug: str) -> bool:
    return str(slug or "").strip().lower() in _TOPIC_BY_SLUG


def get_topic_by_slug(slug: str) -> Optional[SeoTopic]:
    return _TOPIC_BY_SLUG.get(str(slug or "").strip().lower())


def list_topics() -> Tuple[SeoTopic, ...]:
    return SEO_TOPICS


class KeyedSingleFlight:
    """轻量按键单飞锁：同 key 并发冷穿透只查一次库。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: Dict[Hashable, threading.Lock] = {}
        self._refs: Dict[Hashable, int] = {}

    @contextmanager
    def lock_for(self, key: Hashable) -> Iterator[None]:
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
            self._refs[key] = self._refs.get(key, 0) + 1
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._guard:
                rem = self._refs.get(key, 1) - 1
                if rem <= 0:
                    self._refs.pop(key, None)
                    self._locks.pop(key, None)
                else:
                    self._refs[key] = rem


_DEAL_PAGE_CACHE = ThreadSafeTTLCache(maxsize=64, ttl=1800)
_DEAL_EMPTY_CACHE = ThreadSafeTTLCache(maxsize=64, ttl=60)
_DEALS_INDEX_CACHE = ThreadSafeTTLCache(maxsize=4, ttl=1800)
_SITEMAP_CACHE = ThreadSafeTTLCache(maxsize=4, ttl=1800)
_GROUP_HELP_SSR_CACHE = ThreadSafeTTLCache(maxsize=4, ttl=180)
_HOME_SSR_CACHE = ThreadSafeTTLCache(maxsize=4, ttl=180)
_SINGLEFLIGHT = KeyedSingleFlight()

ProductFetcher = Callable[[str, int], List[Dict[str, Any]]]
GroupHelpFetcher = Callable[[int], List[Dict[str, Any]]]


def clear_seo_ssr_caches() -> None:
    """清空全部 SEO SSR、首页速览与 /group_help 速览缓存。"""
    for cache in (
        _DEAL_PAGE_CACHE,
        _DEAL_EMPTY_CACHE,
        _DEALS_INDEX_CACHE,
        _SITEMAP_CACHE,
        _GROUP_HELP_SSR_CACHE,
        _HOME_SSR_CACHE,
    ):
        cache.clear()


def _positive_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return round(num, 2) if num > 0 else None


def _fmt_price(val: float) -> str:
    return f"{float(val):.2f}".rstrip("0").rstrip(".") or "0"


def _json_ld_tag(payload: Dict[str, Any]) -> str:
    dumped = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return f'<script type="application/ld+json">{dumped}</script>'


def _default_product_fetcher(keyword: str, limit: int = MAX_TABLE_ITEMS) -> List[Dict[str, Any]]:
    """纯只读直查仓储层：绝不经过 get_boom_products / DetailPrefetcher，零上游配额与缓存副作用。"""
    if os.environ.get("MOBILE_WEB_OFFLINE_MODE") == "1":
        return []
    try:
        from api.home import product_service

        res = product_service.repo.query_boom_products(
            platform="all",
            keyword=keyword,
            sort_by="score",
            page=1,
            page_size=limit,
        )
        rows = res.get("data") if isinstance(res, dict) else []
        if not isinstance(rows, list):
            return []
        return [
            it for it in rows
            if isinstance(it, dict) and str(it.get("name") or "").strip() and _positive_float(it.get("price")) is not None
        ][:limit]
    except Exception as exc:
        logger.warning("【SEO动态页】只读查库[%s]异常 | 异常<%s>", keyword, format_exc_summary(exc))
        return []


def _default_group_help_fetcher(limit: int = MAX_GROUP_HELP_ITEMS) -> List[Dict[str, Any]]:
    if os.environ.get("MOBILE_WEB_OFFLINE_MODE") == "1":
        return []
    try:
        from api.group_help import group_help_service

        res = group_help_service.list_groups(keyword="", filter_mode="active", offset=0, limit=limit)
        rows = res.get("items") if isinstance(res, dict) else []
        return [it for it in rows if isinstance(it, dict)][:limit] if isinstance(rows, list) else []
    except Exception as exc:
        logger.warning("【多人团SSR】读取活跃拼团异常 | 异常<%s>", format_exc_summary(exc))
        return []


def _normalize_item_rows(raw_items: Sequence[Dict[str, Any]], limit: int = MAX_TABLE_ITEMS) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    seen = set()
    plat_map = {"taobao": "淘宝", "tb": "淘宝", "jd": "京东", "pdd": "拼多多"}
    for it in raw_items or ():
        if not isinstance(it, dict):
            continue
        name = re.sub(r"\s+", " ", str(it.get("name") or "")).strip()
        price = _positive_float(it.get("price"))
        if not name or price is None:
            continue
        key = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", name.lower())[:40]
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        plat_name = str(it.get("platform_name") or "").strip() or plat_map.get(str(it.get("platform") or "").strip().lower(), "电商平台")
        orig = _positive_float(it.get("original_price"))
        coupon = _positive_float(it.get("coupon_amount")) or (round(orig - price, 2) if orig is not None and orig > price else 0.0)
        badge = str(it.get("highlight_badge") or it.get("deal_highlight") or "").strip() or (
            f"隐藏券减 ¥{_fmt_price(coupon)}" if coupon > 0 else "官方直降实价"
        )
        cleaned.append({"name": name, "platform_name": plat_name, "price": price, "badge": badge})
        if len(cleaned) >= limit:
            break
    return cleaned


def _render_page_head(title: str, desc: str, og_desc: str, canonical: str, json_lds: Sequence[Dict[str, Any]]) -> str:
    title_e, desc_e = html.escape(title), html.escape(desc, quote=True)
    og_e, can_e = html.escape(og_desc, quote=True), html.escape(canonical, quote=True)
    ld_html = "".join(_json_ld_tag(p) for p in json_lds)
    return (
        "<head>\n"
        '  <meta charset="UTF-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        '  <meta name="applicable-device" content="pc,mobile">\n'
        f"  <title>{title_e}</title>\n"
        f'  <meta name="description" content="{desc_e}">\n'
        f'  <link rel="canonical" href="{can_e}">\n'
        f'  <meta itemprop="name" content="{html.escape(title, quote=True)}">\n'
        f'  <meta itemprop="description" content="{og_e}">\n'
        f'  <meta itemprop="image" content="{OG_IMAGE_URL}">\n'
        '  <meta property="og:type" content="website">\n'
        f'  <meta property="og:site_name" content="{BRAND_NAME}">\n'
        f'  <meta property="og:title" content="{html.escape(title, quote=True)}">\n'
        f'  <meta property="og:description" content="{og_e}">\n'
        f'  <meta property="og:url" content="{can_e}">\n'
        f'  <meta property="og:image" content="{OG_IMAGE_URL}">\n'
        '  <meta name="twitter:card" content="summary">\n'
        f'  <link rel="icon" type="image/png" sizes="192x192" href="{ICON_192_PATH}">\n'
        '  <link rel="stylesheet" href="/guide/guide.css">\n'
        f"  {ld_html}\n"
        "</head>"
    )


def _common_footer_html(extra_links: Sequence[Tuple[str, str]] = ()) -> str:
    links = list(extra_links) + [
        ("/", "好价商品首页"),
        ("/deals/", "24类实时好价榜"),
        ("/group_help", "拼多多多人团互助"),
        ("/guide/hidden-coupon.html", "隐藏券查法"),
        ("/guide/unit-price-guide.html", "单价对比计算器"),
        ("/guide/pdd-duorentuan.html", "多人团防被鸽指南"),
    ]
    seen, parts = set(), []
    for href, label in links:
        if href not in seen:
            seen.add(href)
            parts.append(f'<a href="{html.escape(href, quote=True)}">{html.escape(label)}</a>')
    return (
        '<footer class="g-footer">\n'
        f'  <nav class="g-footer-nav" aria-label="更多实用页面">{"".join(parts)}</nav>\n'
        f'  <div>{BRAND_NAME}（微信公众号：{BRAND_NAME}） · 成都东部新区便易屋信息技术咨询经营部</div>\n'
        '  <div class="g-footer-records">\n'
        f'    <a href="{ICP_URL}" target="_blank" rel="noopener noreferrer">{ICP_RECORD}</a>\n'
        f'    <a class="mps-beian-link" href="{MPS_URL}" rel="noreferrer" target="_blank"><img class="mps-beian-icon" src="{MPS_ICON_PATH}" alt="公安联网备案图标" width="14" height="14">{MPS_RECORD}</a>\n'
        "  </div>\n"
        "</footer>"
    )


def _render_topic_page(topic: SeoTopic, items: Sequence[Dict[str, Any]], now_ts: float) -> str:
    kw, kw_esc = topic.keyword, html.escape(topic.keyword, quote=True)
    slug_esc = html.escape(topic.slug, quote=True)
    canonical = f"{SITE_ORIGIN}/deals/{topic.slug}.html"
    search_href = f"/?q={urllib.parse.quote(kw)}"
    updated_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M")

    if items:
        prices = [it["price"] for it in items]
        min_p, max_p = _fmt_price(min(prices)), _fmt_price(max(prices))
        title = f"{kw}今日低价与隐藏优惠券（低至¥{min_p}起） - {kw}多少钱划算 | {BRAND_NAME}"
        desc = f"{kw}多少钱划算？{BRAND_NAME}实时汇总淘宝、京东、拼多多在售 {len(items)} 款{kw}隐藏优惠券与券后价（¥{min_p}起），按{topic.unit_hint}比价并支持拼多多多人团互助，直跳官方 App 下单。"
        og_desc = f"今日在售 {len(items)} 款{kw}，券后 ¥{min_p} 起，按{topic.unit_hint}算清实价并查隐藏券。"
        meta_bar = f"更新于 {updated_str} · 在售 <strong>{len(items)}</strong> 款 · 参考价 <strong>¥{min_p}~¥{max_p}</strong> · 口径：<strong>{html.escape(topic.unit_hint)}</strong>"
        rows = "".join(
            f"<tr><td>{html.escape(it['name'])}</td><td><span class=\"seo-badge\">{html.escape(it['platform_name'])}</span></td>"
            f"<td class=\"seo-price\">¥{_fmt_price(it['price'])}</td><td>{html.escape(it['badge'])}</td>"
            f"<td><a href=\"{html.escape(search_href, quote=True)}\">去主站查券 ›</a></td></tr>"
            for it in items
        )
        table_html = (
            '<div class="g-table-wrap"><table class="g-table">'
            "<thead><tr><th>在售商品与规格</th><th>渠道</th><th>券后参考价</th><th>优惠亮点</th><th>直达</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div>"
        )
    else:
        title = f"{kw}今日低价与隐藏优惠券 - {kw}多少钱划算 | {BRAND_NAME}"
        desc = f"{kw}多少钱划算？来{BRAND_NAME}按{topic.unit_hint}对比{kw}规格实价，一键搜索淘宝、京东、拼多多隐藏优惠券与拼多多多人团互助凑人，直跳官方 App 下单。"
        og_desc = f"按{topic.unit_hint}算清{kw}实价，一键搜淘宝/京东/拼多多隐藏优惠券。"
        meta_bar = f"更新于 {updated_str} · 按 <strong>{html.escape(topic.unit_hint)}</strong> 统一比价 · 支持淘宝/京东/拼多多实时搜隐藏券"
        table_html = (
            f'<div class="g-note">当前缓存正在刷新，请直接点击 <a href="{html.escape(search_href, quote=True)}">去主站实时搜「{kw_esc}」</a> '
            '或前往 <a href="/?tab=user">粘贴链接查隐藏券</a> 获取最新在售报价。</div>'
        )

    faqs = [
        (f"{kw}买多少钱划算、怎么算单价不踩坑？", topic.custom_tip),
        (f"买{kw}怎么查隐藏券、拼多多多人团差1人怎么办？", f"复制商品分享口令或链接粘贴进{BRAND_NAME}即可查店铺隐藏券；拼多多百亿补贴多人团差人可到拼多多多人团互助大厅发团，平时帮拼存必成卡，自己开团必有人帮拼成。"),
    ]
    json_lds = [
        {
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "首页", "item": f"{SITE_ORIGIN}/"},
                {"@type": "ListItem", "position": 2, "name": "实时好价榜", "item": f"{SITE_ORIGIN}/deals/"},
                {"@type": "ListItem", "position": 3, "name": kw, "item": canonical},
            ],
        },
        {
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in faqs],
        },
    ]

    sub_chips = "".join(f'<a class="hub-chip" href="/?q={urllib.parse.quote(s)}">{html.escape(s)}</a>' for s in topic.sub_terms)
    rel_topics = [t for t in _TOPICS_BY_GROUP.get(topic.group, ()) if t.slug != topic.slug] + [t for t in SEO_TOPICS if t.group != topic.group]
    rel_chips = "".join(f'<a class="hub-chip" href="/deals/{html.escape(t.slug, quote=True)}.html">{html.escape(t.keyword)}</a>' for t in rel_topics[:10])
    faq_html = "".join(f"<h3>{i}. {html.escape(q)}</h3><p>{html.escape(a)}</p>" for i, (q, a) in enumerate(faqs, 1))
    head_html = _render_page_head(title, desc, og_desc, canonical, json_lds)

    calc_link = _TOPIC_CALCULATOR_MAP.get(topic.slug)
    calc_cta_html = (
        f'<a class="g-btn g-btn-outline" href="{html.escape(calc_link[0], quote=True)}">{html.escape(calc_link[1])}</a>'
        if calc_link
        else '<a class="g-btn g-btn-outline" href="/guide/unit-price-guide.html">日用品单价计算器</a>'
    )
    extra_footer: List[Tuple[str, str]] = [(f"/deals/{slug_esc}.html", f"{kw}实时好价")]
    if calc_link:
        extra_footer.append(calc_link)

    return (
        f"<!DOCTYPE html>\n<html lang=\"zh-CN\">\n{head_html}\n<body>\n"
        '  <header class="g-topbar"><div class="g-topbar-inner">'
        f'<a class="g-brand" href="/"><img src="{ICON_192_PATH}" alt="{BRAND_NAME}"><span>{BRAND_NAME}</span></a>'
        '<nav class="g-nav-links" aria-label="快捷入口"><a href="/deals/">24类好价榜</a><a href="/">实时搜券</a>'
        '<a href="/group_help">多人团互助</a><a href="/guide/unit-price-guide.html">算单价</a></nav></div></header>\n'
        '  <main class="g-container">\n'
        '    <section class="g-hero">\n'
        f"      <h1>{kw_esc}多少钱划算？今日{kw_esc}实时低价与隐藏优惠券对比</h1>\n"
        f'      <div class="seo-meta-bar">{meta_bar}</div>\n'
        f"      <p>汇集淘宝、京东、拼多多当前在售<strong>{kw_esc}</strong>报价与隐藏券入口，支持拼多多多人团互助凑人，点击全部直跳官方 App 下单。</p>\n"
        f'      <div class="g-cta-row"><a class="g-btn g-btn-primary" href="{html.escape(search_href, quote=True)}">去主站实时搜「{kw_esc}」隐藏券 ›</a>'
        f"{calc_cta_html}"
        '<a class="g-btn g-btn-outline" href="/?tab=user">粘贴链接查隐藏券</a>'
        '<a class="g-btn g-btn-outline" href="/group_help">拼多多多人团凑人</a></div>\n    </section>\n'
        f'    <section class="g-card"><h2>今日{kw_esc}实时参考低价清单</h2>{table_html}</section>\n'
        f'    <section class="g-card"><h2>{kw_esc}常见规格与渠道直搜</h2><div class="hub-chip-grid">{sub_chips}</div></section>\n'
        f'    <section class="g-card"><h2>买{kw_esc}怎么算单价与领隐藏券</h2>{faq_html}'
        '<p class="seo-geo-note">价格与优惠券随平台实时波动，实际领券下单以淘宝、京东、拼多多官方 App 结算为准。</p></section>\n'
        f'    <section class="g-card"><h2>更多刚需好价榜</h2><div class="hub-chip-grid">{rel_chips}</div></section>\n'
        "  </main>\n"
        f'  {_common_footer_html(extra_footer)}\n</body>\n</html>'
    )


def render_deal_topic_html(slug: str, *, product_fetcher: Optional[ProductFetcher] = None, now: Optional[float] = None) -> Optional[str]:
    """按 slug 渲染并缓存实时品类/品牌页；有货缓存 30 分钟，空列表短缓存 60 秒自愈。"""
    topic = get_topic_by_slug(slug)
    if topic is None:
        return None
    cached = _DEAL_PAGE_CACHE.get(topic.slug) or _DEAL_EMPTY_CACHE.get(topic.slug)
    if cached is not None:
        return cached
    with _SINGLEFLIGHT.lock_for(("deal", topic.slug)):
        cached = _DEAL_PAGE_CACHE.get(topic.slug) or _DEAL_EMPTY_CACHE.get(topic.slug)
        if cached is not None:
            return cached
        items = _normalize_item_rows((product_fetcher or _default_product_fetcher)(topic.keyword, MAX_TABLE_ITEMS), MAX_TABLE_ITEMS)
        rendered = _render_topic_page(topic, items, float(now) if now is not None else time.time())
        (_DEAL_PAGE_CACHE if items else _DEAL_EMPTY_CACHE).set(topic.slug, rendered)
        return rendered


def render_deals_index_html(*, now: Optional[float] = None) -> str:
    """渲染 /deals/ 24 个高频品类与大牌总导航页。"""
    cached = _DEALS_INDEX_CACHE.get("index")
    if cached is not None:
        return cached
    with _SINGLEFLIGHT.lock_for(("deals_index",)):
        cached = _DEALS_INDEX_CACHE.get("index")
        if cached is not None:
            return cached
        updated_str = datetime.fromtimestamp(float(now) if now is not None else time.time()).strftime("%Y-%m-%d %H:%M")
        n = len(SEO_TOPICS)
        canonical = f"{SITE_ORIGIN}/deals/"
        title = f"高频日用品与大牌实时好价榜（{n}类隐藏优惠券与单价对比） - {BRAND_NAME}"
        desc = f"{BRAND_NAME}整理 {n} 个高频日用品分类与国民大牌实时好价榜（抽纸、维达、纯牛奶、特仑苏、洗衣液、猫粮等），查隐藏券与拼多多多人团互助凑人直跳官方 App。"
        head_html = _render_page_head(title, desc, desc, canonical, [{"@context": "https://schema.org", "@type": "CollectionPage", "name": title, "url": canonical, "description": desc}])
        sections = "".join(
            f'<section class="g-card" id="{GROUP_ANCHORS[grp]}"><h2>{html.escape(grp)}（{len(_TOPICS_BY_GROUP[grp])} 类）</h2>'
            '<div class="hub-chip-grid">'
            + "".join(f'<a class="hub-chip" href="/deals/{html.escape(t.slug, quote=True)}.html">{html.escape(t.keyword)}</a>' for t in _TOPICS_BY_GROUP[grp])
            + "</div></section>"
            for grp in GROUP_ORDER
        )
        calc_chips = "".join(
            f'<a class="hub-chip" href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'
            for href, label in CALCULATOR_TOOL_LINKS
        )
        rendered = (
            f"<!DOCTYPE html>\n<html lang=\"zh-CN\">\n{head_html}\n<body>\n"
            '  <header class="g-topbar"><div class="g-topbar-inner">'
            f'<a class="g-brand" href="/"><img src="{ICON_192_PATH}" alt="{BRAND_NAME}"><span>{BRAND_NAME}</span></a>'
            '<nav class="g-nav-links" aria-label="快捷入口"><a href="/">今日好价首页</a><a href="/group_help">多人团互助</a><a href="/guide/unit-price-guide.html">单价对比</a></nav>'
            "</div></header>\n  <main class=\"g-container\">\n"
            f'    <section class="g-hero"><h1>{BRAND_NAME} · {n} 类高频刚需与大牌实时比价榜</h1>'
            f'<div class="seo-meta-bar">更新于 {updated_str} · 精选 {n} 个高搜日常消费词 · 直跳官方 App</div>'
            "<p>点击任意分类或品牌查看今日淘宝、京东、拼多多参考报价、单价折算方法与隐藏优惠券直达入口。</p>"
            '<div class="g-cta-row"><a class="g-btn g-btn-primary" href="/">去主站实时搜索 ›</a>'
            '<a class="g-btn g-btn-outline" href="/?tab=user">粘贴链接查隐藏券</a>'
            '<a class="g-btn g-btn-outline" href="/group_help">拼多多多人团互助</a></div></section>\n'
            f'    <section class="g-card" id="cat-tools"><h2>免费日用品比价与凑单计算器（{len(CALCULATOR_TOOL_LINKS)} 款）</h2>'
            f'<div class="hub-chip-grid">{calc_chips}</div></section>\n'
            f"    {sections}\n  </main>\n  {_common_footer_html()}\n</body>\n</html>"
        )
        _DEALS_INDEX_CACHE.set("index", rendered)
        return rendered


def get_sitemap_entries() -> List[Tuple[str, str, str]]:
    """返回全站规范 Sitemap 条目 `(url, changefreq, priority)`（单一真源，共 36 条）。"""
    entries: List[Tuple[str, str, str]] = [
        (f"{SITE_ORIGIN}/", "daily", "1.0"),
        (f"{SITE_ORIGIN}/group_help", "daily", "0.9"),
        (f"{SITE_ORIGIN}/deals/", "daily", "0.9"),
    ]
    entries.extend((f"{SITE_ORIGIN}/deals/{t.slug}.html", "daily", "0.8") for t in SEO_TOPICS)
    entries.extend((f"{SITE_ORIGIN}/guide/{f}", freq, prio) for f, freq, prio in STATIC_GUIDE_FILES)
    return entries


def get_all_sitemap_urls() -> List[str]:
    return [url for url, _, _ in get_sitemap_entries()]


def _resolve_url_lastmod(loc: str, dynamic_lastmod: str) -> str:
    """静态 /guide/*.html 优先取真实文件 mtime，避免长期不变页被伪标成每日更新。"""
    prefix = f"{SITE_ORIGIN}/guide/"
    if loc.startswith(prefix):
        filename = loc[len(prefix):]
        if filename and "/" not in filename and "\\" not in filename:
            guide_path = os.path.join(_STATIC_GUIDE_DIR, filename)
            try:
                if os.path.isfile(guide_path):
                    return datetime.fromtimestamp(os.path.getmtime(guide_path)).strftime("%Y-%m-%d")
            except OSError:
                pass
    return dynamic_lastmod


def render_sitemap_xml(*, now: Optional[float] = None) -> str:
    cached = _SITEMAP_CACHE.get("xml")
    if cached is not None:
        return cached
    with _SINGLEFLIGHT.lock_for(("sitemap",)):
        cached = _SITEMAP_CACHE.get("xml")
        if cached is not None:
            return cached
        dynamic_lastmod = datetime.fromtimestamp(float(now) if now is not None else time.time()).strftime("%Y-%m-%d")
        nodes = "\n".join(
            f"  <url>\n    <loc>{html.escape(loc)}</loc>\n    <lastmod>{_resolve_url_lastmod(loc, dynamic_lastmod)}</lastmod>\n    <changefreq>{cf}</changefreq>\n    <priority>{pr}</priority>\n  </url>"
            for loc, cf, pr in get_sitemap_entries()
        )
        xml_body = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{nodes}\n</urlset>\n'
        _SITEMAP_CACHE.set("xml", xml_body)
        return xml_body


def _build_home_details(items: Sequence[Dict[str, Any]], now_ts: float) -> str:
    updated_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M")
    rows: List[str] = []
    for it in items[:MAX_TABLE_ITEMS]:
        name = it["name"]
        short_kw = re.sub(r"[\s【】\[\]()（）]+", " ", name).strip()[:20] or name[:20]
        href = f"/?q={urllib.parse.quote(short_kw)}"
        rows.append(
            f'<li><a href="{html.escape(href, quote=True)}">{html.escape(name)}</a> '
            f'<span>{html.escape(it["platform_name"])} · ¥{_fmt_price(it["price"])} · {html.escape(it["badge"])}</span></li>'
        )
    list_html = (
        f'<ul class="home-ssr-list">{"".join(rows)}</ul>'
        if rows
        else '<p class="home-ssr-empty">支持搜索淘宝、京东、拼多多在售隐藏优惠券，或粘贴商品链接即时比价。</p>'
    )
    tool_links = " · ".join(
        f'<a href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'
        for href, label in CALCULATOR_TOOL_LINKS
    )
    return (
        '<details id="homeSsrSnapshot" class="home-ssr-details">\n'
        "  <summary>查看今日好价与实用比价计算器速览（实时更新）</summary>\n"
        '  <div class="home-ssr-body">\n'
        f'    <p class="home-ssr-desc">更新于 {updated_str} · 免下载 App 直接搜商品或粘链接查店铺隐藏内部券，按每百抽、每升、每斤算清真实单价，并提供拼多多多人团互助凑人，下单全部直跳淘宝、京东、拼多多官方 App。</p>\n'
        f"    {list_html}\n"
        f'    <p class="home-ssr-links">实用计算器：{tool_links}</p>\n'
        '    <p class="home-ssr-links"><a href="/group_help">拼多多多人团互助大厅</a> · <a href="/deals/">24 类高频日用品实时好价榜</a> · <a href="/guide/hidden-coupon.html">隐藏券查法指南</a> · <a href="/guide/pdd-duorentuan.html">多人团防被鸽指南</a></p>\n'
        "  </div>\n</details>\n"
    )


def render_home_page_html(
    base_html: str,
    *,
    product_fetcher: Optional[ProductFetcher] = None,
    now: Optional[float] = None,
) -> str:
    """将 3 分钟缓存、默认折叠的 <details> 首页速览注入 /（纯只读、零闪屏、零 JS 依赖）。"""
    snippet = _HOME_SSR_CACHE.get("snapshot")
    if snippet is None:
        with _SINGLEFLIGHT.lock_for(("home_ssr",)):
            snippet = _HOME_SSR_CACHE.get("snapshot")
            if snippet is None:
                raw_items = (product_fetcher or _default_product_fetcher)("", MAX_TABLE_ITEMS)
                items = _normalize_item_rows(raw_items, MAX_TABLE_ITEMS)
                snippet = _build_home_details(items, float(now) if now is not None else time.time())
                _HOME_SSR_CACHE.set("snapshot", snippet)
    marker = "<!-- 全站合规 ICP 备案号页脚"
    if marker in base_html:
        return base_html.replace(marker, snippet + marker, 1)
    if "</body>" in base_html:
        return base_html.replace("</body>", snippet + "</body>", 1)
    return base_html + snippet


def _build_group_help_details(items: Sequence[Dict[str, Any]], now_ts: float) -> str:
    updated_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M")
    rows: List[str] = []
    for it in items[:MAX_GROUP_HELP_ITEMS]:
        gid = str(it.get("group_order_id") or "").strip()
        name = re.sub(r"\s+", " ", str(it.get("goods_name") or "拼多多多人团商品")).strip()
        price_val = _positive_float(it.get("group_price"))
        price_text = f"¥{_fmt_price(price_val)}" if price_val is not None else "拼团优惠"
        try:
            rem_num = int(it.get("remain_people") or 0)
        except (TypeError, ValueError):
            rem_num = 0
        rem_text = f"差 {rem_num} 人成团" if rem_num > 0 else "正在凑人"
        href = f"/group_help?gid={urllib.parse.quote(gid)}" if gid else "/group_help"
        rows.append(f'<li><a href="{html.escape(href, quote=True)}">{html.escape(name)}</a> <span>{html.escape(price_text)} · {html.escape(rem_text)}</span></li>')

    summary_text = "查看大厅拼团文字速览（实时更新）"
    list_html = f'<ul class="gh-ssr-list">{"".join(rows)}</ul>' if rows else "<p class=\"gh-ssr-empty\">正在同步最新活跃拼团名单。</p>"
    return (
        '<details id="ghSsrSnapshot" class="gh-ssr-details">\n'
        f"  <summary>{html.escape(summary_text)}</summary>\n"
        f'  <div class="gh-ssr-body">\n'
        f'    <p class="gh-ssr-desc">更新于 {updated_str} · 帮人拼 1 单存 1 次必成卡，自己开团必有人帮拼成，免加群不求好友，下单直跳拼多多官方 App。</p>\n'
        f"    {list_html}\n"
        '    <p class="gh-ssr-links"><a href="/guide/pdd-duorentuan.html">查看拼多多多人团教程</a> · <a href="/deals/">逛 24 类实时好价榜</a></p>\n'
        "  </div>\n</details>\n"
    )


def render_group_help_page_html(base_html: str, *, group_help_fetcher: Optional[GroupHelpFetcher] = None, now: Optional[float] = None) -> str:
    """将 3 分钟缓存、默认折叠的 <details> 拼团速览注入 /group_help（零闪屏、零 JS 依赖）。"""
    snippet = _GROUP_HELP_SSR_CACHE.get("snapshot")
    if snippet is None:
        with _SINGLEFLIGHT.lock_for(("group_help_ssr",)):
            snippet = _GROUP_HELP_SSR_CACHE.get("snapshot")
            if snippet is None:
                items = (group_help_fetcher or _default_group_help_fetcher)(MAX_GROUP_HELP_ITEMS)
                snippet = _build_group_help_details(items, float(now) if now is not None else time.time())
                _GROUP_HELP_SSR_CACHE.set("snapshot", snippet)
    marker = "<!-- 全站合规 ICP 备案号页脚"
    if marker in base_html:
        return base_html.replace(marker, snippet + marker, 1)
    if "</body>" in base_html:
        return base_html.replace("</body>", snippet + "</body>", 1)
    return base_html + snippet
