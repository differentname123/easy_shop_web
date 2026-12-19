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
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np
import requests
from PIL import Image

Image.MAX_IMAGE_PIXELS = 25_000_000

from auth import create_access_token, mask_phone
from cache_utils import ThreadSafeTTLCache
from config import logger
from infrastructure.ai_api.json_parser import parse_llm_json
from infrastructure.logging_utils import format_exc_summary
from infrastructure.runtime_io import load_prompt_cached
from infrastructure.transport import create_http_session, register_gateway_fallback_ips
from models.group_help import (
    CLAIM_STATUS_PENDING,
    CLAIM_STATUS_REJECTED,
    ENTRY_TYPE_LINK,
    ENTRY_TYPE_POSTER,
    FIRST_CARD_MAX_BONUS_CARDS,
    GROUP_STATUS_ACTIVE,
    GROUP_STATUS_EXPIRED,
    GROUP_STATUS_FULL,
    GROUP_STATUS_PENDING_CONFIRM,
    HELP_CARD_REWARD_TIERS,
    HELPER_SOURCE_AUTO_SETTLE,
    HELPER_SOURCE_OWNER_CONFIRM,
    IP_TAKEDOWN_BAN_SECONDS,
    MAX_ACTIVE_GROUPS_PER_IP,
    MAX_CLAIM_RESUBMIT_COUNT,
    MAX_CLAIMS_PER_IP_PER_HOUR,
    MAX_PENDING_CLAIMS_PER_IP,
    MAX_PENDING_NICK_EDITS,
    MAX_TAKEDOWNS_PER_WINDOW,
    OFFICIAL_SUPPORT_WECHAT,
    OWNER_AUTO_SETTLE_GRACE_SECONDS,
    PARSE_STATUS_PARSED,
    PERMANENT_BAN_STRIKES,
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
    evaluate_group_reward_offer,
    extract_nick_core_for_match,
    format_group_doc,
    format_viewer_guard,
    is_allowed_pdd_url,
    is_local_group_source,
    is_pdd_product_link_url,
    is_public_client_ip,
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
from repositories.group_help_ledger import (
    calc_owner_escrowed_cards,
    refund_unreserved_escrow as ledger_refund_unreserved_escrow,
    settle_claim_closed,
    settle_claim_confirmed,
    settle_claim_rejected,
)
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
_AUTO_ACCOUNT_WINDOW_SECONDS = 3600
_AUTO_ACCOUNT_MAX_PER_WINDOW = 5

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


def close_pdd_link_session() -> None:
    """停机释放拼多多短链解析连接池句柄。"""
    global _PDD_LINK_SESSION
    with _PDD_LINK_SESSION_LOCK:
        sess = _PDD_LINK_SESSION
        _PDD_LINK_SESSION = None
    if sess is not None:
        try:
            sess.close()
        except Exception:
            pass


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


class _SlidingWindowLimiter:
    """统一内存滑动窗口限频器（替代散落各处的重复时间戳窗口代码）。"""

    def __init__(self, *, window_seconds: int, max_events: int, maxsize: int = 4096):
        self._window = float(window_seconds)
        self._max_events = max(1, int(max_events))
        self._cache = ThreadSafeTTLCache(maxsize=maxsize, ttl=window_seconds)

    def check(self, key: str, *, now: float) -> Tuple[bool, List[float]]:
        cutoff = float(now) - self._window
        recent = [t for t in (self._cache.get(key) or []) if t >= cutoff]
        if len(recent) >= self._max_events:
            self._cache.set(key, recent)
            return False, recent
        return True, recent

    def record(self, key: str, recent: List[float], *, now: float) -> None:
        self._cache.set(key, recent + [float(now)])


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
        self._takedown_limiter = _SlidingWindowLimiter(
            window_seconds=TAKEDOWN_RATE_WINDOW_SECONDS,
            max_events=MAX_TAKEDOWNS_PER_WINDOW,
        )
        self._ip_takedown_limiter = _SlidingWindowLimiter(
            window_seconds=TAKEDOWN_RATE_WINDOW_SECONDS,
            max_events=MAX_TAKEDOWNS_PER_WINDOW,
        )
        self._ip_takedown_strikes = ThreadSafeTTLCache(maxsize=4096, ttl=IP_TAKEDOWN_BAN_SECONDS)
        self._ip_takedown_bans = ThreadSafeTTLCache(maxsize=4096, ttl=IP_TAKEDOWN_BAN_SECONDS)
        self._text_submit_limiter = _SlidingWindowLimiter(
            window_seconds=_TEXT_SUBMIT_WINDOW_SECONDS,
            max_events=_TEXT_SUBMIT_MAX_PER_WINDOW,
        )
        self._auto_account_limiter = _SlidingWindowLimiter(
            window_seconds=_AUTO_ACCOUNT_WINDOW_SECONDS,
            max_events=_AUTO_ACCOUNT_MAX_PER_WINDOW,
        )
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
        if stored_uid and clean_uid:
            return stored_uid == clean_uid
        stored = str(doc.get("owner_token") or "").strip()
        candidate = str(owner_token or "").strip()
        return bool(stored and candidate and hmac.compare_digest(stored, candidate))

    def _issue_initial_account(self, client_ip: str = "") -> Tuple[str, str]:
        """为首次操作的用户分配统一初始账号与长期有效令牌（同 IP 每小时限 5 个防恶意刷库）。"""
        now = time.time()
        ip_key = str(client_ip or "anon").strip() or "anon"
        allowed, recent = self._auto_account_limiter.check(ip_key, now=now)
        if not allowed:
            raise GroupHelpPermissionError(
                "操作过于频繁，请稍后再试",
                error_code="account_rate_limited",
                status_code=429,
            )
        user = self.user_repo.create_initial_user()
        self._auto_account_limiter.record(ip_key, recent, now=now)
        auth_token = create_access_token(user["uid"], ttl=None)
        return str(user["uid"]), auth_token

    def _ensure_viewer_account(
        self,
        viewer_uid: Optional[str],
        *,
        client_ip: str = "",
    ) -> Tuple[str, str]:
        """若当前访问者已有有效账号则复用，否则按需分配统一初始账号。"""
        clean_uid = str(viewer_uid or "").strip()
        if clean_uid and self.user_repo.get_user_by_uid(clean_uid):
            return clean_uid, ""
        return self._issue_initial_account(client_ip=client_ip)

    def _assert_owner_can_publish(self, clean_uid: str) -> None:
        """发新团前检查是否还有未核对的帮拼申请。"""
        if not clean_uid:
            return
        pending_owner_cnt = self.claim_repo.count_pending_for_owner(clean_uid)
        if pending_owner_cnt > 0:
            raise GroupHelpPermissionError(
                f"还有 {pending_owner_cnt} 位拼友帮你拼完在等发卡，先去【我的团】核对完就能马上发新团",
                error_code="owner_has_pending_claims",
                status_code=403,
            )

    def _check_and_count_weekly_nick(
        self,
        clean_uid: str,
        clean_nick: str,
        week_start: float,
    ) -> int:
        """校验单拼多多号每周 4 次帮拼上限，并统计本周去重昵称数。"""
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
        return max(1, len(active_nick_keys))

    def _build_guard_from_user(
        self,
        user: Optional[Dict[str, Any]],
        *,
        token_expired: bool = False,
        pending_owner_cnt: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not isinstance(user, dict) or not str(user.get("uid") or "").strip():
            return format_viewer_guard(None, token_expired=token_expired)
        clean_uid = str(user["uid"]).strip()
        escrowed_cards = calc_owner_escrowed_cards(self.repo.col, clean_uid)
        pending_cnt = (
            self.claim_repo.count_pending_for_owner(clean_uid)
            if pending_owner_cnt is None
            else max(0, int(pending_owner_cnt))
        )
        has_used = bool(user.get("has_used_help_card") or escrowed_cards > 0)
        first_card_boost_eligible = not has_used
        raw_phone = str(user.get("phone") or "").strip()
        return format_viewer_guard(
            user,
            escrowed_cards=escrowed_cards,
            first_card_boost_eligible=first_card_boost_eligible,
            pending_owner_claims_count=pending_cnt,
            masked_phone=mask_phone(raw_phone) if raw_phone else "",
        )

    def get_viewer_guard(
        self,
        viewer_uid: Optional[str] = None,
        token_expired: bool = False,
    ) -> Dict[str, Any]:
        """返回当前访问者在多人团互助中的登录状态、下架权限及帮拼卡钱包状态。"""
        clean_uid = str(viewer_uid or "").strip()
        if not clean_uid:
            return format_viewer_guard(None, token_expired=token_expired)
        user = self.user_repo.get_user_by_uid(clean_uid)
        if not user:
            return format_viewer_guard(None, token_expired=True)
        return self._build_guard_from_user(user)

    def is_starter_card_eligible(self, viewer_uid: Optional[str] = None) -> bool:
        """轻量判断用户是否仍处于未用过必成卡的新手期（避免调用完整 get_viewer_guard 触发多余查询）。"""
        clean_uid = str(viewer_uid or "").strip()
        if not clean_uid:
            return True
        user = self.user_repo.get_user_by_uid(clean_uid)
        if not user:
            return True
        if user.get("has_used_help_card"):
            return False
        return calc_owner_escrowed_cards(self.repo.col, clean_uid) == 0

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

    @staticmethod
    def _is_same_public_ip_creator(doc: Dict[str, Any], client_ip: str = "") -> bool:
        clean_ip = str(client_ip or "").strip()
        creator_ip = str(doc.get("creator_ip") or "").strip()
        return bool(creator_ip and is_public_client_ip(clean_ip) and clean_ip == creator_ip)

    def _get_viewer_claim_block_reason(
        self,
        viewer_uid: str = "",
        client_ip: str = "",
        *,
        guard: Optional[Dict[str, Any]] = None,
        is_resubmit: bool = False,
        now: Optional[float] = None,
    ) -> Tuple[str, str, int]:
        """单一真源：统一评估当前用户与公网 IP 的领卡资格（列表、详情、点击参团、提交申请共用）。"""
        current_ts = float(now if now is not None else time.time())
        clean_uid = str(viewer_uid or "").strip()
        if clean_uid:
            if isinstance(guard, dict):
                can_claim = bool(guard.get("can_claim_help_card", True))
            else:
                user_doc = self.user_repo.get_user_by_uid(clean_uid)
                can_claim = not bool(user_doc.get("gh_help_card_banned")) if isinstance(user_doc, dict) else True
            if not can_claim:
                return ("help_card_banned", "您的领卡功能当前受限，暂不可申请", 403)
            week_start = current_beijing_week_start_ts(current_ts)
            if not is_resubmit and self.claim_repo.count_weekly_rejects(clean_uid, week_start) >= WEEKLY_HELPER_REJECT_LIMIT:
                return (
                    "weekly_reject_limit",
                    "本周已有多次未核对到你的参团，为保互助公平本周暂停领卡，下周一自动恢复（请确保真实参团且昵称一致）",
                    429,
                )
            if self.claim_repo.count_weekly_account_claims(clean_uid, week_start) >= WEEKLY_HELPER_ACCOUNT_CLAIM_LIMIT:
                return (
                    "weekly_account_claim_limit",
                    f"为保障互助公平，每个站内账号每周最多登记领卡 {WEEKLY_HELPER_ACCOUNT_CLAIM_LIMIT} 次，下周一 0 点自动重置",
                    429,
                )
        clean_ip = str(client_ip or "").strip()
        if not is_resubmit and is_public_client_ip(clean_ip):
            if self.claim_repo.count_pending_by_ip(clean_ip) >= MAX_PENDING_CLAIMS_PER_IP:
                return (
                    "ip_claim_rate_limited",
                    "当前网络待核对的领卡申请较多，请等团长核对完成后再继续申请",
                    429,
                )
            if self.claim_repo.count_recent_by_ip(clean_ip, current_ts - 3600) >= MAX_CLAIMS_PER_IP_PER_HOUR:
                return (
                    "ip_claim_rate_limited",
                    "当前网络近 1 小时领卡申请过于频繁，请稍后再试",
                    429,
                )
        return ("", "", 0)

    def _format_with_matched_group(
        self,
        doc: Dict[str, Any],
        now: Optional[float] = None,
        viewer_uid: str = "",
        viewer_starter_eligible: bool = False,
        pending_claim_count: Optional[int] = None,
        client_ip: str = "",
        ip_claim_block_reason: str = "",
    ) -> Dict[str, Any]:
        current_ts = float(now if now is not None else time.time())
        gid = str(doc.get("group_order_id") or "").strip()
        live_pending = (
            self.claim_repo.count_pending_by_group_ids([gid])
            if (pending_claim_count is None and gid)
            else pending_claim_count
        )
        formatted = format_group_doc(
            doc,
            now=current_ts,
            viewer_uid=viewer_uid,
            viewer_starter_eligible=viewer_starter_eligible,
            pending_claim_count=live_pending,
            same_public_ip_creator=self._is_same_public_ip_creator(doc, client_ip),
            ip_claim_block_reason=ip_claim_block_reason,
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
                    pending_claim_count=self.claim_repo.count_pending_by_group_ids([matched_gid]),
                    same_public_ip_creator=self._is_same_public_ip_creator(matched_doc, client_ip),
                    ip_claim_block_reason=ip_claim_block_reason,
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
                        pending_claim_count=live_pending,
                        same_public_ip_creator=self._is_same_public_ip_creator(promoted, client_ip),
                        ip_claim_block_reason=ip_claim_block_reason,
                    )
        return formatted

    def submit_poster_image(
        self,
        image_bytes: bytes,
        owner_token: str = "",
        viewer_uid: Optional[str] = None,
        share_text: str = "",
        client_ip: str = "",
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
        self._assert_owner_can_publish(clean_uid)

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

        clean_ip = str(client_ip or "").strip()
        if existing is None and is_public_client_ip(clean_ip):
            if self.repo.count_active_by_creator_ip(clean_ip, now=now) >= MAX_ACTIVE_GROUPS_PER_IP:
                raise GroupHelpPermissionError(
                    "当前网络同时在架的拼团已达上限，等已有团拼成或下架后再发新团吧",
                    error_code="ip_active_group_limit",
                    status_code=429,
                )

        # 每次上传的图片都必须保存并进入 pending 重新走大模型审核（严禁直接复用旧审核结果导致局部二维码图蒙混过关）
        poster_path = self._save_poster_image(gid, image_bytes)
        clean_uid, issued_auth_token = self._ensure_viewer_account(clean_uid, client_ip=client_ip)
        record_input: Dict[str, Any] = {
            **link_meta,
            "entry_type": ENTRY_TYPE_POSTER,
            "source": SOURCE_USER_UPLOAD,
            "share_text": share_meta["share_text"],
            "share_code": share_meta["share_code"],
            "poster_path": str(poster_path),
            "creator_ip": clean_ip,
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
        if issued_auth_token:
            result["auth_token"] = issued_auth_token
            result["viewer_guard"] = self.get_viewer_guard(clean_uid)
        return result

    def submit_text_group(
        self,
        *,
        share_text: str,
        goods_name: str,
        group_price: float,
        original_price: Optional[float] = None,
        total_people: int = 0,
        remain_people: Optional[int] = None,
        publisher_nick: str = "",
        owner_token: str = "",
        viewer_uid: Optional[str] = None,
        client_ip: str = "",
    ) -> Dict[str, Any]:
        """无图发团：支持直接提交拼多多 ⇥...⇤ 口令或官方拼团链接，走结构化核验、限频防刷与同款匹配。"""
        now = time.time()
        clean_uid = str(viewer_uid or "").strip()
        self._assert_owner_can_publish(clean_uid)

        rate_key = f"u:{clean_uid}" if clean_uid else f"ip:{str(client_ip or 'anon').strip() or 'anon'}"
        allowed, recent_ts = self._text_submit_limiter.check(rate_key, now=now)
        if not allowed:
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

        clean_ip = str(client_ip or "").strip()
        if existing is None and is_public_client_ip(clean_ip):
            if self.repo.count_active_by_creator_ip(clean_ip, now=now) >= MAX_ACTIVE_GROUPS_PER_IP:
                raise GroupHelpPermissionError(
                    "当前网络同时在架的拼团已达上限，等已有团拼成或下架后再发新团吧",
                    error_code="ip_active_group_limit",
                    status_code=429,
                )

        record_input: Dict[str, Any] = {
            **parsed,
            "source": SOURCE_USER_TEXT,
            "poster_path": "",
            "creator_ip": clean_ip,
            "created_at": now,
        }
        clean_uid, issued_auth_token = self._ensure_viewer_account(clean_uid, client_ip=client_ip)
        if existing is None or upgrading_external:
            record_input["owner_token"] = issued_owner_token
            record_input["owner_uid"] = clean_uid

        doc, is_new, matched_doc = self.repo.upsert_parsed_group(
            record_input,
            now=now,
            preserve_local_takedown=True,
            check_similar=(existing is None),
        )
        self._text_submit_limiter.record(rate_key, recent_ts, now=now)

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
        if issued_auth_token:
            result["auth_token"] = issued_auth_token
            result["viewer_guard"] = self.get_viewer_guard(clean_uid)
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
        client_ip: str = "",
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
        _, viewer_block_reason, _ = self._get_viewer_claim_block_reason(
            clean_uid, client_ip, guard=guard, now=now
        )
        gids = [str(item.get("group_order_id") or "").strip() for item in raw["items"]]
        pending_counts = self.claim_repo.count_pending_grouped_by_group_ids(gids)
        return {
            "items": [
                format_group_doc(
                    item,
                    now=now,
                    viewer_uid=clean_uid,
                    viewer_starter_eligible=starter_eligible,
                    pending_claim_count=pending_counts.get(str(item.get("group_order_id") or "").strip(), 0),
                    same_public_ip_creator=self._is_same_public_ip_creator(item, client_ip),
                    ip_claim_block_reason=viewer_block_reason,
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
        client_ip: str = "",
    ) -> Optional[Dict[str, Any]]:
        doc = self.repo.get_by_group_order_id(group_order_id)
        if not doc:
            return None
        now = time.time()
        clean_uid = str(viewer_uid or "").strip()
        _, viewer_block_reason, _ = self._get_viewer_claim_block_reason(clean_uid, client_ip, now=now)
        detail = self._format_with_matched_group(
            doc,
            now=now,
            viewer_uid=clean_uid,
            viewer_starter_eligible=self.is_starter_card_eligible(clean_uid),
            client_ip=client_ip,
            ip_claim_block_reason=viewer_block_reason,
        )
        gid_clean = str(doc.get("group_order_id") or group_order_id or "").strip()
        detail["viewer_clicked"] = bool(clean_uid and self._jump_click_ts.get(f"{clean_uid}:{gid_clean}"))
        return detail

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
        client_ip: str = "",
    ) -> Optional[Dict[str, Any]]:
        doc = self.repo.increment_click(group_order_id)
        if not doc:
            return None
        now = time.time()
        clean_uid = str(viewer_uid or "").strip()
        if clean_uid:
            click_key = f"{clean_uid}:{doc['group_order_id']}"
            if not self._jump_click_ts.get(click_key):
                self._jump_click_ts.set(click_key, now)
        _, viewer_block_reason, _ = self._get_viewer_claim_block_reason(clean_uid, client_ip, now=now)
        return format_group_doc(
            doc,
            now=now,
            viewer_uid=clean_uid,
            viewer_starter_eligible=self.is_starter_card_eligible(clean_uid),
            same_public_ip_creator=self._is_same_public_ip_creator(doc, client_ip),
            ip_claim_block_reason=viewer_block_reason,
        )

    def _refund_group_escrow(self, group_order_id: str, now: Optional[float] = None) -> int:
        """统一委托账本模块退回团内未预留的多余必成卡（满员团须满 30 分钟宽限期，绝不写双账本）。"""
        return ledger_refund_unreserved_escrow(
            self.repo.col,
            self.claim_repo.col,
            self.user_repo.col,
            group_order_id=group_order_id,
            now_ts=now,
        )

    def auto_settle_overdue_claims(self, now: Optional[float] = None) -> Dict[str, int]:
        """团结束满24小时团长仍未处理待核对申请时，按先到先得通过唯一账本自动把保留卡池发给帮拼人。"""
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

            outcome = settle_claim_confirmed(
                self.repo.col,
                self.claim_repo.col,
                self.user_repo.col,
                claim=cl,
                group_doc=group_doc,
                resolve_by_uid="system",
                resolve_source=HELPER_SOURCE_AUTO_SETTLE,
                now=current_ts,
                decrement_remain=False,
            )
            if outcome["ok"]:
                settled += 1
                touched_gids.add(gid)
            elif outcome["reason"] in ("insufficient_escrow", "self_claim_forbidden"):
                closed_doc = settle_claim_closed(
                    self.claim_repo.col,
                    claim_id=cid,
                    resolve_by_uid="system",
                    resolve_source=HELPER_SOURCE_AUTO_SETTLE,
                    now=current_ts,
                )
                if closed_doc is not None:
                    closed += 1
                    touched_gids.add(gid)

        for gid in touched_gids:
            self._refund_group_escrow(gid, now=current_ts)
        return {"settled": settled, "closed": closed}

    def update_user_pdd_nick(
        self,
        viewer_uid: Optional[str],
        pdd_nick: str,
        *,
        client_ip: str = "",
    ) -> Dict[str, Any]:
        clean_nick = validate_pdd_nick(pdd_nick)
        clean_uid = str(viewer_uid or "").strip()
        issued_auth_token = ""
        updated_user = self.user_repo.update_pdd_nick(clean_uid, clean_nick) if clean_uid else None
        if not updated_user:
            clean_uid, issued_auth_token = self._issue_initial_account(client_ip=client_ip)
            updated_user = self.user_repo.update_pdd_nick(clean_uid, clean_nick)
        if not updated_user:
            raise GroupHelpAuthRequiredError("账号状态异常，请稍后重试")
        result: Dict[str, Any] = {
            "viewer_guard": self._build_guard_from_user(updated_user),
        }
        if issued_auth_token:
            result["auth_token"] = issued_auth_token
        return result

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
        cur_active_reward = cur_reward if (cur_reward > 0 and cur_escrow >= cur_reward) else 0
        if tier <= cur_active_reward:
            raise ValueError(f"当前已设置为每人 {cur_active_reward} 张，仅支持向上追加更高档位")

        needed_total = rem_people * tier
        delta = max(0, needed_total - cur_escrow)
        if delta <= 0:
            raise ValueError("当前团里的必成卡已满足该档位")

        cur_bal = max(0, int(guard.get("help_card_balance") or 0))
        is_first_card_candidate = bool(
            tier == 1
            and cur_active_reward == 0
            and cur_escrow == 0
            and guard.get("first_card_boost_eligible")
        )
        shortfall = max(0, delta - cur_bal)
        bonus_cards = 0
        if is_first_card_candidate:
            min_user_cards = max(1, delta - FIRST_CARD_MAX_BONUS_CARDS)
            if cur_bal < min_user_cards:
                raise GroupHelpInputError(
                    f"可用必成卡不足（需 {min_user_cards} 张，当前仅 {cur_bal} 张），先去大厅帮别人拼单领卡吧",
                    error_code="insufficient_help_cards",
                )
            bonus_cards = shortfall
            user_pay = delta - bonus_cards
        else:
            user_pay = delta

        prev_has_used = bool(guard.get("has_used_help_card"))
        debited_user = self.user_repo.debit_help_cards(clean_uid, user_pay)
        if not debited_user:
            raise GroupHelpInputError(
                f"可用必成卡不足（需 {user_pay} 张，当前仅 {cur_bal} 张），先去大厅帮别人拼单领卡吧",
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
            self.user_repo.grant_help_cards(clean_uid, user_pay, max_balance=None)
            if not prev_has_used:
                self.user_repo.col.update_one(
                    {"uid": clean_uid},
                    {"$set": {"has_used_help_card": False}},
                )
            raise ValueError("该拼团状态已变更，请刷新后重试")
        self.claim_repo.bind_owner_uid_for_group(gid, clean_uid)

        pending_cnt = self.claim_repo.count_pending_by_group_ids([gid])
        return {
            "data": format_group_doc(
                updated, now=now, viewer_uid=clean_uid, pending_claim_count=pending_cnt, viewer_is_owner=True
            ),
            "frozen_delta": user_pay,
            "bonus_cards": bonus_cards,
            "viewer_guard": self._build_guard_from_user(debited_user),
        }

    def submit_help_claim(
        self,
        group_order_id: str,
        viewer_uid: Optional[str] = None,
        pdd_nick: str = "",
        client_ip: str = "",
        clicked_at: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """帮拼人点击「我已帮拼，领帮拼卡」登记申请，写入待核对队列（只写申请，绝不反向触碰团长账号）。"""
        gid = str(group_order_id or "").strip()
        existing = self.repo.get_by_group_order_id(gid)
        if not existing:
            return None

        now = time.time()
        if not is_local_group_source(existing.get("source")):
            raise ValueError("该团未带「必成卡」标志，拼单不发卡，请认准带「必成卡」标志的团")

        clean_ip = str(client_ip or "").strip()
        same_ip_creator = self._is_same_public_ip_creator(existing, clean_ip)

        clean_uid = str(viewer_uid or "").strip()
        guard = self.get_viewer_guard(clean_uid) if clean_uid else format_viewer_guard(None)
        issued_auth_token = ""
        owner_uid = str(existing.get("owner_uid") or "").strip()
        if guard.get("logged_in"):
            if not guard.get("can_claim_help_card", True):
                raise GroupHelpPermissionError(
                    "您的领卡功能当前受限，暂不可申请",
                    error_code="help_card_banned",
                    status_code=403,
                )
            if owner_uid and owner_uid == clean_uid:
                raise ValueError("不能给自己的拼团申请必成卡")

        rem_people = int(existing.get("remain_people") if existing.get("remain_people") is not None else 0)
        remaining_seconds = max(0, int(float(existing.get("expires_at") or 0) - now))
        offer = evaluate_group_reward_offer(
            existing,
            effective_status=str(existing.get("group_status") or GROUP_STATUS_ACTIVE),
            remain_people=rem_people,
            remaining_seconds=remaining_seconds,
            is_owner=False,
            viewer_starter_eligible=not bool(guard.get("has_used_help_card")),
            current_ts=now,
        )
        configured_reward = offer["configured_reward"]
        has_real_reward = offer["has_custom_reward"]

        prev_claim = self.claim_repo.get_by_group_and_helper(gid, clean_uid) if clean_uid else None
        is_resubmit = False
        prev_is_starter = False
        if prev_claim is not None:
            prev_status = str(prev_claim.get("status") or CLAIM_STATUS_PENDING)
            if prev_status == CLAIM_STATUS_REJECTED:
                if int(prev_claim.get("resubmit_count") or 0) >= MAX_CLAIM_RESUBMIT_COUNT:
                    raise GroupHelpInputError(
                        f"您对该团的申请已多次未被核对通过。如确认已真实参团，请添加官方客服微信 {OFFICIAL_SUPPORT_WECHAT} 附参团截图，客服会为您核实处理",
                        error_code="claim_needs_support",
                    )
                prev_is_starter = bool(prev_claim.get("is_starter_bonus"))
                is_resubmit = True
            else:
                raise GroupHelpInputError(
                    "您已登记过该拼团，请等待团长核对确认",
                    error_code="already_claimed",
                )

        if float(existing.get("expires_at") or 0) <= now or existing.get("group_status") == GROUP_STATUS_EXPIRED:
            if is_resubmit:
                raise GroupHelpInputError(
                    f"该拼团已结束或必成卡已结算，无法在线重交。如确认已真实参团，请添加官方客服微信 {OFFICIAL_SUPPORT_WECHAT} 附参团截图，客服会为您核实处理",
                    error_code="claim_needs_support",
                )
            raise ValueError("该拼团已结束，无法申请必成卡")

        recorded_click = self._jump_click_ts.get(f"{clean_uid}:{gid}") if clean_uid else None
        any_click = float(recorded_click or clicked_at or 0)
        group_click_count = int(existing.get("click_count") or 0)
        has_viewer_click = bool(
            recorded_click
            or (clicked_at is not None and float(clicked_at) > 0 and group_click_count > 0)
            or is_resubmit
        )
        is_full_group = existing.get("group_status") != GROUP_STATUS_ACTIVE or rem_people <= 0
        if is_full_group:
            has_full_reward_slot = bool(
                offer["grace_reward_cards"] > 0
                or (is_resubmit and prev_is_starter and offer["is_full_grace"])
            )
            can_claim_full = bool(
                existing.get("group_status") == GROUP_STATUS_FULL
                and offer["is_full_grace"]
                and has_viewer_click
                and has_full_reward_slot
            )
            if not can_claim_full:
                if any_click > 0 or is_resubmit:
                    raise GroupHelpInputError(
                        f"该拼团已满员且超过补领时间，无法在线领卡。如确认已真实参团，请添加官方客服微信 {OFFICIAL_SUPPORT_WECHAT} 附参团截图，客服会为您核实补卡",
                        error_code="claim_needs_support",
                    )
                raise ValueError("该拼团已满员，无法再申请必成卡")

        if has_real_reward:
            is_starter_bonus = False
            reward_cards = configured_reward
        elif is_full_group and configured_reward > 0 and offer["grace_reward_cards"] > 0:
            is_starter_bonus = False
            reward_cards = configured_reward
        elif (not guard.get("has_used_help_card")) or (is_resubmit and prev_is_starter):
            is_starter_bonus = True
            reward_cards = STARTER_HELP_CARD_BONUS
        else:
            raise ValueError("该团未带「必成卡」标志，拼单不发卡，请认准带「必成卡」标志的团")

        if is_starter_bonus and same_ip_creator:
            raise GroupHelpInputError(
                "同一网络下暂不支持领取普通团的新人卡，去大厅挑其他拼友的团帮拼吧",
                error_code="same_ip_starter_forbidden",
            )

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

        block_code, block_msg, block_status = self._get_viewer_claim_block_reason(
            clean_uid, clean_ip, guard=guard if guard.get("logged_in") else None, is_resubmit=is_resubmit, now=now
        )
        if block_code:
            raise GroupHelpPermissionError(
                block_msg,
                error_code=block_code,
                status_code=block_status,
            )

        if not guard.get("logged_in"):
            # 所有只读业务校验全部通过后，再按需分配初始账号，绝不为过期/无卡/超限点击制造孤儿账号
            clean_uid, issued_auth_token = self._issue_initial_account(client_ip=client_ip)
            guard = self.get_viewer_guard(clean_uid)

        week_start = current_beijing_week_start_ts(now)
        weekly_distinct_nicks_count = self._check_and_count_weekly_nick(clean_uid, clean_nick, week_start)

        if raw_nick:
            self.user_repo.update_pdd_nick(clean_uid, clean_nick)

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
        new_guard = self.get_viewer_guard(clean_uid)

        res_payload: Dict[str, Any] = {
            "claim": format_claim_doc(claim),
            "data": format_group_doc(
                existing,
                now=now,
                viewer_uid=clean_uid,
                viewer_starter_eligible=not bool(new_guard.get("has_used_help_card")),
                pending_claim_count=pending_cnt,
            ),
            "viewer_guard": new_guard,
        }
        if issued_auth_token:
            res_payload["auth_token"] = issued_auth_token
        return res_payload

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
        weekly_distinct_nicks_count = self._check_and_count_weekly_nick(clean_uid, clean_nick, week_start)

        updated_user = self.user_repo.update_pdd_nick(clean_uid, clean_nick)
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
            "viewer_guard": self._build_guard_from_user(updated_user),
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
        """团长在【我的团】核对拼多多后确认或驳回帮拼领卡申请（统一走唯一账本入口）。"""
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
            if clean_uid and helper_uid and helper_uid == clean_uid:
                raise ValueError("不能确认自己的帮拼申请")

            outcome = settle_claim_confirmed(
                self.repo.col,
                self.claim_repo.col,
                self.user_repo.col,
                claim=claim,
                group_doc=existing,
                resolve_by_uid=clean_uid,
                resolve_source=HELPER_SOURCE_OWNER_CONFIRM,
                now=now,
                decrement_remain=True,
            )
            if not outcome["ok"]:
                if outcome["reason"] == "self_claim_forbidden":
                    raise ValueError("不能确认自己的帮拼申请")
                if outcome["reason"] == "insufficient_escrow":
                    raise GroupHelpInputError(
                        "该团已发完本次设定的全部必成卡，无法再额外发卡",
                        error_code="insufficient_escrow_for_confirm",
                    )
                raise ValueError("该帮拼申请已处理，无需重复操作")

            updated_group = outcome["group"] or existing
            if (
                updated_group.get("group_status") in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED)
                or int(updated_group.get("remain_people") or 0) <= 0
            ):
                self._refund_group_escrow(gid, now=now)
                updated_group = self.repo.get_by_group_order_id(gid) or updated_group

            pending_cnt = self.claim_repo.count_pending_by_group_ids([gid])
            return {
                "claim": format_claim_doc(outcome["claim"]),
                "granted_cards": outcome["granted_cards"],
                "data": format_group_doc(
                    updated_group,
                    now=now,
                    viewer_uid=clean_uid,
                    pending_claim_count=pending_cnt,
                    viewer_is_owner=True,
                ),
                "viewer_guard": self.get_viewer_guard(clean_uid),
            }

        transitioned = settle_claim_rejected(
            self.claim_repo.col,
            claim_id=claim_id,
            resolve_by_uid=clean_uid,
            resolve_source=HELPER_SOURCE_OWNER_CONFIRM,
            now=now,
        )
        if not transitioned:
            raise ValueError("该帮拼申请已处理，无需重复操作")

        updated_group = existing
        if (
            existing.get("group_status") in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED)
            or int(existing.get("remain_people") or 0) <= 0
            or float(existing.get("expires_at") or 0) <= now
        ):
            self._refund_group_escrow(gid, now=now)
            updated_group = self.repo.get_by_group_order_id(gid) or existing

        pending_cnt = self.claim_repo.count_pending_by_group_ids([gid])
        return {
            "claim": format_claim_doc(transitioned),
            "granted_cards": 0,
            "data": format_group_doc(
                updated_group,
                now=now,
                viewer_uid=clean_uid,
                pending_claim_count=pending_cnt,
                viewer_is_owner=True,
            ),
            "viewer_guard": self.get_viewer_guard(clean_uid),
        }

    def get_my_help_center(
        self,
        viewer_uid: Optional[str] = None,
        owner_tokens: Optional[Dict[str, str]] = None,
        token_expired: bool = False,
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
        for cl in my_submitted:
            if not cl.get("can_resubmit"):
                continue
            cgid = str(cl.get("group_order_id") or "").strip()
            gdoc = self.repo.get_by_group_order_id(cgid) if cgid else None
            if not gdoc:
                cl["can_resubmit"] = False
                cl["needs_support"] = True
                continue
            g_expires = float(gdoc.get("expires_at") or 0)
            g_status = str(gdoc.get("group_status") or GROUP_STATUS_ACTIVE)
            g_rem = int(gdoc.get("remain_people") if gdoc.get("remain_people") is not None else 1)
            g_rem_sec = max(0, int(g_expires - now))
            if g_expires <= now or g_status == GROUP_STATUS_EXPIRED:
                cl["can_resubmit"] = False
                cl["needs_support"] = True
                continue
            if g_status != GROUP_STATUS_ACTIVE or g_rem <= 0:
                offer = evaluate_group_reward_offer(
                    gdoc,
                    effective_status=g_status,
                    remain_people=g_rem,
                    remaining_seconds=g_rem_sec,
                    is_owner=False,
                    viewer_starter_eligible=bool(cl.get("is_starter_bonus")),
                    current_ts=now,
                )
                has_full_slot = bool(
                    g_status == GROUP_STATUS_FULL
                    and offer["is_full_grace"]
                    and (offer["grace_reward_cards"] > 0 or bool(cl.get("is_starter_bonus")))
                )
                if not has_full_slot:
                    cl["can_resubmit"] = False
                    cl["needs_support"] = True

        user = self.user_repo.get_user_by_uid(clean_uid) if clean_uid else None
        guard = self._build_guard_from_user(
            user,
            token_expired=(True if (clean_uid and not user) else token_expired),
            pending_owner_cnt=len(pending_claims),
        )
        formatted_owner_groups: List[Dict[str, Any]] = []
        for g in owner_groups:
            og_gid = str(g.get("group_order_id") or "").strip()
            fmt_g = format_group_doc(
                g,
                now=now,
                viewer_uid=clean_uid,
                pending_claim_count=len(pending_by_group.get(og_gid, [])),
                viewer_is_owner=True,
            )
            matched_gid = str(g.get("matched_group_order_id") or "").strip()
            if fmt_g["group_status"] == "pending_confirm":
                fmt_g["matched_group"] = None
                if matched_gid:
                    matched_doc = self.repo.get_by_group_order_id(matched_gid)
                    if (
                        matched_doc
                        and matched_doc.get("parse_status") == "parsed"
                        and matched_doc.get("group_status") == "active"
                        and int(matched_doc.get("remain_people") or 0) > 0
                        and float(matched_doc.get("expires_at") or 0) > now
                    ):
                        fmt_g["matched_group"] = format_group_doc(
                            matched_doc,
                            now=now,
                            viewer_uid=clean_uid,
                            viewer_starter_eligible=not bool(guard.get("has_used_help_card")),
                            pending_claim_count=self.claim_repo.count_pending_by_group_ids([matched_gid]),
                        )
            formatted_owner_groups.append(fmt_g)

        return {
            "viewer_guard": guard,
            "owner_groups": formatted_owner_groups,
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
        client_ip: str = "",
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
                    existing,
                    now=now,
                    viewer_uid=verified_uid,
                    viewer_starter_eligible=starter_eligible,
                    viewer_is_owner=is_owner,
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
                        updated,
                        now=now,
                        viewer_uid=verified_uid,
                        viewer_starter_eligible=starter_eligible,
                        viewer_is_owner=is_owner,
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
                saboteur_uid, saboteur_ip = self.repo.pop_last_takedown_info(
                    group_order_id, exclude_uid=verified_uid
                )
                if saboteur_uid:
                    self.user_repo.inc_false_group_takedown(saboteur_uid, group_order_id)
                    penalized_saboteur = True
                if is_public_client_ip(saboteur_ip):
                    cur_ip_strikes = int(self._ip_takedown_strikes.get(saboteur_ip) or 0) + 1
                    self._ip_takedown_strikes.set(saboteur_ip, cur_ip_strikes)
                    if cur_ip_strikes >= PERMANENT_BAN_STRIKES:
                        self._ip_takedown_bans.set(saboteur_ip, now)
                        logger.warning(
                            "【多人团防破坏封禁】公网IP[%s] 累计误标[%d]次，暂停下架他人拼团24小时（最近涉事团单[%s] 涉事账号[%s]）",
                            saboteur_ip,
                            cur_ip_strikes,
                            group_order_id,
                            saboteur_uid or "-",
                        )
                    penalized_saboteur = True
            new_guard = self.get_viewer_guard(verified_uid)
            return (
                {
                    "data": format_group_doc(
                        updated,
                        now=now,
                        viewer_uid=verified_uid,
                        viewer_starter_eligible=not bool(new_guard.get("has_used_help_card")),
                        viewer_is_owner=is_owner,
                    ),
                    "penalized_saboteur": penalized_saboteur,
                    "viewer_guard": new_guard,
                }
                if updated
                else None
            )

        if is_takedown_feedback(existing, act, remain_people):
            recent_ts: List[float] = []
            ip_recent_ts: List[float] = []
            issued_auth_token = ""
            clean_ip = str(client_ip or "").strip()
            use_ip_guard = is_public_client_ip(clean_ip)
            if not is_owner:
                if use_ip_guard:
                    if self._ip_takedown_bans.get(clean_ip):
                        raise GroupHelpPermissionError(
                            "当前网络因多次误标他人拼团下架，24 小时内暂不可再点「人已满 / 已失效」（浏览、参团、发团都照常使用）",
                            error_code="takedown_banned",
                            status_code=403,
                        )
                    ip_allowed, ip_recent_ts = self._ip_takedown_limiter.check(clean_ip, now=now)
                    if not ip_allowed:
                        raise GroupHelpPermissionError(
                            "当前网络短时间内下架他人拼团过于频繁，请稍后再试",
                            error_code="takedown_rate_limited",
                            status_code=429,
                        )
                if not guard["logged_in"]:
                    verified_uid, issued_auth_token = self._issue_initial_account(client_ip=client_ip)
                    guard = self.get_viewer_guard(verified_uid)
                if not guard["can_takedown"]:
                    raise GroupHelpPermissionError(
                        guard["reason"], error_code="takedown_banned", status_code=403
                    )
                allowed, recent_ts = self._takedown_limiter.check(verified_uid, now=now)
                if not allowed:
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
                operator_ip=clean_ip,
                is_owner=is_owner,
            )
            if not is_owner and updated:
                if verified_uid:
                    self._takedown_limiter.record(verified_uid, recent_ts, now=now)
                if use_ip_guard:
                    self._ip_takedown_limiter.record(clean_ip, ip_recent_ts, now=now)
                logger.info(
                    "【多人团他人下架审计】团单[%s] 动作[%s] 操作账号[%s] 来源IP[%s]",
                    group_order_id,
                    act,
                    verified_uid or "-",
                    clean_ip or "-",
                )
            refunded_cards = 0
            if updated and updated.get("group_status") in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED):
                if int(updated.get("escrow_cards") or 0) > 0:
                    refunded_cards = self._refund_group_escrow(group_order_id, now=now)
                    updated = self.repo.get_by_group_order_id(group_order_id) or updated
            if not updated:
                return None
            out: Dict[str, Any] = {
                "data": format_group_doc(
                    updated, now=now, viewer_uid=verified_uid, viewer_is_owner=is_owner
                ),
                "penalized_saboteur": False,
                "refunded_cards": refunded_cards,
                "pending_refund_cards": (
                    max(0, int(updated.get("escrow_cards") or 0))
                    if (updated.get("group_status") == GROUP_STATUS_FULL and refunded_cards == 0)
                    else 0
                ),
                "viewer_guard": self.get_viewer_guard(verified_uid),
            }
            if issued_auth_token:
                out["auth_token"] = issued_auth_token
            return out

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
                    updated,
                    now=now,
                    viewer_uid=verified_uid,
                    viewer_starter_eligible=starter_eligible,
                    viewer_is_owner=is_owner,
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
