# -*- coding: utf-8 -*-
"""
配置驱动的常青「品类 × 品牌」静态聚合页离线生成器 (`generate_seo_hubs.py`)
================================================================================
设计铁律：
1. 100% 离线只读本地 MongoDB `products` 集合，绝不调用任何淘宝/京东/拼多多外部 API；
2. 复用 `wecom_deal_picker.py` 的同质化刚需单价基线，复用 `public_boundary.encode_item_code`
   生成脱敏站内详情链接 (`/detail?item=...`)，不泄露内部 `goods_id` 或源站标识；
3. 4 道自动质检闸门：精准实体/排除词防串货、有效商品 `< min_items` 跳过（防 Soft 404）、
   跨页商品重合度 `> max_overlap` 跳过（防换壳重复页被降权）、全量 HTML 安全转义；
4. 原子写入目标目录并自动更新 `sitemap.xml` 与 `unit-price-guide.html` 的当日实测底价区间。
"""
from __future__ import annotations

import argparse
import datetime
import html
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
APP_DIR = SCRIPT_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from infrastructure.mongo import gen_db_object
from models.product import clean_product_id, normalize_platform
from public_boundary import encode_item_code
from wecom_deal_picker import (
    HOMOGENEOUS_STAPLE_GROUPS,
    MIN_STAPLE_POOL_SIZE,
    extract_staple_unit_price,
    is_strict_mall,
)

DEFAULT_CONFIG_PATH = SCRIPT_DIR / "seo_hubs.json"
DEFAULT_DEALS_DIR = APP_DIR / "static" / "deals"
DEFAULT_GUIDE_DIR = APP_DIR / "static" / "guide"
DEFAULT_SEO_DIR = APP_DIR / "static" / "seo"

_PLATFORM_LABELS = {
    "taobao": "淘宝",
    "jd": "京东",
    "pdd": "拼多多",
}
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")
MIN_HUB_PRICE = 1.0
_LIVE_BENCHMARK_BLOCK_RE = re.compile(
    r"<!-- LIVE_BENCHMARKS_START -->.*?<!-- LIVE_BENCHMARKS_END -->",
    flags=re.DOTALL,
)

_BENCHMARK_NOTES = {
    "抽纸": "留意纸幅大小与3/4层加厚，切勿把张数当抽数算",
    "纯牛奶": "认准配料表仅含生牛乳，按每升对比不同盒装规格",
    "洗衣液": "区分普通装与浓缩装，拍多件叠券通常更低",
    "卷纸": "按整箱总克重算每斤实价，单卷克重差异较大",
    "湿厕纸": "认准可冲散原生木浆材质，按每80片折算对比",
    "湿巾": "区分手口湿巾与小包便携装，统一看总抽数",
    "大米": "留意产地标准与生产日期，5kg/10kg 统一算每斤",
    "饮用水": "整箱按每500ml折算，留意商超自营包邮门槛",
    "酸奶": "常温箱装与低温冷链区分对比，关注蛋白质含量",
    "啤酒": "330ml/500ml 统一折算每500ml，看清麦芽汁浓度",
    "碳酸饮料": "200ml迷你罐、330ml罐与大瓶装按总毫升对比",
    "洗洁精": "优先看是否食品用A类标准及大瓶替换装折合单价",
}


def load_hubs_config(config_path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("hubs"), list):
        raise ValueError(f"seo_hubs 配置文件格式无效: {config_path}")
    return data


def _positive_float(val: Any) -> Optional[float]:
    try:
        num = float(val)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _resolve_effective_price(doc: Dict[str, Any]) -> Optional[float]:
    cached = _positive_float(doc.get("effective_price"))
    if cached is not None:
        return cached
    di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
    if di.get("is_deal_tip") is True:
        dp = _positive_float(di.get("deal_price"))
        if dp is not None:
            return dp
    return _positive_float(doc.get("activity_price")) or _positive_float(doc.get("price"))


def _resolve_unit_parsed(doc: Dict[str, Any]) -> Optional[Tuple[str, float, str]]:
    cached = doc.get("unit_parsed")
    if isinstance(cached, tuple) and len(cached) == 3:
        return cached
    return extract_staple_unit_price(doc)


def _resolve_core_entity(doc: Dict[str, Any]) -> str:
    for container in (doc.get("deal_info"), doc):
        if not isinstance(container, dict):
            continue
        if container.get("format_status") != "success":
            continue
        fi = container.get("format_info")
        if not isinstance(fi, dict):
            continue
        entities = fi.get("core_entities") or []
        if entities and isinstance(entities[0], dict):
            ent = str(entities[0].get("name") or "").strip()
            if ent:
                return ent
    return ""


