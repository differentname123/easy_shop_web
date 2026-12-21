# -*- coding: utf-8 -*-
"""
数据源 17：粉象好价 TOP50 排行榜 (`https://www.guideofshopping.com/api/rank`)
================================================================================
- 仅采集精选 TOP50 榜单（严禁接入 7,600+/天 未筛选全流）；
- 适配器内置「高有效密度客观折扣门禁」（在解跳与抓详情之前执行，直接过滤 93–95 折常规价与无原价锚点）：
  1. 深度折扣：`现价 / 面价 <= 0.60`（6 折及以下）；
  2. 历史低价标（`近180天最低` / `近30天最低` / `收录以来最低`）且 `现价 / 面价 <= 0.85`
     且满足「立省 >= 15 元」或「单价 <= 20 元且 <= 7 折」；
  3. 官方自营店（`自营`）且 `现价 / 面价 <= 0.75` 且立省 >= 15 元；
- 适配器内完成外链解包与详情教程补全（仅对未入库的新增达标条目发请求）：
  - `GET /api/go/link?t={buyToken}` (`allow_redirects=False`) -> HTTP 302 `Location` 直出真实
    `https://s.click.taobao.com/...` / `https://u.jd.com/...`；
  - `GET /deal/{id}` 提取 `<main>` 内历史最低价记录与省钱步骤（失败时优雅降级至结构化 JSON 说明）。
================================================================================
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote, urljoin

from models.deal_constants import parse_publish_time_epoch
from models.product import detect_platform_signal

from .base import BaseDealSource, FetchContext, FetchResult
from .filters import (
    has_strong_ecommerce_anchor,
    has_valid_detail_and_tutorial,
    is_confirmed_unsupported_deal,
    normalize_explicit_platform_code,
)
from .http_client import DEFAULT_HEADERS, is_rate_limit_status, request_with_retry
from .parsing import build_deal_record, strip_html_tags

GOS_BASE_URL = "https://www.guideofshopping.com"
GOS_RANK_API_URL = f"{GOS_BASE_URL}/api/rank"
GOS_RANK_WEB_URL = f"{GOS_BASE_URL}/rank"
GOS_GO_LINK_API = f"{GOS_BASE_URL}/api/go/link"

_PRICE_NUM_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)")
_MAIN_BLOCK_RE = re.compile(r"<main\b[^>]*>(.*?)</main>", re.S | re.I)


def _parse_gos_price(raw: Any) -> Optional[float]:
    m = _PRICE_NUM_RE.search(str(raw or ""))
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
        return val if val > 0 else None
    except ValueError:
        return None


def _passes_gos_value_gate(
    *,
    price: Optional[float],
    origin_price: Optional[float],
    price_tag: str,
    shop: str,
    deep_discount_ratio: float = 0.60,
    low_tag_max_ratio: float = 0.85,
    low_tag_min_save: float = 15.0,
    self_op_max_ratio: float = 0.75,
    self_op_min_save: float = 15.0,
) -> bool:
    """基于客观价差与历史低价标签过滤 93–95 折常规价，保障进 AI 有效密度。"""
    if price is None or origin_price is None or origin_price <= 0 or price >= origin_price:
        return False
    ratio = price / origin_price
    saved = origin_price - price
    if ratio <= deep_discount_ratio:
        return True
    if "最低" in price_tag and ratio <= low_tag_max_ratio:
        if saved >= low_tag_min_save or (price <= 20.0 and ratio <= 0.70):
            return True
    if "自营" in shop and ratio <= self_op_max_ratio and saved >= self_op_min_save:
        return True
    return False


def _extract_gos_detail_snippet(detail_html: str) -> str:
    """从 `/deal/{id}` `<main>` 区域提取历史最低价对比与省钱步骤（剥离站点导航与 App 下载文案）。"""
    if not detail_html:
        return ""
    m = _MAIN_BLOCK_RE.search(detail_html)
    raw = m.group(1) if m else detail_html
    cleaned = re.sub(r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>", " ", raw, flags=re.S | re.I)
    text = strip_html_tags(cleaned)
    if not text:
        return ""
    # 截断尾部「直接购买 › / 扫码下载购买更方便 / 返利说明」等站内引导段落
    for cut_marker in ("直接购买", "扫码下载购买更方便", "返利说明"):
        idx = text.find(cut_marker)
        if idx > 20:
            text = text[:idx].strip()
    # 剔除面包屑前导与看图提示
    text = re.sub(r"^粉象好价\s*[›>].*?好价\s*[›>]\s*", "", text).strip()
    text = re.sub(r"\b\d+\s*/\s*\d+\s*·\s*点击看大图\b", " ", text)
    text = text.replace("点击看大图", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:450]


class GuideOfShoppingSource(BaseDealSource):
    site_key = "guideofshopping"
    source_key = "guideofshopping"
    troubleshooting = {
        "endpoint": f"{GOS_RANK_API_URL} | {GOS_GO_LINK_API}?t={{buyToken}}",
        "http_403_429": "粉象好价返回频控：请调大 interval_seconds 或降低 max_details。",
        "empty_or_parse": "粉象好价榜单返回 0 条或全部未达客观折扣门禁。",
        "timeout_or_conn": "粉象好价连接超时：下轮将自动重试。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        params = ch.params or {}
        full_sweep = ch.fetch_mode == "full_sweep"
        max_details = ctx.effective_max_details
        skip_set = ctx.known_ids
        fetch_detail = bool(params.get("fetch_detail", True))

        deep_discount_ratio = float(params.get("deep_discount_ratio", 0.60))
        low_tag_max_ratio = float(params.get("low_tag_max_ratio", 0.85))
        low_tag_min_save = float(params.get("low_tag_min_save", 15.0))
        self_op_max_ratio = float(params.get("self_op_max_ratio", 0.75))
        self_op_min_save = float(params.get("self_op_min_save", 15.0))

        api_headers = {
            **DEFAULT_HEADERS,
            "Accept": "application/json, text/plain, */*",
            "Referer": GOS_RANK_WEB_URL,
        }
        t0 = time.perf_counter()

        resp = None
        try:
            resp = request_with_retry(ctx.session, "get", GOS_RANK_API_URL, headers=api_headers, timeout=ctx.timeout)
            if resp.status_code != 200:
                return FetchResult(
                    status="error",
                    http_status=resp.status_code,
                    request_url=GOS_RANK_API_URL,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                    rate_limited=is_rate_limit_status(resp.status_code),
                    detail_errors=[{
                        "error": f"HTTP {resp.status_code}",
                        "http_status": resp.status_code,
                        "error_url": GOS_RANK_API_URL,
                    }],
                )
            body = resp.json()
        except Exception as exc:
            return FetchResult(
                status="error",
                http_status=getattr(resp, "status_code", None),
                request_url=GOS_RANK_API_URL,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail_errors=[{
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "error_url": GOS_RANK_API_URL,
                }],
            )

        data_obj = body.get("data") if isinstance(body, dict) else None
        raw_items = data_obj.get("items") if isinstance(data_obj, dict) else []
        if not isinstance(raw_items, list):
            return FetchResult(
                status="error",
                http_status=resp.status_code,
                request_url=GOS_RANK_API_URL,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail_errors=[{"error": "粉象好价返回结构异常", "error_type": "UpstreamPayloadError"}],
            )

        records: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        touch_ids: Set[str] = set()
        detail_errors: List[Dict[str, Any]] = []
        raw_list_count = 0
        detail_fetched = 0
        skipped_known = 0
        skipped_unsupported = 0
        skipped_no_detail = 0
        rate_limited = False

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id or item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            raw_list_count += 1

            plat_raw = str(item.get("platform") or "").strip()
            shop = str(item.get("shop") or "").strip()
            plat_code = ""
            if any(k in plat_raw for k in ("天猫", "淘宝")):
                plat_code = "taobao"
            elif "京东" in plat_raw:
                plat_code = "jd"
            elif "拼多多" in plat_raw:
                plat_code = "pdd"
            else:
                plat_code = normalize_explicit_platform_code(plat_raw)

            if is_confirmed_unsupported_deal(platform_code=plat_code, mall_name=plat_raw or shop):
                skipped_unsupported += 1
                continue

            price_val = _parse_gos_price(item.get("price"))
            origin_price = _parse_gos_price(item.get("originPrice"))
            price_tag = str(item.get("priceTag") or "").strip()
            if not _passes_gos_value_gate(
                price=price_val,
                origin_price=origin_price,
                price_tag=price_tag,
                shop=shop,
                deep_discount_ratio=deep_discount_ratio,
                low_tag_max_ratio=low_tag_max_ratio,
                low_tag_min_save=low_tag_min_save,
                self_op_max_ratio=self_op_max_ratio,
                self_op_min_save=self_op_min_save,
            ):
                skipped_no_detail += 1
                continue

            if full_sweep:
                touch_ids.add(item_id)
            if item_id in skip_set:
                skipped_known += 1
                continue
            if max_details > 0 and detail_fetched >= max_details:
                continue

            buy_token = str(item.get("buyToken") or "").strip()
            if not buy_token:
                skipped_no_detail += 1
                continue

            go_url = f"{GOS_GO_LINK_API}?t={quote(buy_token, safe='')}"
            detail_path = str(item.get("path") or f"/deal/{item_id}").strip()
            detail_url = urljoin(GOS_BASE_URL, detail_path)

            # 1. 解包 HTTP 302 真实电商直达链
            resolved_url = ""
            try:
                r_go = request_with_retry(
                    ctx.session,
                    "get",
                    go_url,
                    headers={**DEFAULT_HEADERS, "Referer": detail_url},
                    allow_redirects=False,
                    timeout=ctx.timeout,
                )
                detail_fetched += 1
                if r_go.status_code in (301, 302, 303, 307, 308):
                    loc = str(r_go.headers.get("Location") or "").strip()
                    if loc.startswith(("http://", "https://")):
                        resolved_url = loc
                elif is_rate_limit_status(r_go.status_code):
                    rate_limited = True
                    detail_errors.append({
                        "item_id": item_id,
                        "http_status": r_go.status_code,
                        "error_url": go_url,
                        "error_type": "RateLimitError",
                        "error": f"解跳返回 HTTP {r_go.status_code}",
                    })
                    break
                else:
                    detail_errors.append({
                        "item_id": item_id,
                        "http_status": r_go.status_code,
                        "error_url": go_url,
                        "error_type": "RedirectMissing",
                        "error": f"解跳未返回 302 (HTTP {r_go.status_code})",
                    })
                    skipped_no_detail += 1
                    continue
            except Exception as exc:
                detail_errors.append({
                    "item_id": item_id,
                    "error_url": go_url,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                })
                skipped_no_detail += 1
                continue

            if not resolved_url:
                skipped_no_detail += 1
                continue

            links = [{
                "label": "直达链接",
                "url": resolved_url,
                "type": "redirect",
                "platform": detect_platform_signal(resolved_url) or plat_code or "unknown",
            }]
            if not has_strong_ecommerce_anchor(links, []):
                skipped_no_detail += 1
                continue
            if is_confirmed_unsupported_deal(platform_code=plat_code, mall_name=plat_raw or shop, links=links):
                skipped_unsupported += 1
                continue

            # 2. 抓取详情页提取历史最低价对比与省钱步骤（失败时安全退回结构化文案）
            detail_snippet = ""
            if fetch_detail:
                try:
                    self.sleep_detail_delay(ctx)
                    r_det = request_with_retry(
                        ctx.session,
                        "get",
                        detail_url,
                        headers={**DEFAULT_HEADERS, "Referer": GOS_RANK_WEB_URL},
                        timeout=ctx.timeout,
                    )
                    if r_det.status_code == 200:
                        r_det.encoding = "utf-8"
                        detail_snippet = _extract_gos_detail_snippet(r_det.text)
                except Exception:
                    detail_snippet = ""

            title = str(item.get("title") or "").strip()[:120]
            price_str = str(item.get("price") or "").strip()
            orig_str = str(item.get("originPrice") or "").strip()
            remark = str(item.get("remark") or "").strip()
            discount_ratio = round(price_val / origin_price, 3) if (price_val and origin_price) else None

            summary_parts = [f"【{plat_raw or '电商'}·{shop}】{title}" if shop else title]
            price_line = f"到手价：{price_str}（面价：{orig_str}"
            if discount_ratio is not None:
                price_line += f"，约 {discount_ratio * 10:.1f} 折"
            price_line += "）"
            if price_tag:
                price_line += f" · {price_tag}"
            if remark:
                price_line += f" · {remark}"
            summary_parts.append(price_line)
            if detail_snippet:
                summary_parts.append(detail_snippet)
            summary_parts.append(f"购买链接：{resolved_url}")
            tutorial_text = "\n".join(summary_parts).strip()

            pic_url = str(item.get("pic") or "").strip()
            if pic_url.startswith("//"):
                pic_url = "https:" + pic_url
            pub_time = str(item.get("publishTime") or "").strip()
            pub_ts = parse_publish_time_epoch(pub_time)

            rec = build_deal_record(
                source_site=self.site_key,
                source_channel=ch.name,
                source_item_id=item_id,
                source_url=detail_url,
                source_list_page_url=GOS_RANK_WEB_URL,
                source_detail_url=detail_url,
                title=title,
                price=price_val,
                price_text=price_str,
                image_url=pic_url,
                mall_name=f"{plat_raw}·{shop}".strip("·"),
                publish_time=pub_time,
                publish_ts=pub_ts,
                hot_metrics={
                    "origin_price": origin_price,
                    "discount_ratio": discount_ratio,
                    "price_tag": price_tag,
                    "multi_step": bool(item.get("multiStep")),
                },
                tutorial_text=tutorial_text,
                tutorial_images=[pic_url] if pic_url else [],
                extracted_links=links,
                extracted_tokens=[],
                raw_payload={
                    "id": item_id,
                    "platform": plat_raw,
                    "shop": shop,
                    "price": price_str,
                    "originPrice": orig_str,
                    "priceTag": price_tag,
                },
                has_full_detail=True,
            )
            if not has_valid_detail_and_tutorial(rec):
                skipped_no_detail += 1
                continue
            records.append(rec)
            self.sleep_detail_delay(ctx)

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return FetchResult(
            status="ok" if not (rate_limited and not records) else "error",
            http_status=resp.status_code,
            request_url=GOS_RANK_API_URL,
            elapsed_ms=elapsed_ms,
            records=records,
            raw_list_count=raw_list_count,
            detail_fetched=detail_fetched,
            skipped_known=skipped_known,
            skipped_unsupported=skipped_unsupported,
            skipped_no_detail=skipped_no_detail,
            pages_crawled=1,
            touch_ids=sorted(touch_ids),
            sweep_completed=full_sweep and not rate_limited,
            rate_limited=rate_limited,
            allow_empty_ok=not rate_limited,
            detail_errors=detail_errors,
        )
