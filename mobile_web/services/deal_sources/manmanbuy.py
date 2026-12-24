# -*- coding: utf-8 -*-
"""
数据源 21：慢慢买免登频道（精选折扣首页 + 三大排行榜）
================================================================================
- 支持声明式切换 4 个免登可读入口（统一走一套卡片解析、零请求非支持平台预筛与 302 直解链路）：
  - `board="main"`：精选折扣首页 (`https://cu.manmanbuy.com/`)，仅解析 `<li class="item">` 实时主信息流并提取原生发布时间与商城标签，自动隔离顶部榜单轮播与侧栏；
  - `board="hjphb" | "bcphb" | "rpphb"`：好价榜 / 白菜榜 / 热评榜 (`https://cu.manmanbuy.com/zhuanti/rank/Default.aspx?page=...`)；
- 服务端原生响应字符集为 `gb2312` / `GB18030`，强制按 `gb18030` 解码确保中文零乱码；
- 仅对未入库的新增条目调用 `goto_{id}.aspx` 免登 302 跳转解包拿回真实淘宝/京东/拼多多直链，
  绝不触碰受人机核验保护的 `discuxiao_{id}.aspx` 详情页；单站独立隔离，互不连坐。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import re
import time
from typing import Any, Dict, List, Optional, Set

from models.deal_constants import parse_publish_time_epoch

from .base import BaseDealSource, FetchContext, FetchResult
from .filters import (
    SOURCE_SELF_HOSTS,
    has_valid_detail_and_tutorial,
    is_confirmed_unsupported_deal,
)
from .http_client import (
    DEFAULT_HEADERS,
    is_rate_limit_status,
    request_with_retry,
    resolve_redirect_url,
)
from .parsing import (
    build_deal_record,
    extract_first_price,
    strip_html_tags,
)

MMB_BASE_URL = "https://cu.manmanbuy.com"
MMB_RANK_URL = f"{MMB_BASE_URL}/zhuanti/rank/Default.aspx"

_DISCUXIAO_ID_RE = re.compile(r"discuxiao_(\d+)\.aspx", re.I)
_ONERROR_ATTR_RE = re.compile(r'\bonerror\s*=\s*(?:"[^"]*"|\'[^\']*\')', re.I)
_IMG_TAG_RE = re.compile(r"<img\b[^>]+>", re.I)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)[^>]*>.*?</(?:script|style)>", re.S | re.I)
# 剥离慢慢买排行榜卡片头部的 CSS iconfont 私用区图标及紧邻赞/踩/评计数（如 "39 \ue627 5 \ue625 3 \ue626 0 "），绝不误删正文标题数字
_MMB_ICON_COUNTER_RE = re.compile(r"(?:\b\d+\s*)?(?:[\ue000-\uf8ff]\s*\d*\s*)+")
_KNOWN_MALL_KEYWORDS = (
    "京东",
    "天猫",
    "淘宝",
    "拼多多",
    "唯品会",
    "亚马逊",
    "苏宁",
    "考拉",
    "网易严选",
    "小米有品",
    "当当",
    "抖音",
)
_BAD_IMG_HINTS = ("kong.gif", "blank.gif", "loading", "icon", "logo", "avatar")


def _extract_mmb_images(block_html: str) -> List[str]:
    cleaned = _ONERROR_ATTR_RE.sub("", block_html or "")
    imgs: List[str] = []
    for tag in _IMG_TAG_RE.findall(cleaned):
        for attr in ("data-original", "original", "data-src", "src"):
            m = re.search(rf'\b{attr}\s*=\s*["\']([^"\']+)["\']', tag, re.I)
            if not m:
                continue
            u = html_lib.unescape(m.group(1)).strip()
            if u.startswith("//"):
                u = "https:" + u
            if not u.startswith(("http://", "https://")):
                continue
            low = u.lower()
            if any(bad in low for bad in _BAD_IMG_HINTS):
                continue
            if u not in imgs:
                imgs.append(u)
            break
    return imgs[:3]


_LI_BLOCK_RE = re.compile(r"<li\b[^>]*>(.*?)</li>", re.S | re.I)
_MAIN_ITEM_LI_RE = re.compile(r'<li\b[^>]*\bclass\s*=\s*(["\'])[^"\']*\bitem\b[^"\']*\1[^>]*>(.*?)</li>', re.S | re.I)
_ITEM_TITLE_RE = re.compile(r'<a\b[^>]*\bclass\s*=\s*["\'][^"\']*\bitemTitle\b[^"\']*["\'][^>]*>(.*?)</a>', re.S | re.I)
_ITEM_SUBTITLE_RE = re.compile(r'<a\b[^>]*\bclass\s*=\s*["\'][^"\']*\bitemSubTitle\b[^"\']*["\'][^>]*>(.*?)</a>', re.S | re.I)
_SPAN_MALL_RE = re.compile(r'<span\b[^>]*\bclass\s*=\s*["\'][^"\']*\bmall\b[^"\']*["\'][^>]*>(.*?)</span>', re.S | re.I)
_SPAN_TIME_RE = re.compile(r'<span\b[^>]*\bclass\s*=\s*["\'][^"\']*\btime\b[^"\']*["\'][^>]*>(.*?)</span>', re.S | re.I)


def _clean_mmb_text(raw: str) -> str:
    txt = strip_html_tags(_SCRIPT_STYLE_RE.sub(" ", raw or "")).strip()
    return re.sub(r"\s+", " ", _MMB_ICON_COUNTER_RE.sub(" ", txt)).strip()


def _parse_single_mmb_card(did: str, blk: str) -> Dict[str, Any]:
    plain = _clean_mmb_text(blk)
    plain = re.sub(r"\s*去看看(?:\s+去看看)*\s*$", "", plain).strip()

    title = ""
    m_it = _ITEM_TITLE_RE.search(blk)
    if m_it:
        main_t = _clean_mmb_text(m_it.group(1))
        m_sub = _ITEM_SUBTITLE_RE.search(blk)
        sub_t = _clean_mmb_text(m_sub.group(1)) if m_sub else ""
        if len(main_t) >= 3:
            title = f"{main_t} {sub_t}".strip() if sub_t and sub_t not in main_t else main_t

    if len(title) < 4:
        for m_anchor in re.finditer(
            rf'href=["\'][^"\']*discuxiao_{re.escape(did)}\.aspx["\'][^>]*>(.*?)</a>',
            blk,
            re.S | re.I,
        ):
            cand = _clean_mmb_text(m_anchor.group(1))
            if len(cand) >= 4 and not re.fullmatch(r"[\d\s.,+\-/]+", cand) and cand != "去看看":
                title = cand
                break
    if len(title) < 4:
        m_title_attr = re.search(
            rf'href=["\'][^"\']*discuxiao_{re.escape(did)}\.aspx["\'][^>]*\btitle=(["\'])(.{{4,160}}?)\1',
            blk,
            re.I,
        )
        title = html_lib.unescape(m_title_attr.group(2)).strip() if m_title_attr else ""
    if len(title) < 4:
        m_alt = re.search(r'\balt=(["\'])(.{4,160}?)\1', blk, re.I)
        title = html_lib.unescape(m_alt.group(2)).strip() if m_alt else plain[:80]

    mall = ""
    m_mall = _SPAN_MALL_RE.search(blk)
    if m_mall:
        mall = _clean_mmb_text(m_mall.group(1))[:30]
    if not mall:
        for mk in _KNOWN_MALL_KEYWORDS:
            if mk in plain or mk in title:
                mall = mk
                break

    publish_ts: Optional[float] = None
    m_time = _SPAN_TIME_RE.search(blk)
    if m_time:
        t_str = _clean_mmb_text(m_time.group(1))
        if t_str:
            publish_ts = parse_publish_time_epoch(t_str)

    imgs = _extract_mmb_images(blk)
    tutorial_text = plain[:420] if len(plain) >= 6 else title[:420]
    price_val, price_txt = extract_first_price(title, tutorial_text)
    return {
        "item_id": did,
        "title": title[:120],
        "tutorial_text": tutorial_text,
        "mall_name": mall,
        "publish_ts": publish_ts,
        "price": price_val,
        "price_text": price_txt,
        "images": imgs,
        "goto_url": f"{MMB_BASE_URL}/goto_{did}.aspx",
        "post_url": f"{MMB_BASE_URL}/discuxiao_{did}.aspx",
    }


def parse_manmanbuy_main_cards(page_html: str, *, max_cards: int = 40) -> List[Dict[str, Any]]:
    """仅解析慢慢买精选折扣首页 `<li class='item'>` 实时主信息流，天然隔离顶部榜单轮播与侧栏。"""
    if not page_html:
        return []
    cards: List[Dict[str, Any]] = []
    seen: Set[str] = set()

    for _, li_html in _MAIN_ITEM_LI_RE.findall(page_html):
        m = _DISCUXIAO_ID_RE.search(li_html)
        if not m:
            continue
        did = m.group(1)
        if did in seen:
            continue
        seen.add(did)
        cards.append(_parse_single_mmb_card(did, li_html))
        if len(cards) >= max_cards:
            break
    return cards


def parse_manmanbuy_rank_cards(page_html: str, *, max_cards: int = 60) -> List[Dict[str, Any]]:
    """解析慢慢买专题排行榜 HTML 卡片，优先按 `<li>` 卡片边界隔离防跨卡串位。"""
    if not page_html:
        return []
    cards: List[Dict[str, Any]] = []
    seen: Set[str] = set()

    for li_html in _LI_BLOCK_RE.findall(page_html):
        m = _DISCUXIAO_ID_RE.search(li_html)
        if not m:
            continue
        did = m.group(1)
        if did in seen:
            continue
        seen.add(did)
        cards.append(_parse_single_mmb_card(did, li_html))
        if len(cards) >= max_cards:
            return cards

    if cards:
        return cards

    for m in _DISCUXIAO_ID_RE.finditer(page_html):
        did = m.group(1)
        if did in seen:
            continue
        seen.add(did)
        blk = page_html[max(0, m.start() - 350) : m.end() + 900]
        cards.append(_parse_single_mmb_card(did, blk))
        if len(cards) >= max_cards:
            break
    return cards


class ManmanbuySource(BaseDealSource):
    site_key = "manmanbuy"
    source_key = "manmanbuy"
    troubleshooting = {
        "endpoint": f"{MMB_BASE_URL}/ (board=main) | {MMB_RANK_URL}?page={{board}} | {MMB_BASE_URL}/goto_{{id}}.aspx",
        "http_403_429": "慢慢买返回频控：请调大 interval_seconds 或降低 max_details。",
        "empty_or_parse": "慢慢买解析为 0 条：请核查页面 HTML 结构或编码。",
        "timeout_or_conn": "慢慢买连接超时：下轮将自动重试。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        params = ch.params or {}
        t0 = time.perf_counter()

        board = str(params.get("board") or "hjphb").strip().lower()
        is_main = board == "main"
        req_url = f"{MMB_BASE_URL}/" if is_main else f"{MMB_RANK_URL}?page={board}"
        full_sweep = ch.fetch_mode == "full_sweep"
        max_details = ctx.effective_max_details
        skip_set = ctx.known_ids

        headers = {**DEFAULT_HEADERS, "Referer": MMB_BASE_URL + "/"}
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
                        "error": f"慢慢买排行榜返回 HTTP {resp.status_code}",
                    }],
                )
            ct = str(resp.headers.get("Content-Type") or "").lower()
            resp.encoding = "utf-8" if "utf-8" in ct else "gb18030"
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
                    "error": f"慢慢买排行榜请求异常: {str(exc)[:160]}",
                }],
            )

        cards = parse_manmanbuy_main_cards(page_html) if is_main else parse_manmanbuy_rank_cards(page_html)
        if not cards:
            return FetchResult(
                status="ok",
                http_status=200,
                request_url=req_url,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                raw_list_count=0,
                pages_crawled=1,
            )

        ctx.prefetch_known_ids(c["item_id"] for c in cards)

        records: List[Dict[str, Any]] = []
        touch_ids: List[str] = []
        rejected_ids: List[str] = []
        detail_errors: List[Dict[str, Any]] = []
        skipped_known = 0
        skipped_unsupported = 0
        skipped_no_detail = 0
        detail_attempted = 0
        detail_fetched = 0
        rate_limited = False
        circuit_broken = False

        for card in cards:
            did = card["item_id"]
            mall_name = card["mall_name"]
            if mall_name and is_confirmed_unsupported_deal(mall_name=mall_name):
                skipped_unsupported += 1
                rejected_ids.append(did)
                continue

            if full_sweep:
                touch_ids.append(did)

            if did in skip_set:
                skipped_known += 1
                continue

            if circuit_broken or (max_details > 0 and detail_attempted >= max_details):
                if full_sweep:
                    continue
                break

            if detail_attempted > 0:
                self.sleep_detail_delay(ctx)
            detail_attempted += 1

            goto_url = card["goto_url"]
            resolved_url, status_tag, redir_http = resolve_redirect_url(
                ctx.session,
                goto_url,
                timeout=min(8.0, float(ctx.timeout)),
                max_hops=4,
                referer=req_url,
            )
            if redir_http is not None and is_rate_limit_status(redir_http):
                rate_limited = True
                circuit_broken = True
                detail_errors.append({
                    "item_id": did,
                    "error_url": goto_url,
                    "http_status": redir_http,
                    "error_type": f"HTTP_{redir_http}",
                    "error": f"跳转解包触发频控 ({status_tag})",
                })
                if full_sweep:
                    continue
                break

            if status_tag == "unsupported_host":
                skipped_unsupported += 1
                rejected_ids.append(did)
                continue

            if status_tag not in ("already_direct", "redirect_ok", "js_or_meta_ok"):
                skipped_no_detail += 1
                continue

            links = [{"url": resolved_url, "label": "去购买"}]
            if is_confirmed_unsupported_deal(mall_name=mall_name, links=links):
                skipped_unsupported += 1
                rejected_ids.append(did)
                continue

            detail_fetched += 1
            imgs = card["images"]
            record = build_deal_record(
                source_site=self.site_key,
                source_channel=ch.name,
                source_item_id=did,
                source_url=card["post_url"],
                title=card["title"],
                price_text=card["price_text"],
                price=card["price"],
                image_url=imgs[0] if imgs else "",
                mall_name=mall_name,
                publish_ts=float(card["publish_ts"]) if card.get("publish_ts") else float(ctx.now_ts),
                tutorial_text=card["tutorial_text"],
                tutorial_images=imgs,
                extracted_links=links,
                extracted_tokens=[],
                raw_payload={"board": board, "goto_url": goto_url},
                source_list_page_url=req_url,
                source_detail_url=card["post_url"],
                has_full_detail=True,
            )
            if not has_valid_detail_and_tutorial(record):
                skipped_no_detail += 1
                rejected_ids.append(did)
                continue
            records.append(record)

        return FetchResult(
            status="ok",
            http_status=200,
            request_url=req_url,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            records=records,
            raw_list_count=len(cards),
            detail_fetched=detail_fetched,
            skipped_known=skipped_known,
            skipped_unsupported=skipped_unsupported,
            skipped_no_detail=skipped_no_detail,
            pages_crawled=1,
            touch_ids=touch_ids,
            rejected_ids=rejected_ids,
            sweep_completed=bool(full_sweep and not rate_limited and not circuit_broken),
            rate_limited=rate_limited,
            allow_empty_ok=True,
            detail_errors=detail_errors,
        )
