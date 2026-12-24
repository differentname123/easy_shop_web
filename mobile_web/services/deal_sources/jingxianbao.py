# -*- coding: utf-8 -*-
"""
数据源 22：鲸线报多子频道独立适配器 (`https://xianbao.icu`)
================================================================================
- 支持独立配置 `/xianbao/wb`（微博线报）、`/shopping/tb`（淘宝购物）、`/shopping/jd`（京东购物）；
- 复用 `ListDetailDealSource` 统一列表->详情状态机；详情解析严格剥离 `<aside>` 侧栏、
  「相关推荐/最新线报/猜你喜欢」推荐流与顶部导航，彻底防串货；
- 自动解包 `/img-proxy?url=...` 还原真实商品/实拍图片；微博社区流启用强电商锚点门禁。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from models.deal_constants import parse_publish_time_epoch

from .base import FetchContext
from .filters import (
    SOURCE_SELF_HOSTS,
    has_strong_ecommerce_anchor,
    is_confirmed_unsupported_deal,
)
from .list_detail_base import ListDetailDealSource, ListPhaseResult, SkipItem, fetch_page_html
from .parsing import (
    build_deal_record,
    extract_first_price,
    extract_links_images_and_tokens,
    strip_html_tags,
)

JXB_BASE_URL = "https://xianbao.icu"
_JXB_EXCLUDE_HOSTS = set(SOURCE_SELF_HOSTS) | {"xianbao.icu", "www.xianbao.icu"}
_ASIDE_RE = re.compile(r"<aside\b[^>]*>.*?</aside>", re.S | re.I)
_ARTICLE_RE = re.compile(r"<article\b[^>]*>(.*?)</article>", re.S | re.I)
_MAIN_RE = re.compile(r"<main\b[^>]*>(.*?)</main>", re.S | re.I)
_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.S | re.I)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.S | re.I)
_IMG_SRC_RE = re.compile(r'<img\b[^>]+(?:src|data-original|data-src)=["\']([^"\']+)["\']', re.I)
_PUB_TIME_RE = re.compile(r"(202\d-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)")
_NAV_PREFIX_RE = re.compile(
    r"^全部\s+(?:淘宝\s+京东\s+拼多多\s+抖音\s+唯品会\s+其他|鲸线报\s+赚客吧\s+新赚吧\s+小嘀咕\s+微博\s+豆瓣线报\s+酷安)\s*"
)
_CUT_MARKERS = ("相关推荐", "最新线报", "热门线报", "最新购物", "相似商品", "猜你喜欢", "上一篇", "下一篇")
_FOOTER_CUT_MARKERS = ("版权与来源", "来源网址：", "来源网址:", "免责声明")
_TRAILING_UI_RE = re.compile(r"(?:\s*(?:复制|每日|收藏|举报|分享|点赞))+\s*$")
_BAD_IMG_HINTS = ("logo", "avatar", "icon", "qrcode", "blank.gif", "loading")


def _clean_jxb_images(body_html: str) -> List[str]:
    imgs: List[str] = []
    for raw in _IMG_SRC_RE.findall(body_html or ""):
        u = html_lib.unescape(raw).strip()
        if not u or u.startswith("data:"):
            continue
        if u.startswith("/img-proxy?url="):
            u = unquote(u.split("url=", 1)[1]).strip()
        elif u.startswith("//"):
            u = "https:" + u
        elif u.startswith("/"):
            u = JXB_BASE_URL + u
        if not u.startswith(("http://", "https://")):
            continue
        if any(bad in u.lower() for bad in _BAD_IMG_HINTS):
            continue
        if u not in imgs:
            imgs.append(u)
        if len(imgs) >= 4:
            break
    return imgs


class JingxianbaoSource(ListDetailDealSource):
    site_key = "jingxianbao"
    source_key = "jingxianbao"
    troubleshooting = {
        "endpoint": f"{JXB_BASE_URL}/shopping/tb | {JXB_BASE_URL}/shopping/jd | {JXB_BASE_URL}/xianbao/wb",
        "http_403_429": "鲸线报触发访问频控：请调大 interval_seconds 或 detail_delay_seconds。",
        "empty_or_parse": "鲸线报列表解析为 0 条：请核查详情链接路由规则是否变动。",
        "timeout_or_conn": "鲸线报连接超时：下轮将自动重试。",
    }

    def fetch_list_cards(self, ctx: FetchContext, t0: float) -> ListPhaseResult:
        params = ctx.channel.params or {}
        path = str(params.get("path") or "/shopping/tb").strip()
        if not path.startswith("/"):
            path = "/" + path
        list_url = JXB_BASE_URL + path
        kind = "shopping" if path.startswith("/shopping") else "xianbao"

        resp, body, err = fetch_page_html(
            ctx,
            list_url,
            t0=t0,
            referer=JXB_BASE_URL + "/",
            error_prefix="鲸线报列表页失败",
        )
        if err is not None:
            return ListPhaseResult(error_result=err)

        detail_ids = list(dict.fromkeys(re.findall(rf"/{kind}/detail/(\d+)", body)))
        explicit_plat = ""
        if path.endswith("/tb"):
            explicit_plat = "taobao"
        elif path.endswith("/jd"):
            explicit_plat = "jd"

        cards: List[Dict[str, Any]] = []
        for did in detail_ids[:40]:
            cards.append({
                "item_id": f"{kind}_{did}",
                "raw_id": did,
                "kind": kind,
                "explicit_platform": explicit_plat,
                "detail_url": f"{JXB_BASE_URL}/{kind}/detail/{did}",
            })
        return ListPhaseResult(
            cards=cards,
            request_url=list_url,
            http_status=getattr(resp, "status_code", 200),
            pages_crawled=1,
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
        params = ctx.channel.params or {}
        require_strong_anchor = bool(params.get("require_strong_anchor", card.get("kind") == "xianbao"))

        plain_full = strip_html_tags(_SCRIPT_STYLE_RE.sub(" ", det_html or "")).strip()
        m_h1 = _H1_RE.search(det_html or "")
        title = strip_html_tags(m_h1.group(1)).strip() if m_h1 else plain_full[:60]

        no_aside = _ASIDE_RE.sub(" ", det_html or "")
        m_body = _ARTICLE_RE.search(no_aside) or _MAIN_RE.search(no_aside)
        body_html = m_body.group(1) if m_body else no_aside
        for kw in _CUT_MARKERS:
            pos = body_html.find(kw)
            if pos > 120:
                body_html = body_html[:pos]
        for fkw in _FOOTER_CUT_MARKERS:
            pos = body_html.find(fkw)
            if pos > 20:
                body_html = body_html[:pos]

        body_clean = strip_html_tags(_SCRIPT_STYLE_RE.sub(" ", body_html)).strip()
        body_clean = _NAV_PREFIX_RE.sub("", body_clean).strip()
        body_clean = _TRAILING_UI_RE.sub("", body_clean).strip()

        m_tm = _PUB_TIME_RE.search(body_clean or plain_full)
        pub_raw = m_tm.group(1) if m_tm else ""
        pub_ts = parse_publish_time_epoch(pub_raw) if pub_raw else None

        max_age_cutoff = float(ctx.now_ts) - max(3600.0, float(ctx.channel.max_age_days or 2.0) * 86400.0)
        eff_cutoff = max(ctx.cutoff_ts, max_age_cutoff) if ctx.cutoff_ts is not None else max_age_cutoff
        if pub_ts is not None and pub_ts < eff_cutoff:
            raise SkipItem("out_of_window")

        links, _, tokens = extract_links_images_and_tokens(
            body_html,
            base_url=JXB_BASE_URL,
            exclude_hosts=_JXB_EXCLUDE_HOSTS,
        )
        if is_confirmed_unsupported_deal(
            platform_code=card.get("explicit_platform") or "",
            links=links,
            tokens=tokens,
        ):
            raise SkipItem("unsupported")

        if require_strong_anchor and not has_strong_ecommerce_anchor(
            links=links,
            tokens=tokens,
        ):
            raise SkipItem("no_detail")

        imgs = _clean_jxb_images(body_html)
        price_val, price_txt = extract_first_price(title, body_clean)
        return build_deal_record(
            source_site=self.site_key,
            source_channel=ctx.channel.name,
            source_item_id=card["item_id"],
            source_url=card["detail_url"],
            title=(title or f"鲸线报 #{card['raw_id']}")[:120],
            price_text=price_txt,
            price=price_val,
            image_url=imgs[0] if imgs else "",
            publish_time=pub_raw,
            publish_ts=pub_ts,
            tutorial_text=body_clean[:600],
            tutorial_images=imgs,
            extracted_links=links,
            extracted_tokens=tokens,
            raw_payload={"kind": card["kind"], "raw_id": card["raw_id"]},
            explicit_platform=card.get("explicit_platform") or None,
            source_list_page_url=list_res.request_url,
            source_detail_url=card["detail_url"],
            has_full_detail=True,
        )
