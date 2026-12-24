# -*- coding: utf-8 -*-
"""
线报采集专属轻量 HTTP 客户端工厂与瞬断单次重试工具。
================================================================================
- 按站点线程创建独立 `requests.Session`，彻底消除多线程共享 Session 竞争；
- 国内直连站 (`network_mode="direct"`) 强制 `trust_env=False`，避免 Windows 系统代理劫持；
- 海外源如 Telegram (`network_mode="proxy"`) 启用 `trust_env=True` 自动走本地代理；
- 老旧站点（如发现值得买/牛杂网）支持 `close_connection=True` (`Connection: close`)，
  并对瞬时 `ConnectionError` / `ChunkedEncodingError` 做 1 次退避重试（绝不重试 4xx/5xx/验证码）。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import re
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

import requests

from models.product import SUPPORTED_ECOMMERCE_DOMAINS, url_matches_domains
from .filters import CONFIRMED_UNSUPPORTED_HOSTS, is_host_match

DEFAULT_HEADERS: Dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

RATE_LIMIT_STATUSES: Tuple[int, ...] = (403, 429, 502, 503, 504)
TRANSIENT_GATEWAY_STATUSES: Tuple[int, ...] = (502, 503, 504)


def is_rate_limit_status(status_code: Optional[int]) -> bool:
    return status_code in RATE_LIMIT_STATUSES


def create_site_session(
    *,
    network_mode: str = "direct",
    close_connection: bool = False,
    proxy: Optional[str] = None,
) -> requests.Session:
    """为单个站点车道创建线程隔离的 HTTP Session。"""
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    if close_connection:
        session.headers["Connection"] = "close"

    if proxy:
        session.trust_env = False
        session.proxies.update({"http": proxy, "https": proxy})
    else:
        session.trust_env = (str(network_mode or "direct").strip().lower() == "proxy")
    return session


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    retries: int = 1,
    backoff: float = 0.4,
    **kwargs: Any,
) -> requests.Response:
    """对瞬断重试最多 `retries` 次；GET/HEAD 额外重试超时与短暂 502/503/504（绝不重试 4xx/500）。"""
    method_low = method.lower()
    is_idempotent = method_low in ("get", "head")
    retry_excs = (
        (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError, requests.exceptions.Timeout)
        if is_idempotent
        else (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError)
    )
    attempts = max(1, 1 + int(retries))
    last_exc: Optional[Exception] = None
    req_fn = getattr(session, method_low)
    for attempt in range(attempts):
        try:
            resp = req_fn(url, **kwargs)
        except retry_excs as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                if backoff > 0:
                    time.sleep(backoff)
                continue
            raise
        if is_idempotent and getattr(resp, "status_code", None) in TRANSIENT_GATEWAY_STATUSES and attempt + 1 < attempts:
            if hasattr(resp, "close"):
                resp.close()
            if backoff > 0:
                time.sleep(backoff)
            continue
        return resp
    assert last_exc is not None
    raise last_exc


_REDIRECT_QUERY_KEYS: Tuple[str, ...] = ("u", "url", "to", "target", "tourl", "redirect", "dest", "link", "t")
_META_REFRESH_URL_RE = re.compile(r'url\s*=\s*["\']?(https?://[^"\'>\s;]+)', re.I)
_JS_REDIRECT_URL_RE = re.compile(
    r'(?:(?:window|document|top|self)\.)?(?:location(?:\.href)?|location\.replace|window\.open)\s*[=(]\s*["\'](https?://[^"\']+)["\']',
    re.I,
)


def _unwrap_nested_query_url(url: str) -> str:
    cur = html_lib.unescape(str(url or "")).strip()
    for _ in range(3):
        if not cur.startswith(("http://", "https://")):
            break
        try:
            qs = parse_qs(urlsplit(cur).query)
        except Exception:
            break
        found = ""
        for key in _REDIRECT_QUERY_KEYS:
            vals = qs.get(key)
            if vals:
                cand = unquote(str(vals[0] or "")).strip()
                if cand.startswith(("http://", "https://")) and cand != cur:
                    found = cand
                    break
        if not found:
            break
        cur = found
    return cur


def _is_confirmed_unsupported_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    return any(is_host_match(host, bad) for bad in CONFIRMED_UNSUPPORTED_HOSTS)


def resolve_redirect_url(
    session: requests.Session,
    url: str,
    *,
    timeout: float = 6.0,
    max_hops: int = 4,
    referer: str = "",
) -> Tuple[str, str, Optional[int]]:
    """
    轻量免登外链跳转解包器（单一真源）：
    - 仅跟踪 301/302/303/307/308、查询参数内嵌目标链与轻度 meta/JS 跳转；
    - 命中淘宝/京东/拼多多直链或确定非支持商城即刻停止，绝不下载大型电商落地页；
    - 遇 403/429/5xx 立即如实返回 `(cur_url, "http_xxx", status_code)` 供调用方熔断，永不抛出未捕获异常。
    """
    cur = _unwrap_nested_query_url(url)
    if not cur.startswith(("http://", "https://")):
        return cur, "not_http", None
    if url_matches_domains(cur, SUPPORTED_ECOMMERCE_DOMAINS):
        return cur, "already_direct", None
    if _is_confirmed_unsupported_url(cur):
        return cur, "unsupported_host", None

    headers = {**DEFAULT_HEADERS, "Referer": referer} if referer else DEFAULT_HEADERS
    last_status: Optional[int] = None
    try:
        for _ in range(max(1, int(max_hops))):
            resp = request_with_retry(
                session,
                "get",
                cur,
                headers=headers,
                allow_redirects=False,
                timeout=timeout,
            )
            try:
                st = getattr(resp, "status_code", None)
                last_status = st
                if st in (301, 302, 303, 307, 308):
                    loc = str(resp.headers.get("Location") or "").strip()
                    if not loc:
                        return cur, f"http_{st}_no_loc", st
                    if loc.startswith("//"):
                        loc = "https:" + loc
                    elif loc.startswith("/"):
                        sp = urlsplit(cur)
                        loc = f"{sp.scheme}://{sp.netloc}{loc}"
                    nxt = _unwrap_nested_query_url(loc)
                    if not nxt.startswith(("http://", "https://")) or nxt == cur:
                        return cur, f"http_{st}_same", st
                    cur = nxt
                    if url_matches_domains(cur, SUPPORTED_ECOMMERCE_DOMAINS):
                        return cur, "redirect_ok", st
                    if _is_confirmed_unsupported_url(cur):
                        return cur, "unsupported_host", st
                    continue
                if st == 200:
                    txt = str(getattr(resp, "text", "") or "")[:15000]
                    m_js = _JS_REDIRECT_URL_RE.search(txt)
                    m_meta = _META_REFRESH_URL_RE.search(txt)
                    nxt_raw = m_js.group(1) if m_js else (m_meta.group(1) if m_meta else "")
                    nxt = _unwrap_nested_query_url(nxt_raw) if nxt_raw else ""
                    if nxt.startswith(("http://", "https://")) and nxt != cur:
                        cur = nxt
                        if url_matches_domains(cur, SUPPORTED_ECOMMERCE_DOMAINS):
                            return cur, "js_or_meta_ok", st
                        if _is_confirmed_unsupported_url(cur):
                            return cur, "unsupported_host", st
                        continue
                    return cur, "http_200_no_redirect", st
                return cur, f"http_{st}", st
            finally:
                if hasattr(resp, "close"):
                    try:
                        resp.close()
                    except Exception:
                        pass
        return cur, "max_hops", last_status
    except Exception as exc:
        return cur, f"error:{type(exc).__name__}", last_status
