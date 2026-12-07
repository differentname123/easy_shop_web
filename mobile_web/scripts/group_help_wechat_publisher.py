#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把多人团口令逐条发布到微信小程序「拉我拉我拼团」。

前提（脚本不会替你启动微信，也不会登录）：
  1. 当前 Windows 已登录微信；
  2. 微信里已经打开小程序「拉我拉我拼团」，停留在「拉我拼团」页面即可；
  3. 小程序窗口不要最小化，脚本会自动把它切到前台。

输入：
  - 默认读取 `runtime/group_help_wechat/queue.json`（由 group_help_cloud_pull.py 生成）；
  - 也可以用 `--input codes.json` / `--input codes.txt` 指定口令列表；
  - 加 `--pull-cloud` 会先拉取云端真人 token 团，再开始发布。

常用命令：
    python group_help_wechat_publisher.py --pull-cloud --limit 5
    python group_help_wechat_publisher.py --input queue.json --limit 10 --dry-run
    python group_help_wechat_publisher.py --status
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import re
import sys
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl

# 必须在任何 UIA/COM 调用之前把进程设为 Per-Monitor DPI 感知。
# 否则 UIA 返回的是“虚拟化逻辑坐标”（125% 缩放下会缩小 0.8 倍），
# 而 SetCursorPos/mouse_event 使用的是物理像素，点击会整体偏移、全部落空。
if sys.platform == "win32":
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Generator, Iterable, List, Optional, Sequence, Set, Tuple

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from group_help_cloud_pull import (  # noqa: E402
    CloudPullError,
    DEFAULT_API_BASE,
    describe_funnel,
    extract_token,
    load_done_keys,
    pull_cloud_groups,
    write_queue,
)

_MOBILE_WEB_DIR = _THIS_DIR.parent
DEFAULT_RUNTIME_DIR = _MOBILE_WEB_DIR / "runtime" / "group_help_wechat"
DEFAULT_WINDOW_REGEX = r".*拉我.*拼团.*"
STATIC_PAGE_TEXTS = {
    "分享拼团",
    "拼xx",
    "淘b",
    "J东",
    "抖y",
    "使用拼团口令分享",
    "清空",
    "分享",
    "正在分享",
    "松开使用 拉我拉我拼团 打开",
}
SUCCESS_STATUSES = {"success", "duplicate"}
FINAL_STATUSES = {
    "success",
    "duplicate",
    "invalid_token",
    "expired",
    "needs_product_link",
    "link_invalid",
}


class PublisherError(RuntimeError):
    """发布流程中的可读错误。"""


class WeChatUiError(PublisherError):
    """小程序窗口/页面不可用。"""


class NeedsProductLink(PublisherError):
    """小程序要求补充商品链接，但队列里没有链接。"""


@dataclass
class ItemResult:
    status: str
    message: str = ""
    attempts: int = 1


_FILE_LOGGER: Optional[logging.Logger] = None


