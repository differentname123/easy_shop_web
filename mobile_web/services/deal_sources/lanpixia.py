# -*- coding: utf-8 -*-
"""
数据源 15：蓝皮虾微信群实时线报流 (`https://www.lanpixia.com/backend/weixin/group_preview_list`)
================================================================================
- 支持通过 `ChannelConfig.params` 声明式接入指定微信群 `source_id`：
  - `蓝皮虾_PDD买手精选` (`source_id=362`, `platform="pinduoduo"`)
  - `蓝皮虾_PDD壮壮精选` (`source_id=277`, `platform="pinduoduo"`)
  - `蓝皮虾_PDD箫启灵精选` (`source_id=128`, `platform="pinduoduo"`)
  - `蓝皮虾_JD精选首发` (`source_id=202`, `platform="jingdong"`)
  - `蓝皮虾_PDD许愿采集` (`source_id=431`, `platform="pinduoduo"`)
  - `蓝皮虾_JD富贵精简` (`source_id=152`, `platform="jingdong"`)
- 核心工程要点：
  1. `network_mode = "direct"`：国内直连访问；请求头携带公开 SPA `x-appid` 与 `Referer`；
  2. 基于 `send_create={prev_min}` 向上回溯翻页（`size=50`），预留 60 秒跨页边缘缓冲避免首尾配图被切分；
  3. 对齐微信群「先图后文」与「先文后图 + `msg_type=47` 分隔符」双模式，按段与邻近时间窗口双向配对图片；
  4. 严格 Fail-Closed：`status < 0` 或 `action == "login"` 一律报错不静默吞空；严禁将群 `platform` 传入
     `is_confirmed_unsupported_deal`，确保群内混发 `t.vip.com` 等非淘京拼链接被精准拦截。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import math
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlencode

from models.product import is_standalone_ecommerce_token

from .base import BaseDealSource, FetchContext, FetchResult
from .filters import (
    SOURCE_SELF_HOSTS,
    has_valid_detail_and_tutorial,
    is_confirmed_unsupported_deal,
)
from .http_client import DEFAULT_HEADERS, is_rate_limit_status, request_with_retry
from .parsing import (
    build_deal_record,
    extract_links_images_and_tokens,
)

DEFAULT_X_APPID = "2104152554"
GROUP_PREVIEW_API_URL = "https://www.lanpixia.com/backend/weixin/group_preview_list"
GROUP_DETAIL_URL_TEMPLATE = (
    "https://www.lanpixia.com/groupDetail/?platform={platform}&source_id={source_id}&sourceType=group"
)
DEFAULT_PAGE_SIZE = 50
SEGMENT_GAP_SECONDS = 60
MAX_IMAGE_PAIR_DELTA_SECONDS = 45

_PURE_SEPARATOR_RE = re.compile(r"^[-=_*—~·\s]+$")


def _coerce_epoch_int(value: Any) -> Optional[int]:
    """安全解析秒级正整数时间戳（自动将毫秒时间戳除以 1000 归一化）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    if num > 1e12:
        num /= 1000.0
    return int(num)


def _normalize_lanpixia_image_url(raw_url: Any) -> str:
    """将蓝皮虾消息图片地址归一化为 `https://...`；非法或空串返回空。"""
    s = str(raw_url or "").strip()
    if not s:
        return ""
    if s.startswith("//"):
        s = "https:" + s
    if s.startswith(("http://", "https://")):
        return s
    return ""


def _clean_lanpixia_text(raw_content: Any) -> str:
    """清理消息正文：HTML 反转义并统一换行符。"""
    text = html_lib.unescape(str(raw_content or ""))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def _extract_lanpixia_title(clean_text: str, source_id: int, msg_id: str) -> str:
    """从线报纯文本首行提取可读标题，跳过纯链接/口令/分隔符行。"""
    for raw_line in clean_text.splitlines():
        ln = raw_line.strip()
        if not ln:
            continue
        if ln.startswith(("http://", "https://")):
            continue
        if _PURE_SEPARATOR_RE.fullmatch(ln):
            continue
        if is_standalone_ecommerce_token(ln):
            continue
        cleaned = re.sub(r"https?://\S+", "", ln).strip(" -|")
        if len(cleaned) >= 3:
            return cleaned[:120]
    return f"蓝皮虾_{source_id} #{msg_id}"


def _msg_sort_key(msg: Dict[str, Any]) -> Tuple[int, int, str]:
    """按发送时间与消息 ID 生成确定性升序排序键。"""
    ts = _coerce_epoch_int(msg.get("send_create")) or 0
    raw_id = str(msg.get("id") or "").strip()
    id_num = int(raw_id) if raw_id.isdigit() else 0
    return (ts, id_num, raw_id)


