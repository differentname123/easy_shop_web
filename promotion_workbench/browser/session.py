# -*- coding: utf-8 -*-
"""
独立可复用的浏览器生命周期与反检测会话管理。
==============================================================
1. 严格禁止依赖或导入 `xianyu_workbench`，保持推广工作台完全独立。
2. 按账号目录哈希隔离进程内线程锁与 OS 内核文件锁，不同账号互不阻塞。
3. 持久化上下文（有头登录 / 无头执行）与纯内存无痕上下文（匿名验存）均在 finally 中确定性释放。
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import random
import re
import tempfile
import threading
import time
from typing import Any, Dict, Generator, Optional, Tuple

if os.name == "nt":
    import msvcrt
    import winreg
else:
    import fcntl
    winreg = None  # type: ignore[assignment]

try:
    from patchright.sync_api import sync_playwright  # type: ignore[import-not-found]
except ImportError:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sync_playwright = None  # type: ignore[assignment]

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
_DEFAULT_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)
_DEFAULT_HEADLESS_VIEWPORT = {"width": 1440, "height": 900}

_LOCKS_GUARD = threading.Lock()
_PROFILE_THREAD_LOCKS: Dict[str, threading.Lock] = {}
_RESOLVED_DESKTOP_UA: Optional[str] = None


class BrowserLockTimeoutError(TimeoutError):
    """等待账号浏览器目录串行锁超时异常。"""

    def __init__(self, profile_dir: Path, timeout_sec: float) -> None:
        self.profile_dir = Path(profile_dir)
        self.timeout_sec = float(timeout_sec)
        super().__init__(f"等待浏览器目录锁超时 (>{self.timeout_sec:.1f}s): {self.profile_dir}")


def _validate_segment(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if not _SAFE_SEGMENT_RE.fullmatch(cleaned) or cleaned in (".", "..") or ".." in cleaned:
        raise ValueError(f"非法的 {label}: {value!r}（仅允许 1-48 位字母、数字、._- 且不可含路径穿越）")
    return cleaned


def resolve_profiles_root() -> Path:
    """解析多平台浏览器持久化根目录，支持 PROMO_PROFILES_ROOT 环境变量覆写。"""
    env_root = os.environ.get("PROMO_PROFILES_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    repo_promo_root = Path(__file__).resolve().parents[1]
    return (repo_promo_root / "data" / "profiles").resolve()


def resolve_profile_dir(
    platform: str,
    account_role: str = "default",
    profiles_root: Optional[Path] = None,
) -> Path:
    """按平台与账号角色解析隔离的浏览器 Profile 目录（严格防止路径穿越）。"""
    safe_platform = _validate_segment(platform, "platform")
    safe_role = _validate_segment(account_role or "default", "account_role")
    root = Path(profiles_root).expanduser().resolve() if profiles_root is not None else resolve_profiles_root()
    target = (root / safe_platform / safe_role).resolve()
    # 二次确认仍在 root 之下
    target.relative_to(root)
    return target


def resolve_desktop_user_agent() -> str:
    """探测本机 Chrome 主版本号并构造桌面 UA，避免 HeadlessChrome 指纹泄露。"""
    global _RESOLVED_DESKTOP_UA
    if _RESOLVED_DESKTOP_UA:
        return _RESOLVED_DESKTOP_UA

    major = ""
    if os.name == "nt" and winreg is not None:
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for subkey in (
                r"Software\Google\Chrome\BLBeacon",
                r"SOFTWARE\Wow6432Node\Google\Chrome\BLBeacon",
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        ver, _ = winreg.QueryValueEx(key, "version")
                        m = re.match(r"(\d+)\.", str(ver or ""))
                        if m:
                            major = m.group(1)
                            break
                except OSError:
                    continue
            if major:
                break

    _RESOLVED_DESKTOP_UA = (
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
        if major
        else _DEFAULT_DESKTOP_UA
    )
    return _RESOLVED_DESKTOP_UA


def _get_lock_targets(profile_dir: Path) -> Tuple[threading.Lock, Path]:
    norm = os.path.normcase(os.path.abspath(str(profile_dir)))
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]
    with _LOCKS_GUARD:
        tlock = _PROFILE_THREAD_LOCKS.get(digest)
        if tlock is None:
            tlock = threading.Lock()
            _PROFILE_THREAD_LOCKS[digest] = tlock
    lock_path = Path(tempfile.gettempdir()) / f"promo_profile_{digest}.lock"
    return tlock, lock_path


@contextmanager
def acquire_profile_lock(
    profile_dir: Path,
    timeout_sec: float = 90.0,
) -> Generator[None, None, None]:
    """
    按账号目录隔离的「进程内线程锁 + 跨进程 OS 内核文件锁」。
    不同账号目录可并发执行，同一账号目录严格串行排队。
    """
    resolved_dir = Path(profile_dir)
    timeout = max(0.2, float(timeout_sec or 90.0))
    deadline = time.monotonic() + timeout
    thread_lock, lock_file_path = _get_lock_targets(resolved_dir)

    remaining = max(0.05, deadline - time.monotonic())
    if not thread_lock.acquire(timeout=remaining):
        raise BrowserLockTimeoutError(resolved_dir, timeout)

    lock_file = None
    file_locked = False
    try:
        lock_file_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_file_path), os.O_CREAT | os.O_RDWR)
        lock_file = os.fdopen(fd, "r+b")
        if os.fstat(lock_file.fileno()).st_size == 0:
            lock_file.write(b"0")
            lock_file.flush()

        while True:
            try:
                lock_file.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                file_locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise BrowserLockTimeoutError(resolved_dir, timeout)
                time.sleep(0.15)

        yield
    finally:
        if file_locked and lock_file is not None:
            try:
                lock_file.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        if lock_file is not None:
            try:
                lock_file.close()
            except Exception:
                pass
        thread_lock.release()


def _require_sync_playwright():
    if sync_playwright is None:
        raise RuntimeError("未检测到 patchright 或 playwright，请先安装浏览器自动化依赖")
    return sync_playwright


def _build_launch_args(headless: bool) -> list[str]:
    args = ["--disable-blink-features=AutomationControlled"]
    if headless:
        args.extend([
            "--headless=new",
            "--disable-dev-shm-usage",
            "--js-flags=--max-old-space-size=512",
        ])
    else:
        args.extend(["--start-maximized", "--window-position=0,0"])
    return args


@contextmanager
def open_persistent_page(
    profile_dir: Path,
    headless: bool = False,
    lock_timeout_sec: float = 90.0,
    viewport: Optional[Dict[str, int]] = None,
) -> Generator[Tuple[Any, Any], None, None]:
    """
    打开挂载指定持久化账号目录的浏览器页面，返回 `(context, page)`。
    整个生命周期受 `acquire_profile_lock` 保护并在退出时确定性释放资源。
    """
    sp = _require_sync_playwright()
    resolved_dir = Path(profile_dir)
    resolved_dir.mkdir(parents=True, exist_ok=True)

    with acquire_profile_lock(resolved_dir, timeout_sec=lock_timeout_sec):
        pw = sp().start()
        context = None
        try:
            kwargs: Dict[str, Any] = {
                "channel": "chrome",
                "user_data_dir": str(resolved_dir),
                "headless": headless,
                "args": _build_launch_args(headless=headless),
                "ignore_default_args": ["--enable-automation"],
            }
            if headless:
                kwargs["viewport"] = dict(viewport or _DEFAULT_HEADLESS_VIEWPORT)
                kwargs["user_agent"] = resolve_desktop_user_agent()
            else:
                if viewport is not None:
                    kwargs["viewport"] = dict(viewport)
                else:
                    kwargs["no_viewport"] = True

            context = pw.chromium.launch_persistent_context(**kwargs)
            page = context.pages[0] if context.pages else context.new_page()
            yield context, page
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            try:
                pw.stop()
            except Exception:
                pass


@contextmanager
def open_ephemeral_page(
    headless: bool = True,
    viewport: Optional[Dict[str, int]] = None,
) -> Generator[Tuple[Any, Any], None, None]:
    """
    打开纯内存无痕临时浏览器页面（不持久化任何 Cookie/LocalStorage），用于匿名公开可见性验存。
    """
    sp = _require_sync_playwright()
    pw = sp().start()
    browser = None
    context = None
    try:
        browser = pw.chromium.launch(
            channel="chrome",
            headless=headless,
            args=_build_launch_args(headless=headless),
            ignore_default_args=["--enable-automation"],
        )
        ctx_kwargs: Dict[str, Any] = {
            "user_agent": resolve_desktop_user_agent(),
            "viewport": dict(viewport or _DEFAULT_HEADLESS_VIEWPORT),
        }
        context = browser.new_context(**ctx_kwargs)
        page = context.new_page()
        yield context, page
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        try:
            pw.stop()
        except Exception:
            pass


def human_pause(min_sec: float = 0.4, max_sec: float = 1.2) -> None:
    """模拟真人短暂停顿。"""
    low = max(0.05, float(min_sec))
    high = max(low, float(max_sec))
    time.sleep(random.uniform(low, high))


def human_type(page: Any, locator: Any, text: str) -> None:
    """模拟真人点击聚焦后按随机字间延迟输入文本，确保触发前端响应式输入事件。"""
    locator.click()
    human_pause(0.15, 0.35)
    for ch in text:
        page.keyboard.type(ch, delay=random.randint(35, 110))
        if ch in ("，", "。", "！", "？", ",", ".", "\n"):
            time.sleep(random.uniform(0.08, 0.22))
