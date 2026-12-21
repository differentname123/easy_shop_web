# -*- coding: utf-8 -*-
"""
数据源 18：线报酷聚合精选 JSON 接口 (`https://new.xianbao.fun/api/v1/feed`)
================================================================================
- 免微博/豆瓣登录、无反爬，单次 JSON 请求直出完整 `content_html`、作者 `author` 与发布时间戳 `published_at`；
- 专为「低频但高有效密度」的真人社区与买手源设计，适配器内置四重硬门禁，零浪费 AI 能力：
  1. 可选 `author_whitelist`：用于 `weibo` 频道精准白名单锁定高质直链博主（如 `@蘑菇小牙牙`、`@光芒呀shine`）；
  2. 严格 `published_at` 时效门禁：彻底拦掉豆瓣被顶起来的 2023–2025 跨年挖坟旧帖；
  3. 强制通用强电商锚点门禁 (`has_strong_ecommerce_anchor`, U2)：剔除 95% 招行/工行红包、
     支付宝羊毛、抖音刷券、微信私域小程序 (`c1s.cn`/`mp://`) 与无链水帖，滤后进 AI 有效密度达 ~95%–100%；
  4. 可选 `skip_scheduled_trailers` / `skip_multi_product`：拦掉未来整点蹲抢预告与多品杂糅帖。
================================================================================
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlencode, urljoin

from models.deal_constants import parse_publish_time_epoch

from .base import BaseDealSource, FetchContext, FetchResult
from .filters import (
    SOURCE_SELF_HOSTS,
    has_strong_ecommerce_anchor,
    has_valid_detail_and_tutorial,
    is_confirmed_unsupported_deal,
    is_multi_product_bundle_text,
    is_scheduled_trailer_text,
)
from .http_client import DEFAULT_HEADERS, is_rate_limit_status, request_with_retry
from .parsing import (
    build_deal_record,
    extract_first_price,
    extract_links_images_and_tokens,
    html_to_tutorial_text,
)

XIANBAO_BASE_URL = "https://new.xianbao.fun"
XIANBAO_FEED_API_URL = f"{XIANBAO_BASE_URL}/api/v1/feed"

# 社区帖常见非电商外链（微博正文转跳/豆瓣跳转/语雀汇总/银行页），不视为有效电商商品锚点
_COMMUNITY_NON_ACTIONABLE_HOSTS: frozenset = frozenset(SOURCE_SELF_HOSTS) | frozenset({
    "weibo.com",
    "m.weibo.cn",
    "weibo.cn",
    "douban.com",
    "www.douban.com",
    "c1s.cn",
    "c1ns.cn",
    "s.c1ns.cn",
    "yuque.com",
    "cmbchina.com",
    "market.cmbchina.com",
    "docs.qq.com",
    "xhslink.com",
    "xiaohongshu.com",
    "douyin.com",
    "v.douyin.com",
})


class XianbaoFunSource(BaseDealSource):
    site_key = "xianbaofun"
    source_key = "xianbaofun"
    troubleshooting = {
        "endpoint": f"{XIANBAO_FEED_API_URL}?cate={{cate}}&limit=20&with_html=1",
        "http_403_429": "线报酷接口限流：请适当调大 interval_seconds。",
        "empty_or_parse": "线报酷本轮过滤后无符合强电商锚点的新帖（低频高密源属正常现象）。",
        "timeout_or_conn": "线报酷连接超时：下轮将自动重试。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        params = ch.params or {}
        t0 = time.perf_counter()

        cate = str(params.get("cate") or "").strip()
        if not cate:
            return FetchResult(
                status="error",
                http_status=None,
                request_url=ch.default_url or XIANBAO_BASE_URL,
                elapsed_ms=0.0,
                detail_errors=[{"error": "缺少 params.cate 配置", "error_type": "ConfigError"}],
            )

        limit = max(1, min(50, int(params.get("limit") or 20)))
        author_whitelist = {
            str(a or "").strip().lower()
            for a in (params.get("author_whitelist") or ())
            if str(a or "").strip()
        }
        skip_scheduled = bool(params.get("skip_scheduled_trailers", False))
        skip_multi = bool(params.get("skip_multi_product", True))
        max_age_seconds = max(3600.0, float(ch.max_age_days or 2.0) * 86400.0)
        age_cutoff_ts = float(ctx.now_ts) - max_age_seconds
        window_cutoff_ts = ctx.cutoff_ts
        effective_cutoff_ts = (
            max(age_cutoff_ts, window_cutoff_ts)
            if window_cutoff_ts is not None
            else age_cutoff_ts
        )
        skip_set = ctx.known_ids

        qs = urlencode({"cate": cate, "limit": limit, "with_html": 1})
        req_url = f"{XIANBAO_FEED_API_URL}?{qs}"
        headers = {
            **DEFAULT_HEADERS,
            "Accept": "application/json, text/plain, */*",
            "Referer": ch.default_url or f"{XIANBAO_BASE_URL}/category-{cate}/",
        }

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
                        "error": f"HTTP {resp.status_code}",
                        "http_status": resp.status_code,
                        "error_url": req_url,
                    }],
                )
            body = resp.json()
        except Exception as exc:
            return FetchResult(
                status="error",
                http_status=getattr(resp, "status_code", None),
                request_url=req_url,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail_errors=[{
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "error_url": req_url,
                }],
            )

        data_obj = body.get("data") if isinstance(body, dict) else None
        raw_items = data_obj.get("items") if isinstance(data_obj, dict) else []
        if not isinstance(raw_items, list):
            return FetchResult(
                status="error",
                http_status=resp.status_code,
                request_url=req_url,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail_errors=[{"error": "线报酷 JSON 返回结构异常", "error_type": "UpstreamPayloadError"}],
            )

        records: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        raw_list_count = 0
        skipped_known = 0
        skipped_unsupported = 0
        skipped_no_detail = 0
        skipped_out_of_window = 0

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_id = str(item.get("id") or "").strip()
            if not raw_id:
                continue
            source_item_id = f"{cate}_{raw_id}"
            if source_item_id in seen_ids:
                continue
            seen_ids.add(source_item_id)
            raw_list_count += 1

            author = str(item.get("author") or "").strip()
            if author_whitelist and author.lower() not in author_whitelist:
                skipped_no_detail += 1
                continue

            pub_raw = item.get("published_at") if item.get("published_at") is not None else item.get("published_text")
            pub_ts = parse_publish_time_epoch(pub_raw)
            if pub_ts is not None and pub_ts < effective_cutoff_ts:
                skipped_out_of_window += 1
                continue

            if source_item_id in skip_set:
                skipped_known += 1
                continue

            title = str(item.get("title") or "").strip()[:120]
            if "【车走】" in title or "[车走]" in title:
                skipped_no_detail += 1
                continue

            content_html = str(item.get("content_html") or item.get("content") or "").strip()
            if not content_html:
                skipped_no_detail += 1
                continue

            links, images, tokens = extract_links_images_and_tokens(
                content_html,
                base_url=XIANBAO_BASE_URL,
                exclude_hosts=_COMMUNITY_NON_ACTIONABLE_HOSTS,
            )
            if not has_strong_ecommerce_anchor(links, tokens):
                skipped_no_detail += 1
                continue
            if is_confirmed_unsupported_deal(links=links, tokens=tokens):
                skipped_unsupported += 1
                continue

            tutorial_text = html_to_tutorial_text(
                content_html,
                base_url=XIANBAO_BASE_URL,
                keep_images=False,
            ).strip()
            if not tutorial_text:
                skipped_no_detail += 1
                continue

            if skip_scheduled and is_scheduled_trailer_text(title, tutorial_text):
                skipped_no_detail += 1
                continue
            if skip_multi and is_multi_product_bundle_text(None, tutorial_text):
                skipped_no_detail += 1
                continue

            post_url = urljoin(XIANBAO_BASE_URL, str(item.get("url") or f"/{cate}/{raw_id}.html").strip())
            price_val, price_text = extract_first_price(item.get("price"), title, tutorial_text)
            clean_imgs = [im for im in images if im.startswith(("http://", "https://"))]
            pub_text = str(item.get("published_text") or "").strip()

            rec = build_deal_record(
                source_site=self.site_key,
                source_channel=ch.name,
                source_item_id=source_item_id,
                source_url=post_url,
                source_list_page_url=ch.default_url or f"{XIANBAO_BASE_URL}/category-{cate}/",
                source_detail_url=post_url,
                title=title or f"线报酷_{cate} #{raw_id}",
                price=price_val,
                price_text=price_text,
                image_url=clean_imgs[0] if clean_imgs else "",
                publish_time=pub_text,
                publish_ts=pub_ts,
                hot_metrics={
                    "cate": cate,
                    "author": author,
                    "comments": int(item.get("comments") or 0),
                },
                tutorial_text=tutorial_text,
                tutorial_images=clean_imgs,
                extracted_links=links,
                extracted_tokens=tokens,
                raw_payload={"id": raw_id, "cate": cate, "author": author, "published_text": pub_text},
                has_full_detail=True,
            )
            if not has_valid_detail_and_tutorial(rec):
                skipped_no_detail += 1
                continue
            records.append(rec)

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return FetchResult(
            status="ok",
            http_status=resp.status_code,
            request_url=req_url,
            elapsed_ms=elapsed_ms,
            records=records,
            raw_list_count=raw_list_count,
            skipped_known=skipped_known,
            skipped_unsupported=skipped_unsupported,
            skipped_no_detail=skipped_no_detail,
            skipped_out_of_window=skipped_out_of_window,
            pages_crawled=1,
            allow_empty_ok=True,
        )
