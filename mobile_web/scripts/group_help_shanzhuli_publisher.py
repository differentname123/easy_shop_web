#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把多人团口令发布到微信小程序「闪助力」

流程和 `group_help_wechat_publisher.py` 一致：拉云端真人口令 -> 过滤
-> 在小程序「分享我的拼团」弹窗里逐条粘贴并发布。区别只在 UI：
闪助力是一个底部弹窗（pin-fab 打开、wx-dev-textarea 输入、pin-btn--p 发布），
发布成功后弹窗自动关闭并提示「已发布到多人团列表」。

用法：
    python group_help_shanzhuli_publisher.py                # 拉取 + 发布（默认）
    python group_help_shanzhuli_publisher.py --dry-run       # 只拉取、列清单
    python group_help_shanzhuli_publisher.py --status        # 看历史状态
    python group_help_shanzhuli_publisher.py --no-pull       # 不连云端，跑现有队列

前置条件：微信已登录，小程序「闪助力」已打开（可以是最小化或隐藏状态）。
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
import argparse
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# DPI 必须在导入 uiautomation 之前声明，否则 UIA 返回 0.8 倍逻辑坐标，
# 与物理像素的鼠标注入对不上，点击会整体偏移。
try:  # noqa: SIM105
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # noqa: BLE001
    pass

import uiautomation as auto  # noqa: E402
import win32con  # noqa: E402
import win32gui  # noqa: E402
import win32process  # noqa: E402

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

# 拉取/过滤/状态这三块直接复用拉我拼团那套，避免两套判定标准。
from group_help_cloud_pull import (  # noqa: E402
    CloudPullError,
    DEFAULT_API_BASE,
    describe_funnel,
    load_done_keys,
    pull_cloud_groups,
    write_queue,
)
from group_help_wechat_publisher import ClipboardGuard, StateStore  # noqa: E402

_MOBILE_WEB_DIR = _THIS_DIR.parent
DEFAULT_RUNTIME_DIR = _MOBILE_WEB_DIR / "runtime" / "group_help_shanzhuli"
DEFAULT_WINDOW_REGEX = "闪助力"
SUCCESS_PHRASES = ("已发布到多人团列表", "发布成功")
INVALID_PHRASES = ("请到某夕夕拼团页重新复制口令", "无效的拼团口令", "口令无效")
# 弹窗里那句「复制不到口令时，可以粘贴分享链接并补填商品名」是常驻帮助文案，
# 不能当判据用；口令识别不出来时发布按钮会变灰，靠按钮状态判断才准。
SHEET_HINT_WORDS = ("未识别", "待识别", "未获取", "剩余名额")
# failed / unverified 允许跨轮自动重试；成功和明确被拒的状态才永久跳过。
AUTO_RETRY_STATUSES = ("failed", "unverified")
MAX_AUTO_RETRIES = 2

_LOG_PATH: Optional[Path] = None


