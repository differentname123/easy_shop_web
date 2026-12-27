# -*- coding: utf-8 -*-
"""
数据源 20：折淘客云线报微信/QQ群实时流 (`https://www.zhetaoke.com/xianbao.aspx`)
================================================================================
- 免登录 HTML 实时群流，每群按独立 `group_id` 抓取，天然携带精准到秒的发布时间、
  原始群图文案、真实商品/群聊图片与淘宝/京东/拼多多链接/口令；
- 严格遵循 `time_window` 回溯与已知历史早停策略，ID 强制带群号前缀 (`{group_id}_{rid}`)
  防止跨群撞号；单群失效或空窗返回不触发站点级熔断，与其他站点完全物理隔离。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from models.deal_constants import parse_publish_time_epoch
from models.product import is_standalone_ecommerce_token

from .base import BaseDealSource, FetchContext, FetchResult, has_reached_known_history
from .filters import (
    SOURCE_SELF_HOSTS,
    has_valid_detail_and_tutorial,
    is_confirmed_unsupported_deal,
)
from .http_client import DEFAULT_HEADERS, is_rate_limit_status, request_with_retry
from .parsing import (
    build_deal_record,
    extract_first_price,
    extract_links_images_and_tokens,
    html_to_tutorial_text,
)

ZTK_BASE_URL = "https://www.zhetaoke.com"
ZTK_XIANBAO_URL = f"{ZTK_BASE_URL}/xianbao.aspx"
_ZTK_EXCLUDE_HOSTS = set(SOURCE_SELF_HOSTS) | {"zhetaoke.com", "www.zhetaoke.com"}

_PRODUCT_BLOCK_RE = re.compile(r'<div class="sc-product">(.*?)</div>\s*</div>\s*</td>', re.S | re.I)
_DATA_ID_RE = re.compile(r"data-id=['\"](\d+)['\"]", re.I)
_PRODUCT_IMG_RE = re.compile(
    r'<div class="product-img">.*?<img[^>]+(?:src|data-original)=["\']([^"\']+)["\']',
    re.S | re.I,
)
_PRODUCT_TIT_RE = re.compile(r'<div class="product-tit1">(.*?)</div>', re.S | re.I)
_QQ_REPLY_PREFIX_RE = re.compile(
    r"^\s*\[Reply,MsgID=[^\]]*?\](?:\s*\[@[^\]]{1,40}\])?\s*",
    re.S | re.I,
)
_TIMESTAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})")


def _pick_zhetaoke_title(tutorial_text: str, group_id: str, raw_id: str) -> str:
    for raw_ln in (tutorial_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith(("http://", "https://")) or is_standalone_ecommerce_token(ln):
            continue
        cleaned = re.sub(r"https?://\S+", "", ln).strip(" -|")
        if len(cleaned) >= 3:
            return cleaned[:120]
    return f"折淘客_{group_id} #{raw_id}"


def parse_zhetaoke_page(page_html: str, group_id: str, page_url: str) -> List[Dict[str, Any]]:
    """解析折淘客单页群线报卡片列表，提取原生文案、链接、口令、图片与发布时间戳。"""
    if not page_html:
        return []
    blocks = _PRODUCT_BLOCK_RE.findall(page_html)
    if not blocks and '<div class="sc-product">' in page_html:
        blocks = page_html.split('<div class="sc-product">')[1:]

    items: List[Dict[str, Any]] = []
    for idx, blk in enumerate(blocks):
        m_id = _DATA_ID_RE.search(blk)
        raw_id = m_id.group(1).strip() if m_id else f"idx{idx}"
        item_id = f"{group_id}_{raw_id}"

        imgs: List[str] = []
        m_img = _PRODUCT_IMG_RE.search(blk)
        if m_img:
            u = html_lib.unescape(m_img.group(1).strip())
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith(("http://", "https://")) and "nopic" not in u.lower():
                imgs.append(u)

        m_tit = _PRODUCT_TIT_RE.search(blk)
        tit_html = m_tit.group(1) if m_tit else ""
        if tit_html:
            tit_html = _QQ_REPLY_PREFIX_RE.sub("", tit_html)
        tutorial_text = html_to_tutorial_text(tit_html, base_url=ZTK_BASE_URL, keep_images=False).strip()
        tutorial_text = _QQ_REPLY_PREFIX_RE.sub("", tutorial_text).strip()
        links, _, tokens = extract_links_images_and_tokens(
            tit_html,
            base_url=ZTK_BASE_URL,
            exclude_hosts=_ZTK_EXCLUDE_HOSTS,
        )
        if not links and not tokens and tutorial_text:
            links, _, tokens = extract_links_images_and_tokens(
                html_lib.escape(tutorial_text, quote=False),
                base_url=ZTK_BASE_URL,
                exclude_hosts=_ZTK_EXCLUDE_HOSTS,
            )

        m_ts = _TIMESTAMP_RE.search(blk)
        pub_raw = m_ts.group(1) if m_ts else ""
        pub_ts = parse_publish_time_epoch(pub_raw) if pub_raw else None

        title = _pick_zhetaoke_title(tutorial_text, group_id, raw_id)
        price_val, price_txt = extract_first_price(title, tutorial_text)

        items.append({
            "item_id": item_id,
            "raw_id": raw_id,
            "title": title,
            "tutorial_text": tutorial_text,
            "publish_time": pub_raw,
            "publish_ts": pub_ts,
            "price": price_val,
            "price_text": price_txt,
            "links": links,
            "tokens": tokens,
            "images": imgs,
            "post_url": page_url,
        })
    return items


class ZhetaokeSource(BaseDealSource):
    site_key = "zhetaoke"
    source_key = "zhetaoke"
    troubleshooting = {
        "endpoint": f"{ZTK_XIANBAO_URL}?id={{group_id}}&page=1&q=&plat=",
        "http_403_429": "折淘客页面触发频控：请调大 interval_seconds 或 sleep_after。",
        "empty_or_parse": "折淘客该群窗口内暂无新消息或群已停更（若连续失败将自动仅隔离该群）。",
        "timeout_or_conn": "折淘客连接超时：下轮将自动重试。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        params = ch.params or {}
        t0 = time.perf_counter()

        group_id = str(params.get("group_id") or "").strip()
        if not group_id:
            return FetchResult(
                status="error",
                http_status=None,
                request_url=ch.default_url or ZTK_XIANBAO_URL,
                elapsed_ms=0.0,
                detail_errors=[{"error": "缺少 params.group_id 配置", "error_type": "ConfigError"}],
            )

        max_pages = max(1, int(ch.max_pages or 2))
        cutoff_ts = ctx.cutoff_ts
        max_age_cutoff = float(ctx.now_ts) - max(3600.0, float(ch.max_age_days or 2.0) * 86400.0)
        eff_cutoff = max(cutoff_ts, max_age_cutoff) if cutoff_ts is not None else max_age_cutoff
        skip_set = ctx.known_ids

        base_page_url = f"{ZTK_XIANBAO_URL}?id={group_id}&page=1&q=&plat="
        headers = {**DEFAULT_HEADERS, "Referer": ZTK_XIANBAO_URL}

        records: List[Dict[str, Any]] = []
        rejected_ids: List[str] = []
        detail_errors: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        raw_list_count = 0
        skipped_known = 0
        skipped_unsupported = 0
        skipped_no_detail = 0
        skipped_out_of_window = 0
        pages_crawled = 0
        last_http_status: Optional[int] = None
        rate_limited = False

        for page in range(1, max_pages + 1):
            if page > 1:
                self.sleep_detail_delay(ctx)
            page_url = f"{ZTK_XIANBAO_URL}?id={group_id}&page={page}&q=&plat="
            resp = None
            try:
                resp = request_with_retry(ctx.session, "get", page_url, headers=headers, timeout=ctx.timeout)
                last_http_status = resp.status_code
                if resp.status_code != 200:
                    if is_rate_limit_status(resp.status_code):
                        rate_limited = True
                    detail_errors.append({
                        "error_url": page_url,
                        "http_status": resp.status_code,
                        "error_type": f"HTTP_{resp.status_code}",
                        "error": f"第 {page} 页返回 HTTP {resp.status_code}",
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
                    "error": f"第 {page} 页请求异常: {str(exc)[:160]}",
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
            parsed = parse_zhetaoke_page(page_html, group_id, base_page_url)
            if not parsed:
                break

            page_ids = [it["item_id"] for it in parsed]
            ctx.prefetch_known_ids(page_ids)

            hit_cutoff = False
            for it in parsed:
                item_id = it["item_id"]
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                raw_list_count += 1

                pub_ts = it.get("publish_ts")
                if pub_ts is not None and pub_ts < eff_cutoff:
                    skipped_out_of_window += 1
                    hit_cutoff = True
                    continue

                if item_id in skip_set:
                    skipped_known += 1
                    continue

                links = it.get("links") or []
                tokens = it.get("tokens") or []
                if is_confirmed_unsupported_deal(links=links, tokens=tokens):
                    skipped_unsupported += 1
                    rejected_ids.append(item_id)
                    continue

                imgs = it.get("images") or []
                record = build_deal_record(
                    source_site=self.site_key,
                    source_channel=ch.name,
                    source_item_id=item_id,
                    source_url=base_page_url,
                    title=it["title"],
                    price_text=it.get("price_text") or "",
                    price=it.get("price"),
                    image_url=imgs[0] if imgs else "",
                    publish_time=it.get("publish_time") or "",
                    publish_ts=pub_ts,
                    tutorial_text=it.get("tutorial_text") or "",
                    tutorial_images=imgs,
                    extracted_links=links,
                    extracted_tokens=tokens,
                    raw_payload={"group_id": group_id, "raw_id": it.get("raw_id")},
                    source_list_page_url=page_url,
                    source_detail_url=base_page_url,
                    has_full_detail=True,
                )
                if not has_valid_detail_and_tutorial(record):
                    skipped_no_detail += 1
                    rejected_ids.append(item_id)
                    continue
                records.append(record)

            if hit_cutoff or has_reached_known_history(page_ids, skip_set, min_known=3):
                break

        return FetchResult(
            status="ok",
            http_status=last_http_status or 200,
            request_url=base_page_url,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            records=records,
            raw_list_count=raw_list_count,
            detail_fetched=len(records),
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
