# -*- coding: utf-8 -*-
"""
数据源 17：粉象好价 TOP50 排行榜 (`https://www.guideofshopping.com/api/rank`)
================================================================================
- 仅采集精选 TOP50 榜单（严禁接入 7,600+/天 未筛选全流）；
- 保持榜单原始真实形态，不人为拍脑袋叠加折扣/标签过滤阈值（交由下游 AI-2 结合真实官方在售价统一终审）；
- 适配器内完成外链解包与详情教程补全（仅对未入库的新增条目发请求）：
  - `GET /api/go/link?t={buyToken}` (`allow_redirects=False`) -> HTTP 302 `Location` 直出真实
    `https://s.click.taobao.com/...` / `https://u.jd.com/...`；
  - `GET /deal/{id}` 提取 `<main>` 内历史最低价记录与省钱步骤（失败时优雅降级至结构化 JSON 说明）。
================================================================================
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple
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
_H1_START_RE = re.compile(r"<h1\b", re.I)
_IMG_SRC_RE = re.compile(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', re.I)
_IMG_SIZE_SUFFIX_RE = re.compile(
    r"(?:\?x-oss-process=[^\s]+|_(?:\d{2,4}x\d{2,4}(?:q\d+)?)(?:\.[a-z]+)*(?:_\.webp)?)$",
    re.I,
)


def _parse_gos_price(raw: Any) -> Optional[float]:
    m = _PRICE_NUM_RE.search(str(raw or ""))
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
        return val if val > 0 else None
    except ValueError:
        return None


def _slice_gos_core_html(detail_html: str) -> Tuple[str, bool]:
    """精准切出当前商品核心详情块（从 `<h1>` 到购买按钮之前），彻底隔离过期页顶部的「相似在售好价推荐」。"""
    if not detail_html:
        return "", False
    m = _MAIN_BLOCK_RE.search(detail_html)
    raw = m.group(1) if m else detail_html
    price_unverified = ("发布已满 24 小时" in raw) or ("当前价格未核实" in raw)
    # 关键防串货隔离：24h+ 历史页会在 <h1> 之前插入「相似在售好价推荐」3 张其他商品卡片，必须从 <h1> 起切！
    m_h1 = _H1_START_RE.search(raw)
    if m_h1 is not None:
        raw = raw[m_h1.start():]
    for cut_marker in ("直接购买", "查看当前价", "扫码下载购买更方便", "返利说明", "相似在售好价推荐"):
        idx = raw.find(cut_marker)
        if idx > 20:
            raw = raw[:idx]
            break
    return raw, price_unverified


def _extract_gos_detail_snippet(detail_html: str) -> str:
    """从 `/deal/{id}` 核心区块提取历史最低价对比与省钱步骤（零相似推荐串货，剥离站内引导文案）。"""
    core_html, _ = _slice_gos_core_html(detail_html)
    if not core_html:
        return ""
    cleaned = re.sub(r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>", " ", core_html, flags=re.S | re.I)
    text = strip_html_tags(cleaned)
    if not text:
        return ""
    text = re.sub(r"^粉象好价\s*[›>].*?好价\s*[›>]\s*", "", text).strip()
    text = re.sub(r"\b\d+\s*/\s*\d+\s*·\s*点击看大图\b", " ", text)
    text = text.replace("点击看大图", " ")
    text = re.sub(r"更多[^\s›>]{1,16}好价\s*[›>]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:550]


def _extract_gos_detail_images(detail_html: str) -> List[str]:
    """从当前商品核心区块提取高清画廊图（按底图去重，优先 600px 大图，严禁抓入侧栏/相似推荐图）。"""
    core_html, _ = _slice_gos_core_html(detail_html)
    if not core_html:
        return []
    by_base: Dict[str, str] = {}
    order: List[str] = []
    for raw_u in _IMG_SRC_RE.findall(core_html):
        u = str(raw_u or "").strip()
        if not u or u.startswith("data:") or "/w_240/" in u:
            continue
        if u.startswith("//"):
            u = "https:" + u
        if not u.startswith(("http://", "https://")):
            continue
        # 将 120x120 缩略图还原为清晰 600x600 版本（同源 CDN 仅缩放后缀不同）
        if "_120x120q80.jpg_.webp" in u:
            u = u.replace("_120x120q80.jpg_.webp", "_600x600q80.jpg_.webp")
        base = _IMG_SIZE_SUFFIX_RE.sub("", u)
        if base not in by_base:
            by_base[base] = u
            order.append(base)
        elif ("w_600" in u or "600x600" in u) and ("w_600" not in by_base[base] and "600x600" not in by_base[base]):
            by_base[base] = u
    return [by_base[b] for b in order][:5]


class GuideOfShoppingSource(BaseDealSource):
    site_key = "guideofshopping"
    source_key = "guideofshopping"
    troubleshooting = {
        "endpoint": f"{GOS_RANK_API_URL} | {GOS_GO_LINK_API}?t={{buyToken}}",
        "http_403_429": "粉象好价返回频控：请调大 interval_seconds 或降低 max_details。",
        "empty_or_parse": "粉象好价榜单返回 0 条：请核查接口字段或页面状态。",
        "timeout_or_conn": "粉象好价连接超时：下轮将自动重试。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        params = ch.params or {}
        full_sweep = ch.fetch_mode == "full_sweep"
        max_details = ctx.effective_max_details
        skip_set = ctx.known_ids
        fetch_detail = bool(params.get("fetch_detail", True))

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
        consecutive_go_fail = 0
        rate_limited = False

        ctx.prefetch_known_ids(
            str(item.get("id") or "").strip()
            for item in raw_items
            if isinstance(item, dict)
        )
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

            if item_id in skip_set:
                if full_sweep:
                    touch_ids.add(item_id)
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

            if not resolved_url or "#go-fail" in resolved_url or "guideofshopping.com" in resolved_url.lower():
                consecutive_go_fail += 1
                detail_errors.append({
                    "item_id": item_id,
                    "http_status": getattr(r_go, "status_code", None),
                    "error_url": go_url,
                    "error_type": "GoLinkFailed",
                    "error": f"解跳返回站内失败页: {resolved_url or 'empty'}",
                })
                skipped_no_detail += 1
                if consecutive_go_fail >= 3:
                    rate_limited = True
                    break
                self.sleep_detail_delay(ctx)
                continue
            consecutive_go_fail = 0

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
            if full_sweep:
                touch_ids.add(item_id)

            # 2. 抓取详情页提取历史最低价对比、省钱步骤与高清画廊图（失败时安全退回结构化文案）
            detail_snippet = ""
            detail_images: List[str] = []
            price_unverified = False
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
                        _, price_unverified = _slice_gos_core_html(r_det.text)
                        detail_snippet = _extract_gos_detail_snippet(r_det.text)
                        detail_images = _extract_gos_detail_images(r_det.text)
                except Exception:
                    detail_snippet = ""
                    detail_images = []

            title = str(item.get("title") or "").strip()[:120]
            price_str = str(item.get("price") or "").strip()
            orig_str = str(item.get("originPrice") or "").strip()
            remark = str(item.get("remark") or "").strip()
            discount_ratio = round(price_val / origin_price, 3) if (price_val and origin_price) else None

            if detail_snippet:
                summary_parts: List[str] = []
                if price_unverified and "历史好价" not in detail_snippet and "价格未核实" not in detail_snippet:
                    summary_parts.append("【历史好价·当前价格未核实】")
                summary_parts.append(detail_snippet)
                if remark and remark not in detail_snippet:
                    summary_parts.append(f"补充说明：{remark}")
                summary_parts.append(f"购买链接：{resolved_url}")
            else:
                summary_parts = [f"【{plat_raw or '电商'}·{shop}】{title}" if shop else title]
                price_line = f"到手价：{price_str}"
                if orig_str:
                    price_line += f"（面价：{orig_str}"
                    if discount_ratio is not None:
                        price_line += f"，约 {discount_ratio * 10:.1f} 折"
                    price_line += "）"
                if price_tag:
                    price_line += f" · {price_tag}"
                if remark:
                    price_line += f" · {remark}"
                summary_parts.append(price_line)
                summary_parts.append(f"购买链接：{resolved_url}")
            tutorial_text = "\n".join(summary_parts).strip()

            pic_url = str(item.get("pic") or "").strip()
            if pic_url.startswith("//"):
                pic_url = "https:" + pic_url
            all_imgs: List[str] = []
            for im in detail_images:
                if im and im not in all_imgs:
                    all_imgs.append(im)
            if pic_url:
                pic_base = _IMG_SIZE_SUFFIX_RE.sub("", pic_url)
                if not any(_IMG_SIZE_SUFFIX_RE.sub("", x) == pic_base for x in all_imgs):
                    all_imgs.append(pic_url)
            if all_imgs:
                pic_url = all_imgs[0]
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
                    "conditional_price": bool(item.get("conditionalPrice")),
                    "price_unverified": price_unverified,
                },
                tutorial_text=tutorial_text,
                tutorial_images=all_imgs,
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
