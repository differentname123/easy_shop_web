# -*- coding: utf-8 -*-
"""拼多多多人团互助服务层：同步二维码解码与 307 免登录核验 + 后台定时大模型识图任务。"""
import hmac
import io
import re
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import cv2
import numpy as np
import requests
from PIL import Image

Image.MAX_IMAGE_PIXELS = 25_000_000

from cache_utils import ThreadSafeTTLCache
from config import logger
from infrastructure.ai_api.json_parser import parse_llm_json
from infrastructure.logging_utils import format_exc_summary
from infrastructure.runtime_io import load_prompt_cached
from infrastructure.transport import create_http_session, register_gateway_fallback_ips
from models.group_help import (
    CLAIM_STATUS_CLOSED,
    CLAIM_STATUS_CONFIRMED,
    CLAIM_STATUS_PENDING,
    CLAIM_STATUS_REJECTED,
    ENTRY_TYPE_LINK,
    ENTRY_TYPE_POSTER,
    GROUP_STATUS_ACTIVE,
    GROUP_STATUS_EXPIRED,
    GROUP_STATUS_FULL,
    GROUP_STATUS_PENDING_CONFIRM,
    HELP_CARD_REWARD_TIERS,
    HELPER_SOURCE_AUTO_SETTLE,
    HELPER_SOURCE_OWNER_CONFIRM,
    MAX_CLAIM_RESUBMIT_COUNT,
    MAX_PENDING_NICK_EDITS,
    MAX_TAKEDOWNS_PER_WINDOW,
    FULL_GROUP_CLAIM_GRACE_SECONDS,
    OFFICIAL_SUPPORT_WECHAT,
    OWNER_AUTO_SETTLE_GRACE_SECONDS,
    PARSE_STATUS_PARSED,
    SOURCE_USER_TEXT,
    SOURCE_USER_UPLOAD,
    STARTER_HELP_CARD_BONUS,
    TAKEDOWN_RATE_WINDOW_SECONDS,
    WEEKLY_HELPER_ACCOUNT_CLAIM_LIMIT,
    WEEKLY_HELPER_REJECT_LIMIT,
    WEEKLY_PDD_NICK_CLAIM_LIMIT,
    GroupHelpAuthRequiredError,
    GroupHelpInputError,
    GroupHelpPermissionError,
    current_beijing_week_start_ts,
    extract_nick_core_for_match,
    format_group_doc,
    is_allowed_pdd_url,
    is_local_group_source,
    is_pdd_product_link_url,
    is_relist_feedback,
    is_takedown_feedback,
    is_valid_group_order_id,
    normalize_pdd_nick_for_match,
    parse_group_redirect_url,
    parse_pdd_group_share_fields,
    validate_and_normalize_parsed_poster,
    validate_optional_share_text,
    validate_pdd_nick,
)
from repositories.group_help_auto_verify import auto_verify_group_claims_from_pdd_members
from repositories.group_help_repo import (
    GroupHelpClaimRepository,
    GroupHelpRepository,
    format_claim_doc,
)
from repositories.user_repo import UserRepository

_APP_DIR = Path(__file__).resolve().parent.parent
_POSTER_DIR = _APP_DIR / "runtime" / "group_posters"
_PROMPT_FILE = _APP_DIR / "prompt" / "多人团海报识别.txt"
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10MB
_POSTER_RETENTION_SECONDS = 7 * 86400  # 本地海报保留 7 天，自动清理超期历史文件
_TEXT_SUBMIT_WINDOW_SECONDS = 600
_TEXT_SUBMIT_MAX_PER_WINDOW = 5

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def decode_qr_from_image_bytes(image_bytes: bytes) -> str:
    """
    对整张图片进行全局二维码识别（不假设二维码固定在某角落）：
    1. 先对全图做直接识别与二值化识别；
    2. 若二维码在整图中占比过小，按 4 个重叠象限 + 中心区域（共最多 6 个区域）覆盖全图。
    """
    if not image_bytes:
        return ""
    try:
        pil_img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception as exc:
        raise ValueError("无法读取图片文件，请上传有效的 JPG/PNG/WEBP 格式图片") from exc

    rgb_arr = np.array(pil_img)
    gray_full = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2GRAY)
    h, w = gray_full.shape[:2]
    if h == 0 or w == 0:
        return ""

    detector = cv2.QRCodeDetector()

    regions = [gray_full]
    if h >= 200 and w >= 200:
        regions.extend([
            gray_full[int(h * 0.4) :, int(w * 0.35) :],                 # 右下（最常见）
            gray_full[int(h * 0.4) :, : int(w * 0.65)],                 # 左下
            gray_full[: int(h * 0.6), : int(w * 0.65)],                 # 左上
            gray_full[: int(h * 0.6), int(w * 0.35) :],                 # 右上
            gray_full[int(h * 0.2) : int(h * 0.8), int(w * 0.2) : int(w * 0.8)],  # 中心
        ])

    for reg in regions:
        if reg.size == 0:
            continue
        rh, rw = reg.shape[:2]
        scales = [reg]
        if max(rh, rw) < 600:
            scales.append(
                cv2.resize(reg, (int(rw * 1.5), int(rh * 1.5)), interpolation=cv2.INTER_CUBIC)
            )
        for img in scales:
            try:
                text, _, _ = detector.detectAndDecode(img)
                if isinstance(text, str) and text.strip():
                    return text.strip()
            except Exception:
                pass
            try:
                _, thresh = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
                text, _, _ = detector.detectAndDecode(thresh)
                if isinstance(text, str) and text.strip():
                    return text.strip()
            except Exception:
                pass

    return ""


_MAX_REDIRECT_HOPS = 3

register_gateway_fallback_ips("file-link.pinduoduo.com", ("81.69.130.65", "121.5.84.77"))
register_gateway_fallback_ips("p.pinduoduo.com", ("81.69.130.65", "121.5.84.77"))
register_gateway_fallback_ips("mobile.yangkeduo.com", ("81.69.208.12", "81.69.212.29"))

_PDD_LINK_SESSION_LOCK = threading.Lock()
_PDD_LINK_SESSION: Optional[requests.Session] = None


def _get_pdd_link_session() -> requests.Session:
    global _PDD_LINK_SESSION
    if _PDD_LINK_SESSION is None:
        with _PDD_LINK_SESSION_LOCK:
            if _PDD_LINK_SESSION is None:
                _PDD_LINK_SESSION = create_http_session(pool_connections=8, pool_maxsize=16)
    return _PDD_LINK_SESSION


def resolve_pdd_qr_link(qr_url: str, http_get: Optional[Callable] = None) -> Dict[str, str]:
    """免登录核验二维码或分享链接中的拼多多短链，在官方域名白名单内最多追踪 3 跳提取 group_order_id。"""
    clean_url = str(qr_url or "").strip()
    if not is_allowed_pdd_url(clean_url):
        raise GroupHelpInputError(
            "链接不是拼多多官方域名（pinduoduo.com / yangkeduo.com），请上传拼多多【多人团邀请分享图】或官方邀请链接",
            error_code="non_pdd_link",
        )

    # 若本身就是包含 group_order_id 的长链接（含一层 URL 编码嵌套），直接解析
    if "group_order_id" in urllib.parse.unquote(clean_url):
        try:
            parsed = parse_group_redirect_url(clean_url)
            parsed["short_url"] = clean_url
            return parsed
        except GroupHelpInputError:
            pass

    if is_pdd_product_link_url(clean_url):
        raise GroupHelpInputError(
            "您粘贴的是拼多多普通商品链接（不是开团后的邀请链接），请先在拼多多付款开团再点「邀请好友」复制口令或链接",
            error_code="product_link_not_group",
        )

    getter = http_get or _get_pdd_link_session().get
    current_url = clean_url
    visited = {clean_url}

    for _ in range(_MAX_REDIRECT_HOPS):
        try:
            resp = getter(current_url, headers=_DEFAULT_HEADERS, allow_redirects=False, timeout=5)
        except Exception as exc:
            raise ValueError(f"核验拼团短链网络超时，请稍后重试 ({type(exc).__name__})") from exc

        headers = getattr(resp, "headers", None) or {}
        location = headers.get("Location") or headers.get("location") or ""
        status_code = int(getattr(resp, "status_code", 0) or 0)

        if status_code in (301, 302, 303, 307, 308) and location:
            next_url = urllib.parse.urljoin(current_url, str(location).strip())
            if not is_allowed_pdd_url(next_url):
                raise GroupHelpInputError(
                    "重定向目标不是拼多多官方域名链接，已拦截",
                    error_code="non_pdd_link",
                )
            try:
                parsed = parse_group_redirect_url(next_url)
                parsed["short_url"] = clean_url
                return parsed
            except GroupHelpInputError as exc:
                if exc.error_code == "product_link_not_group":
                    raise GroupHelpInputError(
                        "您粘贴的是拼多多普通商品链接（不是开团后的邀请链接），请先在拼多多付款开团再点「邀请好友」复制口令或链接",
                        error_code="product_link_not_group",
                    ) from exc
            if next_url in visited:
                break
            visited.add(next_url)
            current_url = next_url
            continue

        body_text = getattr(resp, "text", None) or ""
        for pat in (
            r'href=["\'](https?://[^"\']+group_order_id=\d+[^"\']*)["\']',
            r'(https?://[A-Za-z0-9.\-]*(?:pinduoduo|yangkeduo)\.com[^"\'<>\s]*group_order_id(?:=|%3D)\d{15,24}[^"\'<>\s]*)',
        ):
            m_href = re.search(pat, body_text, flags=re.IGNORECASE)
            if m_href:
                candidate = m_href.group(1).replace("&amp;", "&")
                if is_allowed_pdd_url(candidate):
                    try:
                        parsed = parse_group_redirect_url(candidate)
                        parsed["short_url"] = clean_url
                        return parsed
                    except ValueError:
                        pass
        break

    raise GroupHelpInputError(
        "该二维码链接无法解析出拼团单号，请确认上传的是【拼多多多人团邀请好友海报】",
        error_code="unresolved_group_link",
    )


