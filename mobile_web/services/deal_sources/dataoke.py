# -*- coding: utf-8 -*-
"""
数据源 16：大淘客联盟跟推线报 (`https://dtkapi.ffquan.cn/dtk-go-goods-center/group-xb/xb-list`)
================================================================================
- 支持通过 `ChannelConfig.params["group_id"]` 声明式接入经 50 条实测筛选的高纯度单品群：
  - `大淘客_飘雪精选` (`group_id=154`，100.0% 单品)
  - `大淘客_福妈母婴` (`group_id=264`，96.0% 单品)
  - `大淘客_芬芬精选` (`group_id=184`，94.0% 单品)
  - `大淘客_大神线报` (`group_id=141`，94.0% 单品)
  - `大淘客_小水狗车` (`group_id=372`，94.0% 单品)
  - `大淘客_小水猫车` (`group_id=371`，90.0% 单品)
- 核心工程要点：
  1. 严格 Fail-Closed：必须显式配置正整数 `group_id`，绝不静默退化为全量 3,400+/天 洪峰流；
  2. 免费公开 JSON 接口（`noToken: true`），直出 `material_original`（文字与实拍图列表），零二次详情请求；
  3. 适配器内置「单品结构门禁」：入库前自动拦截独立可退凑单件（防 `ERR_AI2_MAIN_DEAD_ONLY_FILLER`）
     与多品合集/群聊合包帖（防 `ERR_MULTI_PRODUCT_COLLECTION`），叠加 `U2` 强电商锚点校验，
     把进 AI 的有效密度拉升至 ~97%+。
================================================================================
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlencode

from models.deal_constants import parse_publish_time_epoch
from models.product import is_standalone_ecommerce_token

from .base import BaseDealSource, FetchContext, FetchResult
from .filters import (
    SOURCE_SELF_HOSTS,
    has_strong_ecommerce_anchor,
    has_valid_detail_and_tutorial,
    is_confirmed_unsupported_deal,
    is_multi_product_bundle_text,
    is_scheduled_trailer_text,
    is_standalone_filler_text,
)
from .http_client import DEFAULT_HEADERS, is_rate_limit_status, request_with_retry
from .parsing import (
    build_deal_record,
    extract_first_price,
    extract_links_images_and_tokens,
)

XB_LIST_API_URL = "https://dtkapi.ffquan.cn/dtk-go-goods-center/group-xb/xb-list"
XB_WEB_URL = "https://www.dataoke.com/xp/xb"
DEFAULT_PAGE_SIZE = 25
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")


def _parse_material_original(item: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """从大淘客 `material_original` 拆解纯文本段落与实拍图片列表。"""
    text_segments: List[str] = []
    images: List[str] = []

    raw_segs = item.get("material_original")
    if isinstance(raw_segs, list):
        for seg in raw_segs:
            if not isinstance(seg, dict):
                continue
            content = str(seg.get("content") or "").strip()
            if not content:
                continue
            seg_type = seg.get("type")
            lower_path = content.lower().split("?", 1)[0]
            if seg_type == 2 or (content.startswith(("http://", "https://")) and lower_path.endswith(_IMAGE_EXTS)):
                if content.startswith(("http://", "https://")) and content not in images:
                    images.append(content)
            else:
                text_segments.append(content)

    pic = str(item.get("pic") or "").strip()
    if pic.startswith("//"):
        pic = "https:" + pic
    if pic.startswith(("http://", "https://")) and pic not in images:
        images.append(pic)

    return text_segments, images


def _pick_dataoke_title(item: Dict[str, Any], text_segments: List[str], group_id: int, raw_id: str) -> str:
    """优先使用接口单品标题；缺失时回退至正文首条有效语义行。"""
    api_title = str(item.get("title") or "").strip()
    if len(api_title) >= 4:
        return api_title[:120]
    for seg in text_segments:
        for line in seg.splitlines():
            ln = line.strip()
            if len(ln) < 4 or ln.startswith(("http://", "https://")) or is_standalone_ecommerce_token(ln):
                continue
            return ln[:120]
    return f"大淘客_{group_id} #{raw_id}"


class DataokeSource(BaseDealSource):
    site_key = "dataoke"
    source_key = "dataoke"
    troubleshooting = {
        "endpoint": XB_LIST_API_URL,
        "http_403_429": "大淘客接口返回频控：请调大 interval_seconds 或降低 max_pages。",
        "empty_or_parse": "大淘客单品群返回 0 条：可能该群近期未发言，或 group_id 已调整，请访问 https://www.dataoke.com/xp/xb 核验。",
        "timeout_or_conn": "大淘客接口连接超时：下轮将自动重试。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        params = ch.params or {}
        t0 = time.perf_counter()

        try:
            group_id = int(params.get("group_id") or 0)
        except (TypeError, ValueError):
            group_id = 0
        if group_id <= 0:
            return FetchResult(
                status="error",
                http_status=None,
                request_url=ch.default_url or XB_WEB_URL,
                elapsed_ms=0.0,
                detail_errors=[{
                    "error": "缺少正整数 params.group_id 配置（严禁无群号拉取大淘客全量流）",
                    "error_type": "ConfigError",
                }],
            )

        page_size = max(1, min(50, int(params.get("page_size") or DEFAULT_PAGE_SIZE)))
        max_pages = max(1, int(ch.max_pages or params.get("max_pages") or 2))
        skip_multi = bool(params.get("skip_multi_product", True))
        skip_filler = bool(params.get("skip_standalone_filler", True))
        skip_scheduled = bool(params.get("skip_scheduled_trailers", False))
        cutoff_ts = ctx.cutoff_ts
        skip_set = ctx.known_ids

        headers = {
            **DEFAULT_HEADERS,
            "Accept": "application/json, text/plain, */*",
            "Referer": XB_WEB_URL,
            "Origin": "https://www.dataoke.com",
        }

        records: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        raw_list_count = 0
        skipped_known = 0
        skipped_unsupported = 0
        skipped_no_detail = 0
        skipped_out_of_window = 0
        pages_crawled = 0
        rate_limited = False
        last_http_status: Optional[int] = None
        primary_url = ""

        for page in range(1, max_pages + 1):
            qs = urlencode({
                "platform": 0,
                "content_type": -1,
                "group_id": group_id,
                "page": page,
                "size": page_size,
            })
            req_url = f"{XB_LIST_API_URL}?{qs}"
            if not primary_url:
                primary_url = req_url

            resp = None
            try:
                resp = request_with_retry(
                    ctx.session,
                    "get",
                    req_url,
                    headers=headers,
                    timeout=ctx.timeout,
                )
                last_http_status = getattr(resp, "status_code", None)
                if resp.status_code != 200:
                    if is_rate_limit_status(resp.status_code):
                        rate_limited = True
                    if pages_crawled == 0:
                        return FetchResult(
                            status="error",
                            http_status=resp.status_code,
                            request_url=req_url,
                            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                            rate_limited=rate_limited,
                            detail_errors=[{
                                "error": f"HTTP {resp.status_code}",
                                "http_status": resp.status_code,
                                "error_url": req_url,
                            }],
                        )
                    break
                body = resp.json()
            except Exception as exc:
                if pages_crawled == 0:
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
                break

            if not isinstance(body, dict) or body.get("code") != 1:
                msg = str(body.get("msg") or "invalid_response") if isinstance(body, dict) else "invalid_json"
                if pages_crawled == 0:
                    return FetchResult(
                        status="error",
                        http_status=last_http_status,
                        request_url=req_url,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail_errors=[{
                            "error": f"大淘客接口返回异常: {msg}",
                            "error_type": "UpstreamPayloadError",
                            "error_url": req_url,
                        }],
                    )
                break

            data_block = body.get("data") if isinstance(body.get("data"), dict) else {}
            raw_items = data_block.get("list") or []
            if not isinstance(raw_items, list) or not raw_items:
                break

            pages_crawled += 1
            page_oldest_ts: Optional[float] = None

            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                raw_id = str(item.get("id") or item.get("data_id") or "").strip()
                if not raw_id:
                    continue
                item_gid = item.get("group_id")
                if item_gid is not None and str(item_gid).strip() != str(group_id):
                    continue
                source_item_id = f"{group_id}_{raw_id}"
                if source_item_id in seen_ids:
                    continue
                seen_ids.add(source_item_id)
                raw_list_count += 1

                create_time = str(item.get("create_time") or "").strip()
                pub_ts = parse_publish_time_epoch(create_time)
                if pub_ts is not None:
                    if page_oldest_ts is None or pub_ts < page_oldest_ts:
                        page_oldest_ts = pub_ts
                    if cutoff_ts is not None and pub_ts < cutoff_ts:
                        skipped_out_of_window += 1
                        continue

                if source_item_id in skip_set:
                    skipped_known += 1
                    continue

                text_segments, images = _parse_material_original(item)
                tutorial_text = "\n".join(text_segments).strip()
                if not tutorial_text:
                    skipped_no_detail += 1
                    continue

                if skip_filler and is_standalone_filler_text(text_segments, tutorial_text):
                    skipped_no_detail += 1
                    continue
                if skip_multi and is_multi_product_bundle_text(text_segments, tutorial_text):
                    skipped_no_detail += 1
                    continue

                links, _, tokens = extract_links_images_and_tokens(
                    tutorial_text,
                    exclude_hosts=SOURCE_SELF_HOSTS,
                )
                if not has_strong_ecommerce_anchor(links, tokens):
                    skipped_no_detail += 1
                    continue

                if is_confirmed_unsupported_deal(links=links, tokens=tokens):
                    skipped_unsupported += 1
                    continue

                title = _pick_dataoke_title(item, text_segments, group_id, raw_id)
                if skip_scheduled and is_scheduled_trailer_text(title, tutorial_text):
                    skipped_no_detail += 1
                    continue

                price_val, price_text = extract_first_price(tutorial_text, title, item.get("price"))
                rec = build_deal_record(
                    source_site=self.site_key,
                    source_channel=ch.name,
                    source_item_id=source_item_id,
                    source_url=XB_WEB_URL,
                    source_list_page_url=XB_WEB_URL,
                    source_detail_url=XB_WEB_URL,
                    title=title,
                    price=price_val,
                    price_text=price_text,
                    image_url=images[0] if images else "",
                    publish_time=create_time,
                    publish_ts=pub_ts,
                    hot_metrics={
                        "group_id": group_id,
                        "group_name": str(item.get("group_name") or "").strip(),
                        "push_count": int(item.get("count") or 1),
                        "content_type": list(item.get("content_type") or []),
                        "data_id": str(item.get("data_id") or ""),
                    },
                    tutorial_text=tutorial_text,
                    tutorial_images=images,
                    extracted_links=links,
                    extracted_tokens=tokens,
                    raw_payload={
                        "id": raw_id,
                        "group_id": group_id,
                        "group_name": item.get("group_name"),
                        "price": item.get("price"),
                        "count": item.get("count"),
                    },
                    has_full_detail=True,
                )
                if not has_valid_detail_and_tutorial(rec):
                    skipped_no_detail += 1
                    continue
                records.append(rec)

            if cutoff_ts is not None and page_oldest_ts is not None and page_oldest_ts < cutoff_ts:
                break
            if len(raw_items) < page_size:
                break
            if page < max_pages:
                self.sleep_detail_delay(ctx)

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return FetchResult(
            status="ok" if pages_crawled > 0 and not (rate_limited and not records) else "error",
            http_status=last_http_status,
            request_url=primary_url or XB_LIST_API_URL,
            elapsed_ms=elapsed_ms,
            records=records,
            raw_list_count=raw_list_count,
            skipped_known=skipped_known,
            skipped_unsupported=skipped_unsupported,
            skipped_no_detail=skipped_no_detail,
            skipped_out_of_window=skipped_out_of_window,
            pages_crawled=pages_crawled,
            rate_limited=rate_limited,
            allow_empty_ok=pages_crawled > 0 and not rate_limited,
        )
