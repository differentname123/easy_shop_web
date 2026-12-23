# -*- coding: utf-8 -*-
"""
数据源 4：选单网全站排行榜 (`https://www.xuandan.com/allList.html`)
================================================================================
- 支持三大监控频道：
  - `type=8`: 淘客精选社群素材文案榜（线上 450+ 款，100% 自带真人团队聊天记录与实拍/截图）
  - `type=7&is_hidden=1`: 隐藏券实时销量榜（约 90% 同带公开聊天记录与实拍/截图）
  - `type=11`: 低价实时销量榜（仅约 50% 带素材，默认停用；若启用建议配 `require_pyq=True`）
- 真实上游双层采集机制（2026-12-23 实证升级）：
  1. 列表页 HTML 内的 `<div class="liLayer hide" id="go_{id}">...</div>` 提供稳定的
     商品标题、主图与直达领券/下单链接 (`uland.taobao.com/quan/detail`、`uland.taobao.com/item/edetail`)；
  2. 对未入库的新增商品，默认按 `max_details` 有界配额调用公开免登接口
     `GET /NewHome/pyqInfov3?id={id}`，拉取完整真人社群多轮聊天文案、买手补充 (`TjRemark`)
     以及全部高清实拍图/购物车实付截图/操作教程图 (`img.xuandan.net/realimg/...` & `/wxqun/...`)；
  3. 严格 Fail-Closed：命中 403/429 频控或连续请求异常立即熔断中止，绝不静默降级为残缺卡片；
     支持 `params.require_pyq=True` 显式过滤无社群素材的纯机器卡片。
- 翻页保护：遇到空列表或本页 0 新 ID（防末页回环重复）立即停止；全量模式且采用拉取时间。
================================================================================
"""
from __future__ import annotations

import html as html_lib
import json
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from .base import BaseDealSource, FetchContext, FetchResult
from .filters import SOURCE_SELF_HOSTS, has_valid_detail_and_tutorial
from .http_client import DEFAULT_HEADERS, is_rate_limit_status, request_with_retry
from .parsing import (
    build_deal_record,
    extract_balanced_tag,
    extract_first_price,
    extract_links_images_and_tokens,
    html_to_tutorial_text,
)

_PYQ_PLACEHOLDER_TOKEN_RE = re.compile(r"#(?:微信)?淘口令#(?:\s*[A-Za-z0-9]{2,8})?")
_PYQ_MAX_CONSECUTIVE_ERRORS = 5


def _extract_xuandan_title(tutorial_text: str, item_id: str) -> str:
    for raw_line in tutorial_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("原价", "领券:", "领券：", "抢购:", "抢购：", "下单:", "下单：", "http", "[教程图片")):
            continue
        cleaned = re.sub(r"https?://\S+", "", line).strip()
        if len(cleaned) >= 3:
            return cleaned[:120]
    return f"选单网精选商品 #{item_id}"


def _normalize_xuandan_img_url(raw_url: Any) -> str:
    u = html_lib.unescape(str(raw_url or "")).strip()
    if not u or u.startswith("data:") or "GIF16.gif" in u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    return u if u.startswith(("http://", "https://")) else ""