def extract_json_object(raw_text: str) -> Dict[str, Any]:
    """从大模型输出文本中稳健提取 JSON 字典（支持自动剥离 <think> 思考标签与代码块）。"""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("模型返回内容为空")
    obj = parse_llm_json(raw_text)
    if isinstance(obj, dict):
        return obj
    raise ValueError("无法从模型输出中解析合法 JSON 对象")


class GroupHelpService:
    """多人团互助核心业务服务。"""

    def __init__(
        self,
        repo: Optional[GroupHelpRepository] = None,
        poster_dir: Optional[Path] = None,
        http_get: Optional[Callable] = None,
        ai_generator: Optional[Callable] = None,
        user_repo: Optional[UserRepository] = None,
        claim_repo: Optional[GroupHelpClaimRepository] = None,
    ):
        self.repo = repo if repo is not None else GroupHelpRepository()
        if user_repo is not None:
            self.user_repo = user_repo
        elif getattr(self.repo, "_db", None) is not None:
            self.user_repo = UserRepository(db_instance=self.repo._db)
        else:
            self.user_repo = UserRepository()
        if claim_repo is not None:
            self.claim_repo = claim_repo
        elif getattr(self.repo, "_db", None) is not None:
            self.claim_repo = GroupHelpClaimRepository(db_instance=self.repo._db)
        else:
            self.claim_repo = GroupHelpClaimRepository()
        self.poster_dir = Path(poster_dir) if poster_dir is not None else _POSTER_DIR
        self._http_get = http_get
        self._ai_generator = ai_generator
        self._wake_callback: Optional[Callable[[], None]] = None
        self._takedown_ts = ThreadSafeTTLCache(maxsize=4096, ttl=TAKEDOWN_RATE_WINDOW_SECONDS)
        self._text_submit_ts = ThreadSafeTTLCache(maxsize=4096, ttl=_TEXT_SUBMIT_WINDOW_SECONDS)
        self._jump_click_ts = ThreadSafeTTLCache(maxsize=8192, ttl=3600)
        self._last_poster_cleanup_ts: float = 0.0

    def set_wake_callback(self, callback: Optional[Callable[[], None]]) -> None:
        self._wake_callback = callback

    @staticmethod
    def _has_owner_binding(doc: Dict[str, Any]) -> bool:
        return bool(
            str(doc.get("owner_token") or "").strip()
            or str(doc.get("owner_uid") or "").strip()
        )

    @staticmethod
    def _is_group_owner(doc: Dict[str, Any], owner_token: str = "", viewer_uid: str = "") -> bool:
        stored_uid = str(doc.get("owner_uid") or "").strip()
        clean_uid = str(viewer_uid or "").strip()
        if stored_uid and clean_uid and stored_uid == clean_uid:
            return True
        stored = str(doc.get("owner_token") or "").strip()
        candidate = str(owner_token or "").strip()
        return bool(stored and candidate and hmac.compare_digest(stored, candidate))

    def get_viewer_guard(
        self,
        viewer_uid: Optional[str] = None,
        token_expired: bool = False,
    ) -> Dict[str, Any]:
        """返回当前访问者在多人团互助中的登录状态、下架权限及帮拼卡钱包状态。"""
        clean_uid = str(viewer_uid or "").strip()
        if not clean_uid:
            return {
                "logged_in": False,
                "token_expired": bool(token_expired),
                "uid": "",
                "phone": "",
                "can_takedown": False,
                "strikes": 0,
                "help_card_balance": 0,
                "help_card_frozen": 0,
                "has_used_help_card": False,
                "pdd_nick": "",
                "can_claim_help_card": False,
                "pending_owner_claims_count": 0,
                "reason": "",
            }
        guard = self.user_repo.get_group_help_guard(clean_uid)
        if not guard:
            return {
                "logged_in": False,
                "token_expired": True,
                "uid": "",
                "phone": "",
                "can_takedown": False,
                "strikes": 0,
                "help_card_balance": 0,
                "help_card_frozen": 0,
                "has_used_help_card": False,
                "pdd_nick": "",
                "can_claim_help_card": False,
                "pending_owner_claims_count": 0,
                "reason": "",
            }
        pending_cnt = self.claim_repo.count_pending_for_owner(clean_uid)
        return {
            **guard,
            "pending_owner_claims_count": pending_cnt,
            "token_expired": False,
        }

    def is_starter_card_eligible(self, viewer_uid: Optional[str] = None) -> bool:
        return not bool(self.get_viewer_guard(viewer_uid).get("has_used_help_card"))

    def _save_poster_image(self, group_order_id: str, image_bytes: bytes) -> Path:
        self.poster_dir.mkdir(parents=True, exist_ok=True)
        pil_img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        max_dim = 1280
        w, h = pil_img.size
        if max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            pil_img = pil_img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        target_path = self.poster_dir / f"{group_order_id}.jpg"
        pil_img.save(target_path, format="JPEG", quality=85, optimize=True)
        return target_path

    def get_poster_file_path(self, group_order_id: str) -> Optional[Path]:
        if not is_valid_group_order_id(group_order_id):
            return None
        gid = str(group_order_id).strip()
        doc = self.repo.get_by_group_order_id(gid)
        # 仅对外展示已通过合规审核与字段校验的拼团海报，未审核或无图记录对外不可访问
        if not doc or doc.get("parse_status") != "parsed":
            return None
        poster_path_str = str(doc.get("poster_path") or "").strip()
        if not poster_path_str:
            return None
        path = Path(poster_path_str)
        if path.is_file():
            return path
        fallback = self.poster_dir / f"{gid}.jpg"
        return fallback if fallback.is_file() else None

    def _format_with_matched_group(
        self,
        doc: Dict[str, Any],
        now: Optional[float] = None,
        viewer_uid: str = "",
        viewer_starter_eligible: bool = False,
    ) -> Dict[str, Any]:
        current_ts = float(now if now is not None else time.time())
        formatted = format_group_doc(
            doc,
            now=current_ts,
            viewer_uid=viewer_uid,
            viewer_starter_eligible=viewer_starter_eligible,
        )
        matched_gid = str(doc.get("matched_group_order_id") or "").strip()
        if formatted["group_status"] == "pending_confirm" and matched_gid:
            matched_doc = self.repo.get_by_group_order_id(matched_gid)
            is_match_still_active = bool(
                matched_doc
                and matched_doc.get("parse_status") == "parsed"
                and matched_doc.get("group_status") == "active"
                and int(matched_doc.get("remain_people") or 0) > 0
                and float(matched_doc.get("expires_at") or 0) > current_ts
            )
            if is_match_still_active:
                formatted["matched_group"] = format_group_doc(
                    matched_doc,
                    now=current_ts,
                    viewer_uid=viewer_uid,
                    viewer_starter_eligible=viewer_starter_eligible,
                )
            else:
                # 若此前匹配到的在拼团已满或已过期，自动将该用户的团转正上架
                promoted = self.repo.apply_user_feedback(
                    group_order_id=formatted["group_order_id"],
                    action="confirm_publish",
                    now=current_ts,
                )
                if promoted:
                    formatted = format_group_doc(
                        promoted,
                        now=current_ts,
                        viewer_uid=viewer_uid,
                        viewer_starter_eligible=viewer_starter_eligible,
                    )
        return formatted

    def submit_poster_image(
        self,
        image_bytes: bytes,
        owner_token: str = "",
        viewer_uid: Optional[str] = None,
        share_text: str = "",
    ) -> Dict[str, Any]:
        """
        第一步（同步执行）：
        1. 校验图片体积与格式，以及可选附带拼团口令；
        2. 识别图片中的二维码；
        3. 免登录请求 307 重定向提取 group_order_id 等关键字段；
        4. 为新团签发随机 owner_token，保存海报并在 pdd_multi_groups 表写入待解析记录。
        """
        if not image_bytes:
            raise ValueError("上传的图片内容为空")
        if len(image_bytes) > _MAX_UPLOAD_BYTES:
            raise ValueError("图片大小不能超过 10MB")

        share_meta = validate_optional_share_text(share_text)

        qr_text = decode_qr_from_image_bytes(image_bytes)
        if not qr_text:
            raise GroupHelpInputError(
                "未在图片中识别到二维码，请上传拼多多生成的【多人团分享海报图】（需包含右下角二维码）",
                error_code="qr_not_found",
            )

        link_meta = resolve_pdd_qr_link(qr_text, http_get=self._http_get)
        gid = link_meta["group_order_id"]

        now = time.time()
        clean_uid = str(viewer_uid or "").strip()
        if clean_uid:
            pending_owner_cnt = self.claim_repo.count_pending_for_owner(clean_uid)
            if pending_owner_cnt > 0:
                raise GroupHelpPermissionError(
                    f"还有 {pending_owner_cnt} 位拼友帮你拼完在等发卡，先去【我的团】核对完就能马上发新团",
                    error_code="owner_has_pending_claims",
                    status_code=403,
                )

        existing = self.repo.get_by_group_order_id(gid)
        issued_owner_token = ""
        upgrading_external = False

        if existing is not None:
            if float(existing.get("expires_at") or 0) <= now:
                raise ValueError(
                    "该拼团已超过有效期失效（拼多多拼团仅24小时有效），请在拼多多重新发起新团后再上传最新海报"
                )
            is_owner = (not self._has_owner_binding(existing)) or self._is_group_owner(
                existing, owner_token=owner_token, viewer_uid=clean_uid
            )
            if not is_owner:
                if existing.get("user_takedown") or existing.get("group_status") in (
                    GROUP_STATUS_FULL,
                    GROUP_STATUS_EXPIRED,
                ):
                    raise GroupHelpPermissionError(
                        "该拼团已被下架或已成团，仅团长本人可重新上传恢复",
                        error_code="owner_only",
                        status_code=403,
                    )
                if (
                    existing.get("parse_status") == PARSE_STATUS_PARSED
                    and existing.get("group_status") == GROUP_STATUS_ACTIVE
                ):
                    return {
                        "status": "success",
                        "is_new": False,
                        "message": "该拼团已在互助大厅展示，无需重复上传",
                        "data": self._format_with_matched_group(existing, now=now, viewer_uid=clean_uid),
                    }
            elif not self._has_owner_binding(existing) and not is_local_group_source(existing.get("source")):
                issued_owner_token = secrets.token_hex(12)
                upgrading_external = True
            elif self._is_group_owner(existing, owner_token=owner_token, viewer_uid=clean_uid) and owner_token:
                issued_owner_token = str(owner_token).strip()
        else:
            issued_owner_token = secrets.token_hex(12)

        # 每次上传的图片都必须保存并进入 pending 重新走大模型审核（严禁直接复用旧审核结果导致局部二维码图蒙混过关）
        poster_path = self._save_poster_image(gid, image_bytes)
        record_input: Dict[str, Any] = {
            **link_meta,
            "entry_type": ENTRY_TYPE_POSTER,
            "source": SOURCE_USER_UPLOAD,
            "share_text": share_meta["share_text"],
            "share_code": share_meta["share_code"],
            "poster_path": str(poster_path),
            "created_at": now,
        }
        if existing is None or upgrading_external:
            record_input["owner_token"] = issued_owner_token
            record_input["owner_uid"] = clean_uid

        doc, is_new = self.repo.create_or_refresh_initial_group(record_input)

        # 唤醒后台定时任务立即处理
        if callable(self._wake_callback):
            try:
                self._wake_callback()
            except Exception:
                pass

        formatted = self._format_with_matched_group(doc, now=now, viewer_uid=clean_uid)
        msg = "✅ 二维码核验通过，已加入【我的团】！正在自动审核并识别商品关键信息（约 10~20 秒），完成后立即反馈。"

        result: Dict[str, Any] = {
            "status": "success",
            "is_new": is_new,
            "message": msg,
            "data": formatted,
        }
        if issued_owner_token:
            result["owner_token"] = issued_owner_token
        return result

    def submit_text_group(
        self,
        *,
        share_text: str,
        goods_name: str,
        group_price: float,
        original_price: Optional[float] = None,
        total_people: int = 0,
        remain_people: int = 1,
        publisher_nick: str = "",
        owner_token: str = "",
        viewer_uid: Optional[str] = None,
        client_ip: str = "",
    ) -> Dict[str, Any]:
        """无图发团：支持直接提交拼多多 ⇥...⇤ 口令或官方拼团链接，走结构化核验、限频防刷与同款匹配。"""
        now = time.time()
        clean_uid = str(viewer_uid or "").strip()
        if clean_uid:
            pending_owner_cnt = self.claim_repo.count_pending_for_owner(clean_uid)
            if pending_owner_cnt > 0:
                raise GroupHelpPermissionError(
                    f"还有 {pending_owner_cnt} 位拼友帮你拼完在等发卡，先去【我的团】核对完就能马上发新团",
                    error_code="owner_has_pending_claims",
                    status_code=403,
                )

        rate_key = f"u:{clean_uid}" if clean_uid else f"ip:{str(client_ip or 'anon').strip() or 'anon'}"
        cutoff = now - _TEXT_SUBMIT_WINDOW_SECONDS
        recent_ts = [t for t in (self._text_submit_ts.get(rate_key) or []) if t >= cutoff]
        if len(recent_ts) >= _TEXT_SUBMIT_MAX_PER_WINDOW:
            self._text_submit_ts.set(rate_key, recent_ts)
            raise GroupHelpPermissionError(
                "10 分钟内发布拼团次数已达上限，请稍后再试",
                error_code="submit_rate_limited",
                status_code=429,
            )

        parsed = parse_pdd_group_share_fields(
            share_text=share_text,
            goods_name=goods_name,
            group_price=group_price,
            original_price=original_price,
            total_people=total_people,
            remain_people=remain_people,
            publisher_nick=publisher_nick,
        )

        if parsed["needs_url_resolve"] and parsed["short_url"]:
            try:
                link_meta = resolve_pdd_qr_link(parsed["short_url"], http_get=self._http_get)
                parsed.update(link_meta)
                parsed["entry_type"] = ENTRY_TYPE_LINK
            except GroupHelpInputError as exc:
                if not parsed["share_code"]:
                    if exc.error_code == "product_link_not_group":
                        raise GroupHelpInputError(
                            "您粘贴的是拼多多普通商品链接（还没开团，别人点了拼不了）。请先在拼多多付款开团，再点「邀请好友」复制拼团口令或邀请链接",
                            error_code="product_link_not_group",
                        ) from exc
                    if exc.error_code == "non_pdd_link":
                        raise
                    raise GroupHelpInputError(
                        "该拼多多链接未能解析出有效拼团单号，请确认是开团后点「邀请好友」复制的链接，或改贴 ⇥...⇤ 拼团口令",
                        error_code="unresolved_group_link",
                    ) from exc
            except ValueError as exc:
                if not parsed["share_code"]:
                    raise GroupHelpInputError(
                        "该拼多多链接未能解析出有效拼团单号，请确认是开团后点「邀请好友」复制的链接，或改贴 ⇥...⇤ 拼团口令",
                        error_code="unresolved_group_link",
                    ) from exc

        gid = str(parsed.get("group_order_id") or "").strip()
        if not is_valid_group_order_id(gid):
            raise ValueError("未能生成有效的拼团编号，请检查口令或链接格式")

        existing = self.repo.get_by_group_order_id(gid)
        issued_owner_token = ""
        upgrading_external = False
        if existing is not None:
            orig_status = str(existing.get("group_status") or "")
            if float(existing.get("expires_at") or 0) <= now or orig_status == GROUP_STATUS_EXPIRED:
                raise ValueError("该拼团已超过有效期失效，请在拼多多重新发起新团")
            if orig_status == GROUP_STATUS_FULL:
                raise ValueError("该拼团已被标记满员，如需继续拼单请在详情页点击「未满恢复」")
            is_owner = self._is_group_owner(existing, owner_token=owner_token, viewer_uid=clean_uid)
            if not is_owner:
                if (
                    not is_local_group_source(existing.get("source"))
                    and not self._has_owner_binding(existing)
                    and orig_status == GROUP_STATUS_ACTIVE
                ):
                    upgrading_external = True
                    issued_owner_token = secrets.token_hex(12)
                else:
                    raise ValueError("该拼团口令/链接已在大厅中存在，请直接搜索参团或在详情页反馈人数变化")
            elif owner_token:
                issued_owner_token = str(owner_token).strip()
        else:
            issued_owner_token = secrets.token_hex(12)

        record_input: Dict[str, Any] = {
            **parsed,
            "source": SOURCE_USER_TEXT,
            "poster_path": "",
            "created_at": now,
        }
        if existing is None or upgrading_external:
            record_input["owner_token"] = issued_owner_token
            record_input["owner_uid"] = clean_uid

        doc, is_new, matched_doc = self.repo.upsert_parsed_group(
            record_input,
            now=now,
            preserve_local_takedown=True,
            check_similar=(existing is None),
        )
        self._text_submit_ts.set(rate_key, recent_ts + [now])

        formatted = self._format_with_matched_group(doc, now=now, viewer_uid=clean_uid)
        if formatted.get("group_status") == GROUP_STATUS_PENDING_CONFIRM and matched_doc:
            msg = "🔎 大厅已有同款同价拼团正在凑人！推荐优先参团，或点击「仍发我的团」"
        else:
            msg = "发布成功！"

        result: Dict[str, Any] = {
            "status": "success",
            "is_new": is_new,
            "message": msg,
            "data": formatted,
        }
        if issued_owner_token:
            result["owner_token"] = issued_owner_token
        return result

    def _load_prompt(self) -> str:
        prompt = load_prompt_cached(_PROMPT_FILE)
        if prompt:
            return prompt
        return (
            "请审核并识别这张拼多多多人团分享海报图中的合规性(is_compliant)、是否完整海报(is_group_poster)、"
            "商品名称(goods_name)、搜索关键词数组(keywords)、拼团价(group_price)、几人团(total_people)、"
            "还差几人(remain_people)、剩余时间(remaining_time, HH:MM:SS格式)，严格只输出 JSON 对象。"
        )

    def parse_single_pending_group(self, doc: Dict[str, Any]) -> bool:
        """调用多模态大模型解析单条待处理的多人团海报图。"""
        gid = str(doc.get("group_order_id") or "").strip()
        if not gid:
            return False

        poster_path_str = str(doc.get("poster_path") or "").strip()
        poster_path = Path(poster_path_str) if poster_path_str else (self.poster_dir / f"{gid}.jpg")
        if not poster_path.is_file():
            self.repo.mark_parse_failed(gid, "海报图片文件不存在", permanent=True)
            return False

        prompt = self._load_prompt()
        generator = self._ai_generator
        if generator is None:
            from infrastructure.ai_api.model_api import generate_content
            generator = generate_content

        try:
            res = generator(
                prompt=prompt,
                file_paths=[str(poster_path)],
                preset_model_group="medium",
                max_retries_per_model=2,
                timeout=90,
            )
            if not isinstance(res, dict) or res.get("status") != "✅ 成功":
                err_hist = "; ".join((res or {}).get("error_history") or []) or "大模型调用未返回成功状态"
                self.repo.mark_parse_failed(gid, err_hist, permanent=False)
                logger.warning("【多人团识图告警】团单[%s] 大模型识图失败 | 原因<%s>", gid, err_hist[:200])
                return False

            parsed_json = extract_json_object(res.get("content", ""))
            try:
                validated_data = validate_and_normalize_parsed_poster(parsed_json)
            except ValueError as val_err:
                reason = str(val_err)
                # 保留磁盘上的原始图片供后续复盘分析，仅在数据库标记 failed 阻断外部访问
                self.repo.mark_parse_failed(gid, reason, permanent=True)
                logger.info("【多人团识图拦截】团单[%s] 图片未通过审核拒绝上线 | 原因<%s>", gid, reason)
                return False

            self.repo.mark_parse_succeeded(gid, validated_data)
            logger.info(
                "【多人团识图完成】团单[%s] 商品[%s] 价格[%s] 差额[%s人] 剩余秒数[%s]",
                gid,
                validated_data.get("goods_name"),
                validated_data.get("group_price"),
                validated_data.get("remain_people"),
                validated_data.get("remaining_seconds"),
            )
            return True
        except Exception as exc:
            self.repo.mark_parse_failed(gid, format_exc_summary(exc), permanent=False)
            logger.warning("【多人团识图异常】团单[%s] 解析发生异常 | 异常<%s>", gid, format_exc_summary(exc))
            return False

    def _cleanup_old_poster_files(self, now: Optional[float] = None) -> int:
        current_ts = float(now if now is not None else time.time())
        if current_ts - self._last_poster_cleanup_ts < 3600.0:
            return 0
        self._last_poster_cleanup_ts = current_ts
        if not self.poster_dir.is_dir():
            return 0
        cutoff = current_ts - _POSTER_RETENTION_SECONDS
        removed = 0
        for p in self.poster_dir.glob("*.jpg"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                pass
        return removed

    def process_pending_batch(self, batch_size: int = 2) -> Dict[str, int]:
        """定时任务单次执行入口：先清理超24h过期团与超7天旧海报，再批量解析待识别图片。"""
        expired_count = 0
        parsed_count = 0
        failed_count = 0
        try:
            now_ts = time.time()
            expired_count = self.repo.expire_outdated_groups(now=now_ts)
            for outdated in self.repo.list_outdated_with_escrow(now=now_ts):
                self._refund_group_escrow(str(outdated.get("group_order_id") or ""), now=now_ts)
            self.auto_settle_overdue_claims(now=now_ts)
            self._cleanup_old_poster_files(now=now_ts)
        except Exception as exc:
            logger.warning("【多人团定时任务】自动下线过期团异常 | 异常<%s>", format_exc_summary(exc))

        try:
            pending_list = self.repo.fetch_pending_for_parse(limit=batch_size)
        except Exception as exc:
            logger.warning("【多人团定时任务】拉取待解析队列异常 | 异常<%s>", format_exc_summary(exc))
            return {"expired": expired_count, "parsed": 0, "failed": 0}

        for doc in pending_list:
            ok = self.parse_single_pending_group(doc)
            if ok:
                parsed_count += 1
            else:
                failed_count += 1

        return {"expired": expired_count, "parsed": parsed_count, "failed": failed_count}

    def list_groups(
        self,
        keyword: str = "",
        filter_mode: str = "active",
        offset: int = 0,
        limit: int = 20,
        viewer_uid: Optional[str] = None,
        token_expired: bool = False,
    ) -> Dict[str, Any]:
        now = time.time()
        raw = self.repo.search_groups(
            keyword=keyword,
            filter_mode=filter_mode,
            offset=offset,
            limit=limit,
            now=now,
        )
        clean_uid = str(viewer_uid or "").strip()
        guard = self.get_viewer_guard(viewer_uid=viewer_uid, token_expired=token_expired)
        starter_eligible = not bool(guard.get("has_used_help_card"))
        return {
            "items": [
                format_group_doc(
                    item,
                    now=now,
                    viewer_uid=clean_uid,
                    viewer_starter_eligible=starter_eligible,
                )
                for item in raw["items"]
            ],
            "total": raw["total"],
            "has_more": raw["has_more"],
            "pending_count": raw["pending_count"],
            "viewer_guard": guard,
        }

    def get_group_detail(
        self,
        group_order_id: str,
        viewer_uid: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        doc = self.repo.get_by_group_order_id(group_order_id)
        if not doc:
            return None
        clean_uid = str(viewer_uid or "").strip()
        return self._format_with_matched_group(
            doc,
            viewer_uid=clean_uid,
            viewer_starter_eligible=self.is_starter_card_eligible(clean_uid),
        )

    def get_my_claim_for_group(
        self,
        group_order_id: str,
        viewer_uid: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        clean_uid = str(viewer_uid or "").strip()
        gid = str(group_order_id or "").strip()
        if not clean_uid or not gid:
            return None
        claim = self.claim_repo.get_by_group_and_helper(gid, clean_uid)
        return format_claim_doc(claim) if claim else None

    def record_jump_click(
        self,
        group_order_id: str,
        viewer_uid: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        doc = self.repo.increment_click(group_order_id)
        if not doc:
            return None
        clean_uid = str(viewer_uid or "").strip()
        if clean_uid:
            click_key = f"{clean_uid}:{doc['group_order_id']}"
            if not self._jump_click_ts.get(click_key):
                self._jump_click_ts.set(click_key, time.time())
        return format_group_doc(
            doc,
            viewer_uid=clean_uid,
            viewer_starter_eligible=self.is_starter_card_eligible(clean_uid),
        )

    def _refund_group_escrow(self, group_order_id: str, now: Optional[float] = None) -> int:
        """退回团内多余未发出的托管必成卡给团长（保留非新手待核对申请占用的托管额度）。"""
        gid = str(group_order_id or "").strip()
        pending_claims = self.claim_repo.list_pending_by_group_ids([gid], limit=100)
        keep_reserved = sum(
            max(1, int(c.get("reward_cards") or 1))
            for c in pending_claims
            if not c.get("is_starter_bonus")
        )
        released, owner_uid = self.repo.release_remaining_escrow(
            gid, keep_reserved=keep_reserved, now=now
        )
        if released > 0 and owner_uid:
            self.user_repo.unfreeze_help_cards(owner_uid, released)
        return released

    def auto_settle_overdue_claims(self, now: Optional[float] = None) -> Dict[str, int]:
        """团结束满24小时团长仍未处理待核对申请时，按先到先得自动把保留托管卡发给帮拼人。"""
        current_ts = float(now if now is not None else time.time())
        settled = 0
        closed = 0
        pending_all = self.claim_repo.list_all_pending(limit=100)
        touched_gids = set()
        for cl in pending_all:
            gid = str(cl.get("group_order_id") or "").strip()
            cid = str(cl.get("claim_id") or "").strip()
            if not gid or not cid:
                continue
            group_doc = self.repo.get_by_group_order_id(gid)
            if not group_doc:
                continue
            expires_at = float(group_doc.get("expires_at") or 0)
            g_status = str(group_doc.get("group_status") or GROUP_STATUS_ACTIVE)
            is_closed = g_status in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED) or expires_at <= current_ts
            if not is_closed:
                continue
            closed_at = float(group_doc.get("closed_at") or 0)
            if closed_at <= 0:
                closed_at = expires_at if expires_at <= current_ts else float(group_doc.get("updated_at") or current_ts)
            if current_ts - closed_at < OWNER_AUTO_SETTLE_GRACE_SECONDS:
                continue

            reward_cards = max(1, int(cl.get("reward_cards") or 1))
            helper_uid = str(cl.get("helper_uid") or "").strip()
            helper_nick = str(cl.get("helper_pdd_nick") or "").strip()
            owner_uid = str(group_doc.get("owner_uid") or "").strip()
            needs_owner_escrow = not bool(cl.get("is_starter_bonus"))

            if needs_owner_escrow and self.repo.consume_group_escrow(gid, reward_cards, now=current_ts) is None:
                closed_doc = self.claim_repo.transition_status(
                    cid,
                    from_status=CLAIM_STATUS_PENDING,
                    to_status=CLAIM_STATUS_CLOSED,
                    resolve_by_uid="system",
                    resolve_source=HELPER_SOURCE_AUTO_SETTLE,
                    now=current_ts,
                )
                if closed_doc is not None:
                    closed += 1
                    touched_gids.add(gid)
                continue

            transitioned = self.claim_repo.transition_status(
                cid,
                from_status=CLAIM_STATUS_PENDING,
                to_status=CLAIM_STATUS_CONFIRMED,
                resolve_by_uid="system",
                resolve_source=HELPER_SOURCE_AUTO_SETTLE,
                now=current_ts,
            )
            if transitioned is not None:
                if needs_owner_escrow and owner_uid:
                    self.user_repo.consume_frozen_help_cards(owner_uid, reward_cards)
                if helper_uid:
                    self.user_repo.grant_help_cards(helper_uid, reward_cards)
                self.repo.record_confirmed_helper(
                    gid,
                    pdd_nick=helper_nick,
                    helper_uid=helper_uid,
                    source=HELPER_SOURCE_AUTO_SETTLE,
                    decrement_remain=False,
                    now=current_ts,
                )
                settled += 1
                touched_gids.add(gid)
            elif needs_owner_escrow:
                self.repo.set_reward_escrow(
                    gid,
                    reward_per_helper=int(group_doc.get("reward_per_helper") or 0),
                    add_escrow=reward_cards,
                    now=current_ts,
                )

        for gid in touched_gids:
            pending_cnt = self.claim_repo.count_pending_by_group_ids([gid])
            self.repo.set_pending_claim_count(gid, pending_cnt)
            self._refund_group_escrow(gid, now=current_ts)
        return {"settled": settled, "closed": closed}

    def update_user_pdd_nick(self, viewer_uid: Optional[str], pdd_nick: str) -> Dict[str, Any]:
        clean_uid = str(viewer_uid or "").strip()
        if not clean_uid:
            raise GroupHelpAuthRequiredError("请先登录账号后再设置拼多多昵称")
        clean_nick = validate_pdd_nick(pdd_nick)
        guard = self.user_repo.update_pdd_nick(clean_uid, clean_nick)
        if not guard:
            raise GroupHelpAuthRequiredError("账号状态已失效，请重新登录")
        pending_cnt = self.claim_repo.count_pending_for_owner(clean_uid)
        return {**guard, "pending_owner_claims_count": pending_cnt, "token_expired": False}

    def set_group_reward(
        self,
        group_order_id: str,
        reward_per_helper: int,
        viewer_uid: Optional[str] = None,
        owner_token: str = "",
    ) -> Optional[Dict[str, Any]]:
        """团长在【我的团】按固定档位（每人1/2/3张）设置或向上追加必成卡。"""
        clean_uid = str(viewer_uid or "").strip()
        if not clean_uid:
            raise GroupHelpAuthRequiredError("请先登录后再使用必成卡为自己的拼团加速")
        guard = self.get_viewer_guard(clean_uid)
        if not guard.get("logged_in"):
            raise GroupHelpAuthRequiredError("登录状态已过期，请重新登录")

        gid = str(group_order_id or "").strip()
        existing = self.repo.get_by_group_order_id(gid)
        if not existing:
            return None

        now = time.time()
        if not is_local_group_source(existing.get("source")):
            raise GroupHelpPermissionError("仅支持为您自己发布的拼团设置必成卡", error_code="owner_only")
        if float(existing.get("expires_at") or 0) <= now or existing.get("group_status") == GROUP_STATUS_EXPIRED:
            raise ValueError("该拼团已过期失效，无法加卡")
        rem_people = int(existing.get("remain_people") if existing.get("remain_people") is not None else 0)
        if existing.get("group_status") != GROUP_STATUS_ACTIVE or rem_people <= 0:
            raise ValueError("只有正在凑人的活跃拼团才能加卡加速")

        if not self._is_group_owner(existing, owner_token=owner_token, viewer_uid=clean_uid):
            raise GroupHelpPermissionError("仅发团团长本人可设置该团的必成卡", error_code="owner_only")

        tier = int(reward_per_helper)
        if tier not in HELP_CARD_REWARD_TIERS:
            raise ValueError("每人必成卡档位仅支持 1 张、2 张或 3 张")

        cur_reward = max(0, int(existing.get("reward_per_helper") or 0))
        cur_escrow = max(0, int(existing.get("escrow_cards") or 0))
        if tier <= cur_reward:
            raise ValueError(f"当前已设置为每人 {cur_reward} 张，仅支持向上追加更高档位")

        needed_total = rem_people * tier
        delta = max(0, needed_total - cur_escrow)
        if delta <= 0:
            raise ValueError("当前团里的必成卡已满足该档位")

        frozen_guard = self.user_repo.freeze_help_cards(clean_uid, delta)
        if not frozen_guard:
            raise GroupHelpInputError(
                f"可用必成卡不足（需 {delta} 张，当前仅 {guard['help_card_balance']} 张），先去大厅帮别人拼单领卡吧",
                error_code="insufficient_help_cards",
            )

        updated = self.repo.set_reward_escrow(
            gid,
            reward_per_helper=tier,
            add_escrow=delta,
            owner_uid=clean_uid,
            now=now,
        )
        if not updated:
            self.user_repo.unfreeze_help_cards(clean_uid, delta)
            return None
        self.claim_repo.bind_owner_uid_for_group(gid, clean_uid)

        return {
            "data": format_group_doc(updated, now=now, viewer_uid=clean_uid),
            "frozen_delta": delta,
            "viewer_guard": self.get_viewer_guard(clean_uid),
        }

    def submit_help_claim(
        self,
        group_order_id: str,
        viewer_uid: Optional[str] = None,
        pdd_nick: str = "",
        client_ip: str = "",
        clicked_at: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """帮拼人点击「我已帮拼，领帮拼卡」登记申请，写入待团长核对队列。"""
        clean_uid = str(viewer_uid or "").strip()
        if not clean_uid:
            raise GroupHelpAuthRequiredError(
                "登录后才能保存你的必成卡（换设备不丢），以后自己发团用上大家抢着帮你拼"
            )
        guard = self.get_viewer_guard(clean_uid)
        if not guard.get("logged_in"):
            raise GroupHelpAuthRequiredError("登录状态已过期，请重新登录后再领卡")
        if not guard.get("can_claim_help_card", True):
            raise GroupHelpPermissionError(
                "您的领卡功能当前受限，暂不可申请",
                error_code="help_card_banned",
                status_code=403,
            )

        gid = str(group_order_id or "").strip()
        existing = self.repo.get_by_group_order_id(gid)
        if not existing:
            return None

        now = time.time()
        if not is_local_group_source(existing.get("source")):
            raise ValueError("该团未带「必成卡」标志，拼单不发卡，请认准带「必成卡」标志的团")

        owner_uid = str(existing.get("owner_uid") or "").strip()
        if owner_uid and owner_uid == clean_uid:
            raise ValueError("不能给自己的拼团申请必成卡")

        reward_per_helper = max(0, int(existing.get("reward_per_helper") or 0))
        escrow_cards = max(0, int(existing.get("escrow_cards") or 0))
        rem_people = int(existing.get("remain_people") if existing.get("remain_people") is not None else 0)
        has_real_reward = bool(reward_per_helper > 0 and escrow_cards >= reward_per_helper)

        prev_claim = self.claim_repo.get_by_group_and_helper(gid, clean_uid)
        is_resubmit = False
        if prev_claim is not None:
            prev_status = str(prev_claim.get("status") or CLAIM_STATUS_PENDING)
            if prev_status == CLAIM_STATUS_REJECTED:
                prev_is_starter = bool(prev_claim.get("is_starter_bonus"))
                is_group_open_for_claim = (
                    float(existing.get("expires_at") or 0) > now
                    and existing.get("group_status") == GROUP_STATUS_ACTIVE
                    and rem_people > 0
                    and (has_real_reward or prev_is_starter)
                )
                if int(prev_claim.get("resubmit_count") or 0) >= MAX_CLAIM_RESUBMIT_COUNT:
                    raise GroupHelpInputError(
                        f"您对该团的申请已多次未被核对通过。如确认已真实参团，请添加官方客服微信 {OFFICIAL_SUPPORT_WECHAT} 附参团截图，客服会为您核实处理",
                        error_code="claim_needs_support",
                    )
                if not is_group_open_for_claim:
                    raise GroupHelpInputError(
                        f"该拼团已结束或必成卡已结算，无法在线重交。如确认已真实参团，请添加官方客服微信 {OFFICIAL_SUPPORT_WECHAT} 附参团截图，客服会为您核实处理",
                        error_code="claim_needs_support",
                    )
                is_resubmit = True
            else:
                raise GroupHelpInputError(
                    "您已登记过该拼团，请等待团长核对确认",
                    error_code="already_claimed",
                )

        if float(existing.get("expires_at") or 0) <= now or existing.get("group_status") == GROUP_STATUS_EXPIRED:
            raise ValueError("该拼团已结束，无法申请必成卡")

        recorded_click = self._jump_click_ts.get(f"{clean_uid}:{gid}")
        server_click = float(recorded_click or 0)
        any_click = float(recorded_click or clicked_at or 0)
        last_rph = max(0, int(existing.get("last_reward_per_helper") or 0))
        grace_reward_tier = reward_per_helper if has_real_reward else last_rph
        is_full_group = existing.get("group_status") != GROUP_STATUS_ACTIVE or rem_people <= 0
        if is_full_group:
            closed_at = float(existing.get("closed_at") or 0)
            within_grace = bool(
                existing.get("group_status") == GROUP_STATUS_FULL
                and closed_at > 0
                and (now - closed_at) <= FULL_GROUP_CLAIM_GRACE_SECONDS
                and server_click > 0
                and server_click <= closed_at + 120
                and (has_real_reward or grace_reward_tier > 0 or not guard.get("has_used_help_card"))
            )
            if not within_grace:
                if any_click > 0:
                    raise GroupHelpInputError(
                        f"该拼团刚刚已满员，无法在线领卡。如确认已真实参团，请添加官方客服微信 {OFFICIAL_SUPPORT_WECHAT} 附参团截图，客服会为您核实补卡",
                        error_code="claim_needs_support",
                    )
                raise ValueError("该拼团已满员，无法再申请必成卡")

        needs_grace_reescrow = False
        if has_real_reward:
            is_starter_bonus = False
            reward_cards = reward_per_helper
        elif is_full_group and grace_reward_tier > 0:
            is_starter_bonus = False
            reward_cards = grace_reward_tier
            needs_grace_reescrow = True
        elif (not guard.get("has_used_help_card")) or (
            is_resubmit and bool(prev_claim and prev_claim.get("is_starter_bonus"))
        ):
            is_starter_bonus = True
            reward_cards = STARTER_HELP_CARD_BONUS
        else:
            raise ValueError("该团未带「必成卡」标志，拼单不发卡，请认准带「必成卡」标志的团")

        raw_nick = str(pdd_nick or "").strip()
        if raw_nick:
            clean_nick = validate_pdd_nick(raw_nick)
        else:
            clean_nick = str(guard.get("pdd_nick") or "").strip()
            if not clean_nick:
                raise GroupHelpInputError(
                    "请先填写你的拼多多昵称，方便团长核对",
                    error_code="missing_pdd_nick",
                )

        if is_resubmit and prev_claim is not None:
            if normalize_pdd_nick_for_match(clean_nick) == normalize_pdd_nick_for_match(
                prev_claim.get("helper_pdd_nick")
            ):
                raise GroupHelpInputError(
                    "请修改为你真实的拼多多昵称后再重新提交（不能与上次被驳回的昵称相同）",
                    error_code="same_pdd_nick_resubmit",
                )

        week_start = current_beijing_week_start_ts(now)
        weekly_rejects = self.claim_repo.count_weekly_rejects(clean_uid, week_start)
        if weekly_rejects >= WEEKLY_HELPER_REJECT_LIMIT and not is_resubmit:
            raise GroupHelpPermissionError(
                "本周已有多次未核对到你的参团，为保互助公平本周暂停领卡，下周一自动恢复（请确保真实参团且昵称一致）",
                error_code="weekly_reject_limit",
                status_code=429,
            )

        weekly_nick_cnt = self.claim_repo.count_weekly_nick_claims(clean_uid, clean_nick, week_start)
        if weekly_nick_cnt >= WEEKLY_PDD_NICK_CLAIM_LIMIT:
            raise GroupHelpPermissionError(
                f"拼多多每个号每周最多帮拼 4 次，昵称「{clean_nick}」本周已满。如有其他拼多多号，换填对应昵称再试，或下周一再来",
                error_code="weekly_pdd_nick_limit",
                status_code=429,
            )
        weekly_acct_cnt = self.claim_repo.count_weekly_account_claims(clean_uid, week_start)
        if weekly_acct_cnt >= WEEKLY_HELPER_ACCOUNT_CLAIM_LIMIT:
            raise GroupHelpPermissionError(
                f"为保障互助公平，每个站内账号每周最多登记领卡 {WEEKLY_HELPER_ACCOUNT_CLAIM_LIMIT} 次，下周一 0 点自动重置",
                error_code="weekly_account_claim_limit",
                status_code=429,
            )
        active_nicks = self.claim_repo.list_weekly_active_claim_nicks(clean_uid, week_start)
        active_nick_keys = {
            (extract_nick_core_for_match(n) or normalize_pdd_nick_for_match(n))
            for n in active_nicks
        }
        active_nick_keys.discard("")
        cur_nick_key = extract_nick_core_for_match(clean_nick) or normalize_pdd_nick_for_match(clean_nick)
        if cur_nick_key:
            active_nick_keys.add(cur_nick_key)
        weekly_distinct_nicks_count = max(1, len(active_nick_keys))

        if raw_nick:
            self.user_repo.update_pdd_nick(clean_uid, clean_nick)

        if needs_grace_reescrow:
            if not owner_uid or not self.user_repo.freeze_help_cards(owner_uid, reward_cards):
                raise GroupHelpInputError(
                    f"该拼团刚刚已满员且托管卡已退回，无法自动补扣。如确认已真实参团，请添加官方客服微信 {OFFICIAL_SUPPORT_WECHAT} 附参团截图，客服会为您核实补卡",
                    error_code="claim_needs_support",
                )
            self.repo.set_reward_escrow(
                gid,
                reward_per_helper=0,
                add_escrow=reward_cards,
                now=now,
            )

        click_ts = float(recorded_click or clicked_at or now)
        server_click_ts = float(recorded_click) if recorded_click else 0.0
        if is_resubmit and prev_claim is not None:
            claim = self.claim_repo.resubmit_rejected_claim(
                str(prev_claim.get("claim_id") or ""),
                new_pdd_nick=clean_nick,
                helper_ip=str(client_ip or "").strip(),
                clicked_at=click_ts,
                weekly_distinct_nicks_count=weekly_distinct_nicks_count,
                now=now,
            )
            if claim is None:
                raise GroupHelpInputError(
                    f"您对该团的申请已无法继续重交，如有异议请联系官方客服微信 {OFFICIAL_SUPPORT_WECHAT}",
                    error_code="claim_needs_support",
                )
        else:
            claim = self.claim_repo.create_claim(
                {
                    "group_order_id": gid,
                    "goods_name": str(existing.get("goods_name") or ""),
                    "group_price": existing.get("group_price"),
                    "owner_uid": owner_uid,
                    "helper_uid": clean_uid,
                    "helper_pdd_nick": clean_nick,
                    "helper_ip": str(client_ip or "").strip(),
                    "reward_cards": reward_cards,
                    "is_starter_bonus": is_starter_bonus,
                    "clicked_at": click_ts,
                    "server_clicked_at": server_click_ts,
                    "first_created_at": now,
                    "weekly_distinct_nicks_count": weekly_distinct_nicks_count,
                    "created_at": now,
                }
            )
        pending_cnt = self.claim_repo.count_pending_by_group_ids([gid])
        updated_group = self.repo.set_pending_claim_count(gid, pending_cnt) or existing
        new_guard = self.get_viewer_guard(clean_uid)

        return {
            "claim": format_claim_doc(claim),
            "data": format_group_doc(
                updated_group,
                now=now,
                viewer_uid=clean_uid,
                viewer_starter_eligible=not bool(new_guard.get("has_used_help_card")),
            ),
            "viewer_guard": new_guard,
        }

    def update_pending_claim_nick(
        self,
        claim_id: str,
        viewer_uid: Optional[str],
        pdd_nick: str,
    ) -> Optional[Dict[str, Any]]:
        """待核对期间允许帮拼人自助修正拼多多账号名称，便于快车道立刻重新核对。"""
        clean_uid = str(viewer_uid or "").strip()
        if not clean_uid:
            raise GroupHelpAuthRequiredError("请先登录账号后再修改拼多多昵称")
        guard = self.get_viewer_guard(clean_uid)
        if not guard.get("logged_in"):
            raise GroupHelpAuthRequiredError("登录状态已过期，请重新登录")

        cid = str(claim_id or "").strip()
        claim = self.claim_repo.get_by_claim_id(cid)
        if not claim:
            return None
        if str(claim.get("helper_uid") or "").strip() != clean_uid:
            raise GroupHelpPermissionError(
                "仅本人可修改该申请的拼多多昵称",
                error_code="helper_only",
                status_code=403,
            )
        if str(claim.get("status") or "") != CLAIM_STATUS_PENDING:
            raise ValueError("该申请已有审核结果，无法再修改昵称")

        clean_nick = validate_pdd_nick(pdd_nick)
        if normalize_pdd_nick_for_match(clean_nick) == normalize_pdd_nick_for_match(
            claim.get("helper_pdd_nick")
        ):
            raise GroupHelpInputError(
                "请输入修改后的拼多多昵称（不能与当前相同）",
                error_code="same_pdd_nick",
            )

        if int(claim.get("nick_edit_count") or 0) >= MAX_PENDING_NICK_EDITS:
            raise GroupHelpInputError(
                f"该申请已修改过多次昵称，如确认已真实参团请联系官方客服微信 {OFFICIAL_SUPPORT_WECHAT}",
                error_code="claim_needs_support",
            )

        now = time.time()
        week_start = current_beijing_week_start_ts(now)
        weekly_nick_cnt = self.claim_repo.count_weekly_nick_claims(clean_uid, clean_nick, week_start)
        if weekly_nick_cnt >= WEEKLY_PDD_NICK_CLAIM_LIMIT:
            raise GroupHelpPermissionError(
                f"拼多多每个号每周最多帮拼 4 次，昵称「{clean_nick}」本周已满。如有其他拼多多号，换填对应昵称再试，或下周一再来",
                error_code="weekly_pdd_nick_limit",
                status_code=429,
            )

        active_nicks = self.claim_repo.list_weekly_active_claim_nicks(clean_uid, week_start)
        active_nick_keys = {
            (extract_nick_core_for_match(n) or normalize_pdd_nick_for_match(n))
            for n in active_nicks
        }
        active_nick_keys.discard("")
        cur_nick_key = extract_nick_core_for_match(clean_nick) or normalize_pdd_nick_for_match(clean_nick)
        if cur_nick_key:
            active_nick_keys.add(cur_nick_key)
        weekly_distinct_nicks_count = max(1, len(active_nick_keys))

        self.user_repo.update_pdd_nick(clean_uid, clean_nick)
        updated = self.claim_repo.update_pending_claim_nick(
            cid,
            clean_uid,
            new_pdd_nick=clean_nick,
            weekly_distinct_nicks_count=weekly_distinct_nicks_count,
            now=now,
        )
        if not updated:
            raise GroupHelpInputError(
                f"该申请暂时无法修改昵称，如确认已真实参团请联系官方客服微信 {OFFICIAL_SUPPORT_WECHAT}",
                error_code="claim_needs_support",
            )
        return {
            "claim": format_claim_doc(updated),
            "viewer_guard": self.get_viewer_guard(clean_uid),
        }

    def auto_verify_claims_from_pdd_members(
        self,
        group_order_id: str,
        group_info: Dict[str, Any],
        *,
        now: Optional[float] = None,
        dry_run: bool = False,
        decrement_remain: bool = False,
    ) -> Dict[str, Any]:
        """复用独立 SSOT 自动审核模块，将拼多多实名成员列表与待核对申请执行正向匹配发卡。"""
        return auto_verify_group_claims_from_pdd_members(
            self.repo.col,
            self.claim_repo.col,
            self.user_repo.col,
            group_order_id=group_order_id,
            group_info=group_info,
            now_ts=now,
            dry_run=dry_run,
            decrement_remain=decrement_remain,
        )

    def resolve_help_claim(
        self,
        claim_id: str,
        decision: str,
        viewer_uid: Optional[str] = None,
        owner_token: str = "",
    ) -> Optional[Dict[str, Any]]:
        """团长在【我的团】核对拼多多后确认或驳回帮拼领卡申请。"""
        claim = self.claim_repo.get_by_claim_id(claim_id)
        if not claim:
            return None

        gid = str(claim.get("group_order_id") or "").strip()
        existing = self.repo.get_by_group_order_id(gid)
        if not existing:
            return None

        clean_uid = str(viewer_uid or "").strip()
        if not self._is_group_owner(existing, owner_token=owner_token, viewer_uid=clean_uid):
            raise GroupHelpPermissionError("仅发团团长本人可核对确认该拼团的帮拼申请", error_code="owner_only")

        if clean_uid and not str(existing.get("owner_uid") or "").strip():
            self.repo.bind_owner_uid_if_missing(gid, clean_uid)
            self.claim_repo.bind_owner_uid_for_group(gid, clean_uid)
            existing = self.repo.get_by_group_order_id(gid) or existing

        now = time.time()
        clean_decision = str(decision or "").strip()
        if clean_decision not in ("confirm", "reject"):
            raise ValueError("不支持的核对操作")

        if clean_decision == "confirm":
            if str(claim.get("status") or "") != CLAIM_STATUS_PENDING:
                raise ValueError("该帮拼申请已处理，无需重复操作")

            helper_uid = str(claim.get("helper_uid") or "").strip()
            helper_nick = str(claim.get("helper_pdd_nick") or "").strip()
            reward_cards = max(1, int(claim.get("reward_cards") or 1))
            owner_uid = str(existing.get("owner_uid") or clean_uid or "").strip()
            needs_owner_funding = not bool(claim.get("is_starter_bonus"))

            # 先锁定/扣减卡数再流转状态（Fail-Closed：团长悬赏单无卡可扣绝不允许空确认）
            used_escrow = False
            used_balance = False
            escrow_consumed = None
            if needs_owner_funding:
                escrow_consumed = self.repo.consume_group_escrow(gid, reward_cards, now=now)
                if escrow_consumed is not None:
                    used_escrow = True
                elif owner_uid and self.user_repo.freeze_help_cards(owner_uid, reward_cards):
                    used_balance = True
                else:
                    raise GroupHelpInputError(
                        "团里的必成卡和可用余额都不足，无法确认发卡",
                        error_code="insufficient_escrow_for_confirm",
                    )

            transitioned = self.claim_repo.transition_status(
                claim_id,
                from_status=CLAIM_STATUS_PENDING,
                to_status=CLAIM_STATUS_CONFIRMED,
                resolve_by_uid=clean_uid,
                resolve_source=HELPER_SOURCE_OWNER_CONFIRM,
                now=now,
            )
            if not transitioned:
                if used_escrow:
                    self.repo.set_reward_escrow(
                        gid,
                        reward_per_helper=int(existing.get("reward_per_helper") or 0),
                        add_escrow=reward_cards,
                        now=now,
                    )
                elif used_balance and owner_uid:
                    self.user_repo.unfreeze_help_cards(owner_uid, reward_cards)
                raise ValueError("该帮拼申请已处理，无需重复操作")

            if needs_owner_funding and owner_uid:
                self.user_repo.consume_frozen_help_cards(owner_uid, reward_cards)
            if helper_uid:
                self.user_repo.grant_help_cards(helper_uid, reward_cards)

            updated_group = (
                self.repo.record_confirmed_helper(
                    gid,
                    pdd_nick=helper_nick,
                    helper_uid=helper_uid,
                    source=HELPER_SOURCE_OWNER_CONFIRM,
                    decrement_remain=True,
                    now=now,
                )
                or escrow_consumed
                or existing
            )

            if (
                updated_group.get("group_status") in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED)
                or int(updated_group.get("remain_people") or 0) <= 0
            ):
                self._refund_group_escrow(gid, now=now)
                updated_group = self.repo.get_by_group_order_id(gid) or updated_group

            pending_cnt = self.claim_repo.count_pending_by_group_ids([gid])
            updated_group = self.repo.set_pending_claim_count(gid, pending_cnt) or updated_group
            return {
                "claim": format_claim_doc(transitioned),
                "granted_cards": reward_cards,
                "data": format_group_doc(updated_group, now=now, viewer_uid=clean_uid),
                "viewer_guard": self.get_viewer_guard(clean_uid),
            }

        transitioned = self.claim_repo.transition_status(
            claim_id,
            from_status=CLAIM_STATUS_PENDING,
            to_status=CLAIM_STATUS_REJECTED,
            resolve_by_uid=clean_uid,
            resolve_source=HELPER_SOURCE_OWNER_CONFIRM,
            now=now,
        )
        if not transitioned:
            raise ValueError("该帮拼申请已处理，无需重复操作")

        if (
            existing.get("group_status") in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED)
            or int(existing.get("remain_people") or 0) <= 0
            or float(existing.get("expires_at") or 0) <= now
        ):
            self._refund_group_escrow(gid, now=now)

        pending_cnt = self.claim_repo.count_pending_by_group_ids([gid])
        updated_group = self.repo.set_pending_claim_count(gid, pending_cnt) or existing
        return {
            "claim": format_claim_doc(transitioned),
            "granted_cards": 0,
            "data": format_group_doc(updated_group, now=now, viewer_uid=clean_uid),
            "viewer_guard": self.get_viewer_guard(clean_uid),
        }

    def get_my_help_center(
        self,
        viewer_uid: Optional[str] = None,
        owner_tokens: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """汇总当前用户的团长待确认帮拼申请、名下拼团与个人帮拼领卡记录。"""
        now = time.time()
        clean_uid = str(viewer_uid or "").strip()
        token_map = owner_tokens if isinstance(owner_tokens, dict) else {}

        verified_groups_by_gid: Dict[str, Dict[str, Any]] = {}
        if clean_uid:
            for g in self.repo.list_by_owner(clean_uid, limit=30):
                gid = str(g.get("group_order_id") or "").strip()
                if gid:
                    verified_groups_by_gid[gid] = g

        for raw_gid, raw_tok in list(token_map.items())[:40]:
            gid = str(raw_gid or "").strip()
            tok = str(raw_tok or "").strip()
            if not gid or not tok:
                continue
            doc = verified_groups_by_gid.get(gid) or self.repo.get_by_group_order_id(gid)
            if not doc:
                continue
            if self._is_group_owner(doc, owner_token=tok, viewer_uid=clean_uid):
                if clean_uid and not str(doc.get("owner_uid") or "").strip():
                    doc = self.repo.bind_owner_uid_if_missing(gid, clean_uid) or doc
                    self.claim_repo.bind_owner_uid_for_group(gid, clean_uid)
                verified_groups_by_gid[gid] = doc

        verified_gids = list(verified_groups_by_gid.keys())
        pending_claims = self.claim_repo.list_pending_by_group_ids(verified_gids, limit=100)
        pending_by_group: Dict[str, List[Dict[str, Any]]] = {}
        for c in pending_claims:
            cgid = str(c.get("group_order_id") or "").strip()
            if cgid:
                pending_by_group.setdefault(cgid, []).append(format_claim_doc(c))

        owner_groups = sorted(
            verified_groups_by_gid.values(),
            key=lambda d: float(d.get("created_at") or 0),
            reverse=True,
        )
        my_submitted = (
            [format_claim_doc(c) for c in self.claim_repo.list_by_helper(clean_uid, limit=30)]
            if clean_uid
            else []
        )

        guard = self.get_viewer_guard(clean_uid)
        guard["pending_owner_claims_count"] = len(pending_claims)
        return {
            "viewer_guard": guard,
            "owner_groups": [format_group_doc(g, now=now, viewer_uid=clean_uid) for g in owner_groups],
            "pending_claims_by_group": pending_by_group,
            "pending_total": len(pending_claims),
            "my_submitted_claims": my_submitted,
        }

    def submit_feedback_detailed(
        self,
        group_order_id: str,
        action: str,
        remain_people: Optional[int] = None,
        viewer_uid: Optional[str] = None,
        owner_token: str = "",
    ) -> Optional[Dict[str, Any]]:
        """
        统一处理多人团状态反馈与极简防破坏闭环：
        1. 团长本人（凭本地 owner_token）可免登录自由管理自己的团；
        2. 非团长执行会导致拼团下架的操作（已满/已失效/仅剩1人时点我已参团）必须登录且未被停用下架权限；
        3. 非下架类操作（如多人差额时点“我已参团”人数-1、向上校准人数）免登录可用，被禁下架权限的用户仍可使用；
        4. 当团长本人点击「未满恢复」将已下架的拼团恢复上架时，自动对最近一次下架该团的非团长账号计数 +1（满2次停用下架权限）。
        """
        now = time.time()
        existing = self.repo.get_by_group_order_id(group_order_id)
        if not existing:
            return None

        act = str(action or "").strip()
        if float(existing.get("expires_at") or 0) <= now:
            self._refund_group_escrow(group_order_id, now=now)
            expired_doc = self.repo.apply_user_feedback(
                group_order_id=group_order_id,
                action=act,
                remain_people=remain_people,
                now=now,
            )
            if not expired_doc:
                return None
            return {
                "data": format_group_doc(expired_doc, now=now, viewer_uid=str(viewer_uid or "").strip()),
                "penalized_saboteur": False,
                "viewer_guard": self.get_viewer_guard(viewer_uid),
            }

        guard = self.get_viewer_guard(viewer_uid)
        verified_uid = guard["uid"] if guard["logged_in"] else ""
        starter_eligible = not bool(guard.get("has_used_help_card"))
        is_owner = self._is_group_owner(existing, owner_token=owner_token, viewer_uid=verified_uid)
        has_owner = self._has_owner_binding(existing)

        if act == "cancel_match":
            if has_owner and not is_owner:
                raise GroupHelpPermissionError(
                    "仅发团团长本人可取消同款待确认草稿", error_code="owner_only", status_code=403
                )
            deleted = self.repo.delete_pending_confirm_draft(group_order_id)
            return {
                "data": format_group_doc(
                    existing, now=now, viewer_uid=verified_uid, viewer_starter_eligible=starter_eligible
                ),
                "cancelled": deleted,
                "penalized_saboteur": False,
                "viewer_guard": guard,
            }

        if act == "confirm_publish":
            if has_owner and not is_owner:
                raise GroupHelpPermissionError(
                    "仅发团团长本人可确认上架该拼团", error_code="owner_only", status_code=403
                )
            updated = self.repo.apply_user_feedback(
                group_order_id=group_order_id,
                action=act,
                remain_people=remain_people,
                now=now,
                operator_uid=verified_uid,
                is_owner=is_owner,
            )
            return (
                {
                    "data": format_group_doc(
                        updated, now=now, viewer_uid=verified_uid, viewer_starter_eligible=starter_eligible
                    ),
                    "penalized_saboteur": False,
                    "viewer_guard": guard,
                }
                if updated
                else None
            )

        if is_relist_feedback(existing, act, remain_people):
            if has_owner and not is_owner:
                raise GroupHelpPermissionError(
                    "该拼团已下架，如实际未满仅限发团团长本人恢复上架",
                    error_code="owner_only",
                    status_code=403,
                )
            updated = self.repo.apply_user_feedback(
                group_order_id=group_order_id,
                action=act,
                remain_people=remain_people,
                now=now,
                operator_uid=verified_uid,
                is_owner=is_owner,
            )
            penalized_saboteur = False
            if is_owner and updated and updated.get("group_status") == "active":
                saboteur_uid = self.repo.pop_last_takedown_uid(
                    group_order_id, exclude_uid=verified_uid
                )
                if saboteur_uid:
                    self.user_repo.inc_false_group_takedown(saboteur_uid, group_order_id)
                    penalized_saboteur = True
            new_guard = self.get_viewer_guard(verified_uid)
            return (
                {
                    "data": format_group_doc(
                        updated,
                        now=now,
                        viewer_uid=verified_uid,
                        viewer_starter_eligible=not bool(new_guard.get("has_used_help_card")),
                    ),
                    "penalized_saboteur": penalized_saboteur,
                    "viewer_guard": new_guard,
                }
                if updated
                else None
            )

        if is_takedown_feedback(existing, act, remain_people):
            recent_ts = []
            if not is_owner:
                if not guard["logged_in"]:
                    raise GroupHelpAuthRequiredError(
                        "为防误标下架他人拼团，请先登录（10秒搞定，参团和发团不用登录）"
                    )
                if not guard["can_takedown"]:
                    raise GroupHelpPermissionError(
                        guard["reason"], error_code="takedown_banned", status_code=403
                    )
                cutoff = now - TAKEDOWN_RATE_WINDOW_SECONDS
                recent_ts = [t for t in (self._takedown_ts.get(verified_uid) or []) if t >= cutoff]
                if len(recent_ts) >= MAX_TAKEDOWNS_PER_WINDOW:
                    self._takedown_ts.set(verified_uid, recent_ts)
                    raise GroupHelpPermissionError(
                        "您短时间内下架他人拼团过于频繁，请稍后再试",
                        error_code="takedown_rate_limited",
                        status_code=429,
                    )
            updated = self.repo.apply_user_feedback(
                group_order_id=group_order_id,
                action=act,
                remain_people=remain_people,
                now=now,
                operator_uid=verified_uid,
                is_owner=is_owner,
            )
            if not is_owner and verified_uid and updated:
                self._takedown_ts.set(verified_uid, recent_ts + [now])
            if updated and updated.get("group_status") in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED):
                if self._refund_group_escrow(group_order_id, now=now) > 0:
                    updated = self.repo.get_by_group_order_id(group_order_id) or updated
            return (
                {
                    "data": format_group_doc(updated, now=now, viewer_uid=verified_uid),
                    "penalized_saboteur": False,
                    "viewer_guard": self.get_viewer_guard(verified_uid),
                }
                if updated
                else None
            )

        # 非下架类反馈（多人差额时点“我已参团”人数-1，或向上校准差额人数）：免登录可用，被禁下架权限用户仍可使用
        if act == "set_remain" and not is_owner and remain_people is not None and not isinstance(remain_people, bool):
            cur_rem = int(existing.get("remain_people") if existing.get("remain_people") is not None else 1)
            if 0 < int(remain_people) < cur_rem:
                raise ValueError("参团减少人数请直接点击「我已参团」")

        updated = self.repo.apply_user_feedback(
            group_order_id=group_order_id,
            action=act,
            remain_people=remain_people,
            now=now,
            operator_uid=verified_uid,
            is_owner=is_owner,
        )
        return (
            {
                "data": format_group_doc(
                    updated, now=now, viewer_uid=verified_uid, viewer_starter_eligible=starter_eligible
                ),
                "penalized_saboteur": False,
                "viewer_guard": guard,
            }
            if updated
            else None
        )


class GroupHelpWorker:
    """独立后台定时任务线程：定期将 pending 状态的海报图送入大模型解析，并自动下线超24小时的团。"""

    def __init__(self, service: GroupHelpService, interval_seconds: float = 8.0):
        self.service = service
        self.interval_seconds = max(2.0, float(interval_seconds))
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.service.set_wake_callback(self.wake)

    def wake(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="group-help-worker",
            daemon=True,
        )
        self._thread.start()
        logger.info("【多人团定时任务】后台识图与过期清理线程已启动 (周期 %.1fs)", self.interval_seconds)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._wake_event.set()
            self._thread.join(timeout=5.0)
        self._thread = None
        self._wake_event.clear()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.wait(timeout=self.interval_seconds)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            try:
                self.service.process_pending_batch(batch_size=2)
            except Exception as exc:
                logger.warning("【多人团定时任务】轮询执行异常 | 异常<%s>", format_exc_summary(exc))
