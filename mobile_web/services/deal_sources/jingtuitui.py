# -*- coding: utf-8 -*-
"""
数据源 24：京推推实时京东线报 (`https://www.jingtuitui.com/real`)
================================================================================
- 单次免登 HTML 请求直出全量实时京东商品卡片、券链、下单直链与商品主图（无需二次抓详情）；
- 按京东 SKU 编号去重，自动剔除「一键复制/推广/佣金」等站内后台按钮文案；
- `full_sweep` 巡视模式使用拉取时间保鲜，独立站点隔离零耦合。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import re
import time
from typing import Any, Dict, List, Set

from .base import BaseDealSource, FetchContext, FetchResult
from .filters import has_valid_detail_and_tutorial
from .http_client import DEFAULT_HEADERS, is_rate_limit_status, request_with_retry
from .parsing import build_deal_record, extract_first_price, strip_html_tags

JTT_BASE_URL = "https://www.jingtuitui.com"
JTT_REAL_URL = f"{JTT_BASE_URL}/real"

_INTRO_START_RE = re.compile(r'<div\b[^>]*class=["\'][^"\']*\bintro\b[^"\']*["\'][^>]*>', re.I)
_DIV_TAG_RE = re.compile(r"<(/?)div\b[^>]*>", re.I)
_JD_ITEM_RE = re.compile(r"https?://item\.jd\.com/(\d{6,16})\.html", re.I)
_JD_LINK_RE = re.compile(
    r"https?://(?:item\.jd\.com/\d+\.html|coupon\.m\.jd\.com/[^\s\"'<>]+|u\.jd\.com/[A-Za-z0-9]+)",
    re.I,
)
_IMG_ATTR_RE = re.compile(r'<img\b[^>]+(?:src|data-original|data-src)=["\']([^"\']+)["\']', re.I)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.S | re.I)
_FINAL_PRICE_RE = re.compile(r"(?:到手价|券后价|秒杀价|促销价)[：:\s]*[￥¥]?\s*(\d+(?:\.\d+)?)\s*元?", re.I)
_UI_NOISE_WORDS = ("一键复制", "复制文案", "立即转发", "已复制", "推广", "佣金", "立即转链")
_TITLE_SKIP_PREFIXES = ("http", "领券", "下单", "抢购", "原价", "京东价", "到手价", "券后价", "复制", "京推推", "立即")


def _iter_intro_blocks(page_html: str) -> List[str]:
    """平衡提取所有 `<div class="intro ...">...</div>` 精准单品卡片容器。"""
    blocks: List[str] = []
    for m_start in _INTRO_START_RE.finditer(page_html):
        start_idx = m_start.start()
        depth = 0
        end_idx = None
        for m_tag in _DIV_TAG_RE.finditer(page_html, pos=start_idx):
            if m_tag.group(1) == "/":
                depth -= 1
                if depth == 0:
                    end_idx = m_tag.end()
                    break
            else:
                depth += 1
        if end_idx is not None:
            blocks.append(page_html[start_idx:end_idx])
    return blocks


def parse_jingtuitui_real_cards(page_html: str) -> List[Dict[str, Any]]:
    """解析京推推 `/real` 京东实时线报卡片（精确提取 intro 卡片容器，按 SKU 去重）。"""
    if not page_html:
        return []
    blocks = _iter_intro_blocks(page_html)
    cards: List[Dict[str, Any]] = []
    seen_sku: Set[str] = set()

    for blk in blocks:
        m_sku = _JD_ITEM_RE.search(blk)
        if not m_sku:
            continue
        sku = m_sku.group(1)
        if sku in seen_sku:
            continue
        seen_sku.add(sku)

        clean_blk = _SCRIPT_STYLE_RE.sub(" ", blk)
        raw_lines = [
            strip_html_tags(ln).strip()
            for ln in re.split(r"</div>|<br\s*/?>|\n", clean_blk, flags=re.I)
        ]
        lines = [ln for ln in raw_lines if ln and not any(bad in ln for bad in _UI_NOISE_WORDS)]

        title = ""
        for ln in lines:
            if 4 <= len(ln) <= 110 and not ln.startswith(_TITLE_SKIP_PREFIXES):
                title = ln
                break
        if not title:
            title = f"京东商品 #{sku}"

        jd_links = sorted(set(html_lib.unescape(u) for u in _JD_LINK_RE.findall(blk)))
        imgs: List[str] = []
        for raw_u in _IMG_ATTR_RE.findall(blk):
            u = html_lib.unescape(raw_u).strip()
            if u.startswith("//"):
                u = "https:" + u
            if not u.startswith(("http://", "https://")):
                continue
            if any(h in u.lower() for h in ("360buyimg", "jingtuitui.com/web", "jd.com")):
                if u not in imgs:
                    imgs.append(u)
            if len(imgs) >= 3:
                break

        tutorial_text = "\n".join(lines)[:480]
        m_fp = _FINAL_PRICE_RE.search(tutorial_text)
        if m_fp:
            price_val = float(m_fp.group(1))
            price_txt = f"{m_fp.group(1)}元"
        else:
            price_val, price_txt = extract_first_price(title, tutorial_text)
        cards.append({
            "item_id": sku,
            "title": title[:120],
            "tutorial_text": tutorial_text,
            "price": price_val,
            "price_text": price_txt,
            "links": [{"url": u, "label": "京东链接"} for u in jd_links],
            "images": imgs,
        })
    return cards


class JingtuituiSource(BaseDealSource):
    site_key = "jingtuitui"
    source_key = "jingtuitui"
    troubleshooting = {
        "endpoint": JTT_REAL_URL,
        "http_403_429": "京推推触发频控：请调大 interval_seconds。",
        "empty_or_parse": "京推推实时线报解析为 0 条：请核查页面结构是否变动。",
        "timeout_or_conn": "京推推连接超时：下轮将自动重试。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        t0 = time.perf_counter()
        req_url = ch.default_url or JTT_REAL_URL
        full_sweep = ch.fetch_mode == "full_sweep"
        skip_set = ctx.known_ids

        headers = {**DEFAULT_HEADERS, "Referer": JTT_BASE_URL + "/"}
        resp = None
        try:
            resp = request_with_retry(ctx.session, "get", req_url, headers=headers, timeout=ctx.timeout)
            if resp.status_code != 200:
                return FetchResult(
                    status="error",
                    http_status=resp.status_code,
                    request_url=req_url,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                    rate_limited=is_rate_limit_status(resp.status_code),
                    detail_errors=[{
                        "error_url": req_url,
                        "http_status": resp.status_code,
                        "error_type": f"HTTP_{resp.status_code}",
                        "error": f"京推推返回 HTTP {resp.status_code}",
                    }],
                )
            resp.encoding = "utf-8"
            page_html = resp.text
        except Exception as exc:
            return FetchResult(
                status="error",
                http_status=getattr(resp, "status_code", None),
                request_url=req_url,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                rate_limited=False,
                detail_errors=[{
                    "error_url": req_url,
                    "http_status": getattr(resp, "status_code", None),
                    "error_type": type(exc).__name__,
                    "error": f"京推推请求异常: {str(exc)[:160]}",
                }],
            )

        cards = parse_jingtuitui_real_cards(page_html)
        ctx.prefetch_known_ids(c["item_id"] for c in cards)

        records: List[Dict[str, Any]] = []
        touch_ids: List[str] = []
        rejected_ids: List[str] = []
        skipped_known = 0
        skipped_no_detail = 0

        for card in cards:
            sku = card["item_id"]
            if full_sweep:
                touch_ids.append(sku)
            if sku in skip_set:
                skipped_known += 1
                continue

            imgs = card["images"]
            record = build_deal_record(
                source_site=self.site_key,
                source_channel=ch.name,
                source_item_id=sku,
                source_url=req_url,
                title=card["title"],
                price_text=card["price_text"],
                price=card["price"],
                image_url=imgs[0] if imgs else "",
                mall_name="京东",
                publish_ts=float(ctx.now_ts),
                tutorial_text=card["tutorial_text"],
                tutorial_images=imgs,
                extracted_links=card["links"],
                extracted_tokens=[],
                raw_payload={"sku": sku},
                explicit_platform="jd",
                source_list_page_url=req_url,
                source_detail_url=req_url,
                has_full_detail=True,
            )
            if not has_valid_detail_and_tutorial(record):
                skipped_no_detail += 1
                rejected_ids.append(sku)
                continue
            records.append(record)

        return FetchResult(
            status="ok",
            http_status=200,
            request_url=req_url,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            records=records,
            raw_list_count=len(cards),
            detail_fetched=len(records),
            skipped_known=skipped_known,
            skipped_no_detail=skipped_no_detail,
            pages_crawled=1,
            touch_ids=touch_ids,
            rejected_ids=rejected_ids,
            sweep_completed=bool(full_sweep and len(cards) > 0),
            allow_empty_ok=True,
        )
