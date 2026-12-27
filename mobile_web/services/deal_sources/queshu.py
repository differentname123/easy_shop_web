# -*- coding: utf-8 -*-
"""
数据源 23：缺书网图书捡漏专区 (`https://www.queshu.com/jianlou/`)
================================================================================
- 免登录 HTML 分页抓取，每页直接提供图书编号、标题、封面主图、折扣价格说明与发布时间；
- 仅对未入库的新增条目通过 `https://www.queshu.com/link/{bid}/{bid}/` 免登 302 解包获取真实
  京东/电商直链（Fail-Closed：未解出有效直链则跳过，绝不捏造链接）；单站完全物理隔离。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import re
import time
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlsplit

from models.deal_constants import parse_publish_time_epoch

from .base import BaseDealSource, FetchContext, FetchResult, has_reached_known_history
from .filters import has_valid_detail_and_tutorial, is_confirmed_unsupported_deal
from .http_client import (
    DEFAULT_HEADERS,
    is_rate_limit_status,
    request_with_retry,
    resolve_redirect_url,
)
from .parsing import build_deal_record, extract_first_price, strip_html_tags

QUESHU_BASE_URL = "https://www.queshu.com"
QUESHU_JIANLOU_URL = f"{QUESHU_BASE_URL}/jianlou/"

_BOOK_ID_RE = re.compile(r'href=["\']/book/(\d+)/["\']', re.I)
_STRONG_RE = re.compile(r"<strong>(.*?)</strong>", re.S | re.I)
_IMG120_RE = re.compile(r'<img\b[^>]*class=["\'][^"\']*img120[^"\']*["\'][^>]*src=["\']([^"\']+)["\']', re.I)
_ANY_IMG_RE = re.compile(r'<img\b[^>]*src=["\']([^"\']+)["\']', re.I)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.S | re.I)
_TIME_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}|\d+分钟前|\d+小时前|今天\s*\d{2}:\d{2}|昨天\s*\d{2}:\d{2})"
)
# 缺书网列表卡片原生「捡漏价：118.6 [ 当当 ]」结构：精准锚定捡漏价后的真实商城，绝不误匹配译著作者国籍（如 [ 法 ]/[ 日 ]）
_JIANLOU_PRICE_MALL_RE = re.compile(
    r"捡漏价\s*[：:]\s*(\d+(?:\.\d{1,2})?)\s*(?:\[\s*([^\[\]]{1,12})\s*\])?"
)
# 封面图床兜底预筛：当列表未显式出现 [ 商城 ] 标签时，仍可零请求排除当当/亚马逊图床图书
_UNSUPPORTED_COVER_HOST_SUFFIXES = ("ddimg.cn", "images-amazon.com", "media-amazon.com")


def _is_confirmed_unsupported_cover(images: List[str]) -> bool:
    for u in images or ():
        try:
            host = (urlsplit(u).hostname or "").strip().lower()
        except Exception:
            continue
        if any(host == sfx or host.endswith("." + sfx) for sfx in _UNSUPPORTED_COVER_HOST_SUFFIXES):
            return True
    return False


def parse_queshu_page(page_html: str) -> List[Dict[str, Any]]:
    """解析缺书网捡漏分页 HTML，返回标准化图书卡片列表。"""
    if not page_html or '<div id="jianlou_book">' not in page_html:
        return []
    blocks = page_html.split('<div id="jianlou_book">')[1:]
    items: List[Dict[str, Any]] = []
    for blk in blocks:
        m_id = _BOOK_ID_RE.search(blk)
        if not m_id:
            continue
        bid = m_id.group(1)
        m_tit = _STRONG_RE.search(blk)
        title = strip_html_tags(m_tit.group(1)).strip() if m_tit else f"图书 #{bid}"

        m_img = _IMG120_RE.search(blk) or _ANY_IMG_RE.search(blk)
        img = html_lib.unescape(m_img.group(1).strip()) if m_img else ""
        if img.startswith("//"):
            img = "https:" + img
        elif img.startswith("/"):
            img = QUESHU_BASE_URL + img
        elif img.startswith("http://") and ".360buyimg.com/" in img.lower():
            img = "https://" + img[len("http://") :]
        images = [img] if img.startswith(("http://", "https://")) else []

        plain = strip_html_tags(_SCRIPT_STYLE_RE.sub(" ", blk)).strip()
        m_t = _TIME_RE.search(plain)
        pub_raw = m_t.group(1) if m_t else ""
        pub_ts = parse_publish_time_epoch(pub_raw) if pub_raw else None

        mall_name = ""
        price_val: Optional[float] = None
        price_txt = ""
        m_pm = _JIANLOU_PRICE_MALL_RE.search(plain)
        if m_pm:
            try:
                price_val = float(m_pm.group(1))
                price_txt = f"{m_pm.group(1)}元"
            except ValueError:
                price_val = None
                price_txt = ""
            if m_pm.group(2):
                mall_name = m_pm.group(2).strip()
        if price_val is None:
            price_val, price_txt = extract_first_price(title, plain)

        items.append({
            "item_id": bid,
            "title": title[:120],
            "tutorial_text": plain[:420],
            "mall_name": mall_name,
            "publish_time": pub_raw,
            "publish_ts": pub_ts,
            "price": price_val,
            "price_text": price_txt,
            "images": images,
            "goto_url": f"{QUESHU_BASE_URL}/link/{bid}/{bid}/",
            "post_url": f"{QUESHU_BASE_URL}/book/{bid}/",
        })
    return items


class QueshuSource(BaseDealSource):
    site_key = "queshu"
    source_key = "queshu"
    troubleshooting = {
        "endpoint": f"{QUESHU_BASE_URL}/jianlou/2-1-1-0/ | {QUESHU_BASE_URL}/link/{{bid}}/{{bid}}/",
        "http_403_429": "缺书网触发频控：请调大 interval_seconds 或降低 max_details。",
        "empty_or_parse": "缺书网捡漏页解析为 0 条：请核查 jianlou_book 结构是否变动。",
        "timeout_or_conn": "缺书网连接超时：下轮将自动重试。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        t0 = time.perf_counter()

        max_pages = max(1, int(ch.max_pages or 2))
        max_details = ctx.effective_max_details
        skip_set = ctx.known_ids
        max_age_cutoff = float(ctx.now_ts) - max(3600.0, float(ch.max_age_days or 2.0) * 86400.0)
        eff_cutoff = max(ctx.cutoff_ts, max_age_cutoff) if ctx.cutoff_ts is not None else max_age_cutoff

        headers = {**DEFAULT_HEADERS, "Referer": QUESHU_JIANLOU_URL}
        records: List[Dict[str, Any]] = []
        rejected_ids: List[str] = []
        detail_errors: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        raw_list_count = 0
        detail_attempted = 0
        detail_fetched = 0
        skipped_known = 0
        skipped_unsupported = 0
        skipped_no_detail = 0
        skipped_out_of_window = 0
        pages_crawled = 0
        last_http_status: Optional[int] = None
        rate_limited = False
        circuit_broken = False

        first_url = f"{QUESHU_BASE_URL}/jianlou/2-1-1-0/"
        for page in range(1, max_pages + 1):
            if circuit_broken or (max_details > 0 and detail_attempted >= max_details):
                break
            if page > 1:
                self.sleep_detail_delay(ctx)
            page_url = f"{QUESHU_BASE_URL}/jianlou/2-1-{page}-0/"
            resp = None
            try:
                resp = request_with_retry(
                    ctx.session,
                    "get",
                    page_url,
                    headers=headers,
                    timeout=float(ctx.timeout),
                )
                last_http_status = resp.status_code
                if resp.status_code != 200:
                    if is_rate_limit_status(resp.status_code):
                        rate_limited = True
                    detail_errors.append({
                        "error_url": page_url,
                        "http_status": resp.status_code,
                        "error_type": f"HTTP_{resp.status_code}",
                        "error": f"缺书网第 {page} 页返回 HTTP {resp.status_code}",
                    })
                    if page == 1:
                        return FetchResult(
                            status="error",
                            http_status=resp.status_code,
                            request_url=page_url,
                            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                            rate_limited=rate_limited,
                            detail_errors=detail_errors,
                        )
                    break
                resp.encoding = "utf-8"
                page_html = resp.text
            except Exception as exc:
                detail_errors.append({
                    "error_url": page_url,
                    "http_status": getattr(resp, "status_code", None),
                    "error_type": type(exc).__name__,
                    "error": f"缺书网第 {page} 页请求异常: {str(exc)[:160]}",
                })
                if page == 1:
                    return FetchResult(
                        status="error",
                        http_status=getattr(resp, "status_code", None),
                        request_url=page_url,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        rate_limited=False,
                        detail_errors=detail_errors,
                    )
                break

            pages_crawled += 1
            items = parse_queshu_page(page_html)
            if not items:
                break

            page_ids = [it["item_id"] for it in items]
            ctx.prefetch_known_ids(page_ids)

            hit_cutoff = False
            for it in items:
                bid = it["item_id"]
                if bid in seen_ids:
                    continue
                seen_ids.add(bid)
                raw_list_count += 1

                pub_ts = it.get("publish_ts")
                if pub_ts is not None and pub_ts < eff_cutoff:
                    skipped_out_of_window += 1
                    hit_cutoff = True
                    continue

                if bid in skip_set:
                    skipped_known += 1
                    continue

                # 列表页零请求前置排除确凿当当/亚马逊图书（优先按原生 [ 商城 ] 标签，辅以封面图床兜底），
                # 彻底杜绝当当低价错配 /link/{bid}/{bid}/ 京东高价链，且不消耗跳转配额
                list_mall = str(it.get("mall_name") or "").strip()
                if is_confirmed_unsupported_deal(mall_name=list_mall) or _is_confirmed_unsupported_cover(it["images"]):
                    skipped_unsupported += 1
                    rejected_ids.append(bid)
                    continue

                if circuit_broken or (max_details > 0 and detail_attempted >= max_details):
                    break

                if detail_attempted > 0:
                    self.sleep_detail_delay(ctx)
                detail_attempted += 1

                goto_url = it["goto_url"]
                resolved_url, status_tag, redir_http = resolve_redirect_url(
                    ctx.session,
                    goto_url,
                    timeout=min(8.0, float(ctx.timeout)),
                    max_hops=4,
                    referer=page_url,
                )
                if redir_http is not None and is_rate_limit_status(redir_http):
                    rate_limited = True
                    circuit_broken = True
                    detail_errors.append({
                        "item_id": bid,
                        "error_url": goto_url,
                        "http_status": redir_http,
                        "error_type": f"HTTP_{redir_http}",
                        "error": f"缺书网跳转解包触发频控 ({status_tag})",
                    })
                    break

                if status_tag == "unsupported_host":
                    skipped_unsupported += 1
                    rejected_ids.append(bid)
                    continue

                if status_tag not in ("already_direct", "redirect_ok", "js_or_meta_ok"):
                    skipped_no_detail += 1
                    continue

                links = [{"url": resolved_url, "label": "去购买"}]
                mall_name = list_mall or ("京东" if "jd.com" in resolved_url.lower() else "")
                if is_confirmed_unsupported_deal(mall_name=mall_name, links=links):
                    skipped_unsupported += 1
                    rejected_ids.append(bid)
                    continue

                detail_fetched += 1
                imgs = it["images"]
                record = build_deal_record(
                    source_site=self.site_key,
                    source_channel=ch.name,
                    source_item_id=bid,
                    source_url=it["post_url"],
                    title=it["title"],
                    price_text=it["price_text"],
                    price=it["price"],
                    image_url=imgs[0] if imgs else "",
                    mall_name=mall_name,
                    publish_time=it["publish_time"],
                    publish_ts=pub_ts,
                    tutorial_text=it["tutorial_text"],
                    tutorial_images=imgs,
                    extracted_links=links,
                    extracted_tokens=[],
                    raw_payload={"book_id": bid, "goto_url": goto_url},
                    source_list_page_url=page_url,
                    source_detail_url=it["post_url"],
                    has_full_detail=True,
                )
                if not has_valid_detail_and_tutorial(record):
                    skipped_no_detail += 1
                    rejected_ids.append(bid)
                    continue
                records.append(record)

            if hit_cutoff or has_reached_known_history(page_ids, skip_set, min_known=3):
                break

        return FetchResult(
            status="ok",
            http_status=last_http_status or 200,
            request_url=first_url,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            records=records,
            raw_list_count=raw_list_count,
            detail_fetched=detail_fetched,
            skipped_known=skipped_known,
            skipped_unsupported=skipped_unsupported,
            skipped_no_detail=skipped_no_detail,
            skipped_out_of_window=skipped_out_of_window,
            pages_crawled=pages_crawled,
            rejected_ids=rejected_ids,
            rate_limited=rate_limited,
            allow_empty_ok=(raw_list_count > 0 or pages_crawled > 0),
            detail_errors=detail_errors,
        )