def _log(message: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {message}"
    print(line, flush=True)
    if _LOG_PATH is not None:
        try:
            with _LOG_PATH.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass


class ShanZhuliError(RuntimeError):
    """发布流程里的可读错误。"""


class ShanZhuliUnusable(ShanZhuliError):
    """口令贴进去也发不出去（小程序没识别出团信息，发布按钮是灰的）。重试同一个内容没有意义。"""


class ShanZhuliPublisher:
    """对「闪助力」小程序的操作封装。"""

    def __init__(self, window_regex: str = DEFAULT_WINDOW_REGEX, timeout: float = 12.0):
        self.window_regex = window_regex
        self.timeout = timeout
        self.win = None
        self._topmost_changed = False
        self._edit = None
        self.clip: Optional[ClipboardGuard] = None

    # ------------------------------------------------------------------ 窗口
    def bind(self) -> None:
        auto.SetGlobalSearchTimeout(3)
        candidates = [
            auto.WindowControl(searchDepth=1, RegexName=self.window_regex),
            auto.WindowControl(searchDepth=2, RegexName=self.window_regex),
        ]
        win = None
        for candidate in candidates:
            try:
                if candidate.Exists(0, 0):
                    win = candidate
                    break
            except Exception:  # noqa: BLE001
                continue
        if win is None:
            hwnd = self._find_hwnd()
            if hwnd:
                win = auto.ControlFromHandle(hwnd)
        if win is None:
            raise ShanZhuliError("没找到「闪助力」小程序窗口，请先在微信里打开它")
        self.win = win
        hwnd = self._hwnd()
        try:
            rect = win.BoundingRectangle
            if (hwnd and win32gui.IsIconic(hwnd)) or not rect.width() or rect.left < -1000:
                if hwnd:
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                    time.sleep(0.4)
        except Exception:  # noqa: BLE001
            pass
        self.bring_to_front()
        time.sleep(0.4)

    def _hwnd(self) -> int:
        return int(self.win.NativeWindowHandle) if self.win is not None else 0

    def _find_hwnd(self) -> Optional[int]:
        found: List[int] = []

        def enum(hwnd, _):
            try:
                title = win32gui.GetWindowText(hwnd)
                cls = win32gui.GetClassName(hwnd)
            except Exception:  # noqa: BLE001
                return
            if self.window_regex in title and cls.startswith("Chrome_WidgetWin"):
                found.append(hwnd)

        win32gui.EnumWindows(enum, None)
        return found[0] if found else None

    def rebind(self) -> None:
        self.win = None
        self._topmost_changed = False
        self._edit = None
        self.bind()

    def bring_to_front(self) -> None:
        """把小程序窗口拉回前台并置顶，绕过 Windows 前台窗口锁。"""
        if self.win is None:
            self.bind()
        hwnd = self._hwnd()
        if not hwnd:
            return
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            fg = win32gui.GetForegroundWindow()
            if fg != hwnd:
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
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)

    def restore_topmost(self) -> None:
        if self.win is not None and self._topmost_changed:
            hwnd = self._hwnd()
            restored = False
            if hwnd:
                try:
                    win32gui.SetWindowPos(
                        hwnd,
                        win32con.HWND_NOTOPMOST,
                        0,
                        0,
                        0,
                        0,
                        win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE,
                    )
                    restored = True
                except Exception:  # noqa: BLE001
                    pass
            if not restored:
                try:
                    self.win.SetTopmost(False)
                except Exception:  # noqa: BLE001
                    pass
            self._topmost_changed = False

    # ------------------------------------------------------------------ 控件
    def _walk(self, root, max_depth: int = 22):
        stack = [(root, 0)]
        while stack:
            ctrl, depth = stack.pop()
            yield depth, ctrl
            if depth >= max_depth:
                continue
            try:
                children = ctrl.GetChildren()
            except Exception:  # noqa: BLE001
                continue
            for child in children:
                stack.append((child, depth + 1))

    def _find(self, class_part: str, name_part: str = "", max_depth: int = 22):
        if self.win is None:
            return None
        for _depth, ctrl in self._walk(self.win, max_depth):
            try:
                cls = ctrl.ClassName or ""
                name = (ctrl.Name or "").strip()
            except Exception:  # noqa: BLE001
                continue
            if class_part in cls and (not name_part or name_part in name):
                return ctrl
        return None

    def _click(self, ctrl) -> bool:
        if ctrl is None:
            return False
        self.bring_to_front()
        try:
            ctrl.Click()
            return True
        except Exception:  # noqa: BLE001
            pass
        try:
            rect = ctrl.BoundingRectangle
            auto.Click(rect.left + rect.width() // 2, rect.top + rect.height() // 2)
            return True
        except Exception:  # noqa: BLE001
            return False

    def texts(self) -> List[str]:
        names: List[str] = []
        if self.win is None:
            return names
        for _depth, ctrl in self._walk(self.win, 20):
            try:
                if ctrl.ControlTypeName != "TextControl":
                    continue
                name = (ctrl.Name or "").strip()
            except Exception:  # noqa: BLE001
                continue
            if name and len(name) <= 60:
                names.append(name)
        return names

    def in_sheet(self, texts: Optional[Sequence[str]] = None) -> bool:
        """弹窗是否打开。

        文字判据（标题「分享我的拼团」）优先，再退到结构判据：弹窗里独有的
        「粘贴」按钮和输入框容器。Chromium 重绘时 UIA 偶尔抓不到文字，
        只看文字会把"已经打开"判成"没打开"，进而整条被记成失败。
        """
        names = self.texts() if texts is None else texts
        if any("分享我的拼团" in text for text in names):
            return True
        return self._find("pin-paste-btn") is not None or self._find("pin-textarea") is not None

    # ------------------------------------------------------------------ 弹窗
    def _dismiss_mask(self) -> None:
        """收起上一轮可能残留的全屏遮罩——它会把下一次「发布拼团」点击吃掉。"""
        close_btn = self._find("pin-sheet__close")
        if close_btn is not None:
            self._click(close_btn)
        elif self.win is not None:
            rect = self.win.BoundingRectangle
            auto.Click(rect.left + rect.width() // 2, rect.top + int(rect.height() * 0.25))
        time.sleep(0.6)

    def open_sheet(self) -> None:
        self.bring_to_front()
        if self.in_sheet():
            time.sleep(0.4)
            return
        last_problem = "没找到「发布拼团」按钮"
        for attempt in range(3):
            self.bring_to_front()
            if self._find("pin-sheet-mask") is not None and not self.in_sheet():
                self._dismiss_mask()
            fab = self._find("pin-fab", "发布拼团") or self._find("pin-fab")
            if fab is None:
                # 找不到入口时绝不按坐标瞎点：那会误触列表卡片，把页面带到拼多多。
                last_problem = f"页面上没有「发布拼团」浮动按钮（第 {attempt + 1} 次）"
                time.sleep(1.0)
                continue
            self._click(fab)
            deadline = time.time() + 6
            while time.time() < deadline:
                if self.in_sheet() and self._find_edit() is not None:
                    time.sleep(0.6)  # 等弹窗展开动画结束，控件句柄才稳定
                    return
                time.sleep(0.3)
            last_problem = f"点了「发布拼团」但弹窗没出来（第 {attempt + 1} 次）"
        raise ShanZhuliError(f"没能打开「分享我的拼团」弹窗：{last_problem}")

    def close_sheet(self) -> None:
        for _ in range(2):
            if not self.in_sheet():
                # 弹窗内容已消失，但遮罩可能还挂着，顺手收一下。
                if self._find("pin-sheet-mask") is not None:
                    self._dismiss_mask()
                return
            self._dismiss_mask()

    def _find_edit(self):
        """找到真正承载文本的 EditControl。

        微信小程序的 wx-dev-textarea 外层是一个 GroupControl，里面才是
        真正可粘帖的 EditControl；对 Group 发 Ctrl+V 不会落进文本框。
        """
        for cls in ("wx-dev-textarea", "textarea"):
            node = self._find(cls)
            if node is None:
                continue
            if node.ControlTypeName == "EditControl":
                return node
            for child in node.GetChildren():
                if child.ControlTypeName == "EditControl":
                    return child
        return None

    def fill(self, share_text: str) -> None:
        self.bring_to_front()
        edit = self._find_edit()
        if edit is None:
            raise ShanZhuliError("弹窗里没找到口令输入框")
        self._edit = edit

        clear_btn = self._find("pin-btn", "清空")
        if clear_btn is not None:
            self._click(clear_btn)
            time.sleep(0.4)
            # 清空会让弹窗重绘，重新取一次输入框，避免用失效句柄粘贴。
            edit = self._find_edit() or edit

        clip = self.clip or ClipboardGuard(restore=False)
        clip.set_text(share_text)

        # Chromium 的 wx-dev-textarea 对 SetFocus 不总是生效，先点一下输入框中心。
        try:
            rect = edit.BoundingRectangle
            auto.Click(rect.left + rect.width() // 2, rect.top + rect.height() // 2)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)
        edit.SetFocus()
        time.sleep(0.2)
        edit.SendKeys("{Ctrl}a")
        edit.SendKeys("{Ctrl}v")
        time.sleep(0.6)

        value = ""
        try:
            value = str(edit.GetValuePattern().Value or "")
        except Exception:  # noqa: BLE001
            pass
        if "⇥" not in value and share_text[:6] not in value:
            # 粘贴没生效时，退回到弹窗自带的「粘贴」按钮（它读系统剪贴板）。
            paste_btn = self._find("pin-paste-btn", "粘贴")
            if paste_btn is not None:
                self._click(paste_btn)
                time.sleep(0.6)
                try:
                    value = str(edit.GetValuePattern().Value or "")
                except Exception:  # noqa: BLE001
                    value = ""
        if not value.strip():
            raise ShanZhuliError("口令没有成功粘贴到输入框")
        _log(f"    输入框已填入（{len(value)} 字）：{value}")

    def click_publish(self) -> None:
        publish_btn = self._find("pin-btn--p", "发布拼团")
        if publish_btn is None:
            raise ShanZhuliError("弹窗里没找到「发布拼团」按钮")
        try:
            enabled = bool(publish_btn.IsEnabled)
        except Exception:  # noqa: BLE001
            enabled = True
        if not enabled:
            # 按钮灰掉说明口令没被识别成有效拼团，点了也不会发出去。
            hint = self.sheet_hint()
            raise ShanZhuliUnusable(f"口令没被识别，发布按钮不可点{hint}")
        self._click(publish_btn)

    def sheet_hint(self) -> str:
        """弹窗里解释「为什么发不出去」的那行字，用于日志留痕。"""
        for text in self.texts():
            if any(word in text for word in SHEET_HINT_WORDS):
                return f"（{text[:36]}）"
        return ""

    def wait_result(self) -> Tuple[str, str]:
        """返回 (status, message)：success / invalid_token / unverified / failed。

        判定顺序很关键：先找有没有明确的成功提示，再找明确的拒绝提示，最后才看
        "弹窗是不是已经关了"。反过来的话，弹窗一消失就记成功，失败会被写成成功。
        """
        deadline = time.time() + self.timeout
        last_texts: List[str] = []
        saw_sheet = False
        while time.time() < deadline:
            time.sleep(0.35)
            if not self.win or not self.win.Exists(0, 0):
                self.rebind()
            texts = self.texts()
            last_texts = texts
            joined = "\n".join(texts)
            opened = self.in_sheet(texts)
            if opened:
                saw_sheet = True

            if any(phrase in joined for phrase in SUCCESS_PHRASES):
                return "success", "已发布到多人团列表"
            if any(phrase in joined for phrase in INVALID_PHRASES):
                return "invalid_token", "小程序提示：请重新复制口令或分享链接"
            if saw_sheet and not opened:
                # 弹窗自己关了却始终没抓到成功提示：可能只是渲染太快，也可能静默失败。
                # 不直接算成功，交给下一轮复核。
                return "unverified", "弹窗已关闭但没看到成功提示，下一轮复核"
        tail = " / ".join(last_texts[-3:]) if last_texts else "无文本"
        return "failed", f"等待 {self.timeout:.0f} 秒无明确结果（当前提示：{tail}）"


# ---------------------------------------------------------------------------
# 逐条发布
# ---------------------------------------------------------------------------
class Runner:
    def __init__(self, app: ShanZhuliPublisher, state: StateStore, interval: float = 4.0):
        self.app = app
        self.state = state
        self.interval = interval

    def share_one(self, item: Dict[str, Any]) -> Tuple[str, str]:
        share_text = str(item.get("share_text") or "").strip()
        if not share_text:
            return "failed", "队列里没有口令文本"
        attempts = 0
        last_status, last_message = "failed", "未开始"
        while attempts < 3:
            attempts += 1
            try:
                self.app.open_sheet()
                self.app.fill(share_text)
                self.app.click_publish()
                status, message = self.app.wait_result()
            except ShanZhuliUnusable as exc:
                # 内容本身发不出去，重试同一个口令只是白费时间。
                self.app.close_sheet()
                return "invalid_token", self._with_attempts(str(exc), attempts)
            except ShanZhuliError as exc:
                last_status, last_message = "failed", str(exc)
                time.sleep(1.0)
                self.app.close_sheet()
                continue
            last_status, last_message = status, message
            if status in ("success", "invalid_token"):
                self.app.close_sheet()
                return status, self._with_attempts(message, attempts)
            # unverified / failed 都再试一次：服务端去重，多试不会有副作用。
            time.sleep(2.0 + attempts * 2)
            self.app.close_sheet()
        return last_status, self._with_attempts(last_message, attempts, retries=True)

    @staticmethod
    def _with_attempts(message: str, attempts: int, retries: bool = False) -> str:
        word = "重试" if retries else "尝试"
        return f"{message}（{word} {attempts} 次）"

    def run(self, items: Sequence[Dict[str, Any]], force: bool = False, retry_failed: bool = False) -> Dict[str, int]:
        stats = {"success": 0, "invalid_token": 0, "unverified": 0, "failed": 0, "skipped": 0}
        total = len(items)
        for index, item in enumerate(items, 1):
            key = self.state.key(item)
            skip_reason = skip_reason_for(self.state.get(key), force=force, retry_failed=retry_failed)
            if skip_reason:
                stats["skipped"] += 1
                _log(f"[{index}/{total}] 跳过 {key}：{skip_reason}")
                continue
            title = str(item.get("goods_name") or "")[:22]
            _log(f"[{index}/{total}] 发布 {key}  ¥{item.get('group_price')}  {title}")
            status, message = self.share_one(item)
            prev_attempts = int(self.state.get(key).get("attempts") or 0)
            self.state.mark(key, status, item, message, prev_attempts + 1)
            stats[status] = stats.get(status, 0) + 1
            _log(f"[{index}/{total}] -> {status}：{message}")
            if index < total:
                time.sleep(self.interval)
        return stats


def skip_reason_for(row: Dict[str, Any], *, force: bool, retry_failed: bool) -> str:
    """这条记录该不该跳过。发布前的预筛和发布中的复筛共用这一处判定。"""
    if force:
        return ""
    status = str(row.get("status") or "")
    if not status:
        return ""
    if status in ("success", "duplicate"):
        return f"已处理（{status}）"
    if retry_failed:
        return ""
    attempts = int(row.get("attempts") or 0)
    if status in AUTO_RETRY_STATUSES and attempts < MAX_AUTO_RETRIES:
        return ""  # 失败/待复核的自动再给几次机会，不用手加参数
    return f"状态 {status}，已重试 {attempts} 次仍不行"


def filter_actionable_items(
    items: Sequence[Dict[str, Any]],
    state: StateStore,
    *,
    force: bool = False,
    retry_failed: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    """在绑定窗口前纯内存筛选真正待发的记录，避免无新单或仅历史失败时重复抢占桌面窗口。"""
    actionable: List[Dict[str, Any]] = []
    skipped: List[Tuple[str, str]] = []
    for item in items:
        key = state.key(item)
        row = state.get(key)
        reason = skip_reason_for(row, force=force, retry_failed=retry_failed)
        if reason:
            skipped.append((key, str(row.get("status") or "")))
            continue
        actionable.append(item)
    return actionable, skipped


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把多人团口令发布到微信小程序「闪助力」")
    parser.add_argument("--input", "-i", type=Path, default=None, help="直接给一份口令 JSON/TXT，给了就不连云端")
    parser.add_argument("--no-pull", action="store_true", help="不连云端，只用现有队列发布")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="云端地址")
    parser.add_argument("--limit", type=int, default=20, help="本次最多发布多少条，0 表示不限制")
    parser.add_argument("--interval", type=float, default=4.0, help="两条之间的间隔秒数")
    parser.add_argument("--timeout", type=float, default=12.0, help="单条等待结果的最长秒数")
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME_DIR, help="运行数据目录")
    parser.add_argument("--state", type=Path, default=None, help="状态文件路径")
    parser.add_argument("--window-title", default=DEFAULT_WINDOW_REGEX, help="小程序窗口标题正则")
    parser.add_argument("--force", action="store_true", help="忽略成功/无效状态，强制再发")
    parser.add_argument("--retry-failed", action="store_true", help="重试之前失败的团")
    parser.add_argument("--dry-run", action="store_true", help="只列清单，不操作微信")
    parser.add_argument("--status", action="store_true", help="只看状态统计")
    parser.add_argument("--no-restore-clipboard", action="store_true", help="不恢复原剪贴板")
    return parser


def _load_items(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        raise ShanZhuliError(f"队列文件不存在：{path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        items = data.get("items") or []
    else:
        items = data
    return [item for item in items if isinstance(item, dict)]


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = _build_arg_parser().parse_args(list(argv) if argv is not None else None)
    runtime_dir: Path = args.runtime_dir
    runtime_dir.mkdir(parents=True, exist_ok=True)
    global _LOG_PATH
    _LOG_PATH = runtime_dir / "shanzhuli.log"
    state_path = args.state or (runtime_dir / "state.json")
    state = StateStore(state_path)

    if args.status:
        counts = state.summary()
        print(f"状态文件：{state_path}")
        if counts:
            for key, value in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
                print(f"  {key}: {value}")
        else:
            print("  （还没有处理记录）")
        return 0

    queue_path = args.input or (runtime_dir / "queue.json")

    if args.input is None and not args.no_pull:
        exclude = load_done_keys(state_path)
        try:
            items, pull_stats = pull_cloud_groups(api_base=args.api_base, limit=0, exclude_keys=exclude)
        except CloudPullError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2
        write_queue(queue_path, items, pull_stats, args.api_base)
        for line in describe_funnel(pull_stats, state.summary(), len(items)):
            _log(line)
        if not items:
            _log("当前没有新的可发布真人口令。")

    items = _load_items(queue_path)
    if args.limit and args.limit > 0:
        items = items[: args.limit]

    if args.dry_run:
        print(f"队列：{queue_path}  共 {len(items)} 条（状态文件：{state_path}）")
        for index, item in enumerate(items, 1):
            key = state.key(item)
            print(f"  {index}. [{state.status(key) or 'new'}] {key}  ¥{item.get('group_price')}  {item.get('goods_name')}")
        return 0

    actionable_items, skipped_rows = filter_actionable_items(
        items,
        state,
        force=args.force,
        retry_failed=args.retry_failed,
    )
    if not actionable_items:
        _log(
            f"本次没有待发布的新口令（跳过 {len(skipped_rows)} 条已处理记录），不碰小程序窗口。"
        )
        return 0

    app = ShanZhuliPublisher(window_regex=args.window_title, timeout=args.timeout)
    try:
        app.bind()
        _log(f"已绑定小程序窗口：{app.win.Name}")
    except ShanZhuliError as exc:
        app.restore_topmost()
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 3

    runner = Runner(app, state, interval=args.interval)
    try:
        with ClipboardGuard(restore=not args.no_restore_clipboard) as guard:
            app.clip = guard
            stats = runner.run(
                actionable_items,
                force=args.force,
                retry_failed=args.retry_failed,
            )
    except KeyboardInterrupt:
        state.save()
        print("\n[WARN] 已中断，进度已保存。", file=sys.stderr)
        return 130
    finally:
        app.restore_topmost()
        state.save()

    total_skipped = stats.get("skipped", 0) + len(skipped_rows)
    print(
        "本次完成：成功 {success}，待复核 {unverified}，口令不可发 {invalid_token}，"
        "失败 {failed}，跳过 {skipped}".format(
            success=stats.get("success", 0),
            unverified=stats.get("unverified", 0),
            invalid_token=stats.get("invalid_token", 0),
            failed=stats.get("failed", 0),
            skipped=total_skipped,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