def _pair_segment_images(
    segment: List[Dict[str, Any]],
    *,
    max_pair_delta_seconds: int,
) -> List[Tuple[Dict[str, Any], List[str]]]:
    """在单段微信消息序列中将图片精准配对到对应文案消息。"""
    text_entries: List[Tuple[Optional[int], Dict[str, Any]]] = []
    image_entries: List[Tuple[Optional[int], str]] = []

    for msg in segment:
        msg_type = int(msg.get("msg_type") or 0)
        msg_ts = _coerce_epoch_int(msg.get("send_create"))
        if msg_type == 1:
            if _clean_lanpixia_text(msg.get("content")):
                text_entries.append((msg_ts, msg))
        elif msg_type == 3:
            img_url = _normalize_lanpixia_image_url(msg.get("bigurl"))
            if img_url:
                image_entries.append((msg_ts, img_url))

    if not text_entries:
        return []

    if len(text_entries) == 1:
        unique_imgs = list(dict.fromkeys(url for _, url in image_entries))
        return [(text_entries[0][1], unique_imgs)]

    images_by_idx: List[List[str]] = [[] for _ in text_entries]
    for img_ts, img_url in image_entries:
        if img_ts is None:
            continue
        best_idx: Optional[int] = None
        best_score: Optional[float] = None
        for idx, (txt_ts, _) in enumerate(text_entries):
            if txt_ts is None:
                continue
            dist = abs(img_ts - txt_ts)
            if dist > max_pair_delta_seconds:
                continue
            # 对发图在文案之前的模式给予轻微优先（仅当几乎等距时生效），同时兼容先文后图
            score = float(dist) if img_ts <= txt_ts else float(dist) + 2.0
            if best_score is None or score < best_score:
                best_score = score
                best_idx = idx
        if best_idx is not None and img_url not in images_by_idx[best_idx]:
            images_by_idx[best_idx].append(img_url)

    return [
        (text_msg, images_by_idx[idx])
        for idx, (_, text_msg) in enumerate(text_entries)
    ]


def _pair_lanpixia_messages(
    raw_msgs: List[Dict[str, Any]],
    *,
    segment_gap_seconds: int = SEGMENT_GAP_SECONDS,
    max_pair_delta_seconds: int = MAX_IMAGE_PAIR_DELTA_SECONDS,
) -> List[Tuple[Dict[str, Any], List[str]]]:
    """去重并按时间分组配对图文消息，最终按时间降序（最新在前）返回。"""
    dedup_by_id: Dict[str, Dict[str, Any]] = {}
    for msg in raw_msgs:
        if not isinstance(msg, dict):
            continue
        msg_id = str(msg.get("id") or "").strip()
        if not msg_id:
            continue
        dedup_by_id[msg_id] = msg

    ordered = sorted(dedup_by_id.values(), key=_msg_sort_key)

    segments: List[List[Dict[str, Any]]] = []
    cur_segment: List[Dict[str, Any]] = []
    prev_ts: Optional[int] = None

    for msg in ordered:
        try:
            msg_type = int(msg.get("msg_type") or 0)
        except (TypeError, ValueError):
            continue

        if msg_type == 47:
            if cur_segment:
                segments.append(cur_segment)
                cur_segment = []
                prev_ts = None
            continue

        if msg_type not in (1, 3):
            continue

        cur_ts = _coerce_epoch_int(msg.get("send_create"))
        if cur_segment and cur_ts is not None and prev_ts is not None and (cur_ts - prev_ts) > segment_gap_seconds:
            segments.append(cur_segment)
            cur_segment = []

        cur_segment.append(msg)
        if cur_ts is not None:
            prev_ts = cur_ts

    if cur_segment:
        segments.append(cur_segment)

    paired: List[Tuple[Dict[str, Any], List[str]]] = []
    for seg in segments:
        paired.extend(_pair_segment_images(seg, max_pair_delta_seconds=max_pair_delta_seconds))

    paired.sort(key=lambda item: _msg_sort_key(item[0]), reverse=True)
    return paired