def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _setup_file_logger(log_path: Optional[Path] = None) -> Optional[logging.Logger]:
    """配置有界轮转日志文件（2MB x 3），不污染 root logger。"""
    global _FILE_LOGGER
    log = logging.getLogger("group_help_wechat_publisher")
    log.setLevel(logging.INFO)
    log.propagate = False

    for old in list(log.handlers):
        log.removeHandler(old)
        try:
            old.close()
        except Exception:
            pass

    if log_path is None:
        _FILE_LOGGER = None
        return None

    log_path.parent.mkdir(parents=True, exist_ok=True)
    fh = RotatingFileHandler(
        str(log_path),
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    fh.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(fh)
    _FILE_LOGGER = log
    return log


def _log(msg: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    if _FILE_LOGGER is not None:
        try:
            _FILE_LOGGER.info(line)
        except Exception:
            pass


@contextmanager
def acquire_publisher_lock(runtime_dir: Path) -> Generator[bool, None, None]:
    """微信发布单实例非阻塞文件锁，防止双开同时抢占微信窗口与剪贴板。"""
    runtime_dir.mkdir(parents=True, exist_ok=True)
    lock_path = runtime_dir / "publisher.lock"
    lock_file = None
    locked = False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        lock_file = os.fdopen(fd, "r+b")
        if os.fstat(lock_file.fileno()).st_size == 0:
            lock_file.write(b"0")
            lock_file.flush()
        try:
            lock_file.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            locked = False
        yield locked
    finally:
        if locked and lock_file is not None:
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


def _sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


# ---------------------------------------------------------------------------
# 剪贴板：保存/恢复用户原来的文本，粘贴口令后尽量还原
# ---------------------------------------------------------------------------
class ClipboardGuard:
    def __init__(self, restore: bool = True):
        self.restore_enabled = restore
        self._previous: Optional[str] = None
        self._had_text = False

    def __enter__(self) -> "ClipboardGuard":
        try:
            import win32clipboard as cb
            import win32con

            for _ in range(5):
                try:
                    cb.OpenClipboard()
                    try:
                        if cb.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                            self._previous = cb.GetClipboardData(win32con.CF_UNICODETEXT)
                            self._had_text = True
                        elif cb.IsClipboardFormatAvailable(win32con.CF_TEXT):
                            raw = cb.GetClipboardData(win32con.CF_TEXT)
                            self._previous = raw.decode("gbk", errors="ignore") if isinstance(raw, bytes) else str(raw)
                            self._had_text = True
                    finally:
                        cb.CloseClipboard()
                    break
                except Exception:
                    _sleep(0.15)
        except Exception:
            self._previous = None
        return self

    def set_text(self, text: str) -> None:
        import win32clipboard as cb
        import win32con

        last_err: Optional[Exception] = None
        for _ in range(6):
            try:
                cb.OpenClipboard()
                try:
                    cb.EmptyClipboard()
                    cb.SetClipboardData(win32con.CF_UNICODETEXT, text)
                finally:
                    cb.CloseClipboard()
                return
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                _sleep(0.2)
        raise PublisherError(f"写入剪贴板失败：{last_err}")

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.restore_enabled or not self._had_text or self._previous is None:
            return
        try:
            self.set_text(self._previous)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 微信小程序窗口
# ---------------------------------------------------------------------------
class WeChatMiniProgram:
    def __init__(self, window_regex: str = DEFAULT_WINDOW_REGEX, timeout: float = 18.0):
        self.window_regex = window_regex
        self.timeout = timeout
        self.win = None
        self._topmost_changed = False
        self._edit = None
        self._page = None

    # -- 基础 ---------------------------------------------------------------
    def bind(self) -> None:
        auto = self._auto()
        candidates: List[Any] = []
        for w in auto.GetRootControl().GetChildren():
            try:
                if w.ControlTypeName != "WindowControl":
                    continue
                if w.ClassName != "Chrome_WidgetWin_0":
                    continue
                if not re.search(self.window_regex, w.Name or ""):
                    continue
                candidates.append(w)
            except Exception:
                continue
        if not candidates:
            raise WeChatUiError(
                "没有找到微信小程序窗口「拉我拉我拼团」。请先在微信里打开该小程序并停留在「拉我拼团」页面，再重试。"
            )
        # 标题完全匹配优先，避免误绑其它含“拼团”的小程序。
        candidates.sort(key=lambda w: 0 if "拉我拉我拼团" in (w.Name or "") else 1)
        self.win = candidates[0]
        try:
            import win32con
            import win32gui

            hwnd = self.win.NativeWindowHandle
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        except Exception:
            pass
        self.bring_to_front()
        _sleep(0.4)

    def rebind(self) -> None:
        """小程序窗口被关闭重开后会换 HWND，这里重新绑定一次。"""
        self.win = None
        self._edit = None
        self._page = None
        self.bind()

    def bring_to_front(self) -> None:
        """把小程序窗口拉回前台并置顶。

        鼠标消息只会落到“光标下最上层”的窗口：如果小程序被豆包/终端盖住，
        点击会点到别的窗口上，表现为“脚本点了但没反应”。这里用
        AttachThreadInput + SetForegroundWindow 绕过前台窗口锁，
        再用 HWND_TOPMOST 保证点位不被其它置顶窗口挡住。
        """
        if not self.win:
            return
        try:
            import win32con
            import win32gui
            import win32process

            hwnd = self.win.NativeWindowHandle
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            if win32gui.GetForegroundWindow() != hwnd:
                fg = win32gui.GetForegroundWindow()
                tid_fg = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
                tid_me = ctypes.windll.kernel32.GetCurrentThreadId()
                attached = False
                try:
                    if tid_fg and tid_fg != tid_me:
                        attached = bool(ctypes.windll.user32.AttachThreadInput(tid_me, tid_fg, True))
                    win32gui.BringWindowToTop(hwnd)
                    win32gui.SetForegroundWindow(hwnd)
                    win32gui.SetFocus(hwnd)
                finally:
                    if attached:
                        ctypes.windll.user32.AttachThreadInput(tid_me, tid_fg, False)
            win32gui.SetWindowPos(
                hwnd,
                win32con.HWND_TOPMOST,
                0,
                0,
                0,
                0,
                win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW,
            )
            self._topmost_changed = True
        except Exception:
            pass
        _sleep(0.2)

    def restore_topmost(self) -> None:
        if self.win and self._topmost_changed:
            try:
                self.win.SetTopmost(False)
            except Exception:
                pass
            self._topmost_changed = False

    def _auto(self):
        try:
            import uiautomation as auto
        except Exception as exc:  # noqa: BLE001
            raise PublisherError(
                "缺少 uiautomation 依赖。请先在运行脚本的 Python 环境执行：\n"
                "  python -m pip install uiautomation\n"
                f"原始错误：{exc}"
            )
        return auto

    def _client_rect(self) -> Tuple[int, int, int, int]:
        import win32gui

        _, _, width, height = win32gui.GetClientRect(self.win.NativeWindowHandle)
        left, top = win32gui.ClientToScreen(self.win.NativeWindowHandle, (0, 0))
        return int(left), int(top), int(width), int(height)

    def _find_edit(self, timeout: float = 1.5):
        auto = self._auto()
        old = None
        try:
            old = auto.GetGlobalSearchTimeout()
        except Exception:
            pass
        try:
            auto.SetGlobalSearchTimeout(max(0.3, timeout))
            # 小程序页面层级较深（DocumentControl/Page-Frame 下还有多层 GroupControl），
            # searchDepth 太小会漏掉输入框。
            edit = self.win.EditControl(searchDepth=30)
            if not edit.Exists(0, 0):
                return None
            # 拼团首页也有一个搜索框；分享页的口令输入框是 wx-dev-textarea 且明显更高。
            try:
                rect = edit.BoundingRectangle
                if (edit.ClassName or "") == "wx-dev-textarea" and rect.height() >= 60:
                    return edit
            except Exception:
                return None
            return None
        except Exception:
            return None
        finally:
            if old is not None:
                try:
                    auto.SetGlobalSearchTimeout(old)
                except Exception:
                    pass

    def _page_root(self, edit):
        control = edit
        for _ in range(12):
            try:
                control = control.GetParentControl()
            except Exception:
                return None
            if not control:
                return None
            try:
                if control.ClassName == "page_wrapper":
                    return control
            except Exception:
                continue
        return None

    def _collect(self, root, control_type: str) -> List[Any]:
        if root is None:
            return []
        result: List[Any] = []

        def walk(control, depth: int = 0) -> None:
            if depth > 20:
                return
            try:
                if control.ControlTypeName == control_type:
                    result.append(control)
            except Exception:
                pass
            try:
                children = control.GetChildren()
            except Exception:
                children = []
            for child in children:
                walk(child, depth + 1)

        walk(root)
        return result

    def _texts(self, page) -> List[str]:
        names: List[str] = []
        for control in self._collect(page, "TextControl"):
            try:
                name = (control.Name or "").strip()
            except Exception:
                continue
            if name:
                names.append(name)
        return names

    def _button(self, page, name: str):
        for control in self._collect(page, "ButtonControl"):
            try:
                if (control.Name or "") == name:
                    return control
            except Exception:
                continue
        return None

    def _click_control(self, control) -> bool:
        auto = self._auto()
        self.bring_to_front()
        try:
            rect = control.BoundingRectangle
            if rect.width() > 0 and rect.height() > 0:
                auto.Click((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
                return True
        except Exception:
            pass
        try:
            control.Click()
            return True
        except Exception:
            return False

    # -- 页面 ---------------------------------------------------------------
    def has_share_page(self) -> bool:
        return self._find_edit(0.6) is not None

    def _find_text(self, needle: str):
        for control in self._collect(self.win, "TextControl"):
            try:
                if needle in (control.Name or ""):
                    return control
            except Exception:
                continue
        return None

    def in_link_prompt(self) -> bool:
        """当前是否停在「请补充以下信息以继续分享」的补链接态。

        补链接态页面仍有一个 wx-dev-textarea，`has_share_page()` 会误判为正常
        分享页；此时直接复用它会把口令粘进商品链接框，所以必须先退出去。
        """
        edit = self._find_edit(0.8)
        if edit is None:
            return False
        page = self._page_root(edit)
        return any("请补充以下信息" in text for text in self._texts(page))

    def ensure_share_page(self) -> None:
        if self.has_share_page():
            if self.in_link_prompt():
                self.leave_share_page()
            elif self._find_edit(0.6) is not None:
                return
        for _ in range(3):
            # 拼团 feed 底部的「＋ 分享我的拼团」浮动入口。
            entry = self._find_text("分享我的拼团")
            if entry is not None:
                self._click_control(entry)
            else:
                # 小程序刚打开时可能停在首页，首页上有「拼团中心」入口。
                center = self._find_text("拼团中心")
                if center is None:
                    break
                self._click_control(center)
            deadline = time.time() + 6
            while time.time() < deadline:
                if self.has_share_page():
                    return
                _sleep(0.4)
        raise WeChatUiError(
            "没有进入「分享拼团」页面。请确认小程序已打开、没有停在登录/授权页，"
            "且底部能看到「分享我的拼团」，然后重试。"
        )

    def leave_share_page(self) -> None:
        """点左上角返回，退出「分享拼图/补充链接」页，回到拼团 feed。

        补充链接页会同时出现两个输入框，如果不退出去，下一条口令可能被粘进
        链接框。
        """
        if not self.has_share_page():
            return
        auto = self._auto()
        self.bring_to_front()
        for attempt in range(2):
            try:
                rect = self.win.BoundingRectangle
                auto.Click(rect.left + 44, rect.top + 50)
            except Exception:
                return
            deadline = time.time() + 3
            while time.time() < deadline:
                if not self.has_share_page():
                    _sleep(0.3)
                    return
                _sleep(0.3)
        # 再兜底：按 Esc / Alt+Left。
        try:
            self.win.SendKeys("{Esc}")
            _sleep(0.8)
        except Exception:
            pass

    def select_pdd_tab(self) -> None:
        """确保选中「拼xx」标签页；切错平台会导致口令被判无效。"""
        page = None
        edit = self._find_edit(1.0)
        if edit:
            page = self._page_root(edit)
        if page is None:
            page = self.win
        for control in self._collect(page, "TextControl"):
            try:
                if (control.Name or "").strip() == "拼xx":
                    self._click_control(control)
                    _sleep(0.35)
                    return
            except Exception:
                continue

    def clear_form(self) -> None:
        edit = self._find_edit(1.0)
        if not edit:
            return
        page = self._page_root(edit)
        clear_btn = self._button(page, "清空")
        if clear_btn is not None:
            self.bring_to_front()
            try:
                clear_btn.Click()
                _sleep(0.4)
                return
            except Exception:
                pass
            if self._click_control(clear_btn):
                _sleep(0.4)
                return
        # 兜底：全选删除。
        try:
            edit.SetFocus()
            edit.SendKeys("{Ctrl}a")
            edit.SendKeys("{Delete}")
            _sleep(0.3)
        except Exception:
            pass

    def fill_code(self, share_text: str) -> None:
        self.bring_to_front()
        edit = self._find_edit(2.0)
        if not edit:
            raise WeChatUiError("分享页的输入框不见了，请确认小程序没有被关闭。")
        self._edit = edit
        self._page = self._page_root(edit)
        token = extract_token(share_text)
        last_value = ""
        for attempt in range(2):
            try:
                auto = self._auto()
                rect = edit.BoundingRectangle
                if rect.width() > 0 and rect.height() > 0:
                    auto.Click((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
                edit.SetFocus()
                _sleep(0.15)
                edit.SendKeys("{Ctrl}a")
                _sleep(0.1)
                with ClipboardGuard(restore=False) as guard:
                    guard.set_text(share_text)
                edit.SendKeys("{Ctrl}v")
                _sleep(0.45)
                last_value = edit.GetValuePattern().Value or ""
            except Exception:
                last_value = ""
            if token and token in last_value:
                return
            if not token and share_text[:8] in last_value:
                return
            # 第二次尝试用鼠标点击文本框后再粘贴。
            try:
                auto = self._auto()
                rect = edit.BoundingRectangle
                if rect.width() > 0 and rect.height() > 0:
                    auto.Click((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
                    _sleep(0.2)
            except Exception:
                pass
        raise PublisherError(f"口令没有成功粘贴到输入框（当前内容：{last_value[:40]!r}）")

    def _locate_share_button(self) -> Optional[Tuple[int, int]]:
        """通过截屏找绿色分享按钮，返回屏幕坐标。比 UIA 坐标更抗窗口缩放。"""
        from PIL import ImageGrab

        left, top, width, height = self._client_rect()
        if width <= 0 or height <= 0:
            return None
        img = ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True)
        px = img.load()
        w, h = img.size
        xs: List[int] = []
        ys: List[int] = []
        for y in range(int(h * 0.42), h, 2):
            for x in range(0, w, 2):
                r, g, b = px[x, y][:3]
                if g > 125 and r < 115 and b < 140 and (g - r) > 55 and (g - b) > 30:
                    xs.append(x)
                    ys.append(y)
        if not xs:
            return None
        x1, x2 = min(xs), max(xs)
        y1, y2 = min(ys), max(ys)
        if (x2 - x1) < width * 0.35 or (y2 - y1) < 25:
            return None
        return left + (x1 + x2) // 2, top + (y1 + y2) // 2

    def click_share(self) -> None:
        self.bring_to_front()
        auto = self._auto()
        # 优先用 UIA 给出的按钮矩形（进程已 DPI 感知，矩形即物理像素）。
        edit = self._find_edit(1.0)
        page = self._page_root(edit) if edit else None
        share_btn = self._button(page if page is not None else self.win, "分享")
        if share_btn is not None and self._click_control(share_btn):
            return
        # 兜底：截屏找绿色按钮。
        point = self._locate_share_button()
        if point:
            auto.Click(point[0], point[1])
            return
        raise WeChatUiError("没有找到「分享」按钮，请确认小程序停留在「分享拼团」页面。")

    def _app_index(self, control):
        """从输入框往上找 AppIndex：toast/遮罩挂在它下面，和 page_stack 平级。"""
        parent = control
        for _ in range(14):
            try:
                parent = parent.GetParentControl()
            except Exception:
                return None
            if not parent:
                return None
            try:
                if parent.ControlTypeName == "DocumentControl" and (parent.Name or "") == "AppIndex":
                    return parent
            except Exception:
                continue
        return None

    def _toast_texts(self, app_index) -> List[str]:
        """只遍历 AppIndex 下除 page_stack 外的浅层节点，拿到 toast/遮罩文字。

        整棵窗口树有 800+ 节点，逐节点跨进程读取要约 3~5 秒，会错过只显示
        2~3 秒的 toast；toast 层通常只有几个节点，遍历约 0.02 秒。
        """
        names: List[str] = []
        if app_index is None:
            return names

        def collect(control, depth: int = 0) -> None:
            if depth > 2:
                return
            try:
                if control.ControlTypeName == "TextControl":
                    name = (control.Name or "").strip()
                    if name:
                        names.append(name)
            except Exception:
                pass
            try:
                children = control.GetChildren()
            except Exception:
                children = []
            for child in children:
                collect(child, depth + 1)

        try:
            children = app_index.GetChildren()
        except Exception:
            children = []
        for child in children:
            try:
                if (child.AutomationId or "") == "page_stack":
                    continue
            except Exception:
                pass
            collect(child, 0)
        return names

    def wait_result(self, code_text: str, timeout: Optional[float] = None) -> Tuple[str, str]:
        """等待并识别分享结果。

        返回 (status, message)：
          success / duplicate / invalid_token / expired / needs_product_link /
          link_invalid / transient / no_response / timeout_busy
        """
        deadline = time.time() + (timeout or self.timeout)
        started = time.time()
        busy_seen = False
        seen_toast = ""
        token = extract_token(code_text)

        edit = self._edit
        page = self._page
        app_index = self._app_index(edit) if edit is not None else None

        while time.time() < deadline:
            alive = False
            if edit is not None:
                try:
                    alive = edit.Exists(0, 0)
                except Exception:
                    alive = False
            if not alive:
                # 发布成功后页面会自动关闭；窗口还在就按成功处理。
                if self.win and self._window_alive():
                    return "success", "页面已关闭"
                return "no_response", "小程序窗口消失了"

            texts = self._texts(page) if page is not None else []
            texts.extend(self._toast_texts(app_index))
            joined = "\n".join(texts)

            if "请补充以下信息" in joined:
                detail = next((t for t in texts if "请补充以下信息" in t), "")
                return "needs_product_link", detail or "小程序要求补充商品链接"
            if "请勿重复分享" in joined or "该拼团已分享" in joined:
                return "duplicate", "该拼团已分享过"
            if "无效的拼团口令" in joined:
                return "invalid_token", "无效的拼团口令"
            if "分享成功" in joined:
                return "success", "分享成功"
            if any(k in joined for k in ("拼团已结束", "拼团已满", "已失效", "已过期")):
                return "expired", "拼团已结束或已满员"
            if any(k in joined for k in ("分享失败", "请稍后再试", "系统繁忙", "操作频繁", "服务异常", "网络异常")):
                return "transient", "上游暂时失败"
            if "商品链接" in joined and any(k in joined for k in ("无效", "错误", "不正确")):
                return "link_invalid", "补充的商品链接无效"
            if "正在分享" in joined:
                busy_seen = True

            # 记录一条看起来像 toast 的新文本，超时后用于诊断。
            for text in texts:
                if text in STATIC_PAGE_TEXTS:
                    continue
                if token and token in text:
                    continue
                if len(text) <= 40 and ("失败" in text or "错误" in text or "无效" in text):
                    seen_toast = text
                    break

            _sleep(0.25)

        if busy_seen:
            return "timeout_busy", seen_toast or "分享一直处于处理中"
        return "no_response", seen_toast or f"{int(time.time() - started)} 秒内没有出现分享结果"

    def _window_alive(self) -> bool:
        try:
            return bool(self.win and self.win.Exists(0, 0))
        except Exception:
            return False

    def _find_link_edit(self):
        edit = self._find_edit(1.0)
        if not edit:
            return None
        page = self._page_root(edit)
        edits = []
        for control in self._collect(page, "EditControl"):
            try:
                rect = control.BoundingRectangle
                if rect.height() <= 0:
                    continue
                edits.append((rect.top, rect.left, control))
            except Exception:
                continue
        if len(edits) <= 1:
            return None
        edits.sort(key=lambda row: (row[0], row[1]))
        main_top = None
        try:
            main_top = edit.BoundingRectangle.top
        except Exception:
            main_top = None
        for top, _left, control in edits:
            if main_top is not None and top >= main_top + 60:
                return control
        return edits[-1][2]

    def fill_product_link(self, link: str) -> None:
        self.bring_to_front()
        link_edit = self._find_link_edit()
        if link_edit is None:
            raise PublisherError("小程序要求补充商品链接，但没有找到链接输入框。")
        link_edit.SetFocus()
        _sleep(0.15)
        link_edit.SendKeys("{Ctrl}a")
        _sleep(0.1)
        with ClipboardGuard(restore=False) as guard:
            guard.set_text(link)
        link_edit.SendKeys("{Ctrl}v")
        _sleep(0.5)
        value = ""
        try:
            value = link_edit.GetValuePattern().Value or ""
        except Exception:
            pass
        if "http" not in value:
            raise PublisherError("商品链接没有成功粘贴到补充输入框。")


# ---------------------------------------------------------------------------
# 队列 / 状态
# ---------------------------------------------------------------------------
def load_items(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        raise PublisherError(f"输入文件不存在：{path}")
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            raise PublisherError(f"输入 JSON 解析失败：{exc}") from exc
        if isinstance(data, dict):
            raw_items = data.get("items") or []
        elif isinstance(data, list):
            raw_items = data
        else:
            raw_items = []
    else:
        raw_items = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                raw_items.append({"share_text": line})

    items: List[Dict[str, Any]] = []
    for raw in raw_items:
        if isinstance(raw, str):
            raw = {"share_text": raw}
        if not isinstance(raw, dict):
            continue
        share_text = str(raw.get("share_text") or "").strip()
        share_code = str(raw.get("share_code") or "").strip() or extract_token(share_text)
        if not share_text and share_code:
            share_text = f"⇥{share_code}⇤"
        if not share_text:
            continue
        item = dict(raw)
        item["share_text"] = share_text
        item["share_code"] = share_code
        item["product_link"] = str(raw.get("product_link") or "").strip()
        item["goods_name"] = str(raw.get("goods_name") or "").strip()
        item["group_order_id"] = str(raw.get("group_order_id") or "").strip()
        items.append(item)
    return items


def load_link_map(path: Optional[Path]) -> Dict[str, str]:
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    if isinstance(data, dict):
        if "items" in data and isinstance(data["items"], dict):
            data = data["items"]
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str) and v.strip()}
    return {}


class StateStore:
    def __init__(self, path: Path, max_age_days: int = 30, max_entries: int = 5000):
        self.path = path
        self.max_age_seconds = max_age_days * 86400
        self.max_entries = max_entries
        self.data: Dict[str, Any] = {"version": 1, "updated_at": 0, "items": {}}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), dict):
                self.data = data
        except Exception:
            # 状态文件损坏时不阻断任务，重新开始记录。
            self.data = {"version": 1, "updated_at": 0, "items": {}}

    def key(self, item: Dict[str, Any]) -> str:
        return str(item.get("share_code") or item.get("group_order_id") or "").strip()

    def get(self, key: str) -> Dict[str, Any]:
        row = (self.data.get("items") or {}).get(key)
        return row if isinstance(row, dict) else {}

    def status(self, key: str) -> str:
        return str(self.get(key).get("status") or "")

    def mark(self, key: str, status: str, item: Dict[str, Any], message: str = "", attempts: int = 1) -> None:
        items = self.data.setdefault("items", {})
        items[key] = {
            "status": status,
            "message": message,
            "attempts": attempts,
            "share_code": item.get("share_code", ""),
            "group_order_id": item.get("group_order_id", ""),
            "goods_name": item.get("goods_name", ""),
            "updated_at": int(time.time()),
        }
        self.save()

    def save(self) -> None:
        now = int(time.time())
        items = self.data.get("items") or {}
        cutoff = now - self.max_age_seconds
        kept = {
            k: v
            for k, v in items.items()
            if isinstance(v, dict) and int(v.get("updated_at") or 0) >= cutoff
        }
        if len(kept) > self.max_entries:
            ordered = sorted(kept.items(), key=lambda kv: int(kv[1].get("updated_at") or 0), reverse=True)
            kept = dict(ordered[: self.max_entries])
        self.data["items"] = kept
        self.data["version"] = 1
        self.data["updated_at"] = now
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def summary(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for row in (self.data.get("items") or {}).values():
            status = str((row or {}).get("status") or "unknown")
            counts[status] = counts.get(status, 0) + 1
        return counts


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
class Publisher:
    def __init__(
        self,
        app: WeChatMiniProgram,
        state: StateStore,
        interval: float = 4.0,
        jitter: float = 1.5,
        retries: int = 2,
        timeout: float = 18.0,
        link_map: Optional[Dict[str, str]] = None,
    ):
        self.app = app
        self.state = state
        self.interval = max(0.0, interval)
        self.jitter = max(0.0, jitter)
        self.retries = max(0, retries)
        self.timeout = max(5.0, timeout)
        self.link_map = link_map or {}

    def _product_link(self, item: Dict[str, Any]) -> str:
        code = str(item.get("share_code") or "").strip()
        link = str(item.get("product_link") or "").strip()
        if not link and code:
            link = str(self.link_map.get(code) or "").strip()
        return link

    def _wait(self) -> None:
        pause = self.interval + random.uniform(0, self.jitter) if self.interval else 0
        _sleep(pause)

    def share_one(self, item: Dict[str, Any]) -> ItemResult:
        code_text = str(item.get("share_text") or "")
        key = self.state.key(item)

        last_status = "no_response"
        last_message = ""
        attempts = 0
        invalid_retry_left = 1

        while attempts <= self.retries:
            attempts += 1
            try:
                self.app.ensure_share_page()
                self.app.clear_form()
                self.app.fill_code(code_text)
                self.app.click_share()
                status, message = self.app.wait_result(code_text, timeout=self.timeout)
            except WeChatUiError as exc:
                # 小程序窗口可能被重开（HWND 变了），先尝试重新绑定一次。
                if attempts == 1:
                    _log(f"窗口/页面异常，尝试重新绑定：{exc}")
                    try:
                        self.app.rebind()
                        continue
                    except PublisherError:
                        raise exc
                raise
            except PublisherError as exc:
                last_status, last_message = "failed", str(exc)
                _sleep(1.0)
                continue

            last_status, last_message = status, message
            if status == "needs_product_link":
                link = self._product_link(item)
                if not link:
                    # 小程序弹「请补充以下信息以继续分享」后要停留一会儿，让人能看到
                    # 页面上的提示，再退回 feed，便于排查到底是哪一条要补链接。
                    _sleep(1.0)
                    self.app.leave_share_page()
                    return ItemResult(
                        "needs_product_link",
                        "小程序要求补充商品链接（云端该团没有链接字段）；"
                        "可在 --link-map 里补一条 https 商品链接后用 --retry-failed 重试",
                        attempts,
                    )
                try:
                    self.app.fill_product_link(link)
                    self.app.click_share()
                    status, message = self.app.wait_result(code_text, timeout=self.timeout)
                    last_status, last_message = status, message
                except PublisherError as exc:
                    self.app.leave_share_page()
                    return ItemResult("link_invalid", f"补充商品链接失败：{exc}", attempts)
                if status == "success":
                    return ItemResult("success", message, attempts)
                if status == "duplicate":
                    self.app.leave_share_page()
                    return ItemResult("duplicate", message, attempts)
                if status == "link_invalid":
                    self.app.leave_share_page()
                    return ItemResult("link_invalid", message, attempts)
                if status == "needs_product_link":
                    self.app.leave_share_page()
                    return ItemResult("link_invalid", "补充链接后小程序仍要求商品链接", attempts)
                if status in ("transient", "no_response", "timeout_busy"):
                    continue
                return ItemResult(status, message, attempts)

            if status == "invalid_token" and invalid_retry_left > 0:
                # 可能之前手动切到了淘b/京东标签，导致口令被判无效。
                invalid_retry_left -= 1
                try:
                    self.app.select_pdd_tab()
                    self.app.clear_form()
                except Exception:
                    pass
                _sleep(1.0)
                continue

            if status in FINAL_STATUSES:
                return ItemResult(status, message, attempts)

            if status in ("transient", "no_response", "timeout_busy"):
                _sleep(2.0 + attempts * 2)
                continue

            # 未识别的状态按可重试处理。
            _sleep(1.5)

        if last_status == "needs_product_link":
            return ItemResult("needs_product_link", last_message, attempts)
        return ItemResult("failed" if last_status not in FINAL_STATUSES else last_status, last_message, attempts)

    def run(self, items: Sequence[Dict[str, Any]], force: bool = False, retry_failed: bool = False) -> Dict[str, int]:
        stats = {"success": 0, "duplicate": 0, "needs_product_link": 0, "invalid_token": 0,
                 "expired": 0, "link_invalid": 0, "failed": 0, "skipped": 0}
        total = len(items)
        for idx, item in enumerate(items, 1):
            key = self.state.key(item)
            old_status = self.state.status(key)
            if not force:
                if old_status in SUCCESS_STATUSES:
                    stats["skipped"] += 1
                    _log(f"[{idx}/{total}] 跳过 {key}：已处理（{old_status}）")
                    continue
                if old_status and not retry_failed:
                    stats["skipped"] += 1
                    _log(f"[{idx}/{total}] 跳过 {key}：状态 {old_status}，如需重试请加 --retry-failed")
                    continue

            title = str(item.get("goods_name") or "")[:24]
            price = item.get("group_price")
            _log(f"[{idx}/{total}] 发布 {key}  ¥{price}  {title}")
            result = self.share_one(item)
            self.state.mark(key, result.status, item, result.message, result.attempts)
            stats[result.status] = stats.get(result.status, 0) + 1
            _log(f"[{idx}/{total}] -> {result.status}：{result.message}")
            if idx < total:
                self._wait()
        return stats


def filter_actionable_items(
    items: Sequence[Dict[str, Any]],
    state: StateStore,
    *,
    force: bool = False,
    retry_failed: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    """在拉起微信窗口前纯内存筛选真正待发的记录，避免无新单时也抢占桌面窗口。"""
    actionable: List[Dict[str, Any]] = []
    skipped: List[Tuple[str, str]] = []
    for item in items:
        key = state.key(item)
        old_status = state.status(key)
        if not force:
            if old_status in SUCCESS_STATUSES:
                skipped.append((key, old_status))
                continue
            if old_status and not retry_failed:
                skipped.append((key, old_status))
                continue
        actionable.append(item)
    return actionable, skipped


def _default_queue(runtime_dir: Path) -> Path:
    return runtime_dir / "queue.json"


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把多人团口令逐条发布到微信小程序「拉我拉我拼团」")
    parser.add_argument("--input", "-i", type=Path, default=None, help="直接给一份口令 JSON/TXT，给了就不连云端")
    parser.add_argument("--no-pull", action="store_true", help="不连云端，只用现有 queue.json 发布")
    parser.add_argument("--pull-cloud", action="store_true", help="兼容参数：拉取本来就是默认行为")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="云端地址")
    parser.add_argument("--limit", type=int, default=20, help="本次最多发布多少条，0 表示不限制")
    parser.add_argument("--interval", type=float, default=4.0, help="两条之间的基础间隔秒数")
    parser.add_argument("--jitter", type=float, default=1.5, help="间隔随机抖动秒数")
    parser.add_argument("--timeout", type=float, default=18.0, help="单条等待结果的最长秒数")
    parser.add_argument("--retries", type=int, default=2, help="网络/无响应类失败的重试次数")
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME_DIR, help="运行数据目录")
    parser.add_argument("--state", type=Path, default=None, help="状态文件路径")
    parser.add_argument("--window-title", default=DEFAULT_WINDOW_REGEX, help="小程序窗口标题正则")
    parser.add_argument("--link-map", type=Path, default=None, help="可选的 share_code -> 商品链接 JSON，用于补齐小程序索要链接的团")
    parser.add_argument("--force", action="store_true", help="忽略成功/重复状态，强制再发布")
    parser.add_argument("--retry-failed", action="store_true", help="重试之前失败/跳过的团")
    parser.add_argument("--dry-run", action="store_true", help="只打印队列，不操作微信")
    parser.add_argument("--status", action="store_true", help="只查看状态统计，不发布")
    parser.add_argument("--no-restore-clipboard", action="store_true", help="不恢复用户原剪贴板")
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    _configure_console_utf8()
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    runtime_dir: Path = args.runtime_dir
    runtime_dir.mkdir(parents=True, exist_ok=True)
    _setup_file_logger(None if args.status else (runtime_dir / "publisher.log"))
    state_path = args.state or (runtime_dir / "state.json")
    state = StateStore(state_path)

    try:
        if args.status:
            counts = state.summary()
            print(f"状态文件：{state_path}")
            if counts:
                for key, value in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
                    print(f"  {key}: {value}")
            else:
                print("  （还没有处理记录）")
            return 0

        queue_path = args.input or _default_queue(runtime_dir)

        if args.input is None and not args.no_pull:
            exclude = load_done_keys(state_path)
            try:
                # 拉取阶段扫全量，不受 --limit 影响；--limit 只限制本次发布条数。
                # 否则 --limit 5 会连带只接受 5 条，看起来像“云端只有 5 个”。
                items, pull_stats = pull_cloud_groups(
                    api_base=args.api_base,
                    limit=0,
                    exclude_keys=exclude,
                )
            except CloudPullError as exc:
                print(f"[ERROR] {exc}", file=sys.stderr)
                return 2
            write_queue(queue_path, items, pull_stats, args.api_base)
            for line in describe_funnel(pull_stats, state.summary(), len(items)):
                _log(line)
            if items:
                _log(f"待发布 {len(items)} 条（其余为空表示当前云端没有新的真人口令）：")
                for idx, item in enumerate(items, 1):
                    key = state.key(item)
                    old = state.status(key) or "new"
                    _log(
                        f"    {idx}. {key}  ¥{item.get('group_price')}  "
                        f"{str(item.get('goods_name') or '')[:22]}  上次状态:{old}"
                    )
            else:
                _log("当前没有新的可发布真人口令；新增的团会在下次 --pull-cloud 时自动出现。")

        items = load_items(queue_path)
        link_map = load_link_map(args.link_map)
        if args.limit and args.limit > 0:
            items = items[: args.limit]

        if args.dry_run:
            print(f"队列：{queue_path}  共 {len(items)} 条（状态文件：{state_path}）")
            for idx, item in enumerate(items, 1):
                key = state.key(item)
                print(
                    f"{idx:>3}. [{state.status(key) or 'new'}] {item.get('share_code', '')}  "
                    f"¥{item.get('group_price')}  {str(item.get('goods_name') or '')[:36]}"
                )
            return 0

        if not items:
            _log("没有需要发布的口令。可先用 --pull-cloud 拉取云端数据。")
            return 0

        actionable_items, skipped_rows = filter_actionable_items(
            items,
            state,
            force=args.force,
            retry_failed=args.retry_failed,
        )
        if not actionable_items:
            _log(
                f"本轮没有待发布的新口令（跳过 {len(skipped_rows)} 条已处理/待补链记录），不打扰微信窗口。"
            )
            return 0

        if sys.platform != "win32":
            print("[ERROR] 该发布脚本只能在 Windows（本机微信小程序）上运行。", file=sys.stderr)
            return 2

        with acquire_publisher_lock(runtime_dir) as locked:
            if not locked:
                _log("[WARN] 已有另一个微信发布进程正在运行，跳过本轮避免抢占微信窗口。")
                return 4

            app = WeChatMiniProgram(window_regex=args.window_title, timeout=args.timeout)
            try:
                app.bind()
                app.ensure_share_page()
                app.select_pdd_tab()
                app.clear_form()
                _log(f"已绑定小程序窗口：{app.win.Name}")
            except PublisherError as exc:
                print(f"[ERROR] {exc}", file=sys.stderr)
                return 3

            publisher = Publisher(
                app=app,
                state=state,
                interval=args.interval,
                jitter=args.jitter,
                retries=args.retries,
                timeout=args.timeout,
                link_map=link_map,
            )
            try:
                # 整次运行前保存用户剪贴板，结束后恢复；单条 fill 内部不再重复恢复。
                with ClipboardGuard(restore=not args.no_restore_clipboard):
                    stats = publisher.run(
                        actionable_items,
                        force=args.force,
                        retry_failed=args.retry_failed,
                    )
            except KeyboardInterrupt:
                state.save()
                print("\n[WARN] 已中断，进度已保存。", file=sys.stderr)
                return 130
            except WeChatUiError as exc:
                state.save()
                print(f"[ERROR] {exc}", file=sys.stderr)
                return 3
            finally:
                app.restore_topmost()

        total_skipped = stats.get("skipped", 0) + len(skipped_rows)
        print(
            "本次完成：成功 {success}，重复 {duplicate}，需补链接 {needs_product_link}，"
            "口令无效 {invalid_token}，已结束 {expired}，链接无效 {link_invalid}，"
            "失败 {failed}，跳过 {skipped}".format(
                success=stats.get("success", 0),
                duplicate=stats.get("duplicate", 0),
                needs_product_link=stats.get("needs_product_link", 0),
                invalid_token=stats.get("invalid_token", 0),
                expired=stats.get("expired", 0),
                link_invalid=stats.get("link_invalid", 0),
                failed=stats.get("failed", 0),
                skipped=total_skipped,
            )
        )
        return 0
    finally:
        _setup_file_logger(None)


if __name__ == "__main__":
    raise SystemExit(main())
