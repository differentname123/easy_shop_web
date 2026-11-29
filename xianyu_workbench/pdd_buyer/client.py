# -*- coding: utf-8 -*-
"""拼多多网页版买家账号底层浏览器引擎：交互式截图登录、点击转发、在线核验与隔离目录托管。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import threading
import time
from typing import Any, Callable, Dict, Generator, Optional, Sequence, Tuple
import urllib.parse
import uuid

from ..client.session import (
    _acquire_serial_browser_lock,
    _resolve_desktop_user_agent,
    clean_browser_cache,
    sync_playwright,
)
from .contracts import (
    DEFAULT_VIEWPORT_HEIGHT,
    DEFAULT_VIEWPORT_WIDTH,
    PDD_EXPRESS_URL,
    PDD_LOGIN_URL,
    PDD_ORDERS_URL,
    PDD_ORDER_DETAIL_URL,
    PddAccountStatus,
    PddInteractiveLoginSnapshot,
    PddOfflineError,
    PddOrderLogistics,
    normalize_pdd_order_sn,
)

logger = logging.getLogger("xianyu_workbench.pdd_buyer")

_SAFE_OWNER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
INTERACTIVE_LOGIN_TIMEOUT_SEC = 300.0
MAX_ACTIVE_SESSIONS = 3


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_headless() -> bool:
    raw = str(os.environ.get("XY_PDD_HEADLESS", "") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return True


def _rename_with_retry(src: Path, dst: Path, attempts: int = 8, delay_sec: float = 0.25) -> None:
    """等待 Chrome 子进程退出并释放 Windows 目录句柄后再改名。"""
    last_err: Optional[OSError] = None
    for idx in range(max(1, attempts)):
        try:
            src.rename(dst)
            return
        except OSError as exc:
            last_err = exc
            if idx + 1 < attempts:
                time.sleep(delay_sec)
    assert last_err is not None
    raise last_err


def _replace_profile_dir(staging_dir: Path, target_dir: Path) -> None:
    """用登录成功的临时目录原子替换正式托管目录，失败自动回滚。"""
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


def _launch_pdd_context(
    playwright_obj: Any,
    user_data_dir: str,
    *,
    headless: bool = True,
    viewport_width: int = DEFAULT_VIEWPORT_WIDTH,
    viewport_height: int = DEFAULT_VIEWPORT_HEIGHT,
) -> Any:
    """使用系统真 Chrome + patchright 启动独立目录，保持平台/UA 与真实硬件指纹一致。"""
    os.makedirs(user_data_dir, exist_ok=True)
    args = [
        "--disable-blink-features=AutomationControlled",
        f"--window-size={int(viewport_width) + 40},{int(viewport_height) + 100}",
    ]
    if headless:
        args.extend([
            "--headless=new",
            "--disable-dev-shm-usage",
            "--js-flags=--max-old-space-size=512",
        ])
    return playwright_obj.chromium.launch_persistent_context(
        channel="chrome",
        user_data_dir=user_data_dir,
        headless=bool(headless),
        viewport={"width": int(viewport_width), "height": int(viewport_height)},
        user_agent=_resolve_desktop_user_agent(),
        args=args,
        ignore_default_args=["--enable-automation"],
    )


def _read_cookie_map(context: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for ck in context.cookies() or []:
        if isinstance(ck, dict) and ck.get("name") and ck.get("value"):
            out[str(ck["name"])] = str(ck["value"])
    return out


def _is_login_url(url: str) -> bool:
    low = str(url or "").lower()
    return "/login.html" in low or "/login?" in low


def _wait_and_verify_orders_page(context: Any, page: Any) -> Tuple[bool, Dict[str, str], str]:
    """跳转订单页并等待前端 JS 完成路由校验，严防未登录假阳性。"""
    for _ in range(10):
        cur_url = str(getattr(page, "url", "") or "")
        if _is_login_url(cur_url):
            return False, _read_cookie_map(context), cur_url
        page.wait_for_timeout(220)
    cookies = _read_cookie_map(context)
    cur_url = str(getattr(page, "url", "") or "")
    return bool(cookies.get("PDDAccessToken")) and not _is_login_url(cur_url), cookies, cur_url


def _extract_pdd_identity(cookies: Dict[str, str], page: Any) -> Tuple[str, str]:
    uid = str(cookies.get("pdd_user_id") or "").strip()
    if uid in ("0", "None", "null"):
        uid = ""
    nick = ""
    try:
        raw_nick = page.evaluate(
            """() => {
                const selectors = ['[class*="nick"]', '[class*="user-name"]', '[class*="userName"]'];
                for (const sel of selectors) {
                    const el = document.querySelector(sel);
                    const t = el ? (el.innerText || '').trim() : '';
                    if (t && t.length <= 32 && !t.includes('登录')) return t;
                }
                return '';
            }"""
        )
        nick = str(raw_nick or "").strip()
    except Exception:
        nick = ""
    if not uid and cookies.get("PDDAccessToken"):
        uid = "pdd_" + hashlib.sha1(cookies["PDDAccessToken"].encode("utf-8")).hexdigest()[:8]
    return uid, nick


_COURIER_LINE_RE = re.compile(
    r"([^\s|｜:：/]{2,16}(?:快递|速递|物流|速运|快运|邮政(?:电商标快|标准快递|快递包裹)?|EMS))"
)


def extract_courier_name_from_text(text: str, tracking_number: str = "") -> str:
    """从物流页或列表摘要文本中提取快递公司名称。"""
    raw = str(text or "")
    if not raw:
        return ""
    clean_tn = str(tracking_number or "").strip()
    if clean_tn:
        m_near = re.search(rf"([^\n:：]{{2,20}})\s*[:：]\s*{re.escape(clean_tn)}", raw)
        if m_near:
            cand = m_near.group(1).strip()
            if cand and "单号" not in cand and "订单" not in cand:
                return cand
    m_re = _COURIER_LINE_RE.search(raw)
    return m_re.group(1).strip() if m_re else ""


def parse_pdd_order_record(
    od: Dict[str, Any],
    *,
    courier_name: str = "",
    checked_at: str = "",
) -> Optional[PddOrderLogistics]:
    """将拼多多 `order_list_v4` 单笔订单 JSON 归一化为 `PddOrderLogistics`。"""
    if not isinstance(od, dict):
        return None
    sn = normalize_pdd_order_sn(od.get("order_sn"))
    if not sn:
        return None

    status = int(od.get("status") or 0)
    order_status = int(od.get("order_status") or 0)
    pay_status = int(od.get("pay_status") or 0)
    shipping_status = int(od.get("shipping_status") or 0)
    prompt = str(od.get("order_status_prompt") or "").strip()
    raw_tn = str(od.get("tracking_number") or "").strip()
    tracking_number = "" if raw_tn in ("", "0", "None", "null") else raw_tn
    raw_sid = str(od.get("shipping_id") or "").strip()
    shipping_id = "" if raw_sid in ("", "0", "None", "null") else raw_sid
    after_sales = od.get("after_sales")

    is_refund_or_closed = (
        pay_status == 4
        or status in (5, 6)
        or (isinstance(after_sales, dict) and bool(after_sales))
        or any(k in prompt for k in ("退款", "取消", "关闭"))
    )
    is_shipped = (
        bool(tracking_number)
        and len(tracking_number) >= 6
        and not is_refund_or_closed
        and (shipping_status >= 1 or status in (3, 4))
    )

    goods_list = od.get("order_goods") if isinstance(od.get("order_goods"), list) else []
    first_goods = goods_list[0] if goods_list and isinstance(goods_list[0], dict) else {}

    resolved_courier = str(courier_name or "").strip()
    if not resolved_courier:
        hint = od.get("express_hint") if isinstance(od.get("express_hint"), dict) else {}
        rich = hint.get("rich_context") if isinstance(hint.get("rich_context"), dict) else {}
        contents = rich.get("content") if isinstance(rich.get("content"), list) else []
        hint_text = " ".join(
            str((item.get("text") or {}).get("content") or "")
            for item in contents
            if isinstance(item, dict)
        )
        resolved_courier = extract_courier_name_from_text(hint_text, tracking_number)

    return PddOrderLogistics(
        order_sn=sn,
        found=True,
        status=status,
        order_status=order_status,
        pay_status=pay_status,
        shipping_status=shipping_status,
        order_status_prompt=prompt,
        tracking_number=tracking_number,
        shipping_id=shipping_id,
        courier_name=resolved_courier,
        is_shipped=is_shipped,
        is_refund_or_closed=is_refund_or_closed,
        goods_name=str(first_goods.get("goods_name") or "").strip(),
        spec=str(first_goods.get("spec") or "").strip(),
        order_amount_fen=int(od.get("display_amount") or od.get("order_amount") or 0),
        order_time=int(od.get("order_time") or 0),
        shipping_time=int(od.get("shipping_time") or 0),
        checked_at=checked_at or _now_iso(),
    )


class _PddInteractiveLoginWorker:
    """单线程独占 Playwright 生命周期的拼多多交互式远程登录工作器。"""

    def __init__(
        self,
        *,
        session_id: str,
        owner: str,
        profile_dir: Path,
        headless: bool = True,
        timeout_sec: float = INTERACTIVE_LOGIN_TIMEOUT_SEC,
        viewport_width: int = DEFAULT_VIEWPORT_WIDTH,
        viewport_height: int = DEFAULT_VIEWPORT_HEIGHT,
        on_success: Optional[Any] = None,
    ) -> None:
        self.session_id = session_id
        self.owner = owner
        self.profile_dir = profile_dir
        self.headless = bool(headless)
        self.timeout_sec = max(60.0, float(timeout_sec or INTERACTIVE_LOGIN_TIMEOUT_SEC))
        self.viewport_width = int(viewport_width)
        self.viewport_height = int(viewport_height)
        self._on_success = on_success
        self.deadline = time.monotonic() + self.timeout_sec

        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._cmd_queue: "queue.Queue[Tuple[str, Dict[str, Any], Optional[threading.Event], Optional[Dict[str, Any]]]]" = queue.Queue()

        self._state = "starting"
        self._message = "正在启动独立浏览器并打开拼多多登录页..."
        self._page_url = ""
        self._screenshot_bytes: Optional[bytes] = None
        self._screenshot_hash = ""
        self._screenshot_seq = 0
        self._has_login_cookie = False
        self._account_id = ""
        self._nickname = ""
        self._error_code = ""
        self._thread = threading.Thread(
            target=self._run,
            name=f"pdd-login-{session_id}",
            daemon=True,
        )

    @staticmethod
    def _is_terminal(state: str) -> bool:
        return state in ("success", "expired", "error", "cancelled")

    def start(self) -> None:
        self._thread.start()

    def is_active(self) -> bool:
        with self._lock:
            return not self._is_terminal(self._state) and self._thread.is_alive()

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            if not self._is_terminal(self._state):
                self._state = "cancelled"
                self._message = "已取消本次拼多多登录"
        try:
            self._cmd_queue.put_nowait(("cancel", {}, None, None))
        except Exception:
            pass

    def join(self, timeout: float = 3.0) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def snapshot(self) -> PddInteractiveLoginSnapshot:
        with self._lock:
            rem = max(0, int(round(self.deadline - time.monotonic())))
            return PddInteractiveLoginSnapshot(
                session_id=self.session_id,
                state=self._state,
                message=self._message,
                page_url=self._page_url,
                viewport_width=self.viewport_width,
                viewport_height=self.viewport_height,
                has_screenshot=bool(self._screenshot_bytes),
                screenshot_seq=self._screenshot_seq,
                has_login_cookie=self._has_login_cookie,
                account_id=self._account_id,
                nickname=self._nickname,
                error_code=self._error_code,
                expires_in_sec=0 if self._is_terminal(self._state) else rem,
            )

    def screenshot_bytes(self) -> Optional[bytes]:
        with self._lock:
            return self._screenshot_bytes

    def _set_state(
        self,
        *,
        state: Optional[str] = None,
        message: Optional[str] = None,
        page_url: Optional[str] = None,
        has_login_cookie: Optional[bool] = None,
        account_id: Optional[str] = None,
        nickname: Optional[str] = None,
        error_code: Optional[str] = None,
    ) -> None:
        with self._lock:
            if self._cancel_event.is_set() and state not in (None, "cancelled"):
                return
            if state is not None:
                self._state = state
            if message is not None:
                self._message = message
            if page_url is not None:
                self._page_url = page_url
            if has_login_cookie is not None:
                self._has_login_cookie = bool(has_login_cookie)
            if account_id is not None:
                self._account_id = account_id
            if nickname is not None:
                self._nickname = nickname
            if error_code is not None:
                self._error_code = error_code

    def _update_screenshot(self, raw: Optional[bytes], *, page_url: str, has_cookie: bool) -> None:
        with self._lock:
            if self._cancel_event.is_set():
                return
            self._page_url = page_url
            self._has_login_cookie = bool(has_cookie)
            if raw:
                digest = hashlib.sha1(raw).hexdigest()
                if digest != self._screenshot_hash:
                    self._screenshot_bytes = raw
                    self._screenshot_hash = digest
                    self._screenshot_seq += 1

    def dispatch_command(self, action: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
        with self._lock:
            if self._is_terminal(self._state):
                return {"ok": False, "message": self._message or "当前登录会话已结束", "snapshot": self.snapshot()}
        done_evt = threading.Event()
        box: Dict[str, Any] = {}
        self._cmd_queue.put((action, dict(payload or {}), done_evt, box))
        if not done_evt.wait(timeout=timeout):
            return {"ok": False, "message": "页面响应超时，请稍后刷新画面再试", "snapshot": self.snapshot()}
        return box

    def _capture_page_state(self, context: Any, page: Any, *, force_message: Optional[str] = None) -> None:
        cookies = _read_cookie_map(context)
        has_token = bool(cookies.get("PDDAccessToken"))
        cur_url = str(getattr(page, "url", "") or "")
        raw: Optional[bytes] = None
        try:
            raw = page.screenshot(type="jpeg", quality=82)
        except Exception:
            raw = None
        self._update_screenshot(raw, page_url=cur_url, has_cookie=has_token)
        if force_message is not None:
            self._set_state(message=force_message)
        elif has_token and not _is_login_url(cur_url):
            self._set_state(
                message="已检测到登录凭证，请在确认完成所有画面操作/图片选择后点击「确认完成登录」",
            )
        elif has_token:
            self._set_state(
                message="检测到登录凭证更新，如页面仍在校验请继续点击画面，通过后点「确认完成登录」",
            )

    def _verify_and_finalize(self, context: Any, page: Any) -> Tuple[bool, str, str, str]:
        cookies = _read_cookie_map(context)
        if not cookies.get("PDDAccessToken"):
            return False, "尚未检测到登录凭证（PDDAccessToken），请先完成扫码或手机验证后再点完成", "", ""

        cur_url = str(getattr(page, "url", "") or "")
        try:
            page.goto(PDD_ORDERS_URL, wait_until="domcontentloaded", timeout=15000)
        except Exception as exc:
            return False, f"{'跳转' if _is_login_url(cur_url) else '复核'}订单页失败: {exc}", "", ""

        ok_orders, cookies_after, _ = _wait_and_verify_orders_page(context, page)
        if not ok_orders:
            return False, "页面仍停留在登录或安全验证流程，请继续在画面中完成验证后再试", "", ""

        uid, nick = _extract_pdd_identity(cookies_after, page)
        return True, "登录校验通过", uid, nick

    def _run(self) -> None:
        if sync_playwright is None:
            self._set_state(
                state="error",
                message="未安装 patchright / playwright，无法启动拼多多登录浏览器",
                error_code="PLAYWRIGHT_MISSING",
            )
            return

        staging_dir = self.profile_dir.with_name(f"{self.profile_dir.name}.staging_{self.session_id}")
        committed_identity: Optional[Tuple[str, str]] = None

        try:
            with _acquire_serial_browser_lock(
                user_data_dir=str(self.profile_dir),
                task_name="pdd_interactive_login",
                lock_timeout_sec=15.0,
                lock_scope="profile",
            ):
                if self._cancel_event.is_set():
                    return
                staging_dir.mkdir(parents=True, exist_ok=True)
                with sync_playwright() as p:
                    context = None
                    try:
                        context = _launch_pdd_context(
                            p,
                            str(staging_dir),
                            headless=self.headless,
                            viewport_width=self.viewport_width,
                            viewport_height=self.viewport_height,
                        )
                        context.set_default_timeout(20_000)
                        context.set_default_navigation_timeout(20_000)
                        page = context.pages[0] if context.pages else context.new_page()
                        page.goto(PDD_LOGIN_URL, wait_until="domcontentloaded")
                        page.wait_for_timeout(1800)

                        self._set_state(
                            state="active",
                            message="请在下方画面中操作登录（可点「扫码登录」、扫码及完成图片验证），通过后点「确认完成登录」",
                        )
                        self._capture_page_state(context, page)

                        last_tick = time.monotonic()
                        while not self._cancel_event.is_set():
                            if time.monotonic() >= self.deadline:
                                self._set_state(
                                    state="expired",
                                    message="本次登录会话已超时（5 分钟），请重新打开登录",
                                    error_code="TIMEOUT",
                                )
                                return

                            try:
                                cmd, payload, evt, box = self._cmd_queue.get(timeout=0.35)
                            except queue.Empty:
                                if time.monotonic() - last_tick >= 1.1:
                                    last_tick = time.monotonic()
                                    self._capture_page_state(context, page)
                                continue

                            if cmd == "cancel" or self._cancel_event.is_set():
                                return

                            if cmd == "click":
                                try:
                                    rx = max(0.0, min(1.0, float(payload.get("rx", 0.5))))
                                    ry = max(0.0, min(1.0, float(payload.get("ry", 0.5))))
                                    px = max(1.0, min(self.viewport_width - 1.0, rx * self.viewport_width))
                                    py = max(1.0, min(self.viewport_height - 1.0, ry * self.viewport_height))
                                    page.mouse.click(px, py)
                                    page.wait_for_timeout(450)
                                    self._capture_page_state(context, page)
                                    if box is not None:
                                        box.update({"ok": True, "message": "已发送点击", "snapshot": self.snapshot()})
                                except Exception as exc:
                                    if box is not None:
                                        box.update({"ok": False, "message": f"点击操作失败: {exc}", "snapshot": self.snapshot()})
                                finally:
                                    if evt is not None:
                                        evt.set()
                                last_tick = time.monotonic()

                            elif cmd == "input":
                                try:
                                    txt = str(payload.get("text") or "")
                                    clear_first = bool(payload.get("clear_first"))
                                    if clear_first:
                                        page.keyboard.press("Control+A")
                                        page.keyboard.press("Backspace")
                                    if txt:
                                        page.keyboard.type(txt, delay=35)
                                    page.wait_for_timeout(280)
                                    self._capture_page_state(context, page)
                                    if box is not None:
                                        box.update({"ok": True, "message": "已输入文本", "snapshot": self.snapshot()})
                                except Exception as exc:
                                    if box is not None:
                                        box.update({"ok": False, "message": f"输入失败: {exc}", "snapshot": self.snapshot()})
                                finally:
                                    if evt is not None:
                                        evt.set()
                                last_tick = time.monotonic()

                            elif cmd == "refresh":
                                try:
                                    self._capture_page_state(context, page)
                                    if box is not None:
                                        box.update({"ok": True, "message": "画面已刷新", "snapshot": self.snapshot()})
                                except Exception as exc:
                                    if box is not None:
                                        box.update({"ok": False, "message": f"刷新失败: {exc}", "snapshot": self.snapshot()})
                                finally:
                                    if evt is not None:
                                        evt.set()
                                last_tick = time.monotonic()

                            elif cmd == "finish":
                                self._set_state(state="verifying", message="正在核验拼多多登录态与订单页可达性...")
                                ok_login, msg, uid, nick = self._verify_and_finalize(context, page)
                                if not ok_login:
                                    self._set_state(state="active", message=msg)
                                    self._capture_page_state(context, page, force_message=msg)
                                    if box is not None:
                                        box.update({"ok": False, "message": msg, "snapshot": self.snapshot()})
                                    if evt is not None:
                                        evt.set()
                                    last_tick = time.monotonic()
                                    continue

                                committed_identity = (uid, nick)
                                if box is not None:
                                    box.update({"ok": True, "message": msg, "pending_commit": True})
                                if evt is not None:
                                    evt.set()
                                break
                    finally:
                        if context is not None:
                            try:
                                context.close()
                            except Exception:
                                pass

                if committed_identity is not None and not self._cancel_event.is_set():
                    uid, nick = committed_identity
                    _replace_profile_dir(staging_dir, self.profile_dir)
                    if callable(self._on_success):
                        self._on_success(self.owner, uid, nick)
                    self._set_state(
                        state="success",
                        message=f"拼多多网页版已绑定成功（{nick or uid}）",
                        account_id=uid,
                        nickname=nick,
                        has_login_cookie=True,
                    )
        except Exception as exc:
            logger.exception("[拼多多交互式登录异常] owner=%s: %s", self.owner, exc)
            self._set_state(
                state="error",
                message=f"拼多多登录浏览器异常: {exc}",
                error_code="LOGIN_WORKER_ERROR",
            )
        finally:
            while not self._cmd_queue.empty():
                try:
                    _, _, evt, box = self._cmd_queue.get_nowait()
                    if box is not None and "ok" not in box:
                        box.update({"ok": False, "message": self._message or "登录会话已退出", "snapshot": self.snapshot()})
                    if evt is not None:
                        evt.set()
                except Exception:
                    break
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)


class PddBuyerClient:
    """拼多多网页版买家账号核心适配器（仅管登录、保活检测、解绑与下游会话提供）。"""

    def __init__(
        self,
        profiles_root: Path,
        *,
        headless: Optional[bool] = None,
        login_timeout_sec: float = INTERACTIVE_LOGIN_TIMEOUT_SEC,
        on_account_bound: Optional[Any] = None,
    ) -> None:
        self.profiles_root = Path(profiles_root)
        self.headless = _default_headless() if headless is None else bool(headless)
        self.login_timeout_sec = float(login_timeout_sec or INTERACTIVE_LOGIN_TIMEOUT_SEC)
        self._on_account_bound = on_account_bound
        self._sessions_lock = threading.Lock()
        self._sessions: Dict[str, _PddInteractiveLoginWorker] = {}

    def profile_dir_for(self, owner: str) -> Path:
        clean_owner = str(owner or "").strip()
        if not _SAFE_OWNER_RE.fullmatch(clean_owner):
            raise ValueError(f"非法工作台用户名: {owner!r}")
        root = self.profiles_root.resolve()
        candidate = (root / clean_owner).resolve()
        if candidate.parent != root:
            raise ValueError("拼多多账号托管目录路径越界")
        return candidate

    def _prune_inactive_locked(self) -> None:
        if len(self._sessions) <= 8:
            return
        done = [sid for sid, w in self._sessions.items() if not w.is_active()]
        for sid in done[: len(self._sessions) - 8]:
            self._sessions.pop(sid, None)

    def start_interactive_login(self, owner: str) -> PddInteractiveLoginSnapshot:
        profile_dir = self.profile_dir_for(owner)
        with self._sessions_lock:
            self._prune_inactive_locked()
            to_cancel = [w for w in self._sessions.values() if w.owner == owner and w.is_active()]
            active_others = sum(1 for w in self._sessions.values() if w.owner != owner and w.is_active())
            if active_others >= MAX_ACTIVE_SESSIONS:
                raise RuntimeError("当前拼多多登录会话过多，请稍后再试")

        for old in to_cancel:
            old.cancel()
            old.join(timeout=3.0)

        sid = f"pdd_{uuid.uuid4().hex[:12]}"
        worker = _PddInteractiveLoginWorker(
            session_id=sid,
            owner=owner,
            profile_dir=profile_dir,
            headless=self.headless,
            timeout_sec=self.login_timeout_sec,
            on_success=self._on_account_bound,
        )
        with self._sessions_lock:
            self._sessions[sid] = worker
        worker.start()
        return worker.snapshot()

    def _get_worker(self, owner: str, session_id: str) -> Optional[_PddInteractiveLoginWorker]:
        with self._sessions_lock:
            w = self._sessions.get(str(session_id or "").strip())
            if w is None or w.owner != owner:
                return None
            return w

    def get_login_status(self, owner: str, session_id: str) -> Optional[PddInteractiveLoginSnapshot]:
        w = self._get_worker(owner, session_id)
        return w.snapshot() if w else None

    def get_login_screenshot(self, owner: str, session_id: str) -> Optional[bytes]:
        w = self._get_worker(owner, session_id)
        return w.screenshot_bytes() if w else None

    def click_login_page(self, owner: str, session_id: str, *, rx: float, ry: float) -> Optional[Dict[str, Any]]:
        w = self._get_worker(owner, session_id)
        if w is None:
            return None
        return w.dispatch_command("click", {"rx": rx, "ry": ry})

    def input_login_text(
        self, owner: str, session_id: str, *, text: str, clear_first: bool = False
    ) -> Optional[Dict[str, Any]]:
        w = self._get_worker(owner, session_id)
        if w is None:
            return None
        return w.dispatch_command("input", {"text": text, "clear_first": clear_first})

    def refresh_login_screenshot(self, owner: str, session_id: str) -> Optional[Dict[str, Any]]:
        w = self._get_worker(owner, session_id)
        if w is None:
            return None
        return w.dispatch_command("refresh", {})

    def finish_interactive_login(self, owner: str, session_id: str) -> Optional[Dict[str, Any]]:
        w = self._get_worker(owner, session_id)
        if w is None:
            return None
        res = w.dispatch_command("finish", {}, timeout=25.0)
        if res.get("ok") and res.get("pending_commit"):
            w.join(timeout=8.0)
            res = {
                "ok": w.snapshot().state == "success",
                "message": w.snapshot().message,
                "snapshot": w.snapshot(),
            }
        return res

    def cancel_login(self, owner: str, session_id: Optional[str] = None) -> bool:
        with self._sessions_lock:
            targets = [
                w
                for sid, w in self._sessions.items()
                if w.owner == owner and (not session_id or sid == session_id)
            ]
        if not targets:
            return False
        for w in targets:
            w.cancel()
            w.join(timeout=3.0)
        return True

    def check_status(self, owner: str) -> PddAccountStatus:
        """单次低频检测本地托管拼多多买家目录是否仍有效在线（Fail-Closed）。"""
        profile_dir = self.profile_dir_for(owner)
        if sync_playwright is None:
            return PddAccountStatus(
                bound=False,
                online=False,
                error_code="PLAYWRIGHT_MISSING",
                message="未安装 patchright，无法检测拼多多登录状态",
                checked_at=_now_iso(),
            )
        if not profile_dir.is_dir() or not any(profile_dir.iterdir()):
            return PddAccountStatus(
                bound=False,
                online=False,
                error_code="ACCOUNT_OFFLINE",
                message="尚未绑定拼多多网页版账号",
                checked_at=_now_iso(),
            )

        try:
            with self.open_authenticated_session(owner) as (_ctx, page, uid):
                _, nick = _extract_pdd_identity(_read_cookie_map(_ctx), page)
                return PddAccountStatus(
                    bound=True,
                    online=True,
                    account_id=uid,
                    nickname=nick,
                    auth_method="remote_interactive",
                    error_code="",
                    message="拼多多网页版账号在线",
                    checked_at=_now_iso(),
                )
        except PddOfflineError as exc:
            return PddAccountStatus(
                bound=True,
                online=False,
                error_code=exc.error_code,
                message=exc.reason,
                checked_at=_now_iso(),
            )
        except Exception as exc:
            return PddAccountStatus(
                bound=True,
                online=False,
                error_code="CHECK_ERROR",
                message=f"检测拼多多登录状态失败: {exc}",
                checked_at=_now_iso(),
            )

    @contextmanager
    def open_authenticated_session(
        self,
        owner: str,
        *,
        before_goto: Optional[Callable[[Any], None]] = None,
    ) -> Generator[Tuple[Any, Any, str], None, None]:
        """供当前检测及未来下游模块使用的唯一安全会话入口，未登录立即抛 PddOfflineError。"""
        if sync_playwright is None:
            raise PddOfflineError("", "未安装 patchright", error_code="PLAYWRIGHT_MISSING")

        profile_dir = self.profile_dir_for(owner)
        if not profile_dir.is_dir() or not any(profile_dir.iterdir()):
            raise PddOfflineError(str(profile_dir), "尚未绑定拼多多网页版账号", error_code="ACCOUNT_OFFLINE")

        with _acquire_serial_browser_lock(
            user_data_dir=str(profile_dir),
            task_name="pdd_authenticated_session",
            lock_timeout_sec=20.0,
            lock_scope="profile",
        ):
            clean_browser_cache(str(profile_dir))
            with sync_playwright() as p:
                context = None
                try:
                    context = _launch_pdd_context(p, str(profile_dir), headless=self.headless)
                    context.set_default_timeout(20_000)
                    context.set_default_navigation_timeout(20_000)
                    page = context.pages[0] if context.pages else context.new_page()
                    if callable(before_goto):
                        before_goto(page)
                    page.goto(PDD_ORDERS_URL, wait_until="domcontentloaded")
                    ok_orders, cookies, _ = _wait_and_verify_orders_page(context, page)
                    if not ok_orders:
                        raise PddOfflineError(
                            str(profile_dir),
                            "拼多多登录态已过期或失效，请重新交互扫码绑定",
                            error_code="ACCOUNT_OFFLINE",
                        )
                    uid, _ = _extract_pdd_identity(cookies, page)
                    yield context, page, uid
                finally:
                    if context is not None:
                        try:
                            context.close()
                        except Exception:
                            pass

    def query_orders_logistics(
        self,
        owner: str,
        order_sns: Sequence[str],
        *,
        resolve_courier_names: bool = True,
    ) -> Dict[str, PddOrderLogistics]:
        """无头静默查询指定拼多多订单号的发货状态、快递公司与运单号（Fail-Closed）。"""
        targets: list[str] = []
        seen = set()
        for raw_sn in order_sns:
            clean_sn = normalize_pdd_order_sn(raw_sn)
            if clean_sn and clean_sn not in seen:
                seen.add(clean_sn)
                targets.append(clean_sn)
        if not targets:
            return {}

        target_set = set(targets)
        raw_orders: Dict[str, Dict[str, Any]] = {}
        now_iso = _now_iso()

        def _attach_listener(pg: Any) -> None:
            def _on_resp(resp: Any) -> None:
                try:
                    url = str(getattr(resp, "url", "") or "")
                    if "order_list" not in url:
                        return
                    body = resp.json()
                    if isinstance(body, dict):
                        for od in body.get("orders") or []:
                            if isinstance(od, dict):
                                sn = normalize_pdd_order_sn(od.get("order_sn"))
                                if sn:
                                    raw_orders[sn] = od
                except Exception:
                    pass

            pg.on("response", _on_resp)

        with self.open_authenticated_session(owner, before_goto=_attach_listener) as (_ctx, page, _uid):
            page.wait_for_timeout(1200)
            missing = [sn for sn in targets if sn not in raw_orders]
            for tab_name in ("待发货", "待收货"):
                if not missing:
                    break
                try:
                    tab = page.get_by_text(tab_name, exact=True).first
                    if tab.count() > 0:
                        tab.click()
                        page.wait_for_timeout(2000)
                        missing = [sn for sn in targets if sn not in raw_orders]
                except Exception:
                    pass

            results: Dict[str, PddOrderLogistics] = {}
            for sn in targets:
                od = raw_orders.get(sn)
                if od is not None:
                    parsed = parse_pdd_order_record(od, checked_at=now_iso)
                    if parsed is not None:
                        results[sn] = parsed

            # 对仅存在列表外（例如已退款/交易关闭/已完成较久）的目标按需打开订单详情页一次确认真实状态
            remaining = [sn for sn in targets if sn not in results][:5]
            for sn in remaining:
                try:
                    detail_url = f"{PDD_ORDER_DETAIL_URL}?order_sn={urllib.parse.quote(sn)}"
                    page.goto(detail_url, wait_until="domcontentloaded")
                    page.wait_for_timeout(2400)
                    if _is_login_url(str(getattr(page, "url", "") or "")):
                        raise PddOfflineError("", "拼多多登录态已失效，请重新扫码绑定", error_code="ACCOUNT_OFFLINE")
                    dom_txt = str(
                        page.evaluate("() => (document.body && document.body.innerText) || ''") or ""
                    )
                    head_lines = [ln.strip() for ln in dom_txt.splitlines()[:12] if ln.strip()]
                    prompt = head_lines[0] if head_lines else ""
                    if any(k in dom_txt[:350] for k in ("退款成功", "拼单未成功，已退款", "交易关闭", "已取消", "退款")):
                        results[sn] = PddOrderLogistics(
                            order_sn=sn,
                            found=True,
                            order_status_prompt=prompt or "已退款或关闭",
                            is_refund_or_closed=True,
                            checked_at=now_iso,
                        )
                    elif any(k in dom_txt[:350] for k in ("待发货", "拼单成功，待发货")):
                        results[sn] = PddOrderLogistics(
                            order_sn=sn,
                            found=True,
                            pay_status=2,
                            order_status_prompt=prompt or "拼单成功，待发货",
                            checked_at=now_iso,
                        )
                except PddOfflineError:
                    raise
                except Exception:
                    pass

            # 若目标已出单号但尚未拿到快递公司名，仅针对该单号读一次 goods_express.html 补充
            if resolve_courier_names:
                for sn, rec in list(results.items()):
                    if rec.is_shipped and rec.tracking_number and not rec.courier_name:
                        try:
                            qs = urllib.parse.urlencode(
                                {
                                    "order_sn": sn,
                                    "tracking_number": rec.tracking_number,
                                    "shipping_id": rec.shipping_id or "0",
                                }
                            )
                            page.goto(f"{PDD_EXPRESS_URL}?{qs}", wait_until="domcontentloaded")
                            page.wait_for_timeout(2400)
                            if _is_login_url(str(getattr(page, "url", "") or "")):
                                raise PddOfflineError("", "拼多多登录态已失效，请重新扫码绑定", error_code="ACCOUNT_OFFLINE")
                            exp_txt = str(
                                page.evaluate("() => (document.body && document.body.innerText) || ''") or ""
                            )
                            cname = extract_courier_name_from_text(exp_txt, rec.tracking_number)
                            if cname:
                                od = raw_orders.get(sn)
                                if od is not None:
                                    updated = parse_pdd_order_record(od, courier_name=cname, checked_at=now_iso)
                                    if updated is not None:
                                        results[sn] = updated
                        except PddOfflineError:
                            raise
                        except Exception:
                            pass

            for sn in targets:
                if sn not in results and sn in target_set:
                    results[sn] = PddOrderLogistics(order_sn=sn, found=False, checked_at=now_iso)

        return results

    def clear_profile(self, owner: str) -> None:
        self.cancel_login(owner)
        profile_dir = self.profile_dir_for(owner)
        with _acquire_serial_browser_lock(
            user_data_dir=str(profile_dir),
            task_name="pdd_clear_profile",
            lock_timeout_sec=15.0,
            lock_scope="profile",
        ):
            if profile_dir.exists():
                shutil.rmtree(profile_dir, ignore_errors=True)

    def shutdown(self) -> None:
        with self._sessions_lock:
            workers = list(self._sessions.values())
            self._sessions.clear()
        for w in workers:
            w.cancel()
        for w in workers:
            w.join(timeout=3.0)
