# -*- coding: utf-8 -*-
"""
数据源 25：太平洋聚超值优惠专区 (`https://best.pconline.com.cn/youhui/`)
================================================================================
- 复用 `ListDetailDealSource` 统一列表->详情状态机；
- 列表分页发现新帖 ID 后抓取详情页拿回真实发布时间、完整推荐正文、商品实图与直链；
- 优先使用详情正文直出电商链接，仅当正文无直链时再以短超时轻探 `load.jsp` 跳转，避免慢跳拖累整站。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import re
import time
from typing import Any, Dict, List, Optional, Set

from models.deal_constants import parse_publish_time_epoch

from .base import FetchContext, has_reached_known_history
from .filters import SOURCE_SELF_HOSTS, is_confirmed_unsupported_deal
from .http_client import resolve_redirect_url
from .list_detail_base import ListDetailDealSource, ListPhaseResult, SkipItem, fetch_page_html
from .parsing import (
    build_deal_record,
    extract_first_price,
    extract_links_images_and_tokens,
    strip_html_tags,
)

PC_BASE_URL = "https://best.pconline.com.cn"
_PC_EXCLUDE_HOSTS = set(SOURCE_SELF_HOSTS) | {"best.pconline.com.cn", "pconline.com.cn"}

_TITLE_TAG_RE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
_TITLE_SUFFIX_RE = re.compile(r"多少钱-聚超值.*$")
_ART_TXT_RE = re.compile(r'<div[^>]+class="[^"]*art-txt[^"]*"[^>]*>(.*?)</div>\s*(?:<div|<script)', re.S | re.I)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.S | re.I)
_TIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}|\d{2}-\d{2}\s+\d{2}:\d{2})")
_IMG_ATTR_RE = re.compile(
    r'(?:src|#src|data-src|data-original)=["\']((?:https?:)?//[^"\']+\.(?:jpg|jpeg|png|webp)[^"\']*)["\']',
    re.I,
)
_GOOD_IMG_HINTS = (
    "alicdn",
    "360buyimg",
    "pconline.com.cn/images/upload",
    "pconline.com.cn/images/product",
    "img.pconline",
    "jd.com",
    "pddpic",
)
_KNOWN_MALLS = ("京东", "天猫", "淘宝", "拼多多", "唯品会", "亚马逊", "苏宁", "考拉", "网易严选", "小米有品", "当当")


class PconlineSource(ListDetailDealSource):
    site_key = "pconline"
    source_key = "pconline"
    troubleshooting = {
        "endpoint": f"{PC_BASE_URL}/youhui/ | {PC_BASE_URL}/youhui/{{id}}.html",
        "http_403_429": "太平洋聚超值触发频控：请调大 interval_seconds 或降低 max_details。",
        "empty_or_parse": "太平洋聚超值列表解析为 0 条：请核查列表页 HTML 结构。",
        "timeout_or_conn": "太平洋聚超值连接超时：下轮将自动重试。",
    }

    def fetch_list_cards(self, ctx: FetchContext, t0: float) -> ListPhaseResult:
        params = ctx.channel.params or {}
        section = str(params.get("section") or "youhui").strip().strip("/")
        referer_tag = str(params.get("referer_tag") or ("YH" if section == "youhui" else "FX")).strip()
        max_pages = max(1, int(ctx.channel.max_pages or 2))
        base_url = f"{PC_BASE_URL}/{section}/"

        cards: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        pages_crawled = 0
        last_http: Optional[int] = None
        link_re = re.compile(rf"//best\.pconline\.com\.cn/{re.escape(section)}/(\d+)\.html", re.I)

        for page in range(1, max_pages + 1):
            if page > 1:
                self.sleep_detail_delay(ctx)
            page_url = base_url if page == 1 else f"{base_url}index_{page}.html"
            resp, body, err = fetch_page_html(
                ctx,
                page_url,
                t0=t0,
                referer=PC_BASE_URL + "/",
                error_prefix=f"聚超值第 {page} 页失败",
            )
            if err is not None:
                if page == 1:
                    return ListPhaseResult(error_result=err)
                break
            pages_crawled += 1
            last_http = getattr(resp, "status_code", 200)
            page_ids: List[str] = []
            for tid in link_re.findall(body):
                if tid in seen:
                    continue
                seen.add(tid)
                page_ids.append(tid)
                cards.append({
                    "item_id": tid,
                    "section": section,
                    "referer_tag": referer_tag,
                    "detail_url": f"{PC_BASE_URL}/{section}/{tid}.html",
                })
            if not page_ids:
                break
            ctx.prefetch_known_ids(page_ids)
            if has_reached_known_history(page_ids, ctx.known_ids, min_known=3):
                break

        return ListPhaseResult(
            cards=cards,
            request_url=base_url,
            http_status=last_http or 200,
            pages_crawled=pages_crawled,
            reached_end=True,
            allow_empty_ok=True,
        )

    def parse_detail_record(
        self,
        card: Dict[str, Any],
        det_resp: Any,
        det_html: str,
        list_res: ListPhaseResult,
        ctx: FetchContext,
    ) -> Optional[Dict[str, Any]]:
        tid = card["item_id"]
        m_title = _TITLE_TAG_RE.search(det_html or "")
        title = _TITLE_SUFFIX_RE.sub("", strip_html_tags(m_title.group(1)).strip()) if m_title else f"聚超值 #{tid}"

        m_art = _ART_TXT_RE.search(det_html or "")
        art_html = m_art.group(1) if m_art else (det_html or "")[:30000]
        art_txt = strip_html_tags(_SCRIPT_STYLE_RE.sub(" ", art_html)).strip()
        art_txt = re.sub(r"领[劵券]购买", "领券购买", art_txt)

        m_tm = _TIME_RE.search(art_txt)
        pub_raw = m_tm.group(1) if m_tm else ""
        pub_ts = parse_publish_time_epoch(pub_raw) if pub_raw else None

        max_age_cutoff = float(ctx.now_ts) - max(3600.0, float(ctx.channel.max_age_days or 2.0) * 86400.0)
        eff_cutoff = max(ctx.cutoff_ts, max_age_cutoff) if ctx.cutoff_ts is not None else max_age_cutoff
        if pub_ts is not None and pub_ts < eff_cutoff:
            raise SkipItem("out_of_window")

        mall = ""
        for mk in _KNOWN_MALLS:
            if mk in art_txt or mk in title:
                mall = mk
                break

        links, _, tokens = extract_links_images_and_tokens(
            art_html,
            base_url=PC_BASE_URL,
            exclude_hosts=_PC_EXCLUDE_HOSTS,
        )
        if not links and not tokens:
            go_url = f"{PC_BASE_URL}/load.jsp?topicId={tid}&referer={card['referer_tag']}"
            resolved, status_tag, _ = resolve_redirect_url(
                ctx.session,
                go_url,
                timeout=4.0,
                max_hops=3,
                referer=card["detail_url"],
            )
            if status_tag in ("already_direct", "redirect_ok", "js_or_meta_ok"):
                links = [{"url": resolved, "label": "去购买"}]

        if is_confirmed_unsupported_deal(mall_name=mall, links=links, tokens=tokens):
            raise SkipItem("unsupported")

        imgs: List[str] = []
        for raw_u in _IMG_ATTR_RE.findall((det_html or "")[:45000]):
            u = html_lib.unescape(raw_u).strip()
            if u.startswith("//"):
                u = "https:" + u
            if not u.startswith(("http://", "https://")):
                continue
            low = u.lower()
            if any(h in low for h in _GOOD_IMG_HINTS) and "blank.gif" not in low:
                if u not in imgs:
                    imgs.append(u)
            if len(imgs) >= 4:
                break

        price_val, price_txt = extract_first_price(title, art_txt)
        return build_deal_record(
            source_site=self.site_key,
            source_channel=ctx.channel.name,
            source_item_id=tid,
            source_url=card["detail_url"],
            title=(title or f"聚超值 #{tid}")[:120],
            price_text=price_txt,
            price=price_val,
            image_url=imgs[0] if imgs else "",
            mall_name=mall,
            publish_time=pub_raw,
            publish_ts=pub_ts,
            tutorial_text=art_txt[:600],
            tutorial_images=imgs,
            extracted_links=links,
            extracted_tokens=tokens,
            raw_payload={"topic_id": tid, "section": card["section"]},
            source_list_page_url=list_res.request_url,
            source_detail_url=card["detail_url"],
            has_full_detail=True,
        )
