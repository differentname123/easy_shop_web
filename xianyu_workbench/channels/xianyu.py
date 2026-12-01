# -*- coding: utf-8 -*-
"""闲鱼销售渠道适配器：服务端托管隔离目录、扫码登录、在线检测与真实在售同步。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple
from urllib.parse import urlsplit
import uuid

from PIL import Image

from ..client.seller import (
    XianyuSellerSession,
    check_login_status,
    downshelf_item,
    get_selling_items,
    publish_item,
)
from ..client.session import (
    GOOFISH_PERSONAL_URL,
    XianyuLockTimeoutError,
    _acquire_serial_browser_lock,
    _attach_auth_tracker,
    _detach_tracker_from_context,
    _extract_risk_reasons,
    launch_persistent_context,
    sync_playwright,
)
from .base import (
    ChannelAccountStatus,
    ChannelCapabilities,
    ChannelSyncResult,
    QrLoginSnapshot,
    SellingChannel,
)

logger = logging.getLogger("xianyu_workbench.channels.xianyu")

QR_LOGIN_TIMEOUT_SEC = 300.0
MAX_ACTIVE_QR_SESSIONS = 3

_EXTRA_VERIFY_URL_TOKENS: Tuple[str, ...] = (
    "aq.taobao.com",
    "/iv/",
    "identity_verify",
    "face_verify",
    "biometric",
    "havanaone/login/validate",
    "sec.taobao.com",
    "punish",
    "baxia",
)

_AUTH_ONLY_HOSTS = frozenset({
    "passport.goofish.com",
    "login.taobao.com",
    "passport.taobao.com",
    "aq.taobao.com",
    "sec.taobao.com",
})


def _has_gui_display() -> bool:
    """判断当前运行环境是否具备桌面图形显示能力（Linux 无 DISPLAY/WAYLAND_DISPLAY 时回退无头）。"""
    if os.name == "nt" or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _qr_login_headless() -> bool:
    """
    控制登录浏览器是否无头运行：
    - 显式环境变量 `XY_QR_LOGIN_HEADLESS=1/0` 优先级最高；
    - 未显式设置时，桌面环境默认弹出真实浏览器（False），便于人工处理滑块/短信/多次安全验证；
    - 无头服务器环境（Linux 无 DISPLAY/WAYLAND_DISPLAY）自动安全回退无头（True）。
    """
    raw = str(os.environ.get("XY_QR_LOGIN_HEADLESS", "") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return not _has_gui_display()


def _is_verifying_or_auth_url(url: str) -> bool:
    """判断当前页面 URL 是否仍处于淘宝/闲鱼登录页或二次安全验证流程中。"""
    raw = str(url or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if any(tok in low for tok in _EXTRA_VERIFY_URL_TOKENS):
        return True
    host = (urlsplit(low).hostname or "").strip(".")
    return host in _AUTH_ONLY_HOSTS


def _is_closed_target_error(exc: Exception) -> bool:
    """判断异常是否由用户手动关闭浏览器窗口/标签页引起。"""
    low = str(exc or "").lower()
    return "closed" in low and any(tok in low for tok in ("target", "page", "context", "browser"))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _format_qr_png(raw_png: bytes) -> bytes:
    """放大二维码并补齐白色静区，确保手机相册保存后易于闲鱼 App 识别。"""
    with Image.open(io.BytesIO(raw_png)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        target = 280
        if max(w, h) < target and min(w, h) > 0:
            scale = max(1, (target + min(w, h) - 1) // min(w, h))
            rgb = rgb.resize((w * scale, h * scale), Image.Resampling.NEAREST)
        pad = 20
        canvas = Image.new("RGB", (rgb.width + pad * 2, rgb.height + pad * 2), (255, 255, 255))
        canvas.paste(rgb, (pad, pad))
        buf = io.BytesIO()
        canvas.save(buf, format="PNG")
        return buf.getvalue()


def _rename_with_retry(src: Path, dst: Path, attempts: int = 8, delay_sec: float = 0.25) -> None:
    """等待 Chrome 子进程在关闭后彻底释放 Windows 目录句柄，再执行原子改名。"""
    last_err: Optional[OSError] = None
    for i in range(max(1, attempts)):
        try:
            src.rename(dst)
            return
        except OSError as exc:
            last_err = exc
            if i + 1 < attempts:
                time.sleep(delay_sec)
    assert last_err is not None
    raise last_err


def _replace_profile_dir(staging_dir: Path, target_dir: Path) -> None:
    """用扫码登录成功的全新目录原子替换正式托管目录，失败时自动回滚旧目录。"""
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    backup_dir: Optional[Path] = None
    if target_dir.exists():
        backup_dir = target_dir.with_name(f"{target_dir.name}.bak_{uuid.uuid4().hex[:6]}")
        _rename_with_retry(target_dir, backup_dir)
    try:
        _rename_with_retry(staging_dir, target_dir)
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
            try:
                _rename_with_retry(backup_dir, target_dir)
            except Exception:
                pass
        raise
    if backup_dir is not None and backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)


class _XianyuQrLoginWorker:
    """单线程独占 Playwright 生命周期的闲鱼登录工作器（默认桌面有头弹窗，支持多步人工验证）。"""

    def __init__(
        self,
        *,
        session_id: str,
        owner: str,
        profile_dir: Path,
        timeout_sec: float = QR_LOGIN_TIMEOUT_SEC,
        headless: Optional[bool] = None,
        on_before_replace: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.session_id = session_id
        self.owner = owner
        self.profile_dir = profile_dir
        self.timeout_sec = max(30.0, float(timeout_sec or QR_LOGIN_TIMEOUT_SEC))
        self.headless = _qr_login_headless() if headless is None else bool(headless)
        self._on_before_replace = on_before_replace
        self.deadline = time.monotonic() + self.timeout_sec

        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._state = "starting"
        self._message = (
            "正在打开闲鱼登录页..."
            if self.headless
            else "正在弹出浏览器并加载闲鱼登录页..."
        )
        self._qr_bytes: Optional[bytes] = None
        self._qr_version = ""
        self._account_id = ""
        self._nickname = ""
        self._error_code = ""
        self._thread = threading.Thread(
            target=self._run,
            name=f"xy-qr-{session_id}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            if not self._is_terminal_state(self._state):
                self._state = "cancelled"
                self._message = "已取消扫码登录"
                self._qr_bytes = None
                self._qr_version = ""

    def join(self, timeout: float = 2.0) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    @staticmethod
    def _is_terminal_state(state: str) -> bool:
        return state in ("success", "expired", "risk_blocked", "error", "cancelled")

    def is_active(self) -> bool:
        with self._lock:
            return not self._is_terminal_state(self._state) and self._thread.is_alive()

    def snapshot(self) -> QrLoginSnapshot:
        with self._lock:
            rem = max(0, int(round(self.deadline - time.monotonic())))
            return QrLoginSnapshot(
                session_id=self.session_id,
                channel="xianyu",
                state=self._state,
                message=self._message,
                has_qr=bool(self._qr_bytes),
                qr_version=self._qr_version,
                account_id=self._account_id,
                nickname=self._nickname,
                error_code=self._error_code,
                expires_in_sec=0 if self._is_terminal_state(self._state) else rem,
                browser_visible=not self.headless,
            )

    def qr_bytes(self) -> Optional[bytes]:
        with self._lock:
            return self._qr_bytes

    def _set_state(
        self,
        state: str,
        message: str,
        *,
        qr_bytes: Optional[bytes] = None,
        clear_qr: bool = False,
        account_id: Optional[str] = None,
        nickname: Optional[str] = None,
        error_code: Optional[str] = None,
    ) -> None:
        with self._lock:
            if self._cancel_event.is_set() and state != "cancelled":
                return
            self._state = state
            self._message = message
            if clear_qr:
                self._qr_bytes = None
                self._qr_version = ""
            elif qr_bytes is not None:
                self._qr_bytes = qr_bytes
                self._qr_version = hashlib.sha1(qr_bytes).hexdigest()[:12]
            if account_id is not None:
                self._account_id = account_id
            if nickname is not None:
                self._nickname = nickname
            if error_code is not None:
                self._error_code = error_code

    @staticmethod
    def _find_login_frame(page: Any) -> Any:
        for f in getattr(page, "frames", None) or []:
            url = str(getattr(f, "url", "") or "")
            if "passport.goofish.com/mini_login" in url or "login.taobao.com" in url:
                return f
        return None

    @staticmethod
    def _read_cookies(context: Any) -> Dict[str, str]:
        return {
            c["name"]: c["value"]
            for c in (context.cookies() or [])
            if isinstance(c, dict) and c.get("name") and c.get("value")
        }

    def _capture_qr_png(self, login_frame: Any) -> Optional[bytes]:
        for selector in ("#qrcode-img", "div.qrcode-img", "#qrcode-img canvas"):
            try:
                loc = login_frame.locator(selector).first
                if loc.count() <= 0:
                    continue
                box = loc.bounding_box()
                if not box or box.get("width", 0) < 60 or box.get("height", 0) < 60:
                    continue
                raw = loc.screenshot(type="png")
                if raw:
                    return _format_qr_png(raw)
            except Exception:
                continue
        return None

    def _click_keep_login_if_visible(self, login_frame: Any) -> bool:
        # 必须点击扫码区内的「保持」按钮；若错过倒计时，闲鱼会在该目录永久记住「不保持」
        for sel in (
            ".qrcode-login button.keep-login-confirm-btn.primary",
            "button.keep-login-confirm-btn.primary",
            "button.keep-login-confirm-btn",
        ):
            try:
                btn = login_frame.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    txt = str(btn.inner_text() or "").strip()
                    if "不保持" not in txt:
                        btn.click()
                        return True
            except Exception:
                continue
        try:
            btns = login_frame.locator("button")
            cnt = min(int(btns.count() or 0), 8)
            for idx in range(cnt):
                cand = btns.nth(idx)
                try:
                    if not cand.is_visible():
                        continue
                    txt = str(cand.inner_text() or "").strip()
                    if txt in ("保持", "保持登录", "保持登录状态"):
                        cand.click()
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    @staticmethod
    def _is_post_login_ready(
        cookies: Dict[str, str],
        auth_tracker: Dict[str, Any],
        login_frame: Any,
        frame_text: str = "",
        page_url: str = "",
    ) -> bool:
        if _is_verifying_or_auth_url(page_url):
            return False
        unb = str(cookies.get("unb") or auth_tracker.get("user_id") or "").strip()
        if not unb or not cookies.get("cookie2"):
            return False
        if login_frame is None:
            return True
        has_persistent_sso = bool(cookies.get("havana_lgc2_77") or cookies.get("_hvn_lgc_"))
        return bool(has_persistent_sso and "保持登录状态" not in str(frame_text or ""))

    @staticmethod
    def _detect_extra_verification_from_signals(
        urls: List[str],
        texts: List[str],
        *,
        qr_visible: bool,
    ) -> Optional[Tuple[str, str]]:
        """识别扫码确认后的二次安全验证（严格避开正常登录页的“短信登录/手机扫码安全登录”字样）。"""
        combined = "\n".join(str(t or "") for t in texts if str(t or "").strip())
        if combined:
            if any(kw in combined for kw in ("扫脸", "刷脸", "人脸识别", "人脸验证", "人脸核验", "实人认证", "面部识别")):
                return (
                    "FACE_VERIFY_REQUIRED",
                    "闲鱼要求扫脸/人脸安全验证，网页静默扫码无法完成，请用本机浏览器手动登录后再点「检测在线」",
                )
            if any(
                kw in combined
                for kw in (
                    "安全验证",
                    "身份验证",
                    "验证身份",
                    "账号保护",
                    "校验身份",
                    "拖动滑块",
                    "向右滑动",
                    "请按住滑块",
                    "点击完成验证",
                    "扫码验证",
                )
            ):
                return (
                    "EXTRA_VERIFY_REQUIRED",
                    "闲鱼要求额外安全验证（滑块/身份校验），网页静默扫码无法完成，请用本机浏览器手动登录后再点「检测在线」",
                )
            if (not qr_visible) and any(
                kw in combined
                for kw in ("短信验证", "手机校验", "验证码已发送", "输入短信验证码", "获取短信验证码", "手机验证")
            ):
                return (
                    "SMS_VERIFY_REQUIRED",
                    "闲鱼要求短信/手机验证码二次校验，网页静默扫码无法完成，请用本机浏览器手动登录后再点「检测在线」",
                )

        for u in urls:
            low = str(u or "").lower()
            if not low or "mini_login" in low:
                continue
            if any(tok in low for tok in _EXTRA_VERIFY_URL_TOKENS):
                return (
                    "EXTRA_VERIFY_REQUIRED",
                    "闲鱼跳转到了额外安全验证页面（如扫脸/身份校验），网页静默扫码无法完成，请用本机浏览器手动登录后再点「检测在线」",
                )
        return None

    def _is_qr_visible(self, login_frame: Any) -> bool:
        for selector in ("#qrcode-img", "div.qrcode-img", "#qrcode-img canvas"):
            try:
                loc = login_frame.locator(selector).first
                if loc.count() <= 0 or not loc.is_visible():
                    continue
                box = loc.bounding_box()
                if box and box.get("width", 0) >= 60 and box.get("height", 0) >= 60:
                    return True
            except Exception:
                continue
        return False

    def _collect_extra_verification(
        self,
        page: Any,
        login_frame: Any,
        frame_text: str,
        *,
        qr_visible: bool,
    ) -> Optional[Tuple[str, str]]:
        urls: List[str] = []
        texts: List[str] = []
        if frame_text:
            texts.append(frame_text)
        try:
            if getattr(page, "url", None):
                urls.append(str(page.url))
            for f in getattr(page, "frames", None) or []:
                f_url = str(getattr(f, "url", "") or "")
                if f_url:
                    urls.append(f_url)
                if f is login_frame or "mini_login" in f_url or "xdomain-storage" in f_url:
                    continue
                if "goofish.com" in f_url or "taobao.com" in f_url or "aq.taobao.com" in f_url:
                    sub_txt = self._read_frame_status_text(f)
                    if sub_txt:
                        texts.append(sub_txt)
        except Exception:
            pass
        if login_frame is None or not qr_visible:
            try:
                main_txt = str(page.evaluate("() => (document.body ? document.body.innerText : '').trim()") or "")
                if main_txt:
                    texts.append(main_txt)
            except Exception:
                pass
        return self._detect_extra_verification_from_signals(urls, texts, qr_visible=qr_visible)

    def _read_frame_status_text(self, login_frame: Any) -> str:
        try:
            return str(
                login_frame.evaluate("() => (document.body ? document.body.innerText : '').trim()") or ""
            )
        except Exception:
            return ""

    @staticmethod
    def _is_page_closed(page: Any) -> bool:
        fn = getattr(page, "is_closed", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return True
        return False

    @classmethod
    def _open_pages(cls, context: Any) -> List[Any]:
        return [
            pg
            for pg in list(getattr(context, "pages", None) or [])
            if not cls._is_page_closed(pg)
        ]

    def _collect_risk_and_verify(
        self,
        open_pages: List[Any],
        page: Any,
        auth_tracker: Dict[str, Any],
        login_frame: Any,
        frame_text: str,
        *,
        qr_visible: bool,
    ) -> Tuple[List[str], Optional[Tuple[str, str]]]:
        risk: List[str] = []
        for p_item in open_pages:
            risk = _extract_risk_reasons(p_item, auth_tracker)
            if risk:
                break
        extra_verify = self._collect_extra_verification(
            page,
            login_frame,
            frame_text,
            qr_visible=qr_visible,
        )
        if extra_verify is None:
            for alt_p in reversed(open_pages):
                if alt_p is page:
                    continue
                extra_verify = self._collect_extra_verification(
                    alt_p,
                    None,
                    "",
                    qr_visible=False,
                )
                if extra_verify is not None:
                    break
        return risk, extra_verify

    @staticmethod
    def _format_headed_verify_message(
        extra_verify: Optional[Tuple[str, str]],
        risk: List[str],
    ) -> str:
        if extra_verify is not None:
            code = extra_verify[0]
            if code == "FACE_VERIFY_REQUIRED":
                return "闲鱼需要扫脸/人脸安全验证，请在弹出的浏览器窗口中按提示操作，完成后将自动继续"
            if code == "SMS_VERIFY_REQUIRED":
                return "闲鱼需要短信/手机验证码校验，请在弹出的浏览器窗口中填写并提交（支持多次验证），完成后将自动继续"
        if risk:
            return "检测到滑块/安全风控校验，请在弹出的浏览器窗口中手动完成验证（支持多次验证），完成后将自动继续"
        return "检测到额外安全验证（滑块/短信/身份校验等），请在弹出的浏览器窗口中手动处理，完成后将自动继续"

    def _settle_post_login(
        self,
        context: Any,
        page: Any,
        auth_tracker: Dict[str, Any],
        cookies: Dict[str, str],
        unb: str,
        *,
        use_headless: bool,
    ) -> Tuple[str, Any]:
        """核验长效登录凭证与昵称；有头模式下若触发二次验证则退回主循环交由人工继续处理。"""
        self._set_state("scanned", "已确认登录，正在校验长效凭证...", clear_qr=True)
        has_persistent_sso = bool(
            cookies.get("havana_lgc2_77") or cookies.get("_hvn_lgc_")
        )
        settle_deadline = time.monotonic() + 6.0
        while time.monotonic() < settle_deadline and not self._cancel_event.is_set():
            open_now = self._open_pages(context)
            if not open_now:
                self._set_state(
                    "cancelled",
                    "浏览器登录窗口已关闭，登录已取消",
                    clear_qr=True,
                    error_code="WINDOW_CLOSED",
                )
                return "terminal", None
            if page not in open_now:
                page = open_now[-1]
            lf_now = self._find_login_frame(page)
            if lf_now is not None:
                self._click_keep_login_if_visible(lf_now)
            if not use_headless:
                ft_now = self._read_frame_status_text(lf_now) if lf_now is not None else ""
                qv_now = self._is_qr_visible(lf_now) if lf_now is not None else False
                risk_now, extra_now = self._collect_risk_and_verify(
                    open_now, page, auth_tracker, lf_now, ft_now, qr_visible=qv_now
                )
                auth_url_now = any(
                    _is_verifying_or_auth_url(getattr(p_item, "url", ""))
                    for p_item in open_now
                )
                if risk_now or extra_now is not None or (lf_now is None and auth_url_now):
                    auth_tracker["risk_rets"].clear()
                    return "verify_continue", self._format_headed_verify_message(extra_now, risk_now)
            cookies = self._read_cookies(context)
            has_persistent_sso = bool(
                cookies.get("havana_lgc2_77") or cookies.get("_hvn_lgc_")
            )
            if has_persistent_sso and auth_tracker.get("display_name"):
                break
            page.wait_for_timeout(300)

        if self._cancel_event.is_set():
            return "terminal", None

        if (not has_persistent_sso) and (not use_headless):
            auth_tracker["risk_rets"].clear()
            try:
                page.goto(GOOFISH_PERSONAL_URL, wait_until="domcontentloaded")
                page.wait_for_timeout(1500)
            except Exception as exc:
                if _is_closed_target_error(exc):
                    raise
            open_now = self._open_pages(context)
            if not open_now:
                self._set_state(
                    "cancelled",
                    "浏览器登录窗口已关闭，登录已取消",
                    clear_qr=True,
                    error_code="WINDOW_CLOSED",
                )
                return "terminal", None
            if page not in open_now:
                page = open_now[-1]
            cookies = self._read_cookies(context)
            has_persistent_sso = bool(
                cookies.get("havana_lgc2_77") or cookies.get("_hvn_lgc_")
            )
            if not has_persistent_sso:
                lf_check = self._find_login_frame(page)
                ft_check = self._read_frame_status_text(lf_check) if lf_check is not None else ""
                qv_check = self._is_qr_visible(lf_check) if lf_check is not None else False
                risk_check, extra_check = self._collect_risk_and_verify(
                    open_now, page, auth_tracker, lf_check, ft_check, qr_visible=qv_check
                )
                if (
                    lf_check is not None
                    or risk_check
                    or extra_check is not None
                    or any(_is_verifying_or_auth_url(getattr(p_item, "url", "")) for p_item in open_now)
                ):
                    auth_tracker["risk_rets"].clear()
                    return (
                        "verify_continue",
                        "尚未检测到长效登录态，请在弹出的浏览器窗口中继续完成登录或验证（注意点击「保持登录」）",
                    )

        if not has_persistent_sso:
            logger.warning(
                f"[闲鱼扫码] 未获取到长效持久化 Cookie (havana_lgc2_77/_hvn_lgc_), owner={self.owner}"
            )
            self._set_state(
                "error",
                "未获取到闲鱼长效登录凭证（保持登录未生效），请重新登录并确认「保持登录状态」",
                clear_qr=True,
                error_code="NO_PERSISTENT_SESSION",
            )
            return "terminal", None

        if (not auth_tracker.get("display_name") or auth_tracker.get("expired_rets")) and not self._cancel_event.is_set():
            auth_tracker["risk_rets"].clear()
            try:
                page.goto(GOOFISH_PERSONAL_URL, wait_until="domcontentloaded")
                refresh_deadline = time.monotonic() + 3.5
                while time.monotonic() < refresh_deadline and not self._cancel_event.is_set():
                    if auth_tracker.get("display_name") or _extract_risk_reasons(page, auth_tracker):
                        break
                    page.wait_for_timeout(250)
            except Exception as exc:
                if (not use_headless) and _is_closed_target_error(exc):
                    raise
            open_now = self._open_pages(context)
            if not open_now:
                self._set_state(
                    "cancelled",
                    "浏览器登录窗口已关闭，登录已取消",
                    clear_qr=True,
                    error_code="WINDOW_CLOSED",
                )
                return "terminal", None
            if page not in open_now:
                page = open_now[-1]
            lf_after = self._find_login_frame(page)
            ft_after = self._read_frame_status_text(lf_after) if lf_after is not None else ""
            qv_after = self._is_qr_visible(lf_after) if lf_after is not None else False
            risk_after, extra_after = self._collect_risk_and_verify(
                open_now, page, auth_tracker, lf_after, ft_after, qr_visible=qv_after
            )
            auth_url_after = any(
                _is_verifying_or_auth_url(getattr(p_item, "url", ""))
                for p_item in open_now
            )
            if risk_after or extra_after is not None or (not use_headless and (lf_after is not None or auth_url_after)):
                if not use_headless:
                    auth_tracker["risk_rets"].clear()
                    return "verify_continue", self._format_headed_verify_message(extra_after, risk_after)
                if risk_after:
                    self._set_state(
                        "risk_blocked",
                        f"触发闲鱼安全校验（{risk_after[0]}），已自动停止，请稍后再试",
                        clear_qr=True,
                        error_code="RISK_CONTROL_BLOCKED",
                    )
                    return "terminal", None
                assert extra_after is not None
                self._set_state("risk_blocked", extra_after[1], clear_qr=True, error_code=extra_after[0])
                return "terminal", None
            cookies = self._read_cookies(context)
            unb = str(cookies.get("unb") or auth_tracker.get("user_id") or unb).strip()

        page.wait_for_timeout(500)
        return "ok", {
            "account_id": unb,
            "nickname": str(auth_tracker.get("display_name") or "").strip(),
        }

    def _run(self) -> None:
        if sync_playwright is None:
            self._set_state(
                "error",
                "Playwright 未安装，无法发起扫码登录",
                clear_qr=True,
                error_code="PLAYWRIGHT_MISSING",
            )
            return

        use_headless = self.headless
        profile_str = str(self.profile_dir)
        # 每次登录均从全新的临时目录启动，确保必弹「保持登录状态」且不被历史「不保持」污染
        staging_dir = self.profile_dir.with_name(f"{self.profile_dir.name}.staging_{self.session_id}")
        pending_success: Optional[Dict[str, str]] = None

        try:
            with _acquire_serial_browser_lock(
                user_data_dir=profile_str,
                task_name="qr_login",
                lock_timeout_sec=15.0,
                lock_scope="profile",
            ):
                if self._cancel_event.is_set():
                    return
                self.deadline = time.monotonic() + self.timeout_sec
                staging_dir.mkdir(parents=True, exist_ok=True)
                with sync_playwright() as p:
                    context = None
                    auth_tracker: Optional[Dict[str, Any]] = None
                    on_page_cb = None
                    try:
                        context = launch_persistent_context(
                            p, user_data_dir=str(staging_dir), headless=use_headless
                        )
                        context.set_default_timeout(30_000)
                        context.set_default_navigation_timeout(30_000)
                        page = context.pages[0] if context.pages else context.new_page()
                        if not use_headless and hasattr(page, "bring_to_front"):
                            try:
                                page.bring_to_front()
                            except Exception:
                                pass
                        auth_tracker = _attach_auth_tracker(page)
                        if hasattr(context, "on") and callable(auth_tracker.get("_on_response_cb")):
                            def _on_new_page(new_p):
                                new_p.on("response", auth_tracker["_on_response_cb"])
                            on_page_cb = _on_new_page
                            context.on("page", on_page_cb)

                        page.goto(GOOFISH_PERSONAL_URL, wait_until="domcontentloaded")
                        if not use_headless and hasattr(page, "bring_to_front"):
                            try:
                                page.bring_to_front()
                            except Exception:
                                pass
                        page.wait_for_timeout(2000)

                        last_qr_capture = 0.0
                        had_qr = False
                        qr_gone_since: Optional[float] = None
                        while not self._cancel_event.is_set():
                            if time.monotonic() >= self.deadline:
                                self._set_state("expired", "登录已超时，请重新发起登录", clear_qr=True, error_code="TIMEOUT")
                                return

                            open_pages = self._open_pages(context)
                            if not open_pages:
                                self._set_state(
                                    "cancelled",
                                    "浏览器登录窗口已关闭，登录已取消",
                                    clear_qr=True,
                                    error_code="WINDOW_CLOSED",
                                )
                                return
                            if page not in open_pages:
                                page = open_pages[-1]

                            cookies = self._read_cookies(context)
                            login_frame = self._find_login_frame(page)
                            if login_frame is None and len(open_pages) > 1:
                                for alt_p in reversed(open_pages):
                                    cand_f = self._find_login_frame(alt_p)
                                    if cand_f is not None:
                                        login_frame = cand_f
                                        page = alt_p
                                        break
                            unb = str(cookies.get("unb") or auth_tracker.get("user_id") or "").strip()
                            frame_text = self._read_frame_status_text(login_frame) if login_frame is not None else ""
                            qr_visible = self._is_qr_visible(login_frame) if login_frame is not None else False

                            if login_frame is not None and self._click_keep_login_if_visible(login_frame):
                                self._set_state("scanned", "已确认登录，正在保持长效登录...")
                                page.wait_for_timeout(600)
                                continue

                            risk, extra_verify = self._collect_risk_and_verify(
                                open_pages,
                                page,
                                auth_tracker,
                                login_frame,
                                frame_text,
                                qr_visible=qr_visible,
                            )
                            if risk or extra_verify is not None:
                                if use_headless:
                                    if risk:
                                        self._set_state(
                                            "risk_blocked",
                                            f"触发闲鱼安全校验（{risk[0]}），已自动停止，请稍后再试",
                                            clear_qr=True,
                                            error_code="RISK_CONTROL_BLOCKED",
                                        )
                                        return
                                    assert extra_verify is not None
                                    err_code, err_msg = extra_verify
                                    logger.warning(f"[闲鱼扫码] 触发额外安全验证 owner={self.owner} code={err_code}")
                                    self._set_state("risk_blocked", err_msg, clear_qr=True, error_code=err_code)
                                    return

                                # 有头弹窗模式：不中断浏览器，清除已触发的 MTOP 历史风控码，交由用户连续手动处理多次验证
                                auth_tracker["risk_rets"].clear()
                                qr_gone_since = None
                                png_during_verify = (
                                    self._capture_qr_png(login_frame)
                                    if (qr_visible and login_frame is not None and self.qr_bytes() is None)
                                    else None
                                )
                                self._set_state(
                                    "verifying",
                                    self._format_headed_verify_message(extra_verify, risk),
                                    qr_bytes=png_during_verify,
                                    clear_qr=not qr_visible,
                                )
                                page.wait_for_timeout(400)
                                continue

                            auth_url_pending = any(
                                _is_verifying_or_auth_url(getattr(p_item, "url", ""))
                                for p_item in open_pages
                            )
                            if (not auth_url_pending) and self._is_post_login_ready(
                                cookies,
                                auth_tracker,
                                login_frame,
                                frame_text,
                                str(getattr(page, "url", "") or ""),
                            ):
                                settle_status, settle_payload = self._settle_post_login(
                                    context,
                                    page,
                                    auth_tracker,
                                    cookies,
                                    unb,
                                    use_headless=use_headless,
                                )
                                if settle_status == "ok":
                                    pending_success = settle_payload
                                    break
                                if settle_status == "terminal":
                                    return
                                qr_gone_since = None
                                self._set_state(
                                    "verifying",
                                    str(settle_payload or "检测到安全验证，请在弹出的浏览器窗口中手动处理"),
                                    clear_qr=True,
                                )
                                page.wait_for_timeout(400)
                                continue

                            if (
                                not qr_visible
                                and not unb
                                and not any(k in frame_text for k in ("保持登录状态", "请在手机上确认登录", "扫描成功"))
                            ):
                                if qr_gone_since is None:
                                    qr_gone_since = time.monotonic()
                                elif use_headless and had_qr and (time.monotonic() - qr_gone_since >= 15.0):
                                    logger.warning(f"[闲鱼扫码] 二维码确认后滞留在未知验证步骤 owner={self.owner}")
                                    self._set_state(
                                        "risk_blocked",
                                        "手机确认后页面停留在了额外验证步骤（可能需要扫脸/滑块/验证码），网页静默扫码无法完成，请用本机浏览器手动登录后再点「检测在线」",
                                        clear_qr=True,
                                        error_code="EXTRA_VERIFY_REQUIRED",
                                    )
                                    return
                                elif (not use_headless) and (time.monotonic() - qr_gone_since >= 2.0):
                                    self._set_state(
                                        "verifying",
                                        "请在弹出的浏览器窗口中继续完成登录或安全验证（支持多次验证），完成后将自动保存",
                                        clear_qr=True,
                                    )
                            else:
                                qr_gone_since = None

                            if login_frame is not None:
                                txt = frame_text
                                if "保持登录状态" in txt:
                                    self._set_state("scanned", "已扫码，正在确认保持长效登录...")
                                elif "请在手机上确认登录" in txt or "扫描成功" in txt:
                                    self._set_state("scanned", "已扫码，请在手机闲鱼 App 点击确认登录")
                                elif "二维码已失效" in txt or "已过期" in txt:
                                    if use_headless:
                                        self._set_state("expired", "二维码已失效，请点击刷新重扫", clear_qr=True, error_code="QR_EXPIRED")
                                        return
                                    self._set_state(
                                        "verifying",
                                        "浏览器内二维码已失效，请在弹出浏览器中点击刷新二维码，或改用短信/密码登录",
                                        clear_qr=True,
                                    )
                                elif qr_visible and (
                                    time.monotonic() - last_qr_capture >= 2.5
                                    or self.qr_bytes() is None
                                    or self.snapshot().state != "waiting_scan"
                                ):
                                    png = self._capture_qr_png(login_frame)
                                    if png:
                                        had_qr = True
                                        last_qr_capture = time.monotonic()
                                        scan_msg = (
                                            "请用手机闲鱼 App 扫一扫，或长按保存二维码后在闲鱼相册扫码"
                                            if use_headless
                                            else "请用手机闲鱼 App 扫码，或在弹出的浏览器窗口中登录/处理多次安全验证"
                                        )
                                        self._set_state("waiting_scan", scan_msg, qr_bytes=png)
                            elif (not use_headless) and auth_url_pending:
                                self._set_state(
                                    "verifying",
                                    "正在浏览器中处理登录/安全验证，完成后将自动保存",
                                    clear_qr=True,
                                )

                            page.wait_for_timeout(400)
                    finally:
                        _detach_tracker_from_context(context, auth_tracker, on_page_cb)
                        if context is not None:
                            try:
                                context.close()
                            except Exception:
                                pass

                if pending_success and not self._cancel_event.is_set():
                    if callable(self._on_before_replace):
                        try:
                            self._on_before_replace(self.owner)
                        except Exception:
                            pass
                    _replace_profile_dir(staging_dir, self.profile_dir)
                    unb = pending_success["account_id"]
                    nick = pending_success["nickname"]
                    self._set_state(
                        "success",
                        f"已绑定闲鱼账号：{nick or unb}",
                        clear_qr=True,
                        account_id=unb,
                        nickname=nick,
                    )
        except XianyuLockTimeoutError:
            self._set_state(
                "error",
                "当前账号正在执行状态检测或同步，请几秒后再发起扫码",
                clear_qr=True,
                error_code="LOCK_TIMEOUT",
            )
        except Exception as exc:
            if self._cancel_event.is_set():
                self._set_state("cancelled", "已取消登录", clear_qr=True)
            elif (not use_headless) and _is_closed_target_error(exc):
                self._set_state(
                    "cancelled",
                    "浏览器登录窗口已关闭，登录已取消",
                    clear_qr=True,
                    error_code="WINDOW_CLOSED",
                )
            else:
                logger.exception(f"[闲鱼扫码登录异常] owner={self.owner}: {exc}")
                self._set_state(
                    "error",
                    f"闲鱼扫码绑定失败：{exc}",
                    clear_qr=True,
                    error_code="QR_WORKER_ERROR",
                )
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)


class XianyuChannelAdapter(SellingChannel):
    """闲鱼渠道实现。"""

    channel_code = "xianyu"
    channel_name = "闲鱼"
    capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )

    _UPLOAD_NAME_RE = re.compile(r"^upl_[0-9a-f]{16}\.jpg$")
    _DEAL_IMAGE_ID_RE = re.compile(r"^dsi_[0-9a-f]{20}$")
    _PUBFAIL_NAME_RE = re.compile(r"^pubfail_\d+_[0-9a-f]{8}\.jpg$")

    def __init__(
        self,
        profiles_root: Path,
        *,
        upload_dir: Optional[Path] = None,
        deal_image_dir: Optional[Path] = None,
        publish_fail_dir: Optional[Path] = None,
        login_timeout_sec: float = QR_LOGIN_TIMEOUT_SEC,
        headless: Optional[bool] = None,
    ) -> None:
        super().__init__(profiles_root)
        self.upload_dir = Path(upload_dir) if upload_dir is not None else None
        self.deal_image_dir = Path(deal_image_dir) if deal_image_dir is not None else None
        self.publish_fail_dir = Path(publish_fail_dir) if publish_fail_dir is not None else None
        self.login_timeout_sec = login_timeout_sec
        self.headless = headless
        self._sessions_lock = threading.Lock()
        self._sessions: Dict[str, _XianyuQrLoginWorker] = {}
        self._before_profile_replace_cb: Optional[Callable[[str], None]] = None
        self._live_status_probe_cb: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None

    def set_im_hooks(
        self,
        *,
        on_before_profile_replace: Optional[Callable[[str], None]] = None,
        live_status_probe: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    ) -> None:
        self._before_profile_replace_cb = on_before_profile_replace
        self._live_status_probe_cb = live_status_probe

    def _prune_inactive_locked(self) -> None:
        if len(self._sessions) <= 12:
            return
        finished = [sid for sid, w in self._sessions.items() if not w.is_active()]
        for sid in finished[: len(self._sessions) - 12]:
            self._sessions.pop(sid, None)

    def start_qr_login(self, username: str) -> QrLoginSnapshot:
        profile_dir = self.profile_dir_for(username)
        with self._sessions_lock:
            self._prune_inactive_locked()
            to_cancel = [w for w in self._sessions.values() if w.owner == username and w.is_active()]
            active_others = sum(
                1 for w in self._sessions.values() if w.owner != username and w.is_active()
            )
            if active_others >= MAX_ACTIVE_QR_SESSIONS:
                raise RuntimeError("当前扫码会话过多，请稍后再试")

        for old_worker in to_cancel:
            old_worker.cancel()
            old_worker.join(timeout=2.0)

        sid = f"qr_{uuid.uuid4().hex[:12]}"
        worker = _XianyuQrLoginWorker(
            session_id=sid,
            owner=username,
            profile_dir=profile_dir,
            timeout_sec=self.login_timeout_sec,
            headless=self.headless,
            on_before_replace=self._before_profile_replace_cb,
        )
        with self._sessions_lock:
            self._sessions[sid] = worker
        worker.start()
        return worker.snapshot()

    def _get_worker(self, username: str, session_id: str) -> Optional[_XianyuQrLoginWorker]:
        with self._sessions_lock:
            worker = self._sessions.get(str(session_id or "").strip())
            if worker is None or worker.owner != username:
                return None
            return worker

    def get_qr_login_status(self, username: str, session_id: str) -> Optional[QrLoginSnapshot]:
        worker = self._get_worker(username, session_id)
        return worker.snapshot() if worker else None

    def get_qr_image_bytes(self, username: str, session_id: str) -> Optional[bytes]:
        worker = self._get_worker(username, session_id)
        return worker.qr_bytes() if worker else None

    def cancel_qr_login(self, username: str, session_id: Optional[str] = None) -> bool:
        with self._sessions_lock:
            targets = [
                w
                for sid, w in self._sessions.items()
                if w.owner == username and (not session_id or sid == session_id)
            ]
        if not targets:
            return False
        for w in targets:
            w.cancel()
            w.join(timeout=2.0)
        return True

    @staticmethod
    def _friendly_error_message(error_code: str, default_msg: str) -> str:
        code = str(error_code or "").strip().upper()
        if code == "ACCOUNT_OFFLINE":
            return "账号未登录或已掉线，请点击「扫码绑定」重新登录"
        if code == "RISK_CONTROL_BLOCKED":
            return "触发闲鱼安全校验，已自动暂停，请稍后再试"
        if code == "LOCK_TIMEOUT":
            return "当前账号正在同步或检测中，请稍后再试"
        return default_msg

    def check_status(self, username: str) -> ChannelAccountStatus:
        if callable(self._live_status_probe_cb):
            try:
                live = self._live_status_probe_cb(username)
                if isinstance(live, dict) and live.get("im_state") == "online" and live.get("user_id"):
                    return ChannelAccountStatus(
                        channel=self.channel_code,
                        online=True,
                        account_id=str(live.get("user_id") or "").strip(),
                        nickname=str(live.get("nickname") or "").strip(),
                        error_code="",
                        message="账号在线（实时消息心跳在线）",
                        checked_at=_now_iso(),
                    )
            except Exception:
                pass
        profile_dir = self.profile_dir_for(username)
        res = check_login_status(
            user_data_dir=str(profile_dir),
            lock_timeout_sec=20.0,
            operation_timeout_sec=45.0,
            lock_scope="profile",
        )
        online = bool(res.get("ok"))
        err_code = "" if online else str(res.get("error_code") or "ACCOUNT_OFFLINE")
        msg = "账号在线" if online else self._friendly_error_message(err_code, "账号未登录或已掉线，请重新扫码绑定")
        return ChannelAccountStatus(
            channel=self.channel_code,
            online=online,
            account_id=str(res.get("unb") or "").strip(),
            nickname=str(res.get("nick") or "").strip(),
            error_code=err_code,
            message=msg,
            checked_at=_now_iso(),
        )

    def sync_selling_items(self, username: str) -> ChannelSyncResult:
        profile_dir = self.profile_dir_for(username)
        res = get_selling_items(
            user_data_dir=str(profile_dir),
            lock_timeout_sec=25.0,
            operation_timeout_sec=60.0,
            lock_scope="profile",
        )
        ok = bool(res.get("ok"))
        err_code = "" if ok else str(res.get("error_code") or "SYNC_FAILED")
        is_offline_err = bool(res.get("is_offline")) or err_code in (
            "ACCOUNT_OFFLINE",
            "RISK_CONTROL_BLOCKED",
        )
        # 仅当明确掉线/风控才标 online=False；列表拉取异常/锁超时保留账号在线态以防误触发扫码解绑
        still_online = True if ok else (
            not is_offline_err
            and (
                bool(res.get("unb"))
                or err_code.startswith("SYNC_")
                or err_code == "LOCK_TIMEOUT"
            )
        )
        raw_msg = str(res.get("message") or "").strip()
        msg = (
            "同步完成"
            if ok
            else (
                raw_msg
                if err_code.startswith("SYNC_") and raw_msg
                else self._friendly_error_message(err_code, raw_msg or "同步在售商品失败，请稍后重试")
            )
        )
        return ChannelSyncResult(
            ok=ok,
            channel=self.channel_code,
            online=still_online,
            account_id=str(res.get("unb") or "").strip(),
            nickname=str(res.get("nick") or "").strip(),
            error_code=err_code,
            message=msg,
            online_items=list(res.get("online_items") or []),
            sold_items=list(res.get("sold_items") or []),
            abnormal_items=list(res.get("abnormal_items") or []),
            group_counts=dict(res.get("group_counts") or {}),
            synced_at=_now_iso(),
        )

    def _resolve_publish_images(self, raw_images: Any) -> List[str]:
        """将素材库中的图片列表（远程 URL / 工作台本地上传 / 爆料实拍图）安全解析为可上传路径/URL。"""
        out: List[str] = []
        for entry in (raw_images or []):
            url = str(entry.get("url") if isinstance(entry, dict) else entry or "").strip()
            if not url:
                continue
            if url.startswith(("http://", "https://")):
                out.append(url)
                continue
            if url.startswith("/api/assets/uploads/") and self.upload_dir is not None:
                fname = url.rsplit("/", 1)[-1]
                if not self._UPLOAD_NAME_RE.fullmatch(fname):
                    raise ValueError(f"非法上传图片名: {fname}")
                base = self.upload_dir.resolve()
                cand = (base / fname).resolve()
                if cand.parent != base or not cand.is_file():
                    raise ValueError(f"本地上传图片不存在: {fname}")
                out.append(str(cand))
                continue
            if url.startswith("/api/deals/image/") and self.deal_image_dir is not None:
                img_id = url.rsplit("/", 1)[-1]
                if not self._DEAL_IMAGE_ID_RE.fullmatch(img_id):
                    raise ValueError(f"非法爆料图片ID: {img_id}")
                base = self.deal_image_dir.resolve()
                cand = (base / f"{img_id}.jpg").resolve()
                if cand.parent != base or not cand.is_file():
                    raise ValueError(f"本地爆料图片不存在: {img_id}")
                out.append(str(cand))
                continue
            raise ValueError(f"不支持的图片路径格式: {url}")
        if not out:
            raise ValueError("至少需要 1 张有效商品图片")
        return out

    def _format_publish_result(self, raw_res: Dict[str, Any], price: float) -> Dict[str, Any]:
        ok = bool(raw_res.get("ok"))
        err_code = "" if ok else str(raw_res.get("error_code") or "PUBLISH_FAILED")
        msg = "上架成功" if ok else self._friendly_error_message(
            err_code, str(raw_res.get("message") or "上架失败，请稍后重试")
        )
        shot_file = str(raw_res.get("screenshot_file") or "").strip()
        shot_url = (
            f"/api/assets/publish-failures/{shot_file}"
            if (not ok and shot_file and self._PUBFAIL_NAME_RE.fullmatch(shot_file))
            else ""
        )
        return {
            "ok": ok,
            "is_offline": bool(raw_res.get("is_offline")),
            "error_code": err_code,
            "message": msg,
            "failure_screenshot_url": shot_url,
            "item_id": str(raw_res.get("item_id") or "").strip(),
            "item_url": str(raw_res.get("item_url") or "").strip(),
            "title": str(raw_res.get("title") or "").strip(),
            "price": str(raw_res.get("price") or f"{price:.2f}"),
            "account_id": str(raw_res.get("unb") or "").strip(),
            "nickname": str(raw_res.get("nick") or "").strip(),
        }

    def _format_downshelf_result(self, raw_res: Dict[str, Any], external_item_id: str) -> Dict[str, Any]:
        ok = bool(raw_res.get("ok"))
        err_code = "" if ok else str(raw_res.get("error_code") or "DOWNSHELF_FAILED")
        msg = "下架成功" if ok else self._friendly_error_message(
            err_code, str(raw_res.get("message") or "下架失败，请稍后重试")
        )
        return {
            "ok": ok,
            "is_offline": bool(raw_res.get("is_offline")),
            "error_code": err_code,
            "message": msg,
            "item_id": str(raw_res.get("item_id") or external_item_id).strip(),
            "account_id": str(raw_res.get("unb") or "").strip(),
            "nickname": str(raw_res.get("nick") or "").strip(),
        }

    def publish_item(
        self,
        username: str,
        item_payload: Dict[str, Any],
        *,
        session: Optional[XianyuSellerSession] = None,
    ) -> Dict[str, Any]:
        profile_dir = self.profile_dir_for(username)
        raw_price = (
            item_payload.get("price")
            if item_payload.get("price") is not None
            else item_payload.get("sell_price")
        )
        try:
            price = float(raw_price or 0)
        except (TypeError, ValueError):
            price = 0.0
        if price <= 0:
            return {
                "ok": False,
                "is_offline": False,
                "error_code": "INVALID_PRICE",
                "message": "上架前请先设置大于 0 的标价",
            }
        try:
            images = self._resolve_publish_images(item_payload.get("images"))
            title = str(item_payload.get("title") or "").strip()
            desc = str(item_payload.get("description") or "").strip()
            fail_dir = str(self.publish_fail_dir) if self.publish_fail_dir is not None else None
            if session is not None:
                res = session.publish_item(
                    title=title,
                    desc=desc,
                    images=images,
                    price=price,
                    failure_screenshot_dir=fail_dir,
                )
            else:
                res = publish_item(
                    title=title,
                    desc=desc,
                    images=images,
                    price=price,
                    user_data_dir=str(profile_dir),
                    lock_timeout_sec=30.0,
                    operation_timeout_sec=90.0,
                    lock_scope="profile",
                    failure_screenshot_dir=fail_dir,
                )
        except ValueError as exc:
            return {
                "ok": False,
                "is_offline": False,
                "error_code": "VALIDATION_ERROR",
                "message": str(exc),
            }
        except Exception as exc:
            logger.exception(f"[闲鱼上架异常] owner={username}: {exc}")
            return {
                "ok": False,
                "is_offline": False,
                "error_code": "PUBLISH_ERROR",
                "message": f"上架失败：{exc}",
            }
        return self._format_publish_result(res, price)

    def downshelf_item(
        self,
        username: str,
        external_item_id: str,
        *,
        session: Optional[XianyuSellerSession] = None,
    ) -> Dict[str, Any]:
        profile_dir = self.profile_dir_for(username)
        try:
            if session is not None:
                res = session.downshelf_item(external_item_id, delete=False)
            else:
                res = downshelf_item(
                    item_id=external_item_id,
                    delete=False,
                    user_data_dir=str(profile_dir),
                    lock_timeout_sec=25.0,
                    operation_timeout_sec=60.0,
                    lock_scope="profile",
                )
        except ValueError as exc:
            return {
                "ok": False,
                "is_offline": False,
                "error_code": "VALIDATION_ERROR",
                "message": str(exc),
                "item_id": external_item_id,
            }
        except Exception as exc:
            logger.exception(f"[闲鱼下架异常] owner={username} item={external_item_id}: {exc}")
            return {
                "ok": False,
                "is_offline": False,
                "error_code": "DOWNSHELF_ERROR",
                "message": f"下架失败：{exc}",
                "item_id": external_item_id,
            }
        return self._format_downshelf_result(res, external_item_id)

    @contextmanager
    def batch_session(self, username: str) -> Generator[SellingChannel, None, None]:
        """在批量同步中复用同一个 Chrome 上下文，避免逐件冷启动浏览器。"""
        profile_dir = self.profile_dir_for(username)
        fail_dir = str(self.publish_fail_dir) if self.publish_fail_dir is not None else None
        with XianyuSellerSession(
            user_data_dir=str(profile_dir),
            lock_timeout_sec=30.0,
            operation_timeout_sec=90.0,
            lock_scope="profile",
            failure_screenshot_dir=fail_dir,
        ) as session:
            yield _XianyuSessionAdapter(self, session)

    def shutdown(self) -> None:
        with self._sessions_lock:
            workers = list(self._sessions.values())
            self._sessions.clear()
        for w in workers:
            w.cancel()
        for w in workers:
            w.join(timeout=2.0)


class _XianyuSessionAdapter(SellingChannel):
    """批处理会话内使用的轻量代理适配器：共享同一个 XianyuSellerSession。"""

    def __init__(self, parent: XianyuChannelAdapter, session: XianyuSellerSession) -> None:
        super().__init__(parent.profiles_root)
        self._parent = parent
        self._session = session
        self.channel_code = parent.channel_code
        self.channel_name = parent.channel_name
        self.capabilities = parent.capabilities

    def start_qr_login(self, username: str) -> QrLoginSnapshot:
        return self._parent.start_qr_login(username)

    def get_qr_login_status(self, username: str, session_id: str) -> Optional[QrLoginSnapshot]:
        return self._parent.get_qr_login_status(username, session_id)

    def get_qr_image_bytes(self, username: str, session_id: str) -> Optional[bytes]:
        return self._parent.get_qr_image_bytes(username, session_id)

    def cancel_qr_login(self, username: str, session_id: Optional[str] = None) -> bool:
        return self._parent.cancel_qr_login(username, session_id)

    def check_status(self, username: str) -> ChannelAccountStatus:
        return self._parent.check_status(username)

    def sync_selling_items(self, username: str) -> ChannelSyncResult:
        return self._parent.sync_selling_items(username)

    def publish_item(self, username: str, item_payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._parent.publish_item(username, item_payload, session=self._session)

    def downshelf_item(self, username: str, external_item_id: str) -> Dict[str, Any]:
        return self._parent.downshelf_item(username, external_item_id, session=self._session)