def _is_doc_active(doc: Dict[str, Any]) -> bool:
    if not isinstance(doc, dict):
        return False
    if doc.get("is_off_promotion") is True or doc.get("superseded_by"):
        return False
    user_stats = doc.get("user_stats") if isinstance(doc.get("user_stats"), dict) else {}
    try:
        if int(user_stats.get("unbuyable") or 0) > 0:
            return False
    except (TypeError, ValueError):
        pass
    return True


def _is_doc_valid_for_hub(doc: Dict[str, Any]) -> bool:
    if not _is_doc_active(doc):
        return False
    plat = normalize_platform(doc.get("platform") or "", default="")
    pid = clean_product_id(doc.get("product_id")) or str(doc.get("product_id") or "").strip()
    name = str(doc.get("name") or "").strip()
    price = _resolve_effective_price(doc)
    return bool(plat and pid and name and price is not None and price >= MIN_HUB_PRICE)


def _compute_benchmarks_from_samples(
    prices_by_group: Dict[str, List[float]],
    percentile: float = 0.15,
) -> Dict[str, Dict[str, Any]]:
    safe_pct = max(0.01, min(0.5, float(percentile)))
    benchmarks: Dict[str, Dict[str, Any]] = {}
    for group_name, vals in prices_by_group.items():
        if len(vals) < MIN_STAPLE_POOL_SIZE:
            continue
        sorted_vals = sorted(vals)
        n = len(sorted_vals)
        p_idx = min(n - 1, max(0, int(n * safe_pct)))
        benchmarks[group_name] = {
            "p_cutoff": sorted_vals[p_idx],
            "p50": sorted_vals[n // 2],
            "pool_n": n,
            "unit_label": HOMOGENEOUS_STAPLE_GROUPS[group_name]["label"],
        }
    return benchmarks


def _jaccard_overlap(set_a: Set[Tuple[str, str]], set_b: Set[Tuple[str, str]]) -> float:
    if not set_a or not set_b:
        return 0.0
    union_len = len(set_a | set_b)
    return (len(set_a & set_b) / union_len) if union_len else 0.0


def _build_detail_href(plat: str, pid: str, keyword: str) -> str:
    try:
        item_code = encode_item_code(plat, pid)
        return f"/detail?item={urllib.parse.quote(item_code, safe='')}"
    except Exception:
        return f"/?q={urllib.parse.quote(keyword)}"


def _normalize_title_key(name: str) -> str:
    compact = re.sub(r"[\s【】\[\]()（）]+", "", str(name or "")).lower()
    return re.sub(r"(?<=[\u4e00-\u9fff])[a-z]{1,2}$", "", compact)


def _dedupe_display_docs(docs: Sequence[Dict[str, Any]], max_items: int) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    seen_keys: Set[Any] = set()
    for doc in docs:
        key: Any = _normalize_title_key(str(doc.get("name") or ""))
        if not key:
            key = (doc.get("platform") or "", doc.get("product_id") or "")
        if key in seen_keys:
            continue
        seen_keys.add(key)
        result.append(doc)
        if len(result) >= max_items:
            break
    return result


def _hub_sort_key(
    doc: Dict[str, Any],
    staple_group: str,
    benchmark: Optional[Dict[str, Any]],
) -> Tuple[Any, ...]:
    strict = int(doc.get("is_strict_mall") or 0)
    is_deal = int(doc.get("is_deal_tip") or 0)
    is_rel = int(doc.get("price_is_reliable") or 0)
    has_coupon = 1 if (_positive_float(doc.get("coupon_amount")) or 0.0) > 0 else 0
    price = _resolve_effective_price(doc) or 999999.0

    if staple_group:
        parsed = _resolve_unit_parsed(doc)
        if parsed and parsed[0] == staple_group:
            unit_price = parsed[1]
            floor = (benchmark["p_cutoff"] * 0.5) if benchmark else 0.0
            if unit_price >= floor:
                return (strict, 1, -unit_price, is_deal, is_rel, has_coupon, -price)
        return (strict, 0, 0.0, is_deal, is_rel, has_coupon, -price)

    return (strict, is_deal, is_rel, has_coupon, -price)


def _render_hub_html(
    *,
    hub: Dict[str, Any],
    docs: Sequence[Dict[str, Any]],
    all_generated_hubs: Sequence[Dict[str, Any]],
    brand_name: str,
    site_origin: str,
    generated_date: str,
    max_items: int,
    benchmarks: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    slug = str(hub["slug"])
    keyword = str(hub["keyword"])
    title = str(hub.get("title") or f"今日{keyword}隐藏优惠券与实价汇总")
    staple_group = str(hub.get("staple_group") or "").strip()
    tips = [str(t) for t in (hub.get("tips") or []) if str(t).strip()]
    if not tips:
        tips = [
            f"购买{keyword}前建议对比折合单价，优先查看店铺自营或官方旗舰店。",
            "点击下方任意商品卡可查看算清后的步骤说明与可用隐藏券，并跳转官方 App 下单。",
        ]

    display_docs = _dedupe_display_docs(docs, max_items)
    prices = [p for p in (_resolve_effective_price(d) for d in display_docs) if p is not None]
    min_price = min(prices) if prices else 0.0

    bm = (benchmarks or {}).get(staple_group) if staple_group else None

    canonical = f"{site_origin.rstrip('/')}/deals/{slug}.html"
    desc = (
        f"{brand_name}整理今日{keyword}有效隐藏优惠券与实测好价（共收录{len(docs)}款，"
        f"参考低至¥{min_price:.2f}），下单全部直跳淘宝/京东/拼多多官方 App。"
    )

    stats_cards = [
        f'<div class="deal-stat-pill"><div class="deal-stat-label">当前在售好价款数</div><div class="deal-stat-val">{len(docs)} 款</div></div>',
        f'<div class="deal-stat-pill"><div class="deal-stat-label">券后参考起价</div><div class="deal-stat-val">¥{min_price:.2f}</div></div>',
    ]
    if bm:
        unit_label = html.escape(str(bm["unit_label"]))
        stats_cards.append(
            f'<div class="deal-stat-pill"><div class="deal-stat-label">权威店低价参考线</div><div class="deal-stat-val">{bm["p_cutoff"]:.2f} {unit_label}</div></div>'
        )
        stats_cards.append(
            f'<div class="deal-stat-pill"><div class="deal-stat-label">权威店中位单价</div><div class="deal-stat-val">{bm["p50"]:.2f} {unit_label}</div></div>'
        )

    cards_html: List[str] = []
    for doc in display_docs:
        plat = normalize_platform(doc.get("platform") or "", default="")
        pid = clean_product_id(doc.get("product_id")) or str(doc.get("product_id") or "").strip()
        name = str(doc.get("name") or "").strip()
        mall = str(doc.get("mall_name") or "").strip()
        price = _resolve_effective_price(doc) or 0.0
        coupon = _positive_float(doc.get("coupon_amount")) or 0.0
        img_url = str(doc.get("image_url") or "/static/icons/icon-192.png").strip()
        detail_href = _build_detail_href(plat, pid, keyword)
        plat_label = _PLATFORM_LABELS.get(plat, "精选")

        unit_parsed = _resolve_unit_parsed(doc)
        tags: List[str] = [f'<span class="deal-tag-muted">{html.escape(plat_label)}</span>']
        if coupon > 0:
            tags.append(f'<span class="deal-tag">券减¥{coupon:.2f}</span>')
        if unit_parsed:
            tags.append(f'<span class="deal-tag">{unit_parsed[1]:.2f} {html.escape(unit_parsed[2])}</span>')
        if mall:
            tags.append(f'<span class="deal-tag-muted">{html.escape(mall[:14])}</span>')

        cards_html.append(
            f'<a class="deal-item" href="{html.escape(detail_href, quote=True)}">'
            f'<div><div class="deal-item-top">'
            f'<img class="deal-thumb" src="{html.escape(img_url, quote=True)}" alt="{html.escape(name, quote=True)}" referrerpolicy="no-referrer" loading="lazy">'
            f'<div class="deal-title">{html.escape(name)}</div>'
            f'</div><div class="deal-meta">{"".join(tags)}</div></div>'
            f'<div class="deal-bottom"><span class="deal-price">¥{price:.2f}</span>'
            f'<span class="deal-go">看详情与领券 ›</span></div>'
            f'</a>'
        )

    tips_html = "".join(f"<li>{html.escape(tip)}</li>" for tip in tips)
    related = [
        h for h in all_generated_hubs
        if h["slug"] != slug
    ][:12]
    related_html = "".join(
        f'<a class="hub-chip" href="/deals/{html.escape(str(h["slug"]), quote=True)}.html">{html.escape(str(h["keyword"]))}</a>'
        for h in related
    )
    search_href = f"/?q={urllib.parse.quote(keyword)}"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{html.escape(title)} - {html.escape(brand_name)}</title>
  <meta name="description" content="{html.escape(desc, quote=True)}">
  <link rel="canonical" href="{html.escape(canonical, quote=True)}">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="{html.escape(brand_name, quote=True)}">
  <meta property="og:title" content="{html.escape(title, quote=True)} - {html.escape(brand_name, quote=True)}">
  <meta property="og:description" content="{html.escape(desc, quote=True)}">
  <meta property="og:url" content="{html.escape(canonical, quote=True)}">
  <link rel="icon" type="image/png" sizes="192x192" href="/static/icons/icon-192.png?v=20261111-1">
  <link rel="stylesheet" href="/guide/guide.css">
</head>
<body>
  <header class="g-topbar">
    <div class="g-topbar-inner">
      <a class="g-brand" href="/"><img src="/static/icons/icon-192.png?v=20261111-1" alt="{html.escape(brand_name, quote=True)}"><span>{html.escape(brand_name)}</span></a>
      <nav class="g-nav-links" aria-label="快捷入口">
        <a href="/deals/">全部好价分类</a>
        <a href="/">首页实时搜</a>
        <a href="/group_help">多人团互助</a>
      </nav>
    </div>
  </header>

  <main class="g-container">
    <section class="g-hero">
      <h1>{html.escape(title)}</h1>
      <p>以下内容根据{html.escape(brand_name)}本地已验价商品池离线更新（更新日期：{html.escape(generated_date)}）。点击任意商品可查看完整实拍、领券步骤与当前可买状态，下单全部跳官方 App 完成。</p>
      <div class="deal-stats-bar">{"".join(stats_cards)}</div>
      <div class="g-cta-row" style="margin-top:14px;">
        <a class="g-btn g-btn-primary" href="{html.escape(search_href, quote=True)}">去首页实时搜索更多「{html.escape(keyword)}」 ›</a>
        <a class="g-btn g-btn-outline" href="/?tab=user">我有链接，去查隐藏券</a>
      </div>
    </section>

    <section class="g-card">
      <h2>精选在售好价与折合单价清单</h2>
      <div class="deal-grid">{"".join(cards_html)}</div>
    </section>

    <section class="g-card">
      <h2>{html.escape(keyword)}买前避坑与算价提醒</h2>
      <ul class="g-list">{tips_html}</ul>
      <div class="g-cta-row" style="margin-top:12px;">
        <a class="g-btn g-btn-primary" href="{html.escape(search_href, quote=True)}">搜更多「{html.escape(keyword)}」好价 ›</a>
        <a class="g-btn g-btn-outline" href="/guide/unit-price-guide.html">打开单价对比计算器</a>
      </div>
    </section>

    <section class="g-card">
      <h2>其他分类好价榜</h2>
      <div class="hub-chip-grid">{related_html}</div>
    </section>
  </main>

  <footer class="g-footer">
    <nav class="g-footer-nav" aria-label="更多实用页面">
      <a href="/">{html.escape(brand_name)}首页</a>
      <a href="/deals/">全部好价分类</a>
      <a href="/guide/pdd-duorentuan.html">多人团指南</a>
      <a href="/guide/hidden-coupon.html">隐藏券查法</a>
      <a href="/guide/unit-price-guide.html">单价对比工具</a>
      <a href="/guide/manjian-coudan.html">满减计算器</a>
    </nav>
    <div>{html.escape(brand_name)}（微信公众号：{html.escape(brand_name)}） · 成都东部新区便易屋信息技术咨询经营部 · <a href="https://beian.miit.gov.cn/" target="_blank" rel="noopener noreferrer">蜀ICP备2026073570号-1</a></div>
  </footer>
</body>
</html>
"""


def _render_deals_index_html(
    *,
    generated_entries: Sequence[Dict[str, Any]],
    brand_name: str,
    site_origin: str,
    generated_date: str,
) -> str:
    canonical = f"{site_origin.rstrip('/')}/deals/"
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for entry in generated_entries:
        gname = str(entry.get("group") or "精选分类")
        grouped.setdefault(gname, []).append(entry)

    sections_html: List[str] = []
    for gname, entries in grouped.items():
        chips = "".join(
            f'<a class="hub-chip" href="/deals/{html.escape(str(e["slug"]), quote=True)}.html">'
            f'{html.escape(str(e["keyword"]))}（{int(e["count"])}款 · ¥{float(e["min_price"]):.2f}起）</a>'
            for e in entries
        )
        sections_html.append(
            f'<section class="g-card"><h2>{html.escape(gname)}</h2><div class="hub-chip-grid">{chips}</div></section>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>分类好价榜 - 日用品实测底价与隐藏优惠汇总 - {html.escape(brand_name)}</title>
  <meta name="description" content="{html.escape(brand_name, quote=True)}分类好价榜汇总抽纸、纯牛奶、洗衣液、大米及国民品牌隐藏优惠与实时折合单价。">
  <link rel="canonical" href="{html.escape(canonical, quote=True)}">
  <link rel="icon" type="image/png" sizes="192x192" href="/static/icons/icon-192.png?v=20261111-1">
  <link rel="stylesheet" href="/guide/guide.css">
</head>
<body>
  <header class="g-topbar">
    <div class="g-topbar-inner">
      <a class="g-brand" href="/"><img src="/static/icons/icon-192.png?v=20261111-1" alt="{html.escape(brand_name, quote=True)}"><span>{html.escape(brand_name)}</span></a>
      <nav class="g-nav-links" aria-label="快捷入口">
        <a href="/">今日好价首页</a>
        <a href="/group_help">多人团互助</a>
        <a href="/guide/unit-price-guide.html">单价对比</a>
      </nav>
    </div>
  </header>

  <main class="g-container">
    <section class="g-hero">
      <h1>{html.escape(brand_name)} · 分类好价榜</h1>
      <p>按高频刚需品类与主流品牌汇总当前有效在售好价与算清单价（更新日期：{html.escape(generated_date)}，共收录 {len(generated_entries)} 个常青专题）。</p>
      <div class="g-cta-row">
        <a class="g-btn g-btn-primary" href="/">去首页实时搜全网好价 ›</a>
        <a class="g-btn g-btn-outline" href="/?tab=user">粘链接查隐藏券</a>
      </div>
    </section>

    {"".join(sections_html)}
  </main>

  <footer class="g-footer">
    <nav class="g-footer-nav" aria-label="更多实用页面">
      <a href="/">{html.escape(brand_name)}首页</a>
      <a href="/guide/pdd-duorentuan.html">多人团指南</a>
      <a href="/guide/hidden-coupon.html">隐藏券查法</a>
      <a href="/guide/unit-price-guide.html">单价对比工具</a>
      <a href="/guide/manjian-coudan.html">满减计算器</a>
    </nav>
    <div>{html.escape(brand_name)}（微信公众号：{html.escape(brand_name)}） · 成都东部新区便易屋信息技术咨询经营部 · <a href="https://beian.miit.gov.cn/" target="_blank" rel="noopener noreferrer">蜀ICP备2026073570号-1</a></div>
  </footer>
</body>
</html>
"""


def _build_sitemap_xml(site_origin: str, hub_slugs: Sequence[str], guide_dir: Path) -> str:
    origin = site_origin.rstrip("/")
    entries: List[Tuple[str, str, str]] = [
        (f"{origin}/", "daily", "1.0"),
        (f"{origin}/group_help", "daily", "0.9"),
        (f"{origin}/deals/", "daily", "0.9"),
    ]
    if guide_dir.is_dir():
        for html_file in sorted(guide_dir.glob("*.html")):
            prio = "0.4" if html_file.name == "extension-privacy.html" else "0.8"
            freq = "daily" if html_file.name == "unit-price-guide.html" else "weekly"
            entries.append((f"{origin}/guide/{html_file.name}", freq, prio))
    for slug in hub_slugs:
        entries.append((f"{origin}/deals/{slug}.html", "daily", "0.7"))

    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, freq, prio in entries:
        lines.append("  <url>")
        lines.append(f"    <loc>{html.escape(loc)}</loc>")
        lines.append(f"    <changefreq>{freq}</changefreq>")
        lines.append(f"    <priority>{prio}</priority>")
        lines.append("  </url>")
    lines.append("</urlset>\n")
    return "\n".join(lines)


def _render_live_benchmarks_block(benchmarks: Dict[str, Dict[str, Any]], updated_date: str) -> str:
    rows: List[str] = []
    for group_name, cfg in HOMOGENEOUS_STAPLE_GROUPS.items():
        bm = benchmarks.get(group_name)
        unit_label = str(cfg["label"])
        search_href = f"/?q={urllib.parse.quote(group_name)}"
        if bm:
            threshold_text = (
                f"实测低价线约 {bm['p_cutoff']:.2f} {unit_label}（中位 {bm['p50']:.2f} {unit_label} · 样本 {bm['pool_n']} 款）"
            )
        else:
            threshold_text = _BENCHMARK_NOTES.get(group_name, "对比官方旗舰店折合单价")
        rows.append(
            f"            <tr><td>{html.escape(group_name)}</td><td>{html.escape(unit_label)}</td>"
            f"<td>{html.escape(threshold_text)}</td>"
            f'<td><a href="{html.escape(search_href, quote=True)}">搜{html.escape(group_name)}好价</a></td></tr>'
        )
    return (
        "<!-- LIVE_BENCHMARKS_START -->\n"
        f'      <p class="g-note">以下实测行情基于本地严选权威店铺池最近一次离线统计（更新日期：{html.escape(updated_date)}）。</p>\n'
        '      <div class="g-table-wrap">\n'
        '        <table class="g-table">\n'
        "          <thead>\n"
        "            <tr>\n"
        "              <th>刚需品类</th>\n"
        "              <th>统一算价口径</th>\n"
        "              <th>当日实测好价参考区间</th>\n"
        "              <th>快速直达</th>\n"
        "            </tr>\n"
        "          </thead>\n"
        "          <tbody>\n"
        + "\n".join(rows)
        + "\n          </tbody>\n"
        "        </table>\n"
        "      </div>\n"
        "      <!-- LIVE_BENCHMARKS_END -->"
    )


def _atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp_name, target_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _write_outputs_to_dirs(
    *,
    deals_dir: Path,
    guide_dir: Path,
    seo_dir: Path,
    accepted: Sequence[Tuple[Dict[str, Any], List[Dict[str, Any]], Set[Tuple[str, str]]]],
    generated_entries: Sequence[Dict[str, Any]],
    benchmarks: Dict[str, Dict[str, Any]],
    hub_slugs: Sequence[str],
    brand_name: str,
    site_origin: str,
    generated_date: str,
    max_items_per_page: int,
) -> None:
    deals_dir.mkdir(parents=True, exist_ok=True)
    expected_files = {"index.html"} | {f"{slug}.html" for slug in hub_slugs}
    for existing in deals_dir.glob("*.html"):
        if existing.name not in expected_files:
            existing.unlink()

    for hub, matched_docs, _ in accepted:
        html_body = _render_hub_html(
            hub=hub,
            docs=matched_docs,
            all_generated_hubs=generated_entries,
            brand_name=brand_name,
            site_origin=site_origin,
            generated_date=generated_date,
            max_items=max_items_per_page,
            benchmarks=benchmarks,
        )
        _atomic_write_text(deals_dir / f"{hub['slug']}.html", html_body)

    index_html = _render_deals_index_html(
        generated_entries=generated_entries,
        brand_name=brand_name,
        site_origin=site_origin,
        generated_date=generated_date,
    )
    _atomic_write_text(deals_dir / "index.html", index_html)

    sitemap_xml = _build_sitemap_xml(site_origin, hub_slugs, guide_dir)
    _atomic_write_text(seo_dir / "sitemap.xml", sitemap_xml)

    unit_guide_path = guide_dir / "unit-price-guide.html"
    if unit_guide_path.is_file():
        raw_guide = unit_guide_path.read_text(encoding="utf-8")
        if _LIVE_BENCHMARK_BLOCK_RE.search(raw_guide):
            new_block = _render_live_benchmarks_block(benchmarks, generated_date)
            updated_guide = _LIVE_BENCHMARK_BLOCK_RE.sub(lambda _m: new_block, raw_guide, count=1)
            _atomic_write_text(unit_guide_path, updated_guide)


def _stage_and_sync_public_dir(
    *,
    public_dir: Path,
    source_guide_dir: Path,
    accepted: Sequence[Tuple[Dict[str, Any], List[Dict[str, Any]], Set[Tuple[str, str]]]],
    generated_entries: Sequence[Dict[str, Any]],
    benchmarks: Dict[str, Dict[str, Any]],
    hub_slugs: Sequence[str],
    brand_name: str,
    site_origin: str,
    generated_date: str,
    max_items_per_page: int,
) -> None:
    """在 `--public-dir` 独立暂存目录渲染全部产物并原子切换，绝不污染 Git 跟踪目录。"""
    public_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = public_dir.parent / f".{public_dir.name}.tmp.{os.getpid()}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        stage_deals = tmp_dir / "deals"
        stage_guide = tmp_dir / "guide"
        stage_seo = tmp_dir / "seo"
        if source_guide_dir.is_dir():
            shutil.copytree(source_guide_dir, stage_guide)
        else:
            stage_guide.mkdir(parents=True, exist_ok=True)

        _write_outputs_to_dirs(
            deals_dir=stage_deals,
            guide_dir=stage_guide,
            seo_dir=stage_seo,
            accepted=accepted,
            generated_entries=generated_entries,
            benchmarks=benchmarks,
            hub_slugs=hub_slugs,
            brand_name=brand_name,
            site_origin=site_origin,
            generated_date=generated_date,
            max_items_per_page=max_items_per_page,
        )

        for root_path, dirs, files in os.walk(tmp_dir):
            os.chmod(root_path, 0o755)
            for fname in files:
                os.chmod(Path(root_path) / fname, 0o644)
        for sub_name in ("deals", "guide", "seo"):
            target_sub = public_dir / sub_name
            if target_sub.exists():
                shutil.rmtree(target_sub)
            shutil.move(str(tmp_dir / sub_name), str(target_sub))
        os.chmod(public_dir, 0o755)
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def generate_seo_hubs(
    db: Any,
    config: Dict[str, Any],
    *,
    deals_dir: Path = DEFAULT_DEALS_DIR,
    guide_dir: Path = DEFAULT_GUIDE_DIR,
    seo_dir: Path = DEFAULT_SEO_DIR,
    public_dir: Optional[Path] = None,
    min_items: Optional[int] = None,
    max_overlap: Optional[float] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """根据配置表从本地只读 MongoDB 单遍流式扫描生成常青分类静页，返回执行报告。"""
    brand_name = str(config.get("brand_name") or "好价商品").strip()
    site_origin = str(config.get("site_origin") or "https://www.shop.easyeverything.cn").strip()
    eff_min_items = int(min_items if min_items is not None else config.get("default_min_items", 10))
    eff_max_overlap = float(max_overlap if max_overlap is not None else config.get("default_max_overlap", 0.60))
    max_items_per_page = max(1, int(config.get("max_items_per_page", 18)))

    hub_specs: List[Dict[str, Any]] = []
    for raw_hub in config.get("hubs", []):
        if not isinstance(raw_hub, dict):
            continue
        slug = str(raw_hub.get("slug") or "").strip().lower()
        keyword = str(raw_hub.get("keyword") or "").strip()
        if not slug or not keyword or not _SAFE_SLUG_RE.fullmatch(slug):
            continue
        hub_specs.append({
            "raw": {**raw_hub, "slug": slug, "keyword": keyword},
            "slug": slug,
            "keyword": keyword,
            "kw_lower": keyword.lower(),
            "staple_group": str(raw_hub.get("staple_group") or "").strip(),
            "match_brand": bool(raw_hub.get("match_brand", False)),
            "entities": {str(e).strip().lower() for e in (raw_hub.get("match_entities") or []) if str(e).strip()},
            "excludes": [str(x).strip().lower() for x in (raw_hub.get("exclude_keywords") or []) if str(x).strip()],
        })

    buckets: Dict[str, List[Dict[str, Any]]] = {spec["slug"]: [] for spec in hub_specs}
    seen_by_hub: Dict[str, Set[Tuple[str, str]]] = {spec["slug"]: set() for spec in hub_specs}
    prices_by_group: Dict[str, List[float]] = {g: [] for g in HOMOGENEOUS_STAPLE_GROUPS}
    scanned_valid_products = 0

    prod_col = db.get_collection("products")
    projection = {
        "_id": 0,
        "platform": 1,
        "product_id": 1,
        "name": 1,
        "brand": 1,
        "mall_name": 1,
        "image_url": 1,
        "price": 1,
        "activity_price": 1,
        "original_price": 1,
        "coupon_amount": 1,
        "is_off_promotion": 1,
        "superseded_by": 1,
        "user_stats.unbuyable": 1,
        "format_status": 1,
        "format_info.core_entities": 1,
        "format_info.pricing_basis": 1,
        "deal_info.is_deal_tip": 1,
        "deal_info.deal_price": 1,
        "deal_info.price_is_reliable": 1,
        "deal_info.format_status": 1,
        "deal_info.format_info.core_entities": 1,
        "deal_info.format_info.pricing_basis": 1,
    }
    raw_query = {
        "is_off_promotion": {"$ne": True},
        "superseded_by": {"$exists": False},
        "user_stats.unbuyable": {"$not": {"$gt": 0}},
    }

    for doc in prod_col.find(raw_query, projection):
        if not _is_doc_active(doc):
            continue

        unit_parsed = extract_staple_unit_price(doc)
        if unit_parsed is not None and is_strict_mall(doc.get("mall_name")):
            prices_by_group[unit_parsed[0]].append(unit_parsed[1])

        if not _is_doc_valid_for_hub(doc):
            continue

        scanned_valid_products += 1
        plat = normalize_platform(doc.get("platform") or "", default="")
        pid = clean_product_id(doc.get("product_id")) or str(doc.get("product_id") or "").strip()
        key = (plat, pid)
        name = str(doc.get("name") or "").strip()
        brand = str(doc.get("brand") or "").strip()
        mall_name = str(doc.get("mall_name") or "").strip()
        brand_lower = brand.lower()
        mall_lower = mall_name.lower()
        text_lower = f"{name} {brand}".lower()
        core_ent_lower = _resolve_core_entity(doc).lower()

        price = _resolve_effective_price(doc) or 999999.0
        coupon = _positive_float(doc.get("coupon_amount")) or 0.0
        di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
        is_deal = 1 if di.get("is_deal_tip") is True else 0
        is_reliable = 1 if di.get("price_is_reliable") is True else 0

        slim_doc = {
            "platform": plat,
            "product_id": pid,
            "name": name,
            "mall_name": mall_name,
            "image_url": str(doc.get("image_url") or "/static/icons/icon-192.png").strip(),
            "effective_price": price,
            "coupon_amount": coupon,
            "unit_parsed": unit_parsed,
            "is_strict_mall": 1 if is_strict_mall(mall_name) else 0,
            "is_deal_tip": is_deal,
            "price_is_reliable": is_reliable,
        }

        for spec in hub_specs:
            slug = spec["slug"]
            if key in seen_by_hub[slug]:
                continue
            excludes = spec["excludes"]
            if excludes and any(ex in text_lower for ex in excludes):
                continue
            entities = spec["entities"]
            kw_hit = bool(spec["kw_lower"] and spec["kw_lower"] in text_lower)
            if entities:
                if core_ent_lower:
                    if core_ent_lower not in entities:
                        continue
                elif not kw_hit:
                    continue
            elif spec["match_brand"]:
                if brand_lower or mall_lower:
                    if spec["kw_lower"] not in brand_lower and spec["kw_lower"] not in mall_lower:
                        continue
                elif not kw_hit:
                    continue
            elif not kw_hit:
                continue
            seen_by_hub[slug].add(key)
            buckets[slug].append(slim_doc)

    benchmarks = _compute_benchmarks_from_samples(prices_by_group, percentile=0.15)
    generated_date = datetime.datetime.now().strftime("%Y-%m-%d")
    accepted: List[Tuple[Dict[str, Any], List[Dict[str, Any]], Set[Tuple[str, str]]]] = []
    skipped_low_count: List[Dict[str, Any]] = []
    skipped_overlap: List[Dict[str, Any]] = []

    for spec in hub_specs:
        slug = spec["slug"]
        keyword = spec["keyword"]
        matched_docs = buckets[slug]
        if len(matched_docs) < eff_min_items:
            skipped_low_count.append({"slug": slug, "keyword": keyword, "count": len(matched_docs)})
            continue

        staple_group = spec["staple_group"]
        bm = benchmarks.get(staple_group) if staple_group else None
        matched_docs.sort(key=lambda d: _hub_sort_key(d, staple_group, bm), reverse=True)
        id_set = seen_by_hub[slug]

        overlapped_with = None
        max_seen_ratio = 0.0
        for prev_hub, _, prev_ids in accepted:
            ratio = _jaccard_overlap(id_set, prev_ids)
            if ratio > max_seen_ratio:
                max_seen_ratio = ratio
                overlapped_with = prev_hub["slug"]
        if max_seen_ratio > eff_max_overlap:
            skipped_overlap.append({
                "slug": slug,
                "keyword": keyword,
                "overlap": round(max_seen_ratio, 3),
                "overlapped_with": overlapped_with,
            })
            continue

        accepted.append((spec["raw"], matched_docs, id_set))

    generated_entries: List[Dict[str, Any]] = []
    for hub, matched_docs, _ in accepted:
        display_docs = _dedupe_display_docs(matched_docs, max_items_per_page)
        prices = [p for p in (_resolve_effective_price(d) for d in display_docs) if p is not None]
        generated_entries.append({
            "slug": hub["slug"],
            "keyword": hub["keyword"],
            "group": hub.get("group") or "精选分类",
            "count": len(matched_docs),
            "min_price": min(prices) if prices else 0.0,
        })

    hub_slugs = [entry["slug"] for entry in generated_entries]

    if not dry_run:
        if public_dir is not None:
            _stage_and_sync_public_dir(
                public_dir=public_dir,
                source_guide_dir=guide_dir,
                accepted=accepted,
                generated_entries=generated_entries,
                benchmarks=benchmarks,
                hub_slugs=hub_slugs,
                brand_name=brand_name,
                site_origin=site_origin,
                generated_date=generated_date,
                max_items_per_page=max_items_per_page,
            )
        else:
            _write_outputs_to_dirs(
                deals_dir=deals_dir,
                guide_dir=guide_dir,
                seo_dir=seo_dir,
                accepted=accepted,
                generated_entries=generated_entries,
                benchmarks=benchmarks,
                hub_slugs=hub_slugs,
                brand_name=brand_name,
                site_origin=site_origin,
                generated_date=generated_date,
                max_items_per_page=max_items_per_page,
            )

    return {
        "scanned_valid_products": scanned_valid_products,
        "generated_count": len(generated_entries),
        "generated_slugs": hub_slugs,
        "skipped_low_count": skipped_low_count,
        "skipped_overlap": skipped_overlap,
        "benchmarks_groups": sorted(benchmarks.keys()),
        "dry_run": dry_run,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="从本地只读 MongoDB 生成好价商品常青静态聚合页")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="seo_hubs.json 路径")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_DEALS_DIR, help="聚合页输出目录 (deals/)")
    parser.add_argument("--guide-dir", type=Path, default=DEFAULT_GUIDE_DIR, help="guide 静态目录")
    parser.add_argument("--seo-dir", type=Path, default=DEFAULT_SEO_DIR, help="sitemap 输出目录")
    parser.add_argument("--public-dir", type=Path, default=None, help="可选：同步到 Nginx 直出目录（如 /var/www/easyshop_public）")
    parser.add_argument("--min-items", type=int, default=None, help="最少有效商品数门槛（默认读取配置 10）")
    parser.add_argument("--max-overlap", type=float, default=None, help="跨页最大允许重合度（默认读取配置 0.60）")
    parser.add_argument("--dry-run", action="store_true", help="只统计与过滤，不写入磁盘")
    args = parser.parse_args(argv)

    config = load_hubs_config(args.config)
    db = gen_db_object()
    report = generate_seo_hubs(
        db,
        config,
        deals_dir=args.out_dir,
        guide_dir=args.guide_dir,
        seo_dir=args.seo_dir,
        public_dir=args.public_dir,
        min_items=args.min_items,
        max_overlap=args.max_overlap,
        dry_run=args.dry_run,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