def _clean_pyq_chat_segment(raw_text: Any) -> str:
    """清理单段社群聊天文案：还原换行与实体、去除空标签和未替换的 #淘口令# 占位符。"""
    s = str(raw_text or "")
    if not s.strip():
        return ""
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_lib.unescape(s)
    s = _PYQ_PLACEHOLDER_TOKEN_RE.sub("", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    return "\n".join(lines).strip()


def _parse_pyq_payload(body: Any) -> Optional[Dict[str, Any]]:
    """解析 `/NewHome/pyqInfov3?id={gid}` 返回的 JSON 载荷。"""
    if not isinstance(body, dict):
        return None
    err = body.get("error")
    if err not in (0, "0", None):
        return {"has_material": False}

    raw_data = body.get("data")
    parsed: Dict[str, Any] = {}
    if isinstance(raw_data, str) and raw_data.strip().startswith("{"):
        try:
            obj = json.loads(raw_data)
            if isinstance(obj, dict):
                parsed = obj
        except Exception:
            parsed = {}
    elif isinstance(raw_data, dict):
        parsed = raw_data

    chat_texts: List[str] = []
    pyq_images: List[str] = []
    raw_list = parsed.get("List") if isinstance(parsed, dict) else None
    if isinstance(raw_list, list):
        for seg in raw_list:
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type")
            data_arr = seg.get("data") if isinstance(seg.get("data"), list) else []
            copy_arr = seg.get("copy") if isinstance(seg.get("copy"), list) else []
            if seg_type == 2 or str(seg_type) == "2":
                # 优先取 data（原图），缺失时回退 copy
                for im in (data_arr or copy_arr):
                    im_u = _normalize_xuandan_img_url(im)
                    if im_u and im_u not in pyq_images:
                        pyq_images.append(im_u)
            else:
                for tx in (data_arr or copy_arr):
                    cleaned = _clean_pyq_chat_segment(tx)
                    if cleaned and cleaned not in chat_texts:
                        chat_texts.append(cleaned)

    goods_data = body.get("GoodsData") if isinstance(body.get("GoodsData"), dict) else {}
    goods_name = html_lib.unescape(str(goods_data.get("GoodsName") or "")).strip()[:120]
    tj_remark = _clean_pyq_chat_segment(goods_data.get("TjRemark") or "")
    last_price = str(goods_data.get("LastPrice") or "").strip()
    goods_price = str(goods_data.get("GoodsPrice") or "").strip()
    act_link = html_lib.unescape(str(goods_data.get("ActLink") or "")).strip()
    goods_link = html_lib.unescape(str(goods_data.get("GoodsLink") or "")).strip()

    has_material = bool(chat_texts or pyq_images)
    return {
        "has_material": has_material,
        "chat_texts": chat_texts,
        "pyq_images": pyq_images,
        "goods_name": goods_name,
        "tj_remark": tj_remark,
        "last_price": last_price,
        "goods_price": goods_price,
        "act_link": act_link if act_link.startswith(("http://", "https://")) else "",
        "goods_link": goods_link if goods_link.startswith(("http://", "https://")) else "",
    }


def _merge_xuandan_links(
    go_links: List[Dict[str, Any]],
    act_link: str,
    goods_link: str,
) -> List[Dict[str, Any]]:
    """合并列表发单框与 GoodsData 提供的淘宝直达领券/下单链接。

    关键防重复：淘宝 `uland.taobao.com/item/edetail?id=...` 每次动态加盐生成不同加密串，
    若列表 `#go_{id}` 已含同类 `quan/detail` 或 `edetail` 链接，绝不再叠加 GoodsData 的加盐副本，
    防止下游 AI-1 误以为存在两个不同商品链接。
    """
    merged: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    has_coupon = False
    has_edetail = False
    for lk in go_links:
        u = str(lk.get("url") or "").strip()
        if u and u not in seen:
            seen.add(u)
            merged.append(lk)
            low = u.lower()
            if "quan/detail" in low:
                has_coupon = True
            if "edetail" in low or "item.taobao.com" in low or "detail.tmall.com" in low:
                has_edetail = True
    if act_link and act_link not in seen and not has_coupon:
        seen.add(act_link)
        merged.append({"label": "领券", "url": act_link, "type": "coupon_url", "platform": "taobao"})
    if goods_link and goods_link not in seen and not has_edetail:
        seen.add(goods_link)
        merged.append({"label": "抢购", "url": goods_link, "type": "buy_url", "platform": "taobao"})
    return merged


def _build_pyq_tutorial_text(
    pyq_info: Dict[str, Any],
    links: List[Dict[str, Any]],
    fallback_text: str,
) -> str:
    """用真实社群多轮聊天文案 + 买手补充 + 直达链接拼装清晰教程正文。"""
    parts: List[str] = []
    chat_texts = pyq_info.get("chat_texts") or []
    for seg in chat_texts:
        if seg:
            parts.append(seg)

    tj_remark = str(pyq_info.get("tj_remark") or "").strip()
    joined_chat = "\n".join(parts)
    if tj_remark and tj_remark not in joined_chat:
        parts.append(f"买手补充：{tj_remark}")

    if not parts:
        return fallback_text

    # 附加列表框里的直达领券/抢购链接，确保下游转链与人工核验均有精准动作链接
    existing_text = "\n".join(parts)
    for lk in links:
        u = str(lk.get("url") or "").strip()
        if not u or u in existing_text:
            continue
        lbl = str(lk.get("label") or "").strip()
        if "quan/detail" in u or "领券" in lbl:
            prefix = "领券"
        elif "edetail" in u or "抢购" in lbl or "下单" in lbl:
            prefix = "抢购"
        else:
            prefix = lbl or "直达"
        parts.append(f"{prefix}: {u}")
        existing_text += "\n" + u

    return "\n".join(parts).strip()


class XuandanSource(BaseDealSource):
    site_key = "xuandan"
    source_key = "xuandan"
    troubleshooting = {
        "endpoint": "https://www.xuandan.com/allList.html?type=8|7|11 | /NewHome/pyqInfov3?id={id}",
        "http_403_429": "选单网返回限流：请调大 interval_seconds 或降低 max_details。",
        "empty_or_parse": "选单网未匹配到 #go_{id} 文案块：请检查页面模板是否改版。",
        "timeout_or_conn": "选单网请求超时：列表页较大（~800KB），下轮将自动重试。",
    }

    BASE_URL = "https://www.xuandan.com"
    PYQ_API_URL = f"{BASE_URL}/NewHome/pyqInfov3"

    def _build_page_url(self, type_id: int, is_hidden: Any, page: int) -> str:
        parts = [f"type={type_id}"]
        if is_hidden not in (None, "", 0, False):
            parts.append(f"is_hidden={int(is_hidden)}")
        if page > 1:
            parts.append(f"pageid={page}")
        return f"{self.BASE_URL}/allList.html?{'&'.join(parts)}"

    def _fetch_pyq_material(
        self,
        ctx: FetchContext,
        gid: str,
        referer_url: str,
        timeout: float,
    ) -> Tuple[Optional[Dict[str, Any]], bool, Optional[Dict[str, Any]]]:
        """请求选单网公开社群聊天记录接口，返回 `(parsed_or_None, is_rate_limited, error_dict_or_None)`。"""
        pyq_url = f"{self.PYQ_API_URL}?id={gid}"
        resp = None
        try:
            resp = request_with_retry(
                ctx.session,
                "get",
                pyq_url,
                headers={
                    **DEFAULT_HEADERS,
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "Referer": referer_url,
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=min(15.0, max(8.0, timeout)),
            )
            if resp.status_code != 200:
                rl = is_rate_limit_status(resp.status_code)
                return None, rl, {
                    "item_id": gid,
                    "http_status": resp.status_code,
                    "error_url": pyq_url,
                    "error_type": "RateLimitError" if rl else "PyqHttpError",
                    "error": f"pyqInfov3 HTTP {resp.status_code}",
                }
            body = resp.json()
        except Exception as exc:
            return None, False, {
                "item_id": gid,
                "http_status": getattr(resp, "status_code", None),
                "error_url": pyq_url,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }

        parsed = _parse_pyq_payload(body)
        if parsed is None:
            return None, False, {
                "item_id": gid,
                "http_status": 200,
                "error_url": pyq_url,
                "error_type": "PyqSchemaError",
                "error": "pyqInfov3 返回非字典 JSON",
            }
        return parsed, False, None

    def fetch(self, ctx: FetchContext) -> FetchResult:
        ch = ctx.channel
        params = ch.params or {}
        type_id = int(params.get("type_id") or 8)
        is_hidden = params.get("is_hidden")
        fetch_pyq = bool(params.get("fetch_pyq", True))
        require_pyq = bool(params.get("require_pyq", False))
        max_pages = max(1, int(ch.max_pages or params.get("max_pages") or 10))
        max_details = ctx.effective_max_details if fetch_pyq else 0
        full_sweep = ch.fetch_mode == "full_sweep"
        skip_set = ctx.known_ids

        records: List[Dict[str, Any]] = []
        detail_errors: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        touch_ids: Set[str] = set()
        raw_list_count = 0
        detail_fetched = 0
        pyq_attempted = 0
        consecutive_pyq_errors = 0
        skipped_known = 0
        skipped_no_detail = 0
        pages_crawled = 0
        rate_limited = False
        pyq_circuit_broken = False
        capped_by_max_details = False
        reached_end = False
        last_http_status = None
        primary_url = self._build_page_url(type_id, is_hidden, 1)
        eff_timeout = max(25.0, float(ctx.timeout))
        t0 = time.perf_counter()

        for page in range(1, max_pages + 1):
            page_url = self._build_page_url(type_id, is_hidden, page)
            resp = None
            try:
                resp = request_with_retry(
                    ctx.session,
                    "get",
                    page_url,
                    headers={**DEFAULT_HEADERS, "Referer": primary_url},
                    timeout=eff_timeout,
                )
                last_http_status = resp.status_code
                resp.encoding = "utf-8"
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
                html_text = resp.text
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

            pages_crawled += 1
            go_ids = list(dict.fromkeys(re.findall(r'<div\b[^>]*\bid=["\']go_(\d+)["\']', html_text, re.I)))
            if not go_ids:
                reached_end = pages_crawled > 1
                break

            unseen_on_page = 0
            ctx.prefetch_known_ids(go_ids)
            for gid in go_ids:
                if gid in seen_ids:
                    continue
                seen_ids.add(gid)
                unseen_on_page += 1
                raw_list_count += 1

                if gid in skip_set:
                    if full_sweep:
                        touch_ids.add(gid)
                    skipped_known += 1
                    continue

                if fetch_pyq and (rate_limited or pyq_circuit_broken):
                    continue

                if fetch_pyq and max_details > 0 and pyq_attempted >= max_details:
                    capped_by_max_details = True
                    continue

                div_html = extract_balanced_tag(html_text, "div", rf'\bid=["\']go_{re.escape(gid)}["\']')
                if not div_html:
                    skipped_no_detail += 1
                    continue

                # 从列表卡片外部有限切片提取主图，优先 data-original 避开 GIF16.gif 占位图
                img_url = ""
                marker = f"/Detail.html?id={gid}"
                marker_pos = html_text.find(marker)
                if marker_pos != -1:
                    card_window = html_text[marker_pos : marker_pos + 700]
                    next_pos = card_window.find("/Detail.html?id=", len(marker))
                    if next_pos != -1:
                        card_window = card_window[:next_pos]
                    m_orig = re.search(r'data-original=["\']([^"\']+)["\']', card_window, re.I)
                    if not m_orig:
                        m_orig = re.search(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', card_window, re.I)
                    if m_orig:
                        img_url = _normalize_xuandan_img_url(m_orig.group(1))

                # 去掉内部的 <img ...> 占位，保留清晰纯文案与领券/下单链接
                div_no_img = re.sub(r"<img\b[^>]*>", "", div_html, flags=re.I)
                go_links, inner_imgs, tokens = extract_links_images_and_tokens(
                    div_html, base_url=self.BASE_URL, exclude_hosts=SOURCE_SELF_HOSTS
                )
                go_tutorial_text = html_to_tutorial_text(div_no_img, base_url=self.BASE_URL, keep_images=False).strip()

                # 可选拉取公开社群聊天记录接口（真实多轮买手文案 + 实拍/实付截图/教程图）
                pyq_info: Optional[Dict[str, Any]] = None
                if fetch_pyq:
                    if pyq_attempted > 0:
                        self.sleep_detail_delay(ctx)
                    pyq_attempted += 1
                    pyq_info, pyq_rl, pyq_err = self._fetch_pyq_material(ctx, gid, page_url, eff_timeout)
                    if pyq_rl:
                        rate_limited = True
                        if pyq_err:
                            detail_errors.append(pyq_err)
                        break
                    if pyq_err is not None:
                        detail_errors.append(pyq_err)
                        consecutive_pyq_errors += 1
                        if consecutive_pyq_errors >= _PYQ_MAX_CONSECUTIVE_ERRORS:
                            pyq_circuit_broken = True
                            break
                        if require_pyq:
                            skipped_no_detail += 1
                            continue
                    else:
                        consecutive_pyq_errors = 0
                        detail_fetched += 1

                has_pyq_material = bool(pyq_info and pyq_info.get("has_material"))
                if fetch_pyq and require_pyq and not has_pyq_material:
                    skipped_no_detail += 1
                    continue

                links = _merge_xuandan_links(
                    go_links,
                    (pyq_info or {}).get("act_link") or "",
                    (pyq_info or {}).get("goods_link") or "",
                )
                all_imgs: List[str] = [img_url] if img_url else []
                pyq_imgs = (pyq_info or {}).get("pyq_images") or []
                for im in [*pyq_imgs, *inner_imgs]:
                    im_clean = _normalize_xuandan_img_url(im)
                    if im_clean and im_clean not in all_imgs:
                        all_imgs.append(im_clean)
                if not img_url and all_imgs:
                    img_url = all_imgs[0]

                if has_pyq_material and pyq_info is not None:
                    tutorial_text = _build_pyq_tutorial_text(pyq_info, links, go_tutorial_text)
                else:
                    tutorial_text = go_tutorial_text

                go_title = _extract_xuandan_title(go_tutorial_text, gid)
                goods_name = str((pyq_info or {}).get("goods_name") or "").strip()
                if goods_name and (go_title.startswith("选单网精选商品 #") or len(go_title) < 4):
                    title = goods_name[:120]
                else:
                    title = go_title

                price_val, price_text = extract_first_price(
                    (pyq_info or {}).get("last_price") or "",
                    go_tutorial_text,
                    tutorial_text,
                )
                detail_url = f"{self.BASE_URL}/Detail.html?id={gid}"
                hot_metrics: Dict[str, Any] = {
                    "type_id": type_id,
                    "is_hidden": bool(is_hidden),
                    "has_pyq_material": has_pyq_material,
                    "pyq_image_count": len(pyq_imgs),
                }
                if pyq_info and pyq_info.get("goods_price"):
                    hot_metrics["origin_price_text"] = pyq_info["goods_price"]

                rec = build_deal_record(
                    source_site="xuandan",
                    source_channel=ch.name,
                    source_item_id=gid,
                    source_url=detail_url,
                    source_list_page_url=page_url,
                    source_detail_url=detail_url,
                    title=title,
                    price=price_val,
                    price_text=price_text,
                    image_url=img_url,
                    mall_name="淘宝/天猫",
                    publish_ts=time.time(),
                    explicit_platform="taobao",
                    hot_metrics=hot_metrics,
                    tutorial_text=tutorial_text,
                    tutorial_images=all_imgs,
                    extracted_links=links,
                    extracted_tokens=tokens,
                    raw_payload=div_html,
                    has_full_detail=True,
                )
                if not has_valid_detail_and_tutorial(rec):
                    skipped_no_detail += 1
                    continue
                if full_sweep:
                    touch_ids.add(gid)
                records.append(rec)

            if rate_limited or pyq_circuit_broken:
                break
            if unseen_on_page == 0:
                reached_end = True
                break
            if page < max_pages:
                self.sleep_detail_delay(ctx)

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        is_ok = (
            pages_crawled > 0
            and not (rate_limited and len(records) == 0 and len(touch_ids) == 0)
            and not (pyq_circuit_broken and len(records) == 0 and len(touch_ids) == 0)
        )
        return FetchResult(
            status="ok" if is_ok else "error",
            http_status=last_http_status or 200,
            request_url=primary_url,
            elapsed_ms=elapsed_ms,
            records=records,
            raw_list_count=raw_list_count,
            detail_fetched=detail_fetched if fetch_pyq else len(records),
            skipped_known=skipped_known,
            skipped_no_detail=skipped_no_detail,
            pages_crawled=pages_crawled,
            touch_ids=sorted(touch_ids),
            sweep_completed=bool(
                full_sweep
                and reached_end
                and not rate_limited
                and not pyq_circuit_broken
                and not capped_by_max_details
            ),
            rate_limited=rate_limited,
            detail_errors=detail_errors,
        )
