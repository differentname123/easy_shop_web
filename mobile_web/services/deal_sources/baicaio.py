# -*- coding: utf-8 -*-
"""
数据源 12：白菜哦 (`https://www.baicaio.com/`)
================================================================================
- 支持两个监控频道：
  1. `"nice"` (`https://www.baicaio.com/nice/`)：编辑推荐第一页（20 条），每 30 分钟拉取一次；
  2. `"hour"` (`https://www.baicaio.com/hour/`)：小时排行榜全量巡视，每 30 分钟拉取一次，
     并以本次拉取时间作为发布时间（不以源站更新时间为准）。
- 关键防错与跳板解包机制：
  1. 详情页顶部导航栏硬编码了 `orig-show-id-3`（天猫商城），因此真实商城名必须从商品标签区
     `<div class="mt-15 biaoqian">...<a title="商城：...">` 提取；
  2. 详情页内的购买按钮 (`去购买`) 与正文超链接有时是内部跳板 `/?m=item&a=tgo&to=...`
     （请求后返回 HTTP 302 `Location: https://u.jd.com/...` 或调试正文 `["url"]=>...`），
     本插件会自动解包为真实明文电商短链再入库并参与非淘京拼过滤；
  3. 仅提取 `<!--正文start-->...<!--正文end-->` 正文与主购买按钮，避免边栏推荐串货。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urljoin, urlsplit

from models.deal_constants import parse_publish_time_epoch
from models.product import detect_platform_signal

from .base import FetchContext, FetchResult
from .filters import SOURCE_SELF_HOSTS, is_confirmed_unsupported_deal, is_host_match
from .http_client import DEFAULT_HEADERS, request_with_retry
from .list_detail_base import ListDetailDealSource, ListPhaseResult, SkipItem, fetch_page_html
from .parsing import (
    build_deal_record,
    extract_balanced_tag,
    extract_links_images_and_tokens,
    html_to_tutorial_text,
    strip_html_tags,
)

# ==============================================================================
# 白菜哦专属反爬（acw_sc__v2 JS 挑战）本地化解
# ==============================================================================
# 线上实证（2026-12-20）：命中风控后站点返回仅 4.3KB 的挑战页
#   `<script>var arg1='<40位十六进制>'; ... document.cookie='acw_sc__v2=...'`
# 浏览器执行脚本写 Cookie 后自动重载，因此人工浏览器「一切正常」，而裸 requests
# 只拿到挑战页（列表解析 0 条）；持续不解挑战还会被升级为 TLS 断连(SSLEOF)/
# HTTP 525/403 —— 这正是该源历史报错的主要来源。
# 仅在本数据源内部消化，不改动任何公共 HTTP 层与其它数据源行为。
_ACW_COOKIE_NAME = "acw_sc__v2"
_ACW_XOR_KEY = "3000176000856006061501533003690027800375"
_UNSBOX_ORDER = (
    15, 35, 29, 24, 33, 16, 1, 38, 10, 9,
    19, 31, 40, 27, 22, 23, 25, 13, 6, 11,
    39, 18, 20, 8, 14, 21, 32, 26, 2, 30,
    7, 4, 17, 5, 3, 28, 34, 37, 12, 36,
)
_ARG1_RE = re.compile(r"var\s+arg1\s*=\s*['\"]([0-9A-Fa-f]{40})['\"]")
_challenge_cookie_cache: Dict[str, str] = {}
_challenge_cookie_cache_lock = threading.Lock()


def _host_of(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        return ""


def _unsbox(text: str) -> str:
    slots: List[Optional[str]] = [None] * len(_UNSBOX_ORDER)
    for index, char in enumerate(text or ""):
        for pos, order in enumerate(_UNSBOX_ORDER):
            if order == index + 1:
                slots[pos] = char
                break
    return "".join(ch for ch in slots if ch)


def _solve_acw_cookie(list_html: str) -> str:
    """按挑战页内联脚本等价算法（unsbox + 逐字节异或）计算 Cookie 值。"""
    if not isinstance(list_html, str):
        return ""
    m = _ARG1_RE.search(list_html)
    if not m:
        return ""
    arg1 = m.group(1)
    mixed = _unsbox(arg1)
    out = []
    for i in range(0, min(len(mixed), len(_ACW_XOR_KEY)) - 1, 2):
        out.append("%02x" % (int(mixed[i:i + 2], 16) ^ int(_ACW_XOR_KEY[i:i + 2], 16)))
    return "".join(out)


def _is_acw_challenge(list_html: str) -> bool:
    if not isinstance(list_html, str) or not list_html or len(list_html) > 20000:
        return False
    if _ACW_COOKIE_NAME in list_html:
        return True
    return bool(_ARG1_RE.search(list_html)) and "document.cookie" in list_html



def _parse_nice_list(list_html: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    ul_html = extract_balanced_tag(list_html, "ul", r'\bclass=["\'][^"\']*J_item[^"\']*["\']') or list_html
    # 实测 /nice/ 列表中 <li class="item"> 之间经常省略闭合 </li>，必须前瞻到下一个 <li 边界切分
    for li in re.findall(
        r'<li\s+class=["\']item["\'][^>]*>.*?(?=<li\b|<!--\s*列表end\s*-->|</ul>|$)',
        ul_html,
        re.S | re.I,
    ):
        m_href = re.search(r'href=["\'](https?://www\.baicaio\.com/item/(\d+)\.html)["\']', li, re.I)
        if not m_href:
            continue
        detail_url, item_id = m_href.group(1), m_href.group(2)
        m_img = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', li, re.I)
        img_url = html_lib.unescape(m_img.group(1)).strip() if m_img else ""
        m_t = re.search(r'<div[^>]*class=["\'][^"\']*title[^"\']*["\'][^>]*>.*?<a[^>]*>(.*?)</a>', li, re.S | re.I)
        title = strip_html_tags(m_t.group(1)) if m_t else ""
        m_time = re.search(r'<div\s+class=["\']user["\'][^>]*>.*?<span[^>]*>(.*?)</span>', li, re.S | re.I)
        pub_time = strip_html_tags(m_time.group(1)) if m_time else ""
        items.append({
            "item_id": item_id,
            "detail_url": detail_url,
            "title": title,
            "image_url": img_url,
            "mall_name": "",
            "price_text": "",
            "publish_time": pub_time,
        })
    return items


def _parse_hour_list(list_html: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    ul_html = extract_balanced_tag(list_html, "ul", r'\bclass=["\'][^"\']*list\s+mt-20[^"\']*["\']') or list_html
    for li in re.findall(
        r'<li\s+class=["\']clearfix["\'][^>]*>.*?(?=<li\b|<!--\s*列表循环end\s*-->|</ul>|$)',
        ul_html,
        re.S | re.I,
    ):
        m_href = re.search(r'href=["\'](https?://www\.baicaio\.com/item/(\d+)\.html)["\']', li, re.I)
        if not m_href:
            continue
        detail_url, item_id = m_href.group(1), m_href.group(2)
        m_img = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', li, re.I)
        img_url = html_lib.unescape(m_img.group(1)).strip() if m_img else ""
        m_t = re.search(
            r'<a[^>]+href=["\']https?://www\.baicaio\.com/item/\d+\.html["\'][^>]*title=["\']([^"\']+)["\']',
            li,
            re.I,
        )
        title = strip_html_tags(m_t.group(1)) if m_t else ""
        m_mall = re.search(r'href=["\']https?://www\.baicaio\.com/orig-show-id-\d+["\'][^>]*>(.*?)</a>', li, re.S | re.I)
        mall_name = strip_html_tags(m_mall.group(1)) if m_mall else ""
        m_price = re.search(r'<p[^>]*class=["\'][^"\']*fc-red[^"\']*["\'][^>]*>(.*?)</p>', li, re.S | re.I)
        price_text = strip_html_tags(m_price.group(1)) if m_price else ""
        items.append({
            "item_id": item_id,
            "detail_url": detail_url,
            "title": title,
            "image_url": img_url,
            "mall_name": mall_name,
            "price_text": price_text,
            "publish_time": "",
        })
    return items


class BaicaioSource(ListDetailDealSource):
    site_key = "baicaio"
    source_key = "baicaio"
    troubleshooting = {
        "endpoint": "https://www.baicaio.com/nice/ | https://www.baicaio.com/hour/",
        "http_403_429": "白菜哦返回限流：请调低 max_details 或增大 detail_delay_seconds。",
        "empty_or_parse": "白菜哦列表解析为 0：请核对 nice/hour 页面列表选择器。",
        "timeout_or_conn": "白菜哦请求超时：下轮将自动重试。",
    }

    BASE_URL = "https://www.baicaio.com"

    def _set_challenge_cookie(self, ctx: FetchContext, url: str, value: str) -> bool:
        host = _host_of(url)
        if not host or not value:
            return False
        try:
            ctx.session.cookies.set(_ACW_COOKIE_NAME, value, domain=host, path="/")
        except Exception:
            return False
        return True

    def _prime_challenge_cookie(self, ctx: FetchContext, url: str) -> None:
        """用本进程已验证过的 Cookie 预热会话（有效期 30 分钟），省掉一次挑战往返。"""
        host = _host_of(url)
        if not host:
            return
        with _challenge_cookie_cache_lock:
            cached = _challenge_cookie_cache.get(host) or ""
        if cached:
            self._set_challenge_cookie(ctx, url, cached)

    def _absorb_challenge(self, ctx: FetchContext, url: str, list_html: str) -> bool:
        """识别挑战页并就地求解 Cookie；返回是否值得重放列表请求一次。"""
        if not _is_acw_challenge(list_html):
            return False
        value = _solve_acw_cookie(list_html)
        if not self._set_challenge_cookie(ctx, url, value):
            return False
        host = _host_of(url)
        with _challenge_cookie_cache_lock:
            _challenge_cookie_cache[host] = value
        return True

    @staticmethod
    def _challenge_error(url: str, http_status: Optional[int], size: int) -> FetchResult:
        return FetchResult(
            status="error",
            http_status=http_status,
            request_url=url,
            elapsed_ms=0.0,
            rate_limited=False,
            detail_errors=[{
                "error_url": url,
                "http_status": http_status,
                "error_type": "AntiBotChallengeUnsolved",
                "error": f"白菜哦命中反爬验证中间页（HTML {size} 字节），本地 Cookie 求解未通过",
            }],
        )

    def _unwrap_tgo_url(self, ctx: FetchContext, raw_url: str, referer_url: str) -> str:
        """解析白菜哦站内 `/?m=item&a=tgo&to=...` 跳板，获取真实的电商直达链接。"""
        u = html_lib.unescape(str(raw_url or "")).strip()
        if not u:
            return ""
        if "a=tgo" not in u and "m=item" not in u:
            return u
        full_u = urljoin(self.BASE_URL, u)
        try:
            rg = request_with_retry(
                ctx.session,
                "get",
                full_u,
                headers={**DEFAULT_HEADERS, "Referer": referer_url},
                timeout=ctx.timeout,
                allow_redirects=False,
            )
            loc = rg.headers.get("Location") or rg.headers.get("location") or ""
            if loc.startswith(("http://", "https://")):
                return loc.strip()
            m_dump = re.search(r'\["url"\]\s*=>\s*string\(\d+\)\s*"(https?://[^"]+)"', rg.text)
            if m_dump:
                return html_lib.unescape(m_dump.group(1)).strip()
        except Exception:
            pass
        return ""

    def fetch_list_cards(self, ctx: FetchContext, t0: float) -> ListPhaseResult:
        params = ctx.channel.params or {}
        mode = str(params.get("mode") or "nice").strip().lower()
        list_url = str(
            ctx.channel.default_url or (f"{self.BASE_URL}/hour/" if mode == "hour" else f"{self.BASE_URL}/nice/")
        )
        # 白菜哦命中风控后会返回 acw_sc__v2 JS 挑战页：先用本进程已验证的 Cookie 预热，
        # 拿到挑战页则就地求解 Cookie 并重放一次列表请求（仅本源码内处理，不影响其它数据源）。
        self._prime_challenge_cookie(ctx, list_url)
        resp, list_html, err = fetch_page_html(ctx, list_url, t0=t0)
        if err is not None:
            return ListPhaseResult(request_url=list_url, http_status=err.http_status, error_result=err)

        if _is_acw_challenge(list_html):
            if not self._absorb_challenge(ctx, list_url, list_html):
                return ListPhaseResult(
                    request_url=list_url,
                    http_status=resp.status_code,
                    error_result=self._challenge_error(list_url, resp.status_code, len(list_html)),
                )
            resp, list_html, err = fetch_page_html(ctx, list_url, t0=t0)
            if err is not None:
                return ListPhaseResult(request_url=list_url, http_status=err.http_status, error_result=err)
            if _is_acw_challenge(list_html):
                return ListPhaseResult(
                    request_url=list_url,
                    http_status=resp.status_code,
                    error_result=self._challenge_error(list_url, resp.status_code, len(list_html)),
                )

        cards = _parse_hour_list(list_html) if mode == "hour" else _parse_nice_list(list_html)
        pages_crawled = 1
        if mode == "hour" and not cards:
            m_prev = re.search(
                r'<div[^>]+class=["\'][^"\']*hour-page[^"\']*["\'][^>]*>.*?<a[^>]+href=["\']([^"\']*hour-index-hour-\d+[^"\']*)["\']',
                list_html,
                re.S | re.I,
            )
            if m_prev:
                prev_url = urljoin(self.BASE_URL, html_lib.unescape(m_prev.group(1)).strip())
                try:
                    rp = request_with_retry(
                        ctx.session,
                        "get",
                        prev_url,
                        headers={**DEFAULT_HEADERS, "Referer": list_url},
                        timeout=ctx.timeout,
                    )
                    rp.encoding = "utf-8"
                    if rp.status_code == 200:
                        pages_crawled += 1
                        cards = _parse_hour_list(rp.text)
                except Exception:
                    pass

        return ListPhaseResult(
            cards=cards,
            request_url=list_url,
            http_status=resp.status_code,
            pages_crawled=pages_crawled,
            reached_end=True,
            allow_empty_ok=(mode == "hour" and "list mt-20" in list_html),
        )

    def parse_detail_record(
        self,
        card: Dict[str, Any],
        det_resp: Any,
        det_html: str,
        list_res: ListPhaseResult,
        ctx: FetchContext,
    ) -> Optional[Dict[str, Any]]:
        ch = ctx.channel
        mode = str((ch.params or {}).get("mode") or "nice").strip().lower()
        use_fetch_time = bool(ch.use_fetch_time_as_publish_time or mode == "hour")

        item_id = card["item_id"]
        detail_url = card["detail_url"]
        title = card["title"]
        img_url = card["image_url"]
        price_text = card["price_text"]
        pub_time = card["publish_time"]
        mall_name = card.get("mall_name") or ""

        # 精确提取详情页标题、真实商城与发表时间
        m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", det_html, re.S | re.I)
        if m_h1:
            h1_inner = m_h1.group(1)
            m_red = re.search(r'<span[^>]*class=["\'][^"\']*fc-red[^"\']*["\'][^>]*>(.*?)</span>', h1_inner, re.S | re.I)
            if m_red and not price_text:
                price_text = strip_html_tags(m_red.group(1))
            title = strip_html_tags(h1_inner) or title

        tag_box = extract_balanced_tag(det_html, "div", r'\bclass=["\'][^"\']*biaoqian[^"\']*["\']')
        if tag_box:
            m_mall_tag = re.search(r'title=["\']商城[:：]([^"\']+)["\']', tag_box, re.I)
            if m_mall_tag:
                mall_name = m_mall_tag.group(1).strip()

        if is_confirmed_unsupported_deal(mall_name=mall_name):
            raise SkipItem("unsupported")

        m_det_time = re.search(r"发表时间[:：]\s*([^<\n]+)", det_html)
        if m_det_time:
            pub_time = strip_html_tags(m_det_time.group(1))

        # 提取主购买按钮链接（仅限于正文前的商品主操作区，避免导航栏混淆）
        buy_url_raw = ""
        m_buy = re.search(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>[^<]*去购买[^<]*</a>', det_html, re.S | re.I)
        if not m_buy:
            m_buy = re.search(
                r'<a\b[^>]*class=["\'][^"\']*btn-3[^"\']*["\'][^>]*href=["\']([^"\']+)["\']', det_html, re.S | re.I
            )
        if m_buy:
            buy_url_raw = html_lib.unescape(m_buy.group(1)).strip()

        # 提取 <!--正文start-->...<!--正文end--> 正文片段
        if "<!--正文start-->" in det_html and "<!--正文end-->" in det_html:
            con_html = det_html.split("<!--正文start-->", 1)[1].split("<!--正文end-->", 1)[0]
        else:
            con_html = extract_balanced_tag(det_html, "div", r'\bclass=["\'][^"\']*content\s+mt-20[^"\']*["\']')
        if not con_html:
            return None

        # 剥离富文本编辑器残留的无字无图空壳锚点（如 <a href="..."></a>），
        # 既不白耗 tgo 302 解包请求，也杜绝隐藏跨平台旧链接混入 extracted_links 与教程文案
        def _keep_visible_anchor(match: re.Match) -> str:
            full_tag, inner = match.group(0), match.group(1)
            if "<img" in inner.lower() or "data-clipboard-text" in full_tag.lower() or strip_html_tags(inner):
                return full_tag
            return ""

        con_html = re.sub(r"<a\b[^>]*>(.*?)</a>", _keep_visible_anchor, con_html, flags=re.S | re.I)

        # 解包所有内部 tgo 跳板链接（先替换正文中的 tgo，确保 tutorial_text 也拿到真实短链）
        tgo_cache: Dict[str, str] = {}

        def _resolve_url(candidate: str) -> str:
            c = html_lib.unescape(str(candidate or "")).strip()
            if not c:
                return ""
            if "a=tgo" in c:
                if c not in tgo_cache:
                    tgo_cache[c] = self._unwrap_tgo_url(ctx, c, detail_url)
                return tgo_cache[c]
            return urljoin(self.BASE_URL, c) if c.startswith("/") else c

        con_unwrapped = re.sub(
            r'href=["\']([^"\']*a=tgo[^"\']*)["\']',
            lambda m: f'href="{_resolve_url(m.group(1)) or m.group(1)}"',
            con_html,
            flags=re.I,
        )

        c_links, c_imgs, c_tokens = extract_links_images_and_tokens(
            con_unwrapped,
            base_url=detail_url,
            exclude_hosts=SOURCE_SELF_HOSTS,
        )

        merged_links: List[Dict[str, Any]] = []
        seen_urls: Set[str] = set()
        if buy_url_raw:
            resolved_buy = _resolve_url(buy_url_raw)
            buy_host = (urlsplit(resolved_buy).hostname or "").strip().lower()
            if resolved_buy.startswith(("http://", "https://")) and not any(
                is_host_match(buy_host, sh) for sh in SOURCE_SELF_HOSTS
            ):
                seen_urls.add(resolved_buy)
                merged_links.append({
                    "label": "去购买",
                    "url": resolved_buy,
                    "type": "buy_url",
                    "platform": detect_platform_signal(f"{resolved_buy} {mall_name}") or "unknown",
                })

        for lk in c_links:
            u = str(lk.get("url") or "").strip()
            if u and u not in seen_urls:
                seen_urls.add(u)
                merged_links.append(lk)

        all_imgs: List[str] = [img_url] if img_url else []
        for im in c_imgs:
            if im and im not in all_imgs:
                all_imgs.append(im)

        if is_confirmed_unsupported_deal(mall_name=mall_name, links=merged_links, tokens=c_tokens):
            raise SkipItem("unsupported")

        con_text = html_to_tutorial_text(con_unwrapped, base_url=detail_url).strip()
        buy_line = f"\n直达购买: {merged_links[0]['url']}" if merged_links and merged_links[0]["url"] not in con_text else ""
        tutorial_text = f"【{mall_name or '白菜哦'}】{title}\n{con_text}{buy_line}".strip()

        effective_pub_ts = time.time() if use_fetch_time else parse_publish_time_epoch(pub_time)
        hot_metrics: Dict[str, Any] = {"mode": mode}
        if pub_time:
            hot_metrics["upstream_time"] = pub_time

        return build_deal_record(
            source_site="baicaio",
            source_channel=ch.name,
            source_item_id=item_id,
            source_url=detail_url,
            source_list_page_url=list_res.request_url,
            source_detail_url=detail_url,
            title=title or f"白菜哦 #{item_id}",
            price_text=price_text,
            image_url=img_url,
            mall_name=mall_name,
            publish_ts=effective_pub_ts,
            hot_metrics=hot_metrics,
            tutorial_text=tutorial_text,
            tutorial_images=all_imgs,
            extracted_links=merged_links,
            extracted_tokens=c_tokens,
            raw_payload=con_unwrapped,
            has_full_detail=True,
        )