class LanpixiaSource(BaseDealSource):
    site_key = "lanpixia"
    source_key = "lanpixia"
    troubleshooting = {
        "endpoint": GROUP_PREVIEW_API_URL,
        "http_403_429": "蓝皮虾接口限流：请调大 interval_seconds 或减少同时抓取的群数量。",
        "empty_or_parse": "蓝皮虾群消息为空或接口协议变更（如 x-appid 失效 / 要求登录）：请核对 source_id 与响应 status/action 字段。",
        "timeout_or_conn": "访问 www.lanpixia.com 超时：确认使用 direct 国内直连模式。",
    }

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        params = ch.params or {}
        raw_sid = params.get("source_id")
        try:
            source_id = int(raw_sid)
        except (TypeError, ValueError):
            source_id = 0
        if source_id <= 0:
            return FetchResult(
                status="error",
                http_status=None,
                request_url=ch.default_url,
                elapsed_ms=0.0,
                detail_errors=[{"error": "缺少有效 params.source_id 配置"}],
            )

        lpx_platform = str(params.get("platform") or "").strip().lower()
        try:
            page_size = max(1, min(50, int(params.get("page_size") or DEFAULT_PAGE_SIZE)))
        except (TypeError, ValueError):
            page_size = DEFAULT_PAGE_SIZE
        x_appid = str(params.get("x_appid") or DEFAULT_X_APPID).strip() or DEFAULT_X_APPID
        max_pages = max(1, int(ch.max_pages or 3))
        cutoff_ts = ctx.cutoff_ts
        skip_set = ctx.known_ids

        headers = {
            **DEFAULT_HEADERS,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.lanpixia.com/",
            "Origin": "https://www.lanpixia.com",
            "x-appid": x_appid,
        }

        primary_url = f"{GROUP_PREVIEW_API_URL}?{urlencode({'source_id': source_id, 'size': page_size})}"
        raw_msgs: List[Dict[str, Any]] = []
        seen_cursors: Set[int] = set()
        cursor_send_create: Optional[int] = None
        pages_crawled = 0
        rate_limited = False
        last_http_status: Optional[int] = None
        t0 = time.perf_counter()

        while pages_crawled < max_pages:
            req_params: Dict[str, Any] = {"source_id": source_id, "size": page_size}
            if cursor_send_create is not None:
                req_params["send_create"] = cursor_send_create
            page_url = f"{GROUP_PREVIEW_API_URL}?{urlencode(req_params)}"

            resp = None
            try:
                resp = request_with_retry(
                    ctx.session,
                    "get",
                    GROUP_PREVIEW_API_URL,
                    params=req_params,
                    headers=headers,
                    timeout=max(15.0, float(ctx.timeout)),
                )
                last_http_status = resp.status_code
                if resp.status_code != 200:
                    if is_rate_limit_status(resp.status_code):
                        rate_limited = True
                    if pages_crawled == 0:
                        return FetchResult(
                            status="error",
                            http_status=resp.status_code,
                            request_url=page_url,
                            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                            rate_limited=rate_limited,
                            detail_errors=[{"error": f"HTTP {resp.status_code}", "http_status": resp.status_code}],
                        )
                    break
                body = resp.json()
            except Exception as exc:
                if pages_crawled == 0:
                    return FetchResult(
                        status="error",
                        http_status=getattr(resp, "status_code", None),
                        request_url=page_url,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail_errors=[{"error": str(exc), "error_type": type(exc).__name__}],
                    )
                break

            if not isinstance(body, dict):
                if pages_crawled == 0:
                    return FetchResult(
                        status="error",
                        http_status=last_http_status,
                        request_url=page_url,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail_errors=[{"error": "响应 JSON 非字典对象", "error_type": "LanpixiaSchemaError"}],
                    )
                break

            if str(body.get("action") or "").strip().lower() == "login":
                if pages_crawled == 0:
                    return FetchResult(
                        status="error",
                        http_status=last_http_status,
                        request_url=page_url,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail_errors=[{"error": "蓝皮虾接口要求登录 (action=login)", "error_type": "LanpixiaAuthRequired"}],
                    )
                break

            raw_status = body.get("status")
            if raw_status is not None:
                try:
                    status_int = int(raw_status)
                except (TypeError, ValueError):
                    if pages_crawled == 0:
                        return FetchResult(
                            status="error",
                            http_status=last_http_status,
                            request_url=page_url,
                            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                            detail_errors=[{"error": f"非法 status 字段: {raw_status}", "error_type": "LanpixiaSchemaError"}],
                        )
                    break
                if status_int < 0:
                    if pages_crawled == 0:
                        return FetchResult(
                            status="error",
                            http_status=last_http_status,
                            request_url=page_url,
                            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                            detail_errors=[{
                                "error": f"Lanpixia status={status_int}: {body.get('result')}",
                                "error_type": "LanpixiaApiError",
                            }],
                        )
                    break

            result_list = body.get("result")
            if not isinstance(result_list, list):
                if pages_crawled == 0:
                    return FetchResult(
                        status="error",
                        http_status=last_http_status,
                        request_url=page_url,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail_errors=[{"error": "响应缺少 result 列表", "error_type": "LanpixiaSchemaError"}],
                    )
                break

            pages_crawled += 1
            for item in result_list:
                if isinstance(item, dict):
                    raw_msgs.append(item)

            if not result_list:
                break

            next_min = _coerce_epoch_int(body.get("min"))
            if next_min is None:
                page_ts_vals = [
                    ts for ts in (_coerce_epoch_int(m.get("send_create")) for m in result_list if isinstance(m, dict))
                    if ts is not None
                ]
                next_min = min(page_ts_vals) if page_ts_vals else None

            if next_min is None or next_min <= 0 or next_min in seen_cursors:
                break
            if cursor_send_create is not None and next_min >= cursor_send_create:
                break
            if cutoff_ts is not None and next_min < (cutoff_ts - SEGMENT_GAP_SECONDS):
                break

            seen_cursors.add(next_min)
            cursor_send_create = next_min

            if pages_crawled < max_pages:
                self.sleep_detail_delay(ctx)

        paired = _pair_lanpixia_messages(raw_msgs)
        group_detail_url = GROUP_DETAIL_URL_TEMPLATE.format(
            platform=lpx_platform or "pinduoduo",
            source_id=source_id,
        )

        records: List[Dict[str, Any]] = []
        raw_list_count = 0
        skipped_known = 0
        skipped_unsupported = 0
        skipped_no_detail = 0
        skipped_out_of_window = 0

        ctx.prefetch_known_ids(
            f"{source_id}_{str(tm.get('id') or '').strip()}"
            for tm, _ in paired
            if isinstance(tm, dict) and str(tm.get("id") or "").strip()
        )
        for text_msg, images in paired:
            msg_id = str(text_msg.get("id") or "").strip()
            global_item_id = f"{source_id}_{msg_id}"
            raw_list_count += 1

            msg_ts = _coerce_epoch_int(text_msg.get("send_create"))
            if cutoff_ts is not None and msg_ts is not None and msg_ts < cutoff_ts:
                skipped_out_of_window += 1
                continue

            if global_item_id in skip_set:
                skipped_known += 1
                continue

            tutorial_text = _clean_lanpixia_text(text_msg.get("content"))
            links, _, tokens = extract_links_images_and_tokens(
                html_lib.escape(tutorial_text, quote=False),
                exclude_hosts=SOURCE_SELF_HOSTS,
            )

            # 严禁将微信群标签 platform 传入 platform_code，避免群内混发的 t.vip.com 等非淘京拼链接绕过校验
            if is_confirmed_unsupported_deal(platform_code="", links=links, tokens=tokens):
                skipped_unsupported += 1
                continue

            title = _extract_lanpixia_title(tutorial_text, source_id, msg_id)

            rec = build_deal_record(
                source_site="lanpixia",
                source_channel=ch.name,
                source_item_id=global_item_id,
                source_url=group_detail_url,
                source_list_page_url=primary_url,
                source_detail_url=group_detail_url,
                title=title,
                image_url=images[0] if images else "",
                publish_ts=float(msg_ts) if msg_ts is not None else None,
                hot_metrics={
                    "source_id": source_id,
                    "msg_id": msg_id,
                    "lanpixia_platform": lpx_platform,
                },
                tutorial_text=tutorial_text,
                tutorial_images=images,
                extracted_links=links,
                extracted_tokens=tokens,
                raw_payload={"text_msg": text_msg, "image_urls": images},
                explicit_platform=None,
                has_full_detail=True,
            )
            if not has_valid_detail_and_tutorial(rec):
                skipped_no_detail += 1
                continue

            records.append(rec)

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        is_ok = pages_crawled > 0 and not (rate_limited and len(records) == 0)
        return FetchResult(
            status="ok" if is_ok else "error",
            http_status=last_http_status or 200,
            request_url=primary_url,
            elapsed_ms=elapsed_ms,
            records=records,
            raw_list_count=raw_list_count,
            detail_fetched=len(records),
            skipped_known=skipped_known,
            skipped_unsupported=skipped_unsupported,
            skipped_no_detail=skipped_no_detail,
            skipped_out_of_window=skipped_out_of_window,
            pages_crawled=pages_crawled,
            rate_limited=rate_limited,
        )
