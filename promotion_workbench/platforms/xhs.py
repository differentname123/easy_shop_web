# -*- coding: utf-8 -*-
"""
小红书（Web 端）公域基础动作实现。
==================================
严格基于网络接口监听（主）与 DOM 状态检测（辅），提供：
1. open_for_login        : 人工扫码登录持久化
2. check_account_status  : 在线态与风控状态巡检
3. search_notes          : 关键词搜索（完整保留 note_id + xsec_token）
4. get_note_detail       : 读取完整图文正文、商业带货提示与评论区
5. post_comment          : 发主评或指定楼层回复（支持 dry_run，不支持图评时 Fail-Closed）
6. verify_comment_visible: 无痕或独立号可见性验存 + 点赞/追问信号回查
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qs, quote, urlencode, urlparse

from ..browser.session import (
    BrowserLockTimeoutError,
    human_pause,
    human_type,
    normalize_user_data_dir,
    open_ephemeral_page,
    open_persistent_page,
)
from .base import (
    AccountStatus,
    CommentItem,
    DetailResult,
    NoteDetail,
    NoteSummary,
    PostCommentResult,
    PublicPlatformActions,
    SearchResult,
    VerifyCommentResult,
    now_bj_iso,
)

XHS_EXPLORE_URL = "https://www.xiaohongshu.com/explore"
XHS_SEARCH_URL = "https://www.xiaohongshu.com/search_result"

_HEX_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_EXPLORE_PATH_RE = re.compile(r"/(?:explore|discovery/item|search_result)/([0-9a-fA-F]{24})")
_COUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([万wW千kK]?)")

_RISK_API_CODES = frozenset({300011, 300012, 300013})
_COMMERCIAL_HINT_KEYWORDS = ("#广告", "#商业合作", "#好物推荐官", "品牌合作", "商单")


# ==============================================================================
# 一、纯函数解析与风控判定工具（无浏览器副作用，支持 100% 离线单测）
# ==============================================================================


def parse_xhs_note_url(url_or_id: str) -> Tuple[str, str, str]:
    """从小红书笔记 URL 或纯 24 位 hex ID 中提取 `(note_id, xsec_token, xsec_source)`。"""
    raw = str(url_or_id or "").strip()
    if not raw:
        return "", "", ""
    if _HEX_ID_RE.fullmatch(raw):
        return raw, "", ""

    parsed = urlparse(raw)
    match = _EXPLORE_PATH_RE.search(parsed.path or "")
    note_id = match.group(1) if match else ""
    qs = parse_qs(parsed.query or "", keep_blank_values=False)
    xsec_token = str((qs.get("xsec_token") or [""])[0]).strip()
    xsec_source = str((qs.get("xsec_source") or [""])[0]).strip()
    return note_id, xsec_token, xsec_source


def build_xhs_note_url(
    note_id: str,
    xsec_token: str = "",
    xsec_source: str = "pc_search",
) -> str:
    """规范构造小红书笔记直达链接，保留关键的 `xsec_token` 查询参数。"""
    clean_id = str(note_id or "").strip()
    if not clean_id:
        return ""
    base = f"{XHS_EXPLORE_URL}/{clean_id}"
    params: Dict[str, str] = {}
    if xsec_token:
        params["xsec_token"] = str(xsec_token)
    if xsec_source:
        params["xsec_source"] = str(xsec_source)
    return f"{base}?{urlencode(params)}" if params else base


def parse_xhs_count(value: Any) -> int:
    """将小红书互动数（如 `'1.2万'`、`'532'`、`120`、`''`）转为整数。"""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip().replace(",", "")
    if not text:
        return 0
    m = _COUNT_RE.search(text)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("万", "w"):
        num *= 10000
    elif unit in ("千", "k"):
        num *= 1000
    return max(0, int(num))


def _map_note_type(raw_type: Any) -> str:
    val = str(raw_type or "").strip().lower()
    if val in ("normal", "image", "图文"):
        return "image"
    if val in ("video", "视频"):
        return "video"
    return "unknown"


def _extract_publish_time_text(card: Dict[str, Any]) -> str:
    for tag in card.get("corner_tag_info") or []:
        if isinstance(tag, dict) and tag.get("type") == "publish_time" and tag.get("text"):
            return str(tag["text"]).strip()
    return ""


def parse_xhs_search_items(payload: Dict[str, Any]) -> List[NoteSummary]:
    """解析 `/api/sns/web/v1/search/notes` JSON 响应中的笔记卡片列表。"""
    data = payload.get("data") if isinstance(payload, dict) else None
    raw_items = (data or {}).get("items") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        return []

    results: List[NoteSummary] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_type = str(item.get("model_type") or "note").strip().lower()
        if model_type and model_type != "note":
            continue
        note_id = str(item.get("id") or "").strip()
        card = item.get("note_card")
        if not note_id or not isinstance(card, dict):
            continue

        xsec_token = str(item.get("xsec_token") or card.get("xsec_token") or "").strip()
        xsec_source = "pc_search"
        user = card.get("user") if isinstance(card.get("user"), dict) else {}
        interact = card.get("interact_info") if isinstance(card.get("interact_info"), dict) else {}
        cover = card.get("cover") if isinstance(card.get("cover"), dict) else {}

        cover_url = str(cover.get("url_default") or cover.get("url_pre") or cover.get("url") or "").strip()
        if not cover_url:
            info_list = cover.get("info_list")
            if isinstance(info_list, list) and info_list and isinstance(info_list[0], dict):
                cover_url = str(info_list[0].get("url") or "").strip()

        results.append(
            NoteSummary(
                platform="xhs",
                note_id=note_id,
                title=str(card.get("display_title") or card.get("title") or "").strip(),
                note_url=build_xhs_note_url(note_id, xsec_token=xsec_token, xsec_source=xsec_source),
                xsec_token=xsec_token,
                xsec_source=xsec_source,
                note_type=_map_note_type(card.get("type")),  # type: ignore[arg-type]
                author_id=str(user.get("user_id") or user.get("id") or "").strip(),
                author_name=str(user.get("nickname") or user.get("nick_name") or "").strip(),
                cover_url=cover_url,
                liked_count=parse_xhs_count(interact.get("liked_count")),
                collected_count=parse_xhs_count(interact.get("collected_count")),
                comment_count=parse_xhs_count(interact.get("comment_count")),
                publish_time_text=_extract_publish_time_text(card),
            )
        )
    return results


def _extract_image_urls(image_list: Any) -> List[str]:
    urls: List[str] = []
    if not isinstance(image_list, list):
        return urls
    for img in image_list:
        if not isinstance(img, dict):
            continue
        url = str(img.get("url_default") or img.get("url_pre") or img.get("url") or "").strip()
        if not url:
            info_list = img.get("info_list")
            if isinstance(info_list, list):
                for entry in info_list:
                    if isinstance(entry, dict) and entry.get("url"):
                        url = str(entry["url"]).strip()
                        if str(entry.get("image_scene") or "").upper() == "WB_DFT":
                            break
        if url and url not in urls:
            urls.append(url)
    return urls


def _extract_tags(tag_list: Any) -> List[str]:
    tags: List[str] = []
    if not isinstance(tag_list, list):
        return tags
    for tag in tag_list:
        if isinstance(tag, dict) and tag.get("name"):
            name = str(tag["name"]).strip()
            if name and name not in tags:
                tags.append(name)
        elif isinstance(tag, str) and tag.strip():
            name = tag.strip()
            if name not in tags:
                tags.append(name)
    return tags


def _detect_commercial_hint(card: Dict[str, Any], desc: str, tags: List[str]) -> bool:
    if any(card.get(k) for k in ("goods_info", "goods_list", "shop_info", "interact_tag", "commercial_info")):
        return True
    combined = f"{desc} {' '.join(tags)}"
    return any(kw in combined for kw in _COMMERCIAL_HINT_KEYWORDS)


def parse_xhs_note_detail(payload: Dict[str, Any], note_url: str = "") -> Optional[NoteDetail]:
    """
    兼容解析 `/api/sns/web/v1/feed` 响应 JSON 或页面 `window.__INITIAL_STATE__` 中的笔记详情。
    """
    if not isinstance(payload, dict):
        return None

    card: Optional[Dict[str, Any]] = None
    item_id = ""
    item_xsec_token = ""

    # 形态 1：/api/sns/web/v1/feed -> {"data": {"items": [{"id": ..., "note_card": ...}]}}
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("items"), list) and data["items"]:
        first = data["items"][0]
        if isinstance(first, dict) and isinstance(first.get("note_card"), dict):
            card = first["note_card"]
            item_id = str(first.get("id") or card.get("note_id") or "").strip()
            item_xsec_token = str(first.get("xsec_token") or card.get("xsec_token") or "").strip()

    # 形态 2：window.__INITIAL_STATE__.note.noteDetailMap
    if card is None:
        note_section = payload.get("note") if isinstance(payload.get("note"), dict) else payload
        detail_map = note_section.get("noteDetailMap") if isinstance(note_section, dict) else None
        if isinstance(detail_map, dict):
            target_id, url_token, _ = parse_xhs_note_url(note_url)
            entry = detail_map.get(target_id) if target_id else None
            if not isinstance(entry, dict):
                for key, val in detail_map.items():
                    if isinstance(val, dict) and isinstance(val.get("note"), dict) and val["note"].get("noteId"):
                        entry = val
                        item_id = str(key)
                        break
            if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
                raw_note = entry["note"]
                item_id = str(raw_note.get("noteId") or item_id or target_id).strip()
                item_xsec_token = str(raw_note.get("xsecToken") or url_token).strip()
                card = {
                    "note_id": item_id,
                    "title": raw_note.get("title") or "",
                    "desc": raw_note.get("desc") or "",
                    "type": raw_note.get("type") or "",
                    "user": raw_note.get("user") or {},
                    "image_list": raw_note.get("imageList") or [],
                    "tag_list": raw_note.get("tagList") or [],
                    "interact_info": raw_note.get("interactInfo") or {},
                    "time": raw_note.get("time") or 0,
                    "ip_location": raw_note.get("ipLocation") or "",
                }

    if not isinstance(card, dict):
        return None

    url_id, url_token, url_source = parse_xhs_note_url(note_url)
    note_id = str(item_id or card.get("note_id") or url_id).strip()
    xsec_token = str(item_xsec_token or url_token).strip()
    if not note_id:
        return None

    user = card.get("user") if isinstance(card.get("user"), dict) else {}
    interact = card.get("interact_info") if isinstance(card.get("interact_info"), dict) else {}
    desc = str(card.get("desc") or "").strip()
    tags = _extract_tags(card.get("tag_list"))

    resolved_url = note_url.strip() if note_url.strip() else build_xhs_note_url(
        note_id, xsec_token=xsec_token, xsec_source=url_source or "pc_search"
    )
    if xsec_token and "xsec_token=" not in resolved_url:
        resolved_url = build_xhs_note_url(note_id, xsec_token=xsec_token, xsec_source=url_source or "pc_search")

    return NoteDetail(
        platform="xhs",
        note_id=note_id,
        note_url=resolved_url,
        xsec_token=xsec_token,
        title=str(card.get("title") or card.get("display_title") or "").strip(),
        desc=desc,
        note_type=_map_note_type(card.get("type")),  # type: ignore[arg-type]
        author_id=str(user.get("user_id") or user.get("userId") or "").strip(),
        author_name=str(user.get("nickname") or user.get("nickName") or "").strip(),
        images=_extract_image_urls(card.get("image_list")),
        tags=tags,
        liked_count=parse_xhs_count(interact.get("liked_count") or interact.get("likedCount")),
        collected_count=parse_xhs_count(interact.get("collected_count") or interact.get("collectedCount")),
        comment_count=parse_xhs_count(interact.get("comment_count") or interact.get("commentCount")),
        share_count=parse_xhs_count(interact.get("share_count") or interact.get("shareCount")),
        publish_time_ms=int(card.get("time") or 0),
        ip_location=str(card.get("ip_location") or "").strip(),
        has_commercial_hint=_detect_commercial_hint(card, desc, tags),
    )


def _parse_single_comment(raw: Dict[str, Any], default_note_id: str, parent_id: str = "") -> Optional[CommentItem]:
    if not isinstance(raw, dict):
        return None
    cid = str(raw.get("id") or raw.get("comment_id") or "").strip()
    if not cid:
        return None
    user_info = raw.get("user_info") if isinstance(raw.get("user_info"), dict) else {}
    target_comment = raw.get("target_comment") if isinstance(raw.get("target_comment"), dict) else {}
    resolved_parent = str(parent_id or target_comment.get("id") or "").strip()

    sub_items: List[CommentItem] = []
    for sub in raw.get("sub_comments") or []:
        parsed_sub = _parse_single_comment(sub, default_note_id=default_note_id, parent_id=cid)
        if parsed_sub is not None:
            sub_items.append(parsed_sub)

    return CommentItem(
        comment_id=cid,
        note_id=str(raw.get("note_id") or default_note_id).strip(),
        content=str(raw.get("content") or "").strip(),
        author_id=str(user_info.get("user_id") or "").strip(),
        author_name=str(user_info.get("nickname") or "").strip(),
        like_count=parse_xhs_count(raw.get("like_count")),
        create_time_ms=int(raw.get("create_time") or 0),
        ip_location=str(raw.get("ip_location") or "").strip(),
        parent_comment_id=resolved_parent,
        sub_comment_count=parse_xhs_count(raw.get("sub_comment_count") or len(sub_items)),
        sub_comments=sub_items,
        status=str(raw.get("status") or ""),
    )


def parse_xhs_comments(payload: Dict[str, Any], note_id: str = "") -> List[CommentItem]:
    """解析 `/api/sns/web/v2/comment/page` 返回的评论列表及楼中楼子评论。"""
    data = payload.get("data") if isinstance(payload, dict) else None
    raw_list = (data or {}).get("comments") if isinstance(data, dict) else None
    if not isinstance(raw_list, list):
        return []
    comments: List[CommentItem] = []
    for item in raw_list:
        parsed = _parse_single_comment(item, default_note_id=note_id)
        if parsed is not None:
            comments.append(parsed)
    return comments


def detect_xhs_risk_or_offline(
    api_events: List[Dict[str, Any]],
    page_url: str,
    has_login_modal: bool = False,
    has_captcha_dom: bool = False,
) -> Tuple[str, str]:
    """
    依据接口返回与页面信号识别小红书风控/掉线状态，返回 `(error_code, reason)`。
    优先判风控，其次判掉线；正常则返回 `("", "")`。
    """
    url_lower = str(page_url or "").lower()
    if "/website-login/captcha" in url_lower or has_captcha_dom:
        return "RISK_CONTROL_BLOCKED", "页面触发小红书安全验证码拦截"

    for ev in api_events:
        status = int(ev.get("status") or 200)
        code = ev.get("code")
        endpoint = str(ev.get("endpoint") or "")
        msg = str(ev.get("msg") or "")
        if status in (461, 471):
            return "RISK_CONTROL_BLOCKED", f"接口返回 HTTP {status} 风控拦截 ({endpoint})"
        if code in _RISK_API_CODES or "安全验证" in msg or "验证码" in msg:
            return "RISK_CONTROL_BLOCKED", f"接口返回风控码 code={code} ({endpoint}: {msg})"

    for ev in api_events:
        code = ev.get("code")
        endpoint = str(ev.get("endpoint") or "")
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        if "user/me" in endpoint and data.get("guest") is True:
            return "ACCOUNT_OFFLINE", "user/me 返回 guest=True（未登录或会话失效）"
        if code in (-100, -101):
            return "ACCOUNT_OFFLINE", f"接口返回未登录状态 code={code} ({endpoint})"

    if has_login_modal:
        return "ACCOUNT_OFFLINE", "页面弹出小红书登录弹窗"

    return "", ""


def match_verified_comment(
    comments: List[CommentItem],
    comment_id: str = "",
    expected_text: str = "",
) -> Optional[CommentItem]:
    """在评论树（主评论 + 楼中楼）中按 comment_id 精确匹配或按去空白后的正文匹配。"""
    target_id = str(comment_id or "").strip()
    norm_expected = re.sub(r"\s+", "", str(expected_text or ""))

    def _walk() -> List[CommentItem]:
        flat: List[CommentItem] = []
        for c in comments:
            flat.append(c)
            flat.extend(c.sub_comments)
        return flat

    all_comments = _walk()
    if target_id:
        for c in all_comments:
            if c.comment_id == target_id:
                return c
    if norm_expected:
        for c in all_comments:
            norm_content = re.sub(r"\s+", "", c.content)
            if norm_expected in norm_content or (len(norm_content) >= 6 and norm_content in norm_expected):
                return c
    return None


# ==============================================================================
# 二、小红书 Web 端浏览器动作实现
# ==============================================================================


def _merge_comments(existing: List[CommentItem], incoming: List[CommentItem]) -> List[CommentItem]:
    by_id: Dict[str, CommentItem] = {c.comment_id: c for c in existing}
    ordered = list(existing)
    for c in incoming:
        if c.comment_id in by_id:
            prev = by_id[c.comment_id]
            if len(c.sub_comments) > len(prev.sub_comments):
                prev.sub_comments = c.sub_comments
            prev.like_count = max(prev.like_count, c.like_count)
        else:
            by_id[c.comment_id] = c
            ordered.append(c)
    return ordered


class XhsActions(PublicPlatformActions):
    """小红书 Web 端 6 大原子动作实现。"""

    platform_code = "xhs"

    def _attach_network_tracker(self, page: Any) -> Dict[str, Any]:
        tracker: Dict[str, Any] = {
            "user_me": None,
            "search_payloads": [],
            "feed_payloads": [],
            "comment_payloads": [],
            "post_comment_payloads": [],
            "api_events": [],
        }

        def _on_response(resp: Any) -> None:
            try:
                req = getattr(resp, "request", None)
                if req is not None and str(getattr(req, "method", "") or "").upper() == "OPTIONS":
                    return
            except Exception:
                pass
            url = str(getattr(resp, "url", "") or "")
            status = int(getattr(resp, "status", 200) or 200)
            is_api = "/api/sns/web/" in url
            if not is_api and status not in (461, 471):
                return

            endpoint = urlparse(url).path or url.split("?")[0]
            body: Optional[Dict[str, Any]] = None
            if is_api:
                try:
                    raw = resp.json()
                    if isinstance(raw, dict):
                        body = raw
                except Exception:
                    body = None

            event = {
                "endpoint": endpoint,
                "status": status,
                "code": body.get("code") if isinstance(body, dict) else None,
                "msg": body.get("msg") if isinstance(body, dict) else "",
                "body": body or {},
            }
            tracker["api_events"].append(event)

            if not isinstance(body, dict):
                return
            if "/user/me" in endpoint:
                tracker["user_me"] = body
            elif "/search/notes" in endpoint:
                tracker["search_payloads"].append(body)
            elif "/feed" in endpoint:
                tracker["feed_payloads"].append(body)
            elif "/comment/page" in endpoint or "/comment/sub/page" in endpoint:
                tracker["comment_payloads"].append(body)
            elif "/comment/post" in endpoint:
                tracker["post_comment_payloads"].append(body)

        page.on("response", _on_response)
        return tracker

    @staticmethod
    def _inspect_dom_flags(page: Any) -> Tuple[bool, bool]:
        """检测页面是否存在明显的登录遮罩弹窗或验证码容器。"""
        try:
            flags = page.evaluate(
                """() => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const s = window.getComputedStyle(el);
                        if (!s || s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') <= 0) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 10 && r.height > 10;
                    };
                    const loginSelectors = ['.login-container', '.login-modal', '[class*="login-box"]'];
                    const captchaSelectors = ['.captcha-container', '[class*="captcha"]', '#red-captcha'];
                    const hasLogin = loginSelectors.some(sel => Array.from(document.querySelectorAll(sel)).some(isVis));
                    const hasCaptcha = captchaSelectors.some(sel => Array.from(document.querySelectorAll(sel)).some(isVis));
                    return { hasLogin, hasCaptcha };
                }"""
            )
            return bool(flags.get("hasLogin")), bool(flags.get("hasCaptcha"))
        except Exception:
            return False, False

    def _parse_user_me(self, tracker: Dict[str, Any]) -> Tuple[bool, str, str]:
        payload = tracker.get("user_me")
        if not isinstance(payload, dict):
            return False, "", ""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if data.get("guest") is True:
            return False, "", ""
        uid = str(data.get("user_id") or "").strip()
        nickname = str(data.get("nickname") or "").strip()
        if uid and payload.get("success") is not False and payload.get("code") in (0, None):
            return True, uid, nickname
        return False, "", ""

    def _wait_user_me_online(self, page: Any, tracker: Dict[str, Any], wait_sec: float = 18.0) -> Tuple[bool, str, str]:
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            online, uid, nickname = self._parse_user_me(tracker)
            if online:
                return True, uid, nickname
            # 详情页直达 SSR 时可能不重发 user/me，但评论接口 data.user_id 会返回当前登录用户 ID
            for cp in tracker.get("comment_payloads") or []:
                cdata = cp.get("data") if isinstance(cp, dict) and isinstance(cp.get("data"), dict) else {}
                cuid = str(cdata.get("user_id") or "").strip()
                if cuid and cp.get("code") in (0, None):
                    has_login, _ = self._inspect_dom_flags(page)
                    if not has_login:
                        return True, cuid, ""
            # 若已收到明确的 guest=True 或 code=-100/-101 响应且未处于扫码等待，提前结束
            payload = tracker.get("user_me")
            if isinstance(payload, dict):
                data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                if data.get("guest") is True or payload.get("code") in (-100, -101):
                    return False, "", ""
            page.wait_for_timeout(250)
        return self._parse_user_me(tracker)

    @staticmethod
    def _collect_page_toasts(page: Any) -> str:
        """采集页面可见的报错/频控/敏感词 Toast 提示文本，辅助观测者提前感知风险。"""
        try:
            texts = page.evaluate(
                """() => {
                    const sels = ['.reds-toast', '[class*="toast"]', '[class*="Toast"]', '.error-msg', '[class*="risk"]'];
                    const out = [];
                    for (const sel of sels) {
                        for (const el of document.querySelectorAll(sel)) {
                            const s = window.getComputedStyle(el);
                            if (!s || s.display === 'none' || s.visibility === 'hidden') continue;
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) continue;
                            const t = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                            if (t && t.length <= 120 && !out.includes(t)) out.push(t);
                        }
                    }
                    return out.slice(0, 4);
                }"""
            )
            return " | ".join(str(x) for x in (texts or []) if x)
        except Exception:
            return ""

    def _check_risk_or_offline(self, page: Any, tracker: Dict[str, Any]) -> Tuple[str, str]:
        has_login, has_captcha = self._inspect_dom_flags(page)
        return detect_xhs_risk_or_offline(
            tracker.get("api_events") or [],
            page_url=str(getattr(page, "url", "") or ""),
            has_login_modal=has_login,
            has_captcha_dom=has_captcha,
        )

    def _read_initial_state(self, page: Any) -> Dict[str, Any]:
        try:
            raw = page.evaluate(
                """() => {
                    if (!window.__INITIAL_STATE__) return null;
                    try {
                        return JSON.parse(JSON.stringify(window.__INITIAL_STATE__));
                    } catch (e) {
                        return null;
                    }
                }"""
            )
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def open_for_login(
        self,
        user_data_dir: Union[str, Path],
        timeout_sec: float = 180.0,
    ) -> AccountStatus:
        try:
            resolved_dir = normalize_user_data_dir(user_data_dir)
        except ValueError as exc:
            return AccountStatus(
                platform=self.platform_code,
                user_data_dir=str(user_data_dir or ""),
                online=False,
                error_code="INVALID_ARGUMENT",
                message=str(exc),
            )
        try:
            with open_persistent_page(resolved_dir, headless=False) as (_ctx, page):
                tracker = self._attach_network_tracker(page)
                page.goto(XHS_EXPLORE_URL, wait_until="domcontentloaded", timeout=30000)

                deadline = time.monotonic() + max(10.0, float(timeout_sec or 180.0))
                while time.monotonic() < deadline:
                    online, uid, nickname = self._parse_user_me(tracker)
                    if online:
                        page.wait_for_timeout(1500)
                        return AccountStatus(
                            platform=self.platform_code,
                            user_data_dir=str(resolved_dir),
                            online=True,
                            user_id=uid,
                            nickname=nickname,
                            message="账号已登录并持久化浏览器凭证",
                        )
                    page.wait_for_timeout(500)

                err_code, reason = self._check_risk_or_offline(page, tracker)
                return AccountStatus(
                    platform=self.platform_code,
                    user_data_dir=str(resolved_dir),
                    online=False,
                    error_code=err_code or "LOGIN_TIMEOUT",
                    is_risk_blocked=(err_code == "RISK_CONTROL_BLOCKED"),
                    message=reason or f"等待扫码登录超时（{timeout_sec:.0f}s）",
                )
        except BrowserLockTimeoutError as exc:
            return AccountStatus(
                platform=self.platform_code,
                user_data_dir=str(resolved_dir),
                online=False,
                error_code="LOCK_TIMEOUT",
                message=str(exc),
            )
        except Exception as exc:
            return AccountStatus(
                platform=self.platform_code,
                user_data_dir=str(resolved_dir),
                online=False,
                error_code="BROWSER_ERROR",
                message=str(exc),
            )

    def check_account_status(
        self,
        user_data_dir: Union[str, Path],
        headless: bool = True,
    ) -> AccountStatus:
        try:
            resolved_dir = normalize_user_data_dir(user_data_dir)
        except ValueError as exc:
            return AccountStatus(
                platform=self.platform_code,
                user_data_dir=str(user_data_dir or ""),
                online=False,
                error_code="INVALID_ARGUMENT",
                message=str(exc),
            )
        try:
            with open_persistent_page(resolved_dir, headless=headless) as (_ctx, page):
                tracker = self._attach_network_tracker(page)
                page.goto(XHS_EXPLORE_URL, wait_until="domcontentloaded", timeout=30000)
                online, uid, nickname = self._wait_user_me_online(page, tracker, wait_sec=10.0)
                err_code, reason = self._check_risk_or_offline(page, tracker)

                if err_code == "RISK_CONTROL_BLOCKED":
                    return AccountStatus(
                        platform=self.platform_code,
                        user_data_dir=str(resolved_dir),
                        online=False,
                        error_code="RISK_CONTROL_BLOCKED",
                        is_risk_blocked=True,
                        message=reason,
                    )
                if online:
                    return AccountStatus(
                        platform=self.platform_code,
                        user_data_dir=str(resolved_dir),
                        online=True,
                        user_id=uid,
                        nickname=nickname,
                        message="账号在线状态正常",
                    )
                return AccountStatus(
                    platform=self.platform_code,
                    user_data_dir=str(resolved_dir),
                    online=False,
                    error_code=err_code or "ACCOUNT_OFFLINE",
                    message=reason or "未检测到有效登录凭证，请先执行 open_for_login 扫码登录",
                )
        except BrowserLockTimeoutError as exc:
            return AccountStatus(
                platform=self.platform_code,
                user_data_dir=str(resolved_dir),
                online=False,
                error_code="LOCK_TIMEOUT",
                message=str(exc),
            )
        except Exception as exc:
            return AccountStatus(
                platform=self.platform_code,
                user_data_dir=str(resolved_dir),
                online=False,
                error_code="BROWSER_ERROR",
                message=str(exc),
            )

    def _apply_search_filters(self, page: Any, tracker: Dict[str, Any], sort: str, note_type: str) -> None:
        """按排序（最新/最热）和类型（图文/视频）点击页面筛选标签，触发重新拉取搜索接口。"""
        sort_map = {
            "latest": "最新",
            "time_descending": "最新",
            "hot": "最多点赞",
            "popularity_descending": "最多点赞",
        }
        type_map = {
            "image": "图文",
            "normal": "图文",
            "video": "视频",
        }
        target_labels: List[str] = []
        if sort in sort_map:
            target_labels.append(sort_map[sort])
        if note_type in type_map:
            target_labels.append(type_map[note_type])

        if not target_labels:
            return

        # 打开筛选面板（如页面折叠在“筛选”按钮内）
        filter_btn = page.locator("div.filter, button:has-text('筛选'), span:has-text('筛选')").first
        try:
            if filter_btn.count() > 0 and filter_btn.is_visible():
                filter_btn.hover()
                page.wait_for_timeout(300)
        except Exception:
            pass

        for label in target_labels:
            candidates = [label]
            if label == "最多点赞":
                candidates.extend(["最热", "热度"])
            clicked = False
            for cand in candidates:
                loc = page.locator(f"text={cand}").first
                try:
                    if loc.count() > 0 and loc.is_visible():
                        before_count = len(tracker["search_payloads"])
                        loc.click()
                        clicked = True
                        # 等待新搜索响应回来
                        deadline = time.monotonic() + 6.0
                        while time.monotonic() < deadline:
                            if len(tracker["search_payloads"]) > before_count:
                                break
                            page.wait_for_timeout(200)
                        break
                except Exception:
                    continue
            if clicked:
                human_pause(0.4, 0.8)

    def _dom_fallback_search_items(self, page: Any) -> List[NoteSummary]:
        """当首屏为 SSR 且未捕获 XHR 时，从 DOM 卡片提取基础帖子摘要（优先保留含 xsec_token 的 href）。"""
        try:
            raw_cards = page.evaluate(
                """() => {
                    const out = [];
                    for (const card of document.querySelectorAll('section.note-item')) {
                        const tokLink = card.querySelector('a[href*="xsec_token"]');
                        const anyLink = tokLink || card.querySelector('a.cover, a.title, a[href*="/explore/"], a[href*="/search_result/"]');
                        const href = anyLink ? (anyLink.getAttribute('href') || '') : '';
                        const titleEl = card.querySelector('.title, .footer .title span');
                        const authorEl = card.querySelector('.author .name');
                        const likeEl = card.querySelector('.like-wrapper .count');
                        const imgEl = card.querySelector('img');
                        out.push({
                            href,
                            title: titleEl ? titleEl.innerText.trim() : '',
                            author: authorEl ? authorEl.innerText.trim() : '',
                            likes: likeEl ? likeEl.innerText.trim() : '',
                            cover: imgEl ? (imgEl.getAttribute('src') || '') : ''
                        });
                    }
                    return out;
                }"""
            )
        except Exception:
            return []

        items: List[NoteSummary] = []
        seen: set[str] = set()
        for row in raw_cards or []:
            href = str(row.get("href") or "")
            nid, token, src = parse_xhs_note_url(href)
            if not nid or nid in seen:
                continue
            seen.add(nid)
            canonical_url = build_xhs_note_url(nid, xsec_token=token, xsec_source=src or "pc_search")
            items.append(
                NoteSummary(
                    platform="xhs",
                    note_id=nid,
                    title=str(row.get("title") or ""),
                    note_url=canonical_url,
                    xsec_token=token,
                    xsec_source=src or "pc_search",
                    author_name=str(row.get("author") or ""),
                    cover_url=str(row.get("cover") or ""),
                    liked_count=parse_xhs_count(row.get("likes")),
                )
            )
        return items

    def _dom_extract_note_detail(self, page: Any, target_url: str) -> Optional[NoteDetail]:
        """直接从小红书详情页 SSR DOM 提取完整正文、图片、作者、标签与互动数。"""
        url_id, url_token, _ = parse_xhs_note_url(target_url)
        if not url_id:
            return None
        try:
            raw = page.evaluate(
                """() => {
                    const pick = (sel) => {
                        const el = document.querySelector(sel);
                        return el ? (el.innerText || '').trim() : '';
                    };
                    const title = pick('#detail-title, .note-content .title');
                    const desc = pick('#detail-desc, .note-content .desc');
                    const author = pick('.author-wrapper .username, .info .username');
                    const authorHref = (() => {
                        const a = document.querySelector('.author-wrapper a[href*="/user/profile/"]');
                        return a ? (a.getAttribute('href') || '') : '';
                    })();
                    const likes = pick('.engage-bar-style .like-wrapper .count, .like-wrapper .count');
                    const collects = pick('.engage-bar-style .collect-wrapper .count, .collect-wrapper .count');
                    const commentsText = pick('.engage-bar-style .chat-wrapper .count, .comments-container .total, .total');
                    const imgs = [];
                    for (const img of document.querySelectorAll('.swiper-slide img, .note-slider-img, .media-container img')) {
                        const src = img.getAttribute('src') || '';
                        if (src && !imgs.includes(src)) imgs.push(src);
                    }
                    const tags = [];
                    for (const a of document.querySelectorAll('a#hash-tag, a.tag')) {
                        const t = (a.innerText || '').trim().replace(/^#/, '');
                        if (t && !tags.includes(t)) tags.push(t);
                    }
                    const hasVideo = Boolean(document.querySelector('video, .player-container, [class*="xgplayer"]'));
                    const hasGoods = Boolean(document.querySelector('.goods-card, [class*="goods-card"], [class*="commodity"]'));
                    return { title, desc, author, authorHref, likes, collects, commentsText, imgs, tags, hasVideo, hasGoods };
                }"""
            )
        except Exception:
            return None

        if not isinstance(raw, dict):
            return None
        title = str(raw.get("title") or "").strip()
        desc = str(raw.get("desc") or "").strip()
        imgs = [str(u) for u in (raw.get("imgs") or []) if str(u).strip()]
        if not title and not desc and not imgs:
            return None

        author_id = ""
        m_uid = re.search(r"/user/profile/([0-9a-zA-Z]+)", str(raw.get("authorHref") or ""))
        if m_uid:
            author_id = m_uid.group(1)

        tags = [str(t).strip() for t in (raw.get("tags") or []) if str(t).strip()]
        has_commercial = bool(raw.get("hasGoods")) or any(kw in f"{title} {desc}" for kw in _COMMERCIAL_HINT_KEYWORDS)

        return NoteDetail(
            platform="xhs",
            note_id=url_id,
            note_url=target_url,
            xsec_token=url_token,
            title=title,
            desc=desc,
            note_type="video" if raw.get("hasVideo") else ("image" if imgs else "unknown"),
            author_id=author_id,
            author_name=str(raw.get("author") or "").strip(),
            images=imgs,
            tags=tags,
            liked_count=parse_xhs_count(raw.get("likes")),
            collected_count=parse_xhs_count(raw.get("collects")),
            comment_count=parse_xhs_count(raw.get("commentsText")),
            has_commercial_hint=has_commercial,
        )

    def search_notes(
        self,
        keyword: str,
        user_data_dir: Union[str, Path],
        limit: int = 10,
        sort: str = "general",
        note_type: str = "all",
        headless: bool = True,
    ) -> SearchResult:
        kw = str(keyword or "").strip()
        if not kw:
            return SearchResult(ok=False, platform=self.platform_code, keyword=kw, error_code="INVALID_ARGUMENT", message="搜索关键字不能为空")
        max_limit = max(1, min(100, int(limit or 10)))
        try:
            resolved_dir = normalize_user_data_dir(user_data_dir)
        except ValueError as exc:
            return SearchResult(ok=False, platform=self.platform_code, keyword=kw, error_code="INVALID_ARGUMENT", message=str(exc))

        try:
            with open_persistent_page(resolved_dir, headless=headless) as (_ctx, page):
                tracker = self._attach_network_tracker(page)
                target_url = f"{XHS_SEARCH_URL}?keyword={quote(kw)}&source=web_search_result_notes"
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

                deadline = time.monotonic() + 18.0
                while time.monotonic() < deadline:
                    if tracker["search_payloads"]:
                        break
                    err_code, _ = self._check_risk_or_offline(page, tracker)
                    if err_code:
                        break
                    page.wait_for_timeout(250)

                err_code, reason = self._check_risk_or_offline(page, tracker)
                if err_code:
                    return SearchResult(
                        ok=False,
                        platform=self.platform_code,
                        keyword=kw,
                        error_code=err_code,
                        message=reason,
                        is_offline=(err_code == "ACCOUNT_OFFLINE"),
                        is_risk_blocked=(err_code == "RISK_CONTROL_BLOCKED"),
                    )

                if sort not in ("", "general") or note_type not in ("", "all"):
                    prev_len = len(tracker["search_payloads"])
                    self._apply_search_filters(page, tracker, sort=sort, note_type=note_type)
                    # 若触发了筛选请求，只保留筛选后的新批次结果
                    if len(tracker["search_payloads"]) > prev_len:
                        tracker["search_payloads"] = tracker["search_payloads"][prev_len:]

                collected: List[NoteSummary] = []
                seen_ids: set[str] = set()

                def _drain_payloads() -> bool:
                    has_more = True
                    for pl in tracker["search_payloads"]:
                        data = pl.get("data") if isinstance(pl.get("data"), dict) else {}
                        if data.get("has_more") is False:
                            has_more = False
                        for item in parse_xhs_search_items(pl):
                            if item.note_id not in seen_ids:
                                seen_ids.add(item.note_id)
                                collected.append(item)
                    return has_more

                has_more = _drain_payloads()
                no_new_rounds = 0
                for _ in range(8):
                    if len(collected) >= max_limit or not has_more:
                        break
                    before = len(collected)
                    before_payloads = len(tracker["search_payloads"])
                    page.mouse.wheel(0, 1400)
                    human_pause(0.9, 1.6)
                    wait_end = time.monotonic() + 4.0
                    while time.monotonic() < wait_end and len(tracker["search_payloads"]) == before_payloads:
                        page.wait_for_timeout(200)
                    err_code, reason = self._check_risk_or_offline(page, tracker)
                    if err_code:
                        break
                    has_more = _drain_payloads()
                    if len(collected) == before:
                        no_new_rounds += 1
                        if no_new_rounds >= 2:
                            break
                    else:
                        no_new_rounds = 0

                if not collected:
                    collected = self._dom_fallback_search_items(page)

                if not collected:
                    err_code, reason = self._check_risk_or_offline(page, tracker)
                    if err_code:
                        return SearchResult(
                            ok=False,
                            platform=self.platform_code,
                            keyword=kw,
                            error_code=err_code,
                            message=reason,
                            is_offline=(err_code == "ACCOUNT_OFFLINE"),
                            is_risk_blocked=(err_code == "RISK_CONTROL_BLOCKED"),
                        )

                return SearchResult(
                    ok=True,
                    platform=self.platform_code,
                    keyword=kw,
                    items=collected[:max_limit],
                    message=f"共获取 {min(len(collected), max_limit)} 条结果",
                )
        except BrowserLockTimeoutError as exc:
            return SearchResult(ok=False, platform=self.platform_code, keyword=kw, error_code="LOCK_TIMEOUT", message=str(exc))
        except Exception as exc:
            return SearchResult(ok=False, platform=self.platform_code, keyword=kw, error_code="BROWSER_ERROR", message=str(exc))

    def _collect_comments_on_page(
        self,
        page: Any,
        tracker: Dict[str, Any],
        note_id: str,
        max_comments: int,
    ) -> List[CommentItem]:
        comments: List[CommentItem] = []
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not tracker["comment_payloads"]:
            page.wait_for_timeout(250)

        def _drain() -> bool:
            nonlocal comments
            has_more = True
            for pl in tracker["comment_payloads"]:
                data = pl.get("data") if isinstance(pl.get("data"), dict) else {}
                if data.get("has_more") is False:
                    has_more = False
                comments = _merge_comments(comments, parse_xhs_comments(pl, note_id=note_id))
            return has_more

        has_more = _drain()
        no_new_rounds = 0
        for _ in range(10):
            if len(comments) >= max_comments or not has_more:
                break
            before = len(comments)
            before_pl = len(tracker["comment_payloads"])
            try:
                page.evaluate(
                    """() => {
                        const scroller = document.querySelector('.note-scroller, .comments-container, .interaction-container');
                        if (scroller) { scroller.scrollTop += 900; } else { window.scrollBy(0, 900); }
                    }"""
                )
            except Exception:
                page.mouse.wheel(0, 900)
            human_pause(0.8, 1.4)
            wait_end = time.monotonic() + 3.5
            while time.monotonic() < wait_end and len(tracker["comment_payloads"]) == before_pl:
                page.wait_for_timeout(200)
            has_more = _drain()
            if len(comments) == before:
                no_new_rounds += 1
                if no_new_rounds >= 2:
                    break
            else:
                no_new_rounds = 0

        return comments[:max_comments]

    def get_note_detail(
        self,
        note_url: str,
        user_data_dir: Union[str, Path],
        fetch_comments: bool = True,
        max_comments: int = 20,
        headless: bool = True,
    ) -> DetailResult:
        raw_url = str(note_url or "").strip()
        note_id, xsec_token, _ = parse_xhs_note_url(raw_url)
        if not note_id:
            return DetailResult(ok=False, platform=self.platform_code, note_url=raw_url, error_code="INVALID_URL", message="无法从入参解析出有效的小红书 24 位 note_id")

        target_url = raw_url if raw_url.startswith("http") else build_xhs_note_url(note_id, xsec_token=xsec_token)
        try:
            resolved_dir = normalize_user_data_dir(user_data_dir)
        except ValueError as exc:
            return DetailResult(ok=False, platform=self.platform_code, note_url=target_url, error_code="INVALID_ARGUMENT", message=str(exc))

        try:
            with open_persistent_page(resolved_dir, headless=headless) as (_ctx, page):
                tracker = self._attach_network_tracker(page)
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

                detail: Optional[NoteDetail] = None
                deadline = time.monotonic() + 14.0
                while time.monotonic() < deadline:
                    if tracker["feed_payloads"]:
                        detail = parse_xhs_note_detail(tracker["feed_payloads"][-1], note_url=target_url)
                        if detail is not None:
                            break
                    state = self._read_initial_state(page)
                    if state:
                        detail = parse_xhs_note_detail(state, note_url=target_url)
                        if detail is not None:
                            break
                    err_code, _ = self._check_risk_or_offline(page, tracker)
                    if err_code:
                        break
                    # 小红书 /explore/<id>?xsec_token=... 首屏常以 SSR HTML 直出（不发 /feed，__INITIAL_STATE__ 亦可能为空）
                    dom_detail = self._dom_extract_note_detail(page, target_url=target_url)
                    if dom_detail is not None:
                        detail = dom_detail
                        break
                    page.wait_for_timeout(250)

                err_code, reason = self._check_risk_or_offline(page, tracker)
                if detail is None and err_code:
                    toast = self._collect_page_toasts(page)
                    full_reason = f"{reason} | Toast: {toast}" if toast else reason
                    return DetailResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        error_code=err_code,
                        message=full_reason,
                        is_offline=(err_code == "ACCOUNT_OFFLINE"),
                        is_risk_blocked=(err_code == "RISK_CONTROL_BLOCKED"),
                    )

                if detail is None:
                    toast = self._collect_page_toasts(page)
                    return DetailResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        error_code="NOTE_NOT_FOUND",
                        message=f"未能解析到笔记详情（可能已删除、无 xsec_token 或被限流）{f' | Toast: {toast}' if toast else ''}",
                    )

                if fetch_comments and max_comments > 0:
                    detail.comments = self._collect_comments_on_page(
                        page, tracker, note_id=detail.note_id, max_comments=max(1, int(max_comments))
                    )

                return DetailResult(
                    ok=True,
                    platform=self.platform_code,
                    note_url=detail.note_url,
                    detail=detail,
                    message="获取笔记详情成功",
                )
        except BrowserLockTimeoutError as exc:
            return DetailResult(ok=False, platform=self.platform_code, note_url=target_url, error_code="LOCK_TIMEOUT", message=str(exc))
        except Exception as exc:
            return DetailResult(ok=False, platform=self.platform_code, note_url=target_url, error_code="BROWSER_ERROR", message=str(exc))

    def _activate_comment_input(self, page: Any) -> Any:
        """展开并定位小红书 Web 端评论可编辑框。"""
        triggers = [
            ".engage-bar-style .content-edit",
            ".input-box .content-edit",
            "span:has-text('说点什么')",
            "div:has-text('说点什么')",
        ]
        for sel in triggers:
            loc = page.locator(sel).first
            try:
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    page.wait_for_timeout(300)
                    break
            except Exception:
                continue

        editors = [
            "#content-textarea",
            "p#content-textarea",
            ".comment-input [contenteditable='true']",
            "[contenteditable='true']",
        ]
        for sel in editors:
            loc = page.locator(sel).first
            try:
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception:
                continue
        return None

    def _click_reply_button(self, page: Any, reply_to_comment_id: str) -> bool:
        """查找目标评论节点并点击其回复按钮；未找到时返回 False（绝不降级为主评论）。"""
        for _ in range(8):
            target = page.locator(f"#comment-{reply_to_comment_id}, [data-id='{reply_to_comment_id}']").first
            try:
                if target.count() > 0:
                    target.scroll_into_view_if_needed()
                    page.wait_for_timeout(300)
                    reply_btn = target.locator(".reply.icon-container, .reply, span:has-text('回复'), button:has-text('回复')").first
                    if reply_btn.count() > 0 and reply_btn.is_visible():
                        reply_btn.click()
                        page.wait_for_timeout(300)
                        return True
            except Exception:
                pass
            try:
                page.evaluate(
                    """() => {
                        const scroller = document.querySelector('.note-scroller, .comments-container, .interaction-container');
                        if (scroller) { scroller.scrollTop += 700; } else { window.scrollBy(0, 700); }
                    }"""
                )
            except Exception:
                page.mouse.wheel(0, 700)
            page.wait_for_timeout(600)
        return False

    def post_comment(
        self,
        note_url: str,
        content: str,
        user_data_dir: Union[str, Path],
        reply_to_comment_id: str = "",
        image_paths: Optional[List[str]] = None,
        dry_run: bool = False,
        headless: bool = False,
    ) -> PostCommentResult:
        raw_url = str(note_url or "").strip()
        note_id, xsec_token, _ = parse_xhs_note_url(raw_url)
        clean_text = str(content or "").strip()
        if not note_id:
            return PostCommentResult(ok=False, platform=self.platform_code, note_url=raw_url, error_code="INVALID_URL", message="无法解析有效的小红书 note_id")
        if not clean_text:
            return PostCommentResult(ok=False, platform=self.platform_code, note_url=raw_url, note_id=note_id, error_code="EMPTY_CONTENT", message="评论正文不能为空")

        normalized_images: List[str] = []
        for p in image_paths or []:
            path_obj = Path(str(p))
            if not path_obj.is_file():
                return PostCommentResult(
                    ok=False,
                    platform=self.platform_code,
                    note_url=raw_url,
                    note_id=note_id,
                    error_code="IMAGE_FILE_NOT_FOUND",
                    message=f"待上传评论图片不存在: {p}",
                )
            normalized_images.append(str(path_obj.resolve()))

        target_url = raw_url if raw_url.startswith("http") else build_xhs_note_url(note_id, xsec_token=xsec_token)
        try:
            resolved_dir = normalize_user_data_dir(user_data_dir)
        except ValueError as exc:
            return PostCommentResult(ok=False, platform=self.platform_code, note_url=target_url, note_id=note_id, error_code="INVALID_ARGUMENT", message=str(exc))

        try:
            with open_persistent_page(resolved_dir, headless=headless) as (_ctx, page):
                tracker = self._attach_network_tracker(page)
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

                # 先确认账号在线且未触发风控
                online, _uid, _nick = self._wait_user_me_online(page, tracker, wait_sec=8.0)
                err_code, reason = self._check_risk_or_offline(page, tracker)
                if err_code == "RISK_CONTROL_BLOCKED":
                    return PostCommentResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        note_id=note_id,
                        dry_run=dry_run,
                        error_code=err_code,
                        message=reason,
                        is_risk_blocked=True,
                    )
                if not online or err_code == "ACCOUNT_OFFLINE":
                    return PostCommentResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        note_id=note_id,
                        dry_run=dry_run,
                        error_code="ACCOUNT_OFFLINE",
                        message=reason or f"发评账号目录 ({resolved_dir}) 未登录或已掉线，请先扫码登录",
                        is_offline=True,
                    )

                if reply_to_comment_id:
                    found_reply = self._click_reply_button(page, reply_to_comment_id)
                    if not found_reply:
                        return PostCommentResult(
                            ok=False,
                            platform=self.platform_code,
                            note_url=target_url,
                            note_id=note_id,
                            reply_to_comment_id=reply_to_comment_id,
                            dry_run=dry_run,
                            error_code="REPLY_TARGET_NOT_FOUND",
                            message=f"未在评论区找到目标评论 {reply_to_comment_id}，为防止错发主评已中止",
                        )

                editor = self._activate_comment_input(page)
                if editor is None:
                    return PostCommentResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        note_id=note_id,
                        reply_to_comment_id=reply_to_comment_id,
                        dry_run=dry_run,
                        error_code="COMMENT_INPUT_NOT_FOUND",
                        message="未能定位小红书评论输入框（可能该笔记已关闭评论或页面结构变更）",
                    )

                if normalized_images:
                    file_input = page.locator(".comment-input input[type='file'], .input-box input[type='file']").first
                    if file_input.count() == 0:
                        return PostCommentResult(
                            ok=False,
                            platform=self.platform_code,
                            note_url=target_url,
                            note_id=note_id,
                            reply_to_comment_id=reply_to_comment_id,
                            dry_run=dry_run,
                            error_code="IMAGE_COMMENT_NOT_SUPPORTED",
                            message="当前小红书 Web 端评论输入框未提供图片上传入口，已严格拒绝发送（不会静默丢弃图片）",
                        )
                    file_input.set_input_files(normalized_images)
                    human_pause(0.8, 1.5)

                if dry_run:
                    return PostCommentResult(
                        ok=True,
                        platform=self.platform_code,
                        note_url=target_url,
                        note_id=note_id,
                        content=clean_text,
                        reply_to_comment_id=reply_to_comment_id,
                        dry_run=True,
                        message="dry_run 预检通过：账号在线、未触发风控且评论输入框已就绪（未真实发送）",
                    )

                human_pause(0.5, 1.0)
                human_type(page, editor, clean_text)
                human_pause(0.4, 0.9)

                submit_btn = page.locator("button.btn.submit, button.submit, button:has-text('发送')").first
                if submit_btn.count() == 0 or not submit_btn.is_visible():
                    return PostCommentResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        note_id=note_id,
                        content=clean_text,
                        reply_to_comment_id=reply_to_comment_id,
                        error_code="SUBMIT_BUTTON_NOT_FOUND",
                        message="未能找到评论发送按钮",
                    )

                before_posts = len(tracker["post_comment_payloads"])
                submit_btn.click()

                deadline = time.monotonic() + 12.0
                while time.monotonic() < deadline and len(tracker["post_comment_payloads"]) == before_posts:
                    err_code, reason = self._check_risk_or_offline(page, tracker)
                    if err_code:
                        toast = self._collect_page_toasts(page)
                        return PostCommentResult(
                            ok=False,
                            platform=self.platform_code,
                            note_url=target_url,
                            note_id=note_id,
                            content=clean_text,
                            reply_to_comment_id=reply_to_comment_id,
                            error_code=err_code,
                            message=f"{reason} | Toast: {toast}" if toast else reason,
                            is_offline=(err_code == "ACCOUNT_OFFLINE"),
                            is_risk_blocked=(err_code == "RISK_CONTROL_BLOCKED"),
                        )
                    page.wait_for_timeout(250)

                if len(tracker["post_comment_payloads"]) == before_posts:
                    toast = self._collect_page_toasts(page)
                    return PostCommentResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        note_id=note_id,
                        content=clean_text,
                        reply_to_comment_id=reply_to_comment_id,
                        error_code="COMMENT_RESPONSE_TIMEOUT",
                        message=f"已点击发送，但 12s 内未捕获到服务端 /comment/post 响应{f' | Toast: {toast}' if toast else ''}",
                    )

                resp_body = tracker["post_comment_payloads"][-1]
                code = resp_body.get("code")
                success = resp_body.get("success")
                if success is False or code not in (0, None):
                    msg = str(resp_body.get("msg") or "发送评论失败")
                    toast = self._collect_page_toasts(page)
                    full_msg = f"服务端拒绝评论 (code={code}): {msg}{f' | Toast: {toast}' if toast else ''}"
                    is_risk = code in _RISK_API_CODES or any(w in full_msg for w in ("验证", "禁言", "违规", "异常"))
                    return PostCommentResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        note_id=note_id,
                        content=clean_text,
                        reply_to_comment_id=reply_to_comment_id,
                        error_code="RISK_CONTROL_BLOCKED" if is_risk else f"API_ERROR_{code}",
                        message=full_msg,
                        is_risk_blocked=is_risk,
                    )

                comment_obj = ((resp_body.get("data") or {}).get("comment")) or {}
                new_comment_id = str(comment_obj.get("id") or "").strip()
                return PostCommentResult(
                    ok=True,
                    platform=self.platform_code,
                    note_url=target_url,
                    note_id=note_id,
                    comment_id=new_comment_id,
                    content=clean_text,
                    reply_to_comment_id=reply_to_comment_id,
                    dry_run=False,
                    message="评论已发送并收到服务端确认，请稍后调用 verify 进行公开可见性验存",
                )
        except BrowserLockTimeoutError as exc:
            return PostCommentResult(ok=False, platform=self.platform_code, note_url=target_url, note_id=note_id, error_code="LOCK_TIMEOUT", message=str(exc))
        except Exception as exc:
            return PostCommentResult(ok=False, platform=self.platform_code, note_url=target_url, note_id=note_id, error_code="BROWSER_ERROR", message=str(exc))

    def verify_comment_visible(
        self,
        note_url: str,
        comment_id: str = "",
        expected_text: str = "",
        viewer_user_data_dir: Union[str, Path] = "",
        max_comments: int = 30,
        headless: bool = True,
    ) -> VerifyCommentResult:
        raw_url = str(note_url or "").strip()
        note_id, xsec_token, _ = parse_xhs_note_url(raw_url)
        if not note_id:
            return VerifyCommentResult(ok=False, platform=self.platform_code, note_url=raw_url, verdict="inconclusive", error_code="INVALID_URL", message="无法解析有效的小红书 note_id")
        if not str(comment_id or "").strip() and not str(expected_text or "").strip():
            return VerifyCommentResult(ok=False, platform=self.platform_code, note_url=raw_url, verdict="inconclusive", error_code="INVALID_ARGUMENT", message="comment_id 与 expected_text 至少需提供一个")

        target_url = raw_url if raw_url.startswith("http") else build_xhs_note_url(note_id, xsec_token=xsec_token)

        viewer_dir_raw = str(viewer_user_data_dir or "").strip()
        ctx_mgr = (
            open_persistent_page(normalize_user_data_dir(viewer_dir_raw), headless=headless)
            if viewer_dir_raw
            else open_ephemeral_page(headless=headless)
        )

        try:
            with ctx_mgr as (_ctx, page):
                tracker = self._attach_network_tracker(page)
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

                comments = self._collect_comments_on_page(
                    page, tracker, note_id=note_id, max_comments=max(1, int(max_comments))
                )
                err_code, reason = self._check_risk_or_offline(page, tracker)

                if not comments and err_code:
                    return VerifyCommentResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        verdict="inconclusive",
                        scanned_comments=0,
                        error_code=err_code,
                        message=f"验存受阻（无法确定是否被吞评）: {reason}",
                        is_offline=(err_code == "ACCOUNT_OFFLINE"),
                        is_risk_blocked=(err_code == "RISK_CONTROL_BLOCKED"),
                    )

                if not tracker["comment_payloads"] and not comments:
                    return VerifyCommentResult(
                        ok=False,
                        platform=self.platform_code,
                        note_url=target_url,
                        verdict="inconclusive",
                        scanned_comments=0,
                        error_code="COMMENTS_NOT_LOADED",
                        message="未能拉取到评论接口数据（可能访客态被登录墙拦截），建议传入独立探针目录 viewer_user_data_dir",
                    )

                matched = match_verified_comment(comments, comment_id=comment_id, expected_text=expected_text)
                if matched is not None:
                    return VerifyCommentResult(
                        ok=True,
                        platform=self.platform_code,
                        note_url=target_url,
                        verdict="visible",
                        matched_comment=matched,
                        like_count=matched.like_count,
                        replies=list(matched.sub_comments),
                        scanned_comments=len(comments),
                        message="公开视角验存成功：目标评论真实可见",
                    )

                return VerifyCommentResult(
                    ok=True,
                    platform=self.platform_code,
                    note_url=target_url,
                    verdict="not_visible",
                    scanned_comments=len(comments),
                    message=f"已扫描前 {len(comments)} 条公开评论，未找到目标评论（可能已被系统暗吞或超出扫描深度）",
                )
        except BrowserLockTimeoutError as exc:
            return VerifyCommentResult(ok=False, platform=self.platform_code, note_url=target_url, verdict="inconclusive", error_code="LOCK_TIMEOUT", message=str(exc))
        except Exception as exc:
            return VerifyCommentResult(ok=False, platform=self.platform_code, note_url=target_url, verdict="inconclusive", error_code="BROWSER_ERROR", message=str(exc))
