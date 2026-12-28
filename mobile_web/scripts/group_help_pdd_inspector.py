# -*- coding: utf-8 -*-
"""
拼多多多人团云端巡检与信息/截图采集单脚本 (`group_help_pdd_inspector.py`)。
================================================================================
- 单脚本一体化（默认每 10 分钟自动巡检维护云端多人团，覆盖口令 / 链接 / 海报全部类型）：
  1. 默认直接运行：云端活跃多人团采用「事件驱动 + 缓存直连 + 夜间低频保号」策略按需巡检：
     - 同一纯口令首次查出官方 19 位 `pdd_group_order_id` 后即永久缓存，后续全走直连详情页，不再反复打 `search_result.html`；
     - 仅在发现新团、有新领卡/点击/反馈变动、跨过拼团到期点或达到兜底复查间隔（默认 3 小时，北京时间 01:00-07:00 对无新动态旧团静默）时才启动浏览器，否则 0 请求直接跳过（可加 `--force` 强制全量立即巡检）；
     - 复用已登录浏览器目录直跳拼多多落地页，按原数据库主键 `group_order_id` 保存截图 PNG 与完整 JSON；对「100% 实锤已满/过期」的记录同步下架云端 `pdd_multi_groups`，并对实测仍在拼的记录精确同步剩余人数（无把握绝不误杀；账号掉线/风控立即告警停机）。
  2. 附带 `--once`（单轮退出）、`--force`（忽略低频冷却强制全查）、`--dry-run`（演练不写库）、`--no-takedown`（仅采集不下架）、
     `--login`（打开浏览器扫码登录）与 `--check`（校验登录态）。
- 产物目录（默认 `mobile_web/runtime/group_help_pdd/`）：
  - `screenshots/<group_order_id>.png` ：拼多多多人团页面截图（自动保留 7 天）
  - `records/<group_order_id>.json`    ：单条拼团完整采集 JSON（自动保留 7 天）
  - `latest_summary.json`              ：最近一次巡检汇总索引
  - `inspector.log`                    ：有界轮转运行日志（2MB x 3）
- 常用命令：
    python mobile_web/scripts/group_help_pdd_inspector.py
    python mobile_web/scripts/group_help_pdd_inspector.py --once --dry-run
    python mobile_web/scripts/group_help_pdd_inspector.py --login
    python mobile_web/scripts/group_help_pdd_inspector.py --check
    python mobile_web/scripts/group_help_pdd_inspector.py "0:/⇥wtaEJ32yN6b6Z⇤ ..."
    python mobile_web/scripts/group_help_pdd_inspector.py 3523444480950352077
================================================================================
"""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import html as html_lib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Generator, List, Optional, Sequence, Tuple
import urllib.parse

import requests

if os.name == "nt":
    import msvcrt
    import winreg
else:
    import fcntl

    winreg = None  # type: ignore[assignment]

_PLAYWRIGHT_ENGINE = ""
try:
    from patchright.sync_api import sync_playwright  # type: ignore[import-not-found]

    _PLAYWRIGHT_ENGINE = "patchright"
except ImportError:
    try:
        from playwright.sync_api import sync_playwright

        _PLAYWRIGHT_ENGINE = "playwright"
    except ImportError:
        sync_playwright = None

# ==============================================================================
# 常量与运维直改配置区
# ==============================================================================
PDD_LOGIN_URL = "https://mobile.yangkeduo.com/login.html"
PDD_ORDERS_URL = "https://mobile.yangkeduo.com/orders.html"
PDD_PERSONAL_URL = "https://mobile.yangkeduo.com/personal.html"
PDD_SEARCH_RESULT_URL = "https://mobile.yangkeduo.com/search_result.html"
PDD_GROUP_CARD_URL = "https://mobile.yangkeduo.com/pincard_ask.html"
DEFAULT_API_BASE = "https://www.shop.easyeverything.cn"

MOBILE_WEB_DIR = Path(__file__).resolve().parents[1]
if str(MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(MOBILE_WEB_DIR))
from infrastructure.runtime_io import atomic_write_json

DEFAULT_PROFILE_DIR = MOBILE_WEB_DIR / "runtime" / "pdd_browser_profile"
DEFAULT_PROFILE_DIR_2 = MOBILE_WEB_DIR / "runtime" / "pdd_browser_profile_2"
DEFAULT_PROFILE_DIRS: Tuple[Path, ...] = (
    DEFAULT_PROFILE_DIR,
    DEFAULT_PROFILE_DIR_2,
)
DEFAULT_DATA_DIR = MOBILE_WEB_DIR / "runtime" / "group_help_pdd"
DEFAULT_CONFIG_FILE = MOBILE_WEB_DIR / "config.local.json"
CLOUD_GROUP_COLLECTION = "pdd_multi_groups"
CLOUD_CLAIMS_COLLECTION = "pdd_group_claims"
CLOUD_USERS_COLLECTION = "users"
ENV_PROFILE_DIR = "PDD_BROWSER_PROFILE_DIR"
ENV_PROFILE_DIRS = "PDD_BROWSER_PROFILE_DIRS"
ACCOUNT_COOLDOWN_SEC = 6 * 3600  # 单账号掉线/风控后冷却 6 小时（--login 登录后自动清零）
LOCAL_GROUP_SOURCES = ("user_text", "user_upload")

DEFAULT_WINDOW_WIDTH = 480
DEFAULT_WINDOW_HEIGHT = 920
DEFAULT_HEADLESS_VIEWPORT = {"width": 430, "height": 844}
DEFAULT_DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

INSPECTOR_CONFIG: Dict[str, Any] = {
    "profile_dir": str(DEFAULT_PROFILE_DIR),
    "profile_dirs": [str(p) for p in DEFAULT_PROFILE_DIRS],  # 巡检账号目录列表（按序热备，前一个掉线/风控自动切下一个）
    "account_cooldown_sec": ACCOUNT_COOLDOWN_SEC,
    "desktop_alert": True,  # 账号掉线/风控时在 Windows 桌面弹出原生提醒框（非阻塞，点确定或×才消失）
    "data_dir": str(DEFAULT_DATA_DIR),
    "api_base": DEFAULT_API_BASE,
    "source": "local",        # "local" = 仅真实用户上传 | "all" = 全部来源
    "limit": 0,               # 0 = 全量拉取全部未下架真实用户口令
    "cycle_seconds": 600,     # 定时守护周期：默认每 10 分钟（600 秒）运行一轮
    "retention_days": 7,      # 本地 screenshots/ 与 records/ 自动保留天数（0 表示不清理）
    "max_consecutive_errors": 3,  # 连续意外异常达 N 轮自动停机
    "interval_sec": 2.5,
    "channel": "chrome",
    "save_screenshot": True,
    "sync_takedown": True,    # 云端定时/单轮维护默认开启严格 Fail-Closed 下架；手工传口令默认只读
    "auto_verify_claims": True,  # 顺手并行核对待审帮拼领卡申请（仅正向实证发卡，失败静默退回团长人工）
    "fast_claim_poll_seconds": 8,  # 快车道：每隔 N 秒轻查云端是否有待审申请，命中立即拉团页核对
    "fast_claim_max_per_hour": 60,  # 快车道单小时最大触发拉团页次数，防风控限流
    "fast_claim_retry_delays": (45, 180),  # 同团未变动申请的重试退避秒数（首次即时 -> 45s -> 180s 后退回 10 分钟常规巡检）
    "idle_recheck_sec": 10800,          # 无新动态的活跃团常规兜底复查间隔（默认 3 小时 = 10800 秒）
    "pending_claim_recheck_sec": 1800,  # 仍有未结待审申请的活跃团常规兜底复查间隔（默认 30 分钟；快车道负责秒级首查）
    "activity_cooldown_sec": 60,        # 检测到点击/反馈/新申请等变动时的最小防抖间隔（秒）
    "quiet_hours_start": 1,             # 夜间低频静默时段开始小时（北京时间 0~23，默认 01:00）
    "quiet_hours_end": 7,               # 夜间低频静默时段结束小时（北京时间 0~23，默认 07:00；与 start 相等则关闭静默）
    "window_width": DEFAULT_WINDOW_WIDTH,
    "window_height": DEFAULT_WINDOW_HEIGHT,
}

_DISPOSABLE_CACHE_DIRS = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "ShaderCache",
    "GrShaderCache",
    "Service Worker",
    "CacheStorage",
)
_ALLOWED_PDD_DOMAINS = ("yangkeduo.com", "pinduoduo.com")
_RISK_URL_KEYWORDS = (
    "verify",
    "verification",
    "captcha",
    "baxia",
    "punish",
    "antispam",
    "risk",
    "blocked",
    "security_verify",
)
_EXPIRE_CLOCK_SKEW_SEC = 60
_BEIJING_TZ = timezone(timedelta(hours=8))
_TOKEN_CODE_RE = re.compile(r"⇥\s*([A-Za-z0-9]{6,28})\s*⇤")
_GROUP_ID_RE = re.compile(r"^\d{15,24}$")
_RAW_DATA_ASSIGN_RE = re.compile(r"window\.rawData\s*=\s*")
_PERSONAL_NICKNAME_TAG_RE = re.compile(
    r'<p[^>]*class=["\'][^"\']*\bnickname\b[^"\']*["\'][^>]*>\s*([^<]+?)\s*</p>',
    re.IGNORECASE,
)
_PLACEHOLDER_NICKNAMES = frozenset({"登录", "点击登录", "立即登录", "未登录", "去登录"})

_PROFILE_LOCKS_GUARD = threading.Lock()
_PROFILE_THREAD_LOCKS: Dict[str, threading.Lock] = {}
_RESOLVED_CHROME_UA: Optional[str] = None


class ProfileLockTimeoutError(TimeoutError):
    """等待同一浏览器目录独占锁超时。"""

    def __init__(self, profile_dir: str, timeout_sec: float) -> None:
        self.profile_dir = str(profile_dir)
        self.timeout_sec = float(timeout_sec)
        super().__init__(
            f"已有另一个任务正在使用浏览器目录（等待锁超时 >{self.timeout_sec:.1f}s）: {self.profile_dir}"
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def setup_logger(
    log_path: Optional[Path] = None,
    *,
    stream: Any = None,
) -> logging.Logger:
    """配置有界轮转且精简的独立 logger，不污染 root logger。"""
    log = logging.getLogger("group_help_pdd_inspector")
    log.setLevel(logging.INFO)
    log.propagate = False

    for old in list(log.handlers):
        log.removeHandler(old)
        try:
            old.close()
        except Exception:
            pass

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    eff_stream = stream if stream is not None else sys.stdout
    if eff_stream is not None:
        sh = logging.StreamHandler(eff_stream)
        sh.setFormatter(fmt)
        log.addHandler(sh)
    else:
        log.addHandler(logging.NullHandler())

    if log_path is not None and os.environ.get("WEB_LOG_DIR", "").strip() != "-":
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            str(log_path),
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        log.addHandler(fh)

    return log


# ==============================================================================
# 一、浏览器目录解析、独占锁、缓存清理与持久化上下文启动
# ==============================================================================
def resolve_profile_dir(explicit_dir: Optional[str | Path] = None) -> Path:
    """优先级：显式参数 > 环境变量 PDD_BROWSER_PROFILE_DIR > INSPECTOR_CONFIG > 默认目录。"""
    candidates = (
        explicit_dir,
        os.environ.get(ENV_PROFILE_DIR, ""),
        INSPECTOR_CONFIG.get("profile_dir", ""),
        DEFAULT_PROFILE_DIR,
    )
    for item in candidates:
        raw = str(item or "").strip()
        if raw:
            return Path(raw).expanduser().resolve()
    return DEFAULT_PROFILE_DIR.resolve()


def _parse_profile_dirs_spec(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, (str, Path)):
        text = str(raw).strip()
        if not text:
            return []
        return [seg.strip() for seg in re.split(r"[;,\r\n]+", text) if seg.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [str(item).strip() for item in raw if str(item or "").strip()]
    return []


def _norm_profile_key(profile_dir: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(Path(profile_dir).expanduser().resolve())))


def _dedup_resolved_paths(raw_items: Sequence[str | Path]) -> List[Path]:
    out: List[Path] = []
    seen: set[str] = set()
    for item in raw_items:
        raw = str(item or "").strip()
        if not raw:
            continue
        resolved = Path(raw).expanduser().resolve()
        key = os.path.normcase(os.path.abspath(str(resolved)))
        if key in seen:
            continue
        seen.add(key)
        out.append(resolved)
    return out


def resolve_profile_dirs(
    explicit_dir: Optional[str | Path] = None,
    explicit_dirs: Optional[Sequence[str | Path] | str] = None,
) -> List[Path]:
    """解析多账号浏览器目录列表（去重保序）。
    优先级：explicit_dirs > explicit_dir(单账号) > ENV_PROFILE_DIRS > ENV_PROFILE_DIR > INSPECTOR_CONFIG > DEFAULT_PROFILE_DIRS。
    """
    parsed_explicit_dirs = _parse_profile_dirs_spec(explicit_dirs)
    if parsed_explicit_dirs:
        return _dedup_resolved_paths(parsed_explicit_dirs)

    if str(explicit_dir or "").strip():
        return [Path(str(explicit_dir).strip()).expanduser().resolve()]

    env_multi = _parse_profile_dirs_spec(os.environ.get(ENV_PROFILE_DIRS, ""))
    if env_multi:
        return _dedup_resolved_paths(env_multi)

    env_single = str(os.environ.get(ENV_PROFILE_DIR, "") or "").strip()
    if env_single:
        return [Path(env_single).expanduser().resolve()]

    cfg_dirs = _parse_profile_dirs_spec(INSPECTOR_CONFIG.get("profile_dirs"))
    cfg_single = str(INSPECTOR_CONFIG.get("profile_dir", "") or "").strip()
    raw_list: List[str | Path] = []
    if cfg_single:
        default_key = _norm_profile_key(DEFAULT_PROFILE_DIR)
        if not cfg_dirs or _norm_profile_key(cfg_single) != default_key:
            raw_list.append(cfg_single)
    raw_list.extend(cfg_dirs)
    resolved = _dedup_resolved_paths(raw_list)
    if resolved:
        return resolved
    return _dedup_resolved_paths(DEFAULT_PROFILE_DIRS)


def select_profile_by_account(
    profile_dirs: Sequence[Path],
    account: Optional[int],
) -> Tuple[int, Path]:
    """按 1-based 账号序号选择目录（未指定时默认选第 1 个）。"""
    dirs = list(profile_dirs)
    if not dirs:
        return 1, DEFAULT_PROFILE_DIR.resolve()
    if account is None:
        return 1, dirs[0]
    idx = int(account)
    if idx < 1 or idx > len(dirs):
        raise ValueError(
            f"账号序号 --account={idx} 超出范围（当前共配置 {len(dirs)} 个账号：1~{len(dirs)}）"
        )
    return idx, dirs[idx - 1]


def _account_number_of(profile_dirs: Sequence[Path], target: Path) -> int:
    key = _norm_profile_key(target)
    for i, p in enumerate(profile_dirs, start=1):
        if _norm_profile_key(p) == key:
            return i
    return 1


def _account_pool_state_path(data_dir: Optional[Path]) -> Optional[Path]:
    if data_dir is None:
        return None
    return Path(data_dir).expanduser().resolve() / "account_pool_state.json"


def load_account_pool_state(data_dir: Optional[Path]) -> Dict[str, Any]:
    path = _account_pool_state_path(data_dir)
    if path is None or not path.is_file():
        return {"active_profile": "", "profiles": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            profiles = raw.get("profiles")
            return {
                "active_profile": str(raw.get("active_profile") or ""),
                "profiles": dict(profiles) if isinstance(profiles, dict) else {},
            }
    except Exception:
        pass
    return {"active_profile": "", "profiles": {}}


def format_account_display_tag(
    *,
    nickname: str = "",
    user_id: str = "",
    profile_dir: str | Path = "",
) -> str:
    """统一组装人类一眼可辨认的拼多多账号展示标签（拼多多昵称 + 内部 ID）。"""
    clean_nick = str(nickname or "").strip()
    clean_uid = str(user_id or "").strip()
    if clean_nick and clean_uid:
        return f"{clean_nick} | ID:{clean_uid}"
    if clean_nick:
        return clean_nick
    if clean_uid:
        return f"ID:{clean_uid}"
    if profile_dir:
        return Path(profile_dir).name
    return ""


def _resolve_cached_nickname(prev_info: Any, current_uid: str = "") -> str:
    """同一账号或离线无 Cookie 时保留上次缓存昵称；切换了不同 user_id 时绝不沿用旧昵称。"""
    if not isinstance(prev_info, dict):
        return ""
    prev_uid = str(prev_info.get("user_id") or "").strip()
    cur_uid = str(current_uid or "").strip()
    if cur_uid and prev_uid and cur_uid != prev_uid:
        return ""
    return str(prev_info.get("nickname") or "").strip()


def update_account_pool_state(
    data_dir: Optional[Path],
    profile_dir: Path | str,
    *,
    status: str,
    user_id: str = "",
    nickname: str = "",
    error: str = "",
    cooldown_sec: float = 0.0,
    set_active: bool = False,
    last_alert_at: Optional[int] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """记录单个账号的在线/掉线/风控冷却与提醒状态（跨短进程共享，避免重复拉起或刷屏弹窗）。"""
    state = load_account_pool_state(data_dir)
    resolved = Path(profile_dir).expanduser().resolve()
    key = _norm_profile_key(resolved)
    now = float(now_ts if now_ts is not None else time.time())
    prev = state["profiles"].get(key) if isinstance(state["profiles"].get(key), dict) else {}
    new_uid = str(user_id or "").strip()
    eff_uid = new_uid or str(prev.get("user_id") or "").strip()
    new_nick = str(nickname or "").strip()
    eff_nick = new_nick if new_nick else _resolve_cached_nickname(prev, new_uid)
    if last_alert_at is not None:
        eff_alert_at = max(0, int(last_alert_at))
    elif str(status or "") == "ok":
        eff_alert_at = 0
    else:
        eff_alert_at = max(0, int(prev.get("last_alert_at") or 0))
    state["profiles"][key] = {
        "profile_dir": str(resolved),
        "status": str(status or "unknown"),
        "user_id": eff_uid,
        "nickname": eff_nick,
        "last_error": str(error or ""),
        "updated_at": int(now),
        "cooldown_until": int(now + float(cooldown_sec)) if float(cooldown_sec or 0.0) > 0 else 0,
        "last_alert_at": eff_alert_at,
    }
    if set_active:
        state["active_profile"] = str(resolved)
    path = _account_pool_state_path(data_dir)
    if path is not None:
        try:
            atomic_write_json(path, state)
        except Exception:
            pass
    return state


def launch_desktop_alert(
    title: str,
    message: str,
    *,
    urgent: bool = False,
    log: Optional[logging.Logger] = None,
) -> bool:
    """在 Windows 桌面弹出非阻塞原生提醒窗（不置顶锁屏，需手动点确定或 × 关闭，绝不阻塞巡检进程）。"""
    if os.name != "nt" or os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    clean_title = str(title or "拼多多巡检提醒").strip()
    clean_msg = str(message or "").strip()
    if not clean_msg:
        return False
    # MB_OK (0x0) | MB_ICONERROR (0x10) 或 MB_ICONWARNING (0x30) | MB_SETFOREGROUND (0x10000)
    # 刻意不加 MB_TOPMOST，不强行压在所有窗口最上面，但未点确定/×前会一直留在桌面与任务栏
    mb_flags = (0x00000010 if urgent else 0x00000030) | 0x00010000
    py_exe = sys.executable
    pythonw = Path(py_exe).with_name("pythonw.exe")
    if pythonw.is_file():
        py_exe = str(pythonw)
    code = (
        "import ctypes, sys; "
        "ctypes.windll.user32.MessageBoxW(0, sys.argv[2], sys.argv[1], int(sys.argv[3]))"
    )
    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    try:
        subprocess.Popen(
            [py_exe, "-c", code, clean_title, clean_msg, str(mb_flags)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
        )
        return True
    except Exception as exc:
        if log is not None:
            log.warning(f"弹出桌面提醒窗口失败（不影响巡检继续）: {exc}")
        return False


def _notify_account_issues_if_needed(
    *,
    out_dir: Optional[Path],
    configured_profiles: Sequence[Path],
    tried_accounts: Sequence[Dict[str, Any]],
    prev_pool_state: Dict[str, Any],
    all_failed: bool,
    used_profile: Path,
    used_user_id: str,
    used_nickname: str = "",
    cooldown_sec: float,
    alert_fn: Optional[Callable[..., bool]] = None,
    log: Optional[logging.Logger] = None,
    now_ts: Optional[float] = None,
) -> bool:
    """账号掉线或触发风控时，每起故障只弹 1 次原生桌面提醒（冷却期内绝不刷屏）。"""
    now = float(now_ts if now_ts is not None else time.time())
    prev_profiles = (
        prev_pool_state.get("profiles")
        if isinstance(prev_pool_state.get("profiles"), dict)
        else {}
    )
    to_alert: List[Dict[str, Any]] = []
    for row in tried_accounts:
        err = str(row.get("error_code") or "").strip()
        if err not in ("ACCOUNT_OFFLINE", "RISK_BLOCKED"):
            continue
        p_raw = str(row.get("profile_dir") or "").strip()
        if not p_raw:
            continue
        p_key = _norm_profile_key(p_raw)
        prev_info = prev_profiles.get(p_key) if isinstance(prev_profiles.get(p_key), dict) else {}
        last_alert = float(prev_info.get("last_alert_at") or 0)
        if last_alert > 0 and (now - last_alert) < max(60.0, float(cooldown_sec or ACCOUNT_COOLDOWN_SEC)):
            continue
        row_uid = str(row.get("user_id") or "").strip()
        uid = row_uid or str(prev_info.get("user_id") or "").strip()
        nick = str(row.get("nickname") or "").strip() or _resolve_cached_nickname(prev_info, row_uid)
        to_alert.append({
            "account": int(row.get("account") or 1),
            "profile_dir": p_raw,
            "user_id": uid,
            "nickname": nick,
            "error_code": err,
            "detail": str(row.get("detail") or "").strip(),
        })

    if not to_alert:
        return False

    lines: List[str] = []
    for item in to_alert:
        tag = format_account_display_tag(
            nickname=item["nickname"],
            user_id=item["user_id"],
            profile_dir=item["profile_dir"],
        )
        if item["error_code"] == "RISK_BLOCKED":
            det = str(item.get("detail") or "")
            if "无法获取多人团信息" in det or "静默风控" in det:
                reason_cn = "无法获取多人团信息（触发风控安全验证/静默屏蔽，建议换其他拼多多号登录）"
            else:
                reason_cn = "触发风控安全验证"
        else:
            reason_cn = "登录态已掉线"
        lines.append(f"• 账号 #{item['account']}（{tag}）：{reason_cn}")

    relogin_cmds = " / ".join(f"--login --account {item['account']}" for item in to_alert)
    if all_failed:
        title = "【紧急】拼多多巡检账号全部不可用"
        message = (
            "以下拼多多巡检账号已失效，且暂无可用备用号，巡检与自动审卡已暂停：\n"
            + "\n".join(lines)
            + "\n\n请尽快重新扫码登录（"
            + relogin_cmds
            + "），完成后重启调度器恢复。"
        )
    else:
        backup_no = _account_number_of(configured_profiles, used_profile)
        backup_prev = prev_profiles.get(_norm_profile_key(used_profile))
        backup_nick = str(used_nickname or "").strip() or _resolve_cached_nickname(backup_prev, used_user_id)
        backup_tag = format_account_display_tag(
            nickname=backup_nick,
            user_id=used_user_id,
            profile_dir=used_profile,
        )
        title = "拼多多巡检账号异常提醒"
        message = (
            "检测到拼多多巡检账号异常：\n"
            + "\n".join(lines)
            + f"\n\n已自动切换至备用账号 #{backup_no}（{backup_tag}）继续运行，当前服务未中断。"
            + "\n\n方便时请重新扫码恢复该账号，保持双号热备：\n"
            + f"python mobile_web/scripts/group_help_pdd_inspector.py {relogin_cmds}"
        )

    fn = alert_fn if alert_fn is not None else (lambda t, m, urgent=False: launch_desktop_alert(t, m, urgent=urgent, log=log))
    fired = bool(fn(title, message, urgent=all_failed))
    if fired and out_dir is not None:
        for item in to_alert:
            update_account_pool_state(
                out_dir,
                item["profile_dir"],
                status="risk_blocked" if item["error_code"] == "RISK_BLOCKED" else "offline",
                user_id=item["user_id"],
                nickname=item["nickname"],
                error=item["error_code"],
                cooldown_sec=cooldown_sec,
                set_active=False,
                last_alert_at=int(now),
                now_ts=now,
            )
    return fired


def order_candidate_profiles(
    profile_dirs: Sequence[Path],
    state: Optional[Dict[str, Any]] = None,
    *,
    now_ts: Optional[float] = None,
) -> List[Path]:
    """按「上次健康主账号优先 + 跳过冷却中账号」排定本轮候选账号顺序。
    若全部账号都在冷却中，回退返回全量顺序以允许手动重试/重探。
    """
    dirs = _dedup_resolved_paths(profile_dirs)
    if len(dirs) <= 1:
        return dirs
    st = state if isinstance(state, dict) else {}
    profiles_map = st.get("profiles") if isinstance(st.get("profiles"), dict) else {}
    active_raw = str(st.get("active_profile") or "").strip()
    start_idx = 0
    if active_raw:
        active_key = _norm_profile_key(active_raw)
        for i, p in enumerate(dirs):
            if _norm_profile_key(p) == active_key:
                start_idx = i
                break
    rotated = dirs[start_idx:] + dirs[:start_idx]
    now = float(now_ts if now_ts is not None else time.time())
    ready: List[Path] = []
    for p in rotated:
        info = profiles_map.get(_norm_profile_key(p))
        cooldown_until = float(info.get("cooldown_until") or 0) if isinstance(info, dict) else 0.0
        if cooldown_until <= now:
            ready.append(p)
    return ready if ready else rotated


def _profile_lock_target(profile_dir: Path | str) -> Tuple[threading.Lock, Path]:
    norm = os.path.normcase(os.path.abspath(str(profile_dir)))
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]
    with _PROFILE_LOCKS_GUARD:
        tlock = _PROFILE_THREAD_LOCKS.get(digest)
        if tlock is None:
            tlock = threading.Lock()
            _PROFILE_THREAD_LOCKS[digest] = tlock
    return tlock, Path(tempfile.gettempdir()) / f"xianyu_profile_{digest}.lock"


@contextmanager
def acquire_profile_lock(
    profile_dir: Path | str,
    timeout_sec: float = 15.0,
) -> Generator[None, None, None]:
    """按浏览器目录隔离的「跨线程 + 跨进程」独占锁，防止双开 Chrome 损坏 Cookie 库。"""
    timeout = max(0.2, float(timeout_sec or 15.0))
    deadline = time.monotonic() + timeout
    thread_lock, lock_path = _profile_lock_target(profile_dir)

    remaining = max(0.05, deadline - time.monotonic())
    if not thread_lock.acquire(timeout=remaining):
        raise ProfileLockTimeoutError(str(profile_dir), timeout)

    lock_file = None
    file_locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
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
                    raise ProfileLockTimeoutError(str(profile_dir), timeout)
                time.sleep(0.1)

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


def clean_browser_cache(profile_dir: Path | str) -> int:
    """清理冗余缓存目录，严格保留 Cookies 与 Local Storage 等登录凭证。"""
    root = Path(profile_dir)
    if not root.is_dir():
        return 0
    deleted = 0
    for base in (root, root / "Default"):
        for folder in _DISPOSABLE_CACHE_DIRS:
            target = base / folder
            if not target.exists():
                continue
            try:
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink()
                deleted += 1
            except OSError:
                pass
    return deleted


def _resolve_desktop_user_agent() -> str:
    global _RESOLVED_CHROME_UA
    if _RESOLVED_CHROME_UA:
        return _RESOLVED_CHROME_UA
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
                        match = re.match(r"(\d+)\.", str(ver or ""))
                        if match:
                            major = match.group(1)
                            break
                except OSError:
                    continue
            if major:
                break
    _RESOLVED_CHROME_UA = (
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
        if major
        else DEFAULT_DESKTOP_USER_AGENT
    )
    return _RESOLVED_CHROME_UA


def launch_pdd_context(
    playwright_obj: Any,
    profile_dir: Path | str,
    *,
    headless: bool = False,
    channel: str = "chrome",
    window_width: int = DEFAULT_WINDOW_WIDTH,
    window_height: int = DEFAULT_WINDOW_HEIGHT,
    bypass_system_proxy: bool = True,
) -> Any:
    """启动挂载指定持久化目录的 Chrome/Chromium 上下文（默认跳过系统 HTTP/PAC 代理直连国内拼多多）。"""
    os.makedirs(str(profile_dir), exist_ok=True)
    args = ["--disable-blink-features=AutomationControlled"]
    if bypass_system_proxy:
        args.append("--no-proxy-server")
    kwargs: Dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": bool(headless),
        "args": args,
        "ignore_default_args": ["--enable-automation"],
    }
    clean_channel = str(channel or "").strip()
    if clean_channel and clean_channel.lower() != "chromium":
        kwargs["channel"] = clean_channel

    if headless:
        args.extend([
            "--headless=new",
            "--disable-dev-shm-usage",
            "--js-flags=--max-old-space-size=512",
        ])
        kwargs["viewport"] = dict(DEFAULT_HEADLESS_VIEWPORT)
        kwargs["user_agent"] = _resolve_desktop_user_agent()
    else:
        args.append(f"--window-size={max(320, int(window_width))},{max(480, int(window_height))}")
        kwargs["no_viewport"] = True

    return playwright_obj.chromium.launch_persistent_context(**kwargs)


# ==============================================================================
# 二、登录态检测与交互式登录（--check / --login）
# ==============================================================================
def _is_pdd_host(host: str) -> bool:
    clean = str(host or "").strip().lower().lstrip(".")
    return bool(clean) and any(
        clean == dom or clean.endswith(f".{dom}") for dom in _ALLOWED_PDD_DOMAINS
    )


def is_login_url(url: str) -> bool:
    low = str(url or "").lower()
    return "/login.html" in low or "/login?" in low


def read_pdd_cookies(context: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for ck in context.cookies() or []:
        if not isinstance(ck, dict):
            continue
        domain = str(ck.get("domain") or "").strip().lower().lstrip(".")
        if domain and not _is_pdd_host(domain):
            continue
        name = str(ck.get("name") or "").strip()
        value = str(ck.get("value") or "")
        if name and value:
            out[name] = value
    return out


def extract_pdd_user_id(cookies: Dict[str, str]) -> str:
    uid = str(cookies.get("pdd_user_id") or "").strip()
    if uid in ("0", "None", "null"):
        uid = ""
    if not uid and cookies.get("PDDAccessToken"):
        uid = "pdd_" + hashlib.sha1(cookies["PDDAccessToken"].encode("utf-8")).hexdigest()[:8]
    return uid


def _clean_pdd_nickname(raw: Any) -> str:
    nick = html_lib.unescape(str(raw or "")).strip()
    if not nick or len(nick) > 64 or nick in _PLACEHOLDER_NICKNAMES:
        return ""
    return nick


def extract_pdd_account_profile_from_html(html_text: str) -> Dict[str, str]:
    """从拼多多 `personal.html` SSR HTML 提取账号昵称与内部数字 UID（严禁编造占位值）。"""
    raw_str = str(html_text or "")
    if not raw_str:
        return {"nickname": "", "user_id": ""}

    nickname = ""
    uid = ""
    raw_data = extract_raw_data_from_html(raw_str)
    if isinstance(raw_data, dict):
        stores = raw_data.get("stores") if isinstance(raw_data.get("stores"), dict) else {}
        candidates = (
            (stores.get("store") or {}).get("userInfo") if isinstance(stores.get("store"), dict) else None,
            (raw_data.get("store") or {}).get("userInfo") if isinstance(raw_data.get("store"), dict) else None,
            raw_data.get("userInfo"),
        )
        for info in candidates:
            if not isinstance(info, dict):
                continue
            if not nickname:
                nickname = _clean_pdd_nickname(info.get("nickname") or info.get("nick_name"))
            if not uid:
                cand_uid = str(info.get("uid") or info.get("user_id") or "").strip()
                if cand_uid and cand_uid not in ("0", "None", "null"):
                    uid = cand_uid
            if nickname and uid:
                break

    if not nickname:
        matched = _PERSONAL_NICKNAME_TAG_RE.search(raw_str)
        if matched:
            nickname = _clean_pdd_nickname(matched.group(1))

    return {"nickname": nickname, "user_id": uid}


def fetch_pdd_account_profile(
    context: Any,
    page: Any = None,
    *,
    timeout_ms: int = 8_000,
) -> Dict[str, str]:
    """借用已登录页面同源 `fetch('/personal.html')` 获取拼多多昵称（复用真 Chrome TLS/HTTP2 连接，约 0.2s、不渲染页面；不可用时降级 `context.request.get`）。"""
    eff_timeout = max(2_000, int(timeout_ms))
    if page is not None and callable(getattr(page, "evaluate", None)):
        cur_url = str(getattr(page, "url", "") or "")
        parsed_host = urllib.parse.urlparse(cur_url).hostname or ""
        if parsed_host.lower() == "mobile.yangkeduo.com":
            try:
                payload = page.evaluate(
                    """async (timeoutMs) => {
                        const ctrl = new AbortController();
                        const timer = setTimeout(() => ctrl.abort(), timeoutMs);
                        try {
                            const resp = await fetch('/personal.html', {
                                credentials: 'include',
                                signal: ctrl.signal,
                            });
                            return {status: resp.status, url: resp.url || '', text: await resp.text()};
                        } finally {
                            clearTimeout(timer);
                        }
                    }""",
                    eff_timeout,
                )
                if isinstance(payload, dict):
                    status = int(payload.get("status") or 0)
                    final_url = str(payload.get("url") or "")
                    if status == 200 and not is_login_url(final_url):
                        parsed = extract_pdd_account_profile_from_html(str(payload.get("text") or ""))
                        if parsed.get("nickname") or parsed.get("user_id"):
                            return parsed
            except Exception:
                pass

    req = getattr(context, "request", None)
    if req is None or not callable(getattr(req, "get", None)):
        return {"nickname": "", "user_id": ""}
    try:
        resp = req.get(PDD_PERSONAL_URL, timeout=eff_timeout)
        status = int(getattr(resp, "status", 200) or 0)
        final_url = str(getattr(resp, "url", "") or "")
        if status != 200 or is_login_url(final_url):
            return {"nickname": "", "user_id": ""}
        return extract_pdd_account_profile_from_html(resp.text())
    except Exception:
        return {"nickname": "", "user_id": ""}


def inspect_login_state(context: Any, page: Any = None) -> Dict[str, Any]:
    cookies = read_pdd_cookies(context)
    page_url = str(getattr(page, "url", "") or "") if page is not None else ""
    has_token = bool(cookies.get("PDDAccessToken"))
    on_login_page = is_login_url(page_url)
    return {
        "has_token": has_token,
        "on_login_page": on_login_page,
        "logged_in": has_token and not on_login_page,
        "user_id": extract_pdd_user_id(cookies) if has_token else "",
        "page_url": page_url,
    }


def wait_and_verify_orders_page(
    context: Any,
    page: Any,
    *,
    checks: int = 10,
    interval_ms: int = 220,
) -> Dict[str, Any]:
    for _ in range(max(1, int(checks))):
        cur_url = str(getattr(page, "url", "") or "")
        if is_login_url(cur_url):
            return inspect_login_state(context, page)
        page.wait_for_timeout(interval_ms)
    return inspect_login_state(context, page)


def _active_page(context: Any) -> Any:
    pages = list(getattr(context, "pages", None) or [])
    return pages[-1] if pages else None


def _is_timeout_error(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError"


def open_pdd_login_browser(
    profile_dir: Path | str,
    *,
    start_url: str = "",
    channel: str = "chrome",
    window_width: int = DEFAULT_WINDOW_WIDTH,
    window_height: int = DEFAULT_WINDOW_HEIGHT,
    clean_cache: bool = False,
    poll_interval_ms: int = 600,
    timeout_sec: float = 0.0,
    lock_timeout_sec: float = 15.0,
    log: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """打开有头浏览器加载指定目录，人工扫码登录并关闭窗口后自动持久化会话。"""
    if sync_playwright is None:
        raise RuntimeError("未安装 patchright 或 playwright，无法启动拼多多登录浏览器")

    emit = log.info if log is not None else print
    target_dir = Path(profile_dir).expanduser().resolve()
    last_state: Dict[str, Any] = {
        "has_token": False,
        "on_login_page": False,
        "logged_in": False,
        "user_id": "",
        "nickname": "",
        "page_url": "",
    }
    interrupted = False
    resolved_nick = ""
    nick_fetched_uid = ""

    def _enrich_nickname_once(ctx: Any, pg: Any, st: Dict[str, Any]) -> None:
        nonlocal resolved_nick, nick_fetched_uid
        if not st.get("logged_in"):
            return
        cur_uid = str(st.get("user_id") or "").strip()
        if cur_uid and cur_uid == nick_fetched_uid:
            st["nickname"] = resolved_nick
            return
        prof = fetch_pdd_account_profile(ctx, pg)
        resolved_nick = str(prof.get("nickname") or "").strip()
        nick_fetched_uid = cur_uid or "__fetched__"
        st["nickname"] = resolved_nick

    with acquire_profile_lock(target_dir, timeout_sec=lock_timeout_sec):
        if clean_cache:
            clean_browser_cache(target_dir)

        with sync_playwright() as p:
            context = None
            closed_flag = {"closed": False}
            try:
                context = launch_pdd_context(
                    p,
                    target_dir,
                    headless=False,
                    channel=channel,
                    window_width=window_width,
                    window_height=window_height,
                )
                context.set_default_timeout(30_000)
                context.set_default_navigation_timeout(30_000)

                def _on_close(*_args: Any, **_kwargs: Any) -> None:
                    closed_flag["closed"] = True

                if hasattr(context, "on"):
                    try:
                        context.on("close", _on_close)
                    except Exception:
                        pass

                page = context.pages[0] if context.pages else context.new_page()
                try:
                    page.bring_to_front()
                except Exception:
                    pass

                explicit_url = str(start_url or "").strip()
                if explicit_url:
                    target_url = explicit_url
                else:
                    target_url = PDD_ORDERS_URL if read_pdd_cookies(context).get("PDDAccessToken") else PDD_LOGIN_URL

                emit(f"打开持久化目录: {target_dir} -> {target_url}")
                page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)
                try:
                    page.wait_for_timeout(800)
                except Exception:
                    pass

                try:
                    active_pg = _active_page(context) or page
                    last_state = inspect_login_state(context, active_pg)
                    _enrich_nickname_once(context, active_pg, last_state)
                except Exception:
                    pass

                if last_state["logged_in"]:
                    tag = format_account_display_tag(
                        nickname=str(last_state.get("nickname") or ""),
                        user_id=str(last_state.get("user_id") or ""),
                    )
                    emit(f"检测到已有有效登录态 (账号: {tag})，关闭窗口即可保留会话退出")
                else:
                    emit("请在弹出窗口中登录拼多多，完成后直接关闭浏览器窗口即可保存目录")

                deadline = (time.monotonic() + float(timeout_sec)) if float(timeout_sec or 0.0) > 0 else None
                while not closed_flag["closed"]:
                    if deadline is not None and time.monotonic() >= deadline:
                        emit("已达等待超时上限，正在保存会话并关闭浏览器")
                        break

                    wait_ms = max(150, int(poll_interval_ms))
                    if deadline is not None:
                        wait_ms = min(wait_ms, max(50, int((deadline - time.monotonic()) * 1000)))

                    try:
                        context.wait_for_event("close", timeout=wait_ms)
                        closed_flag["closed"] = True
                        break
                    except Exception as exc:
                        if not _is_timeout_error(exc):
                            closed_flag["closed"] = True
                            break

                    if closed_flag["closed"]:
                        break

                    cur_page = _active_page(context)
                    if cur_page is None:
                        closed_flag["closed"] = True
                        break

                    try:
                        cur_state = inspect_login_state(context, cur_page)
                    except Exception:
                        closed_flag["closed"] = True
                        break

                    if cur_state["logged_in"]:
                        _enrich_nickname_once(context, cur_page, cur_state)
                    else:
                        resolved_nick = ""
                        nick_fetched_uid = ""
                        cur_state["nickname"] = ""

                    if cur_state["logged_in"] and not last_state["logged_in"]:
                        tag = format_account_display_tag(
                            nickname=str(cur_state.get("nickname") or ""),
                            user_id=str(cur_state.get("user_id") or ""),
                        )
                        emit(f"已检测到登录成功 (账号: {tag})，关闭浏览器窗口即可保存")
                    elif not cur_state["logged_in"] and last_state["logged_in"]:
                        emit("登录态已退出或跳回登录页，请重新登录")
                    last_state = cur_state

            except KeyboardInterrupt:
                interrupted = True
                emit("收到中断信号，正在关闭浏览器并保存会话...")
            finally:
                if context is not None:
                    if not closed_flag["closed"]:
                        try:
                            cur_page = _active_page(context)
                            if cur_page is not None:
                                last_state = inspect_login_state(context, cur_page)
                                _enrich_nickname_once(context, cur_page, last_state)
                        except Exception:
                            pass
                    try:
                        context.close()
                    except Exception:
                        pass

    logged_in = bool(last_state.get("logged_in"))
    uid = str(last_state.get("user_id") or "")
    nick = str(last_state.get("nickname") or "") if logged_in else ""
    display_tag = format_account_display_tag(nickname=nick, user_id=uid)
    summary_msg = (
        f"拼多多会话已保存至 {target_dir}" + (f" (账号: {display_tag})" if display_tag else "")
        if logged_in
        else f"浏览器已关闭，当前目录暂未检测到有效登录凭证 ({target_dir})"
    )
    emit(summary_msg)
    return {
        "ok": True,
        "profile_dir": str(target_dir),
        "logged_in": logged_in,
        "user_id": uid,
        "nickname": nick,
        "page_url": str(last_state.get("page_url") or ""),
        "engine": _PLAYWRIGHT_ENGINE,
        "interrupted": interrupted,
        "message": summary_msg,
    }


def check_pdd_login_status(
    profile_dir: Path | str,
    *,
    headless: bool = True,
    channel: str = "chrome",
    timeout_ms: int = 20_000,
    lock_timeout_sec: float = 15.0,
) -> Dict[str, Any]:
    """非交互式校验指定浏览器目录是否仍保持有效的拼多多登录状态（Fail-Closed）。"""
    target_dir = Path(profile_dir).expanduser().resolve()
    if sync_playwright is None:
        return {
            "ok": False,
            "online": False,
            "profile_dir": str(target_dir),
            "user_id": "",
            "nickname": "",
            "page_url": "",
            "error_code": "PLAYWRIGHT_MISSING",
            "engine": _PLAYWRIGHT_ENGINE,
            "message": "未安装 patchright 或 playwright，无法检测拼多多登录状态",
        }

    if not target_dir.is_dir() or not any(target_dir.iterdir()):
        return {
            "ok": False,
            "online": False,
            "profile_dir": str(target_dir),
            "user_id": "",
            "nickname": "",
            "page_url": "",
            "error_code": "PROFILE_EMPTY",
            "engine": _PLAYWRIGHT_ENGINE,
            "message": "指定目录不存在或为空，尚未保存拼多多登录态",
        }

    nick = ""
    with acquire_profile_lock(target_dir, timeout_sec=lock_timeout_sec):
        with sync_playwright() as p:
            context = None
            try:
                context = launch_pdd_context(p, target_dir, headless=headless, channel=channel)
                context.set_default_timeout(timeout_ms)
                context.set_default_navigation_timeout(timeout_ms)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(PDD_ORDERS_URL, wait_until="domcontentloaded", timeout=timeout_ms)
                state = wait_and_verify_orders_page(context, page)
                if state.get("logged_in"):
                    prof = fetch_pdd_account_profile(context, page, timeout_ms=min(8_000, timeout_ms))
                    nick = str(prof.get("nickname") or "").strip()
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass

    online = bool(state.get("logged_in"))
    uid = str(state.get("user_id") or "")
    display_tag = format_account_display_tag(nickname=nick, user_id=uid)
    return {
        "ok": online,
        "online": online,
        "profile_dir": str(target_dir),
        "user_id": uid,
        "nickname": nick if online else "",
        "page_url": str(state.get("page_url") or ""),
        "error_code": "" if online else "ACCOUNT_OFFLINE",
        "engine": _PLAYWRIGHT_ENGINE,
        "message": f"拼多多登录态有效 (账号: {display_tag})" if online else "拼多多未登录或登录态已过期，请加 --login 重新扫码",
    }


# ==============================================================================
# 三、云端真实用户未下架多人团拉取（口令 + 链接 + 海报，保留原数据库主键 group_order_id）
# ==============================================================================
def extract_share_code(text: str) -> str:
    matched = _TOKEN_CODE_RE.search(str(text or ""))
    return matched.group(1).strip() if matched else ""


def derive_db_group_id(
    share_code: str,
    share_text: str,
    cloud_group_order_id: str = "",
) -> str:
    """优先使用云端数据库主键 `group_order_id`（如 `tok_...`），缺失时按同规则推导。"""
    explicit = str(cloud_group_order_id or "").strip()
    if explicit:
        return explicit
    code = str(share_code or "").strip() or extract_share_code(share_text)
    if code:
        return f"tok_{code}"
    digest = hashlib.sha1(str(share_text or "").encode("utf-8")).hexdigest()[:12]
    return f"tok_{digest}"


def _to_float_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    text = str(val).strip()
    if not text or text.lower() in ("none", "null"):
        return None
    try:
        return round(float(text), 2)
    except (TypeError, ValueError):
        return None


def _to_int_or_none(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _build_task_from_cloud_group_doc(
    raw: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """把云端 `pdd_multi_groups` 文档或 `/list` 条目统一组装为巡检任务契约。"""
    if not isinstance(raw, dict):
        return None
    raw_gid = str(raw.get("group_order_id") or "").strip()
    entry_type = str(raw.get("entry_type") or "").strip()
    share_text = str(raw.get("share_text") or "").strip()
    share_code = str(raw.get("share_code") or "").strip() or extract_share_code(share_text)

    if _GROUP_ID_RE.fullmatch(raw_gid):
        inspect_mode = "direct_gid"
        db_group_id = raw_gid
        eff_entry_type = entry_type or "link"
        cached_pdd_gid = ""
    elif share_text or share_code:
        if not share_text and share_code:
            share_text = f"⇥{share_code}⇤"
        db_group_id = derive_db_group_id(share_code, share_text, raw_gid)
        eff_entry_type = entry_type or "token"
        raw_pdd_gid = str(raw.get("pdd_group_order_id") or "").strip()
        if _GROUP_ID_RE.fullmatch(raw_pdd_gid):
            inspect_mode = "direct_gid"
            cached_pdd_gid = raw_pdd_gid
        else:
            inspect_mode = "token"
            cached_pdd_gid = ""
    else:
        return None

    task_doc: Dict[str, Any] = {
        "group_order_id": db_group_id,
        "entry_type": eff_entry_type,
        "inspect_mode": inspect_mode,
        "share_code": share_code,
        "share_text": share_text,
        "cloud_meta": {
            "group_order_id": db_group_id,
            "entry_type": eff_entry_type,
            "source": str(raw.get("source") or ""),
            "is_local_user": bool(raw.get("is_local_user") or raw.get("source") in LOCAL_GROUP_SOURCES),
            "goods_name": str(raw.get("goods_name") or ""),
            "group_price": raw.get("group_price"),
            "total_people": raw.get("total_people"),
            "remain_people": raw.get("remain_people"),
            "click_count": int(raw.get("click_count") or 0),
            "feedback_count": int(raw.get("feedback_count") or 0),
            "pending_claim_count": int(raw.get("pending_claim_count") or 0),
            "group_status": str(raw.get("group_status") or ""),
            "user_takedown": bool(raw.get("user_takedown")),
            "created_at": raw.get("created_at"),
            "updated_at": raw.get("updated_at"),
            "expires_at": raw.get("expires_at"),
            "remaining_seconds": raw.get("remaining_seconds"),
            "pdd_group_order_id": str(raw.get("pdd_group_order_id") or ""),
            "hd_thumb_url": str(raw.get("hd_thumb_url") or ""),
            "h5_join_url": str(raw.get("h5_join_url") or ""),
            "checked_at": now_ts if now_ts is not None else time.time(),
        },
    }
    if cached_pdd_gid:
        task_doc["pdd_group_order_id"] = cached_pdd_gid
        task_doc["cached_pdd_group_order_id"] = cached_pdd_gid
    return task_doc


def fetch_cloud_active_tokens(
    *,
    api_base: str = DEFAULT_API_BASE,
    source: str = "local",
    limit: int = 0,
    max_scan: int = 5000,
    timeout: int = 15,
    session: Optional[requests.Session] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """
    从云端 `/api/group_help/list` 拉取未下架的活跃多人团（默认全量拉取真实用户记录：口令 + 链接 + 海报）。
    - 自动设置 `trust_env=False`，避免本机系统代理导致连接中断；
    - 严格保留原始数据库主键 `group_order_id` 便于后续写回映射。
    """
    own_session = session is None
    sess = session or requests.Session()
    if own_session:
        sess.trust_env = False

    target_limit = max(0, int(limit or 0))
    fetch_cap = max(target_limit * 3, 60) if target_limit > 0 else 0
    page_size = 50
    offset = 0
    stats = {
        "scanned": 0,
        "pages": 0,
        "matched": 0,
        "matched_token": 0,
        "matched_direct": 0,
        "skipped_takedown_or_inactive": 0,
        "skipped_non_local": 0,
        "skipped_unsupported": 0,
    }
    seen_ids: set[str] = set()
    tasks: List[Dict[str, Any]] = []
    endpoint = api_base.rstrip("/") + "/api/group_help/list"
    now_ts = time.time()

    try:
        while stats["scanned"] < max_scan:
            if fetch_cap > 0 and len(tasks) >= fetch_cap:
                break

            payload: Optional[Dict[str, Any]] = None
            last_err: Optional[Exception] = None
            for attempt in range(3):
                try:
                    resp = sess.get(
                        endpoint,
                        params={
                            "filter_mode": "active",
                            "offset": offset,
                            "limit": page_size,
                        },
                        headers={"User-Agent": "Mozilla/5.0 (group-help-pdd-inspector/1.0)"},
                        timeout=timeout,
                    )
                    if resp.status_code == 429:
                        time.sleep(1.5 + attempt * 1.5)
                        last_err = RuntimeError("云端接口 HTTP 429 限流")
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    if not isinstance(data, dict):
                        raise RuntimeError("云端接口返回格式不是 JSON 对象")
                    payload = data
                    break
                except Exception as exc:
                    last_err = exc
                    if attempt < 2:
                        time.sleep(1.0 + attempt * 1.5)

            if payload is None:
                raise RuntimeError(f"拉取云端多人团列表失败: {last_err}")

            page_items = (payload.get("data") or {}).get("items") or []
            stats["pages"] += 1
            if not isinstance(page_items, list) or not page_items:
                break

            for raw in page_items:
                stats["scanned"] += 1
                if not isinstance(raw, dict):
                    continue

                if source == "local":
                    raw_source = str(raw.get("source") or "").strip()
                    if raw.get("is_local_user") is not True or raw_source not in (*LOCAL_GROUP_SOURCES, ""):
                        stats["skipped_non_local"] += 1
                        continue

                rem_sec = _to_float_or_none(raw.get("remaining_seconds"))
                exp_ts = _to_float_or_none(raw.get("expires_at"))
                still_valid_time = (rem_sec is not None and rem_sec > 0) or (
                    rem_sec is None and (exp_ts is None or exp_ts > now_ts)
                )
                if (
                    str(raw.get("group_status") or "") != "active"
                    or raw.get("user_takedown") is True
                    or not still_valid_time
                ):
                    stats["skipped_takedown_or_inactive"] += 1
                    continue

                task = _build_task_from_cloud_group_doc(raw, now_ts=now_ts)
                if task is None:
                    stats["skipped_unsupported"] += 1
                    continue

                db_group_id = str(task["group_order_id"])
                if db_group_id in seen_ids:
                    continue
                seen_ids.add(db_group_id)

                if task["inspect_mode"] == "direct_gid":
                    stats["matched_direct"] += 1
                else:
                    stats["matched_token"] += 1

                tasks.append(task)
                stats["matched"] += 1
                if fetch_cap > 0 and len(tasks) >= fetch_cap:
                    break

            if len(page_items) < page_size:
                break
            if source == "local" and isinstance(page_items[-1], dict):
                last_src = str(page_items[-1].get("source") or "").strip()
                if page_items[-1].get("is_local_user") is not True or last_src not in (*LOCAL_GROUP_SOURCES, ""):
                    break
            offset += len(page_items)

        # 优先巡检有待核对帮拼申请的团，让在线等待发卡的拼友最快被“雪中送炭”自动审过
        tasks.sort(
            key=lambda t: 0
            if int(((t.get("cloud_meta") or {}).get("pending_claim_count") or 0)) > 0
            else 1
        )
        if target_limit > 0 and len(tasks) > target_limit:
            tasks = tasks[:target_limit]
            stats["matched"] = len(tasks)
            stats["matched_direct"] = sum(1 for t in tasks if t.get("inspect_mode") == "direct_gid")
            stats["matched_token"] = sum(1 for t in tasks if t.get("inspect_mode") == "token")
    finally:
        if own_session:
            try:
                sess.close()
            except Exception:
                pass

    return tasks, stats


# ==============================================================================
# 四、拼多多跳转解析、SSR JSON 提取与截图保存
# ==============================================================================
def build_token_search_url(token_text: str) -> str:
    clean = str(token_text or "").strip()
    if not clean:
        raise ValueError("拼团口令内容不能为空")
    qs = urllib.parse.urlencode(
        {"search_key": clean, "search_type": "goods", "source": "index"},
        quote_via=urllib.parse.quote,
    )
    return f"{PDD_SEARCH_RESULT_URL}?{qs}"


def build_direct_group_url(group_order_id: str) -> str:
    gid = str(group_order_id or "").strip()
    if not _GROUP_ID_RE.fullmatch(gid):
        raise ValueError(f"非法的拼多多数字团单号: {group_order_id!r}")
    qs = urllib.parse.urlencode(
        {"__rp_name": "brand_amazing_price_group", "group_order_id": gid}
    )
    return f"{PDD_GROUP_CARD_URL}?{qs}"


def _resolve_task_target(task: Dict[str, Any]) -> Tuple[str, str, str]:
    """解析单条巡检任务的访问模式、目标 URL 与数据库主键 `(inspect_mode, target_url, db_group_id)`。"""
    if not isinstance(task, dict):
        return "", "", ""
    raw_gid = str(task.get("group_order_id") or "").strip()
    share_text = str(task.get("share_text") or "").strip()
    share_code = str(task.get("share_code") or "").strip() or extract_share_code(share_text)
    if _GROUP_ID_RE.fullmatch(raw_gid):
        return "direct_gid", build_direct_group_url(raw_gid), raw_gid
    cached_pdd_gid = str(
        task.get("pdd_group_order_id") or task.get("cached_pdd_group_order_id") or ""
    ).strip()
    if _GROUP_ID_RE.fullmatch(cached_pdd_gid):
        db_gid = (
            derive_db_group_id(share_code, share_text, raw_gid)
            if (share_code or share_text or raw_gid)
            else cached_pdd_gid
        )
        return "direct_gid", build_direct_group_url(cached_pdd_gid), db_gid
    if share_text:
        db_gid = derive_db_group_id(share_code, share_text, raw_gid)
        return "token", build_token_search_url(share_text), db_gid
    return "", "", raw_gid


def extract_group_order_id_from_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    gid = (urllib.parse.parse_qs(parsed.query).get("group_order_id") or [""])[0].strip()
    return gid if _GROUP_ID_RE.fullmatch(gid) else ""


def extract_pcode_from_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    qs = urllib.parse.parse_qs(parsed.query)
    for key in ("_ex_pcode", "_x_pcode"):
        val = (qs.get(key) or [""])[0].strip()
        if val:
            return val
    return ""


def is_risk_or_block_url(url: str) -> bool:
    """仅检查 host + path，防止普通 query 参数误触发风控判定。"""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    target = f"{parsed.hostname or ''}{parsed.path or ''}".lower()
    if not target:
        return False
    return any(kw in target for kw in _RISK_URL_KEYWORDS)


def is_group_page_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if not _is_pdd_host(parsed.hostname or ""):
        return False
    path = (parsed.path or "").lower()
    if "pincard_ask.html" in path or "group7.html" in path:
        return True
    return bool(extract_group_order_id_from_url(url))


def build_canonical_join_url(final_url: str, pdd_group_order_id: str) -> str:
    gid = str(pdd_group_order_id or "").strip()
    if not _GROUP_ID_RE.fullmatch(gid):
        return ""
    path = "/pincard_ask.html"
    rp_name = ""
    try:
        parsed = urllib.parse.urlsplit(str(final_url or "").strip())
        if parsed.path and ("pincard_ask.html" in parsed.path.lower() or "group7.html" in parsed.path.lower()):
            path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        rp_name = (qs.get("__rp_name") or [""])[0].strip()
    except ValueError:
        pass
    params: Dict[str, str] = {}
    if rp_name:
        params["__rp_name"] = rp_name
    params["group_order_id"] = gid
    return f"https://mobile.yangkeduo.com{path}?{urllib.parse.urlencode(params)}"


def extract_raw_data_from_html(html_text: str) -> Optional[Dict[str, Any]]:
    raw = str(html_text or "")
    if not raw:
        return None
    decoder = json.JSONDecoder()
    for match in _RAW_DATA_ASSIGN_RE.finditer(raw):
        idx = match.end()
        length = len(raw)
        while idx < length and raw[idx].isspace():
            idx += 1
        if idx >= length or raw[idx] != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(raw, idx)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _get_store_dict(raw_data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(raw_data, dict):
        return {}
    candidate = raw_data.get("store")
    if isinstance(candidate, dict):
        return candidate
    if "goodsInfo" in raw_data or "groupInfo" in raw_data:
        return raw_data
    return {}


def extract_compact_pdd_raw(raw_data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """保留拼多多落地页核心原始字典（goodsInfo + groupInfo），剔除无关首页推荐流噪音。"""
    store = _get_store_dict(raw_data)
    out: Dict[str, Any] = {}
    if isinstance(store.get("goodsInfo"), dict):
        out["goodsInfo"] = store["goodsInfo"]
    if isinstance(store.get("groupInfo"), dict):
        out["groupInfo"] = store["groupInfo"]
    return out


def is_unreadable_group_page(
    raw_data: Optional[Dict[str, Any]],
    parsed: Dict[str, Any],
) -> bool:
    """
    单一判定入口：已落到拼多多多人团落地页（pincard_ask.html / group7.html），却拿不到有效团状态与商品信息，
    默认判定当前账号无法获取多人团信息（Fail-Closed，触发切号与弹窗告警）。
    唯一放行：服务端明确表明“团单号本身不存在”（extraInfo.activityStatus<0 且无 goodsId 且未隐藏价格），
    防止单条假团单号误伤健康账号。
    """
    if str(parsed.get("status") or "") != "unknown":
        return False
    if str(parsed.get("goods_name") or "").strip():
        return False
    store = _get_store_dict(raw_data)
    goods_info = store.get("goodsInfo") if isinstance(store.get("goodsInfo"), dict) else {}
    extra_info = store.get("extraInfo") if isinstance(store.get("extraInfo"), dict) else {}
    act_status = _to_int_or_none(extra_info.get("activityStatus"))
    has_goods_id = str(goods_info.get("goodsId") or "").strip() not in ("", "0")
    is_price_hidden = goods_info.get("isPriceHidden") is True
    if act_status is not None and act_status < 0 and not has_goods_id and not is_price_hidden:
        return False
    return True


def _resolve_effective_goods_info(
    goods_info: Dict[str, Any],
    group_info: Dict[str, Any],
) -> Tuple[Dict[str, Any], bool]:
    """解析有效商品字典；兼容“主题多选多人团”(groupOrderType=1, goodsInfo 为空，商品在 subjectGroupGoodsList)。"""
    if isinstance(goods_info, dict) and str(goods_info.get("goodsName") or "").strip():
        return goods_info, False

    raw_list = group_info.get("subjectGroupGoodsList") if isinstance(group_info, dict) else None
    if not isinstance(raw_list, list):
        return {}, False

    candidates = [
        item for item in raw_list if isinstance(item, dict) and str(item.get("goodsName") or "").strip()
    ]
    if not candidates:
        return {}, False

    owner_thumb = ""
    users = group_info.get("groupUserList") if isinstance(group_info, dict) else None
    if isinstance(users, list):
        for user in users:
            if isinstance(user, dict) and user.get("isOwner") is True:
                owner_thumb = str(user.get("thumbUrl") or "").strip()
                break

    if owner_thumb:
        for cand in candidates:
            for key in ("hdThumbUrl", "hdUrl", "whiteThumbUrl", "hdUrlOriginal"):
                if str(cand.get(key) or "").strip() == owner_thumb:
                    return cand, True

    return candidates[0], True


def parse_pdd_group_payload(
    raw_data: Optional[Dict[str, Any]],
    *,
    final_url: str,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """归一化拼多多页面 SSR 数据；`pdd_group_order_id` 为官方 19 位团单号。"""
    store = _get_store_dict(raw_data)
    goods_info = store.get("goodsInfo") if isinstance(store.get("goodsInfo"), dict) else {}
    group_info = store.get("groupInfo") if isinstance(store.get("groupInfo"), dict) else {}
    eff_goods, is_subject_goods = _resolve_effective_goods_info(goods_info, group_info)

    pdd_group_order_id = str(group_info.get("groupOrderId") or "").strip() or extract_group_order_id_from_url(final_url)
    goods_id = str(eff_goods.get("goodsId") or "").strip()
    goods_name = str(eff_goods.get("goodsName") or "").strip()
    brand_name = str(eff_goods.get("brandName") or "").strip()
    hd_thumb_url = str(eff_goods.get("hdThumbUrl") or "").strip()

    if is_subject_goods:
        act_fen = _to_int_or_none(eff_goods.get("originActivityPrice"))
        if act_fen is None or act_fen <= 0:
            act_fen = _to_int_or_none(eff_goods.get("activityPrice"))
        group_price = round(act_fen / 100.0, 2) if act_fen is not None and act_fen > 0 else None

        orig_fen = _to_int_or_none(eff_goods.get("originPrice"))
        origin_price = round(orig_fen / 100.0, 2) if orig_fen is not None and orig_fen > 0 else None

        reduce_fen = _to_int_or_none(eff_goods.get("groupOrderPriceReduce"))
        if reduce_fen is None or reduce_fen <= 0:
            reduce_fen = _to_int_or_none(eff_goods.get("priceReduce"))
        price_reduce = round(reduce_fen / 100.0, 2) if reduce_fen is not None and reduce_fen > 0 else None
    else:
        group_price = _to_float_or_none(eff_goods.get("activityPrice"))
        if group_price is None:
            origin_act_fen = _to_int_or_none(eff_goods.get("originActivityPrice"))
            if origin_act_fen is not None and origin_act_fen > 0:
                group_price = round(origin_act_fen / 100.0, 2)

        origin_price = _to_float_or_none(eff_goods.get("originPrice"))
        price_reduce_fen = _to_int_or_none(eff_goods.get("priceReduce"))
        price_reduce = round(price_reduce_fen / 100.0, 2) if price_reduce_fen is not None and price_reduce_fen > 0 else None

    sales_tip = str(eff_goods.get("salesTip") or "").strip()
    tags: List[str] = []
    for item in eff_goods.get("tagInfoList") or []:
        if isinstance(item, dict):
            txt = str(item.get("text") or "").strip()
            if txt and txt not in tags:
                tags.append(txt)

    total_people = _to_int_or_none(group_info.get("customerNum"))
    if total_people is not None and total_people <= 0:
        total_people = None

    joined_people = _to_int_or_none(group_info.get("memberNumWithoutPromote"))
    if joined_people is not None and joined_people < 0:
        joined_people = None

    expire_time = _to_int_or_none(group_info.get("expireTime"))
    if expire_time is not None and expire_time <= 0:
        expire_time = None

    raw_group_status = _to_int_or_none(group_info.get("groupStatus"))
    now_val = int(now_ts if now_ts is not None else time.time())
    remain_people: Optional[int] = None

    if raw_group_status == 1:
        status = "full"
        remain_people = 0
    elif raw_group_status == 2:
        status = "expired"
        remain_people = 0
    elif raw_group_status == 0:
        if expire_time is not None and expire_time <= now_val:
            status = "expired"
            remain_people = 0
        else:
            status = "active"
            rem_count = _to_int_or_none(group_info.get("groupRemainCount"))
            if rem_count is not None and rem_count >= 0:
                remain_people = rem_count
            elif total_people is not None and joined_people is not None:
                remain_people = max(0, total_people - joined_people)
    else:
        status = "unknown"

    return {
        "pdd_group_order_id": pdd_group_order_id,
        "h5_join_url": build_canonical_join_url(final_url, pdd_group_order_id),
        "status": status,
        "goods_id": goods_id,
        "goods_name": goods_name,
        "brand_name": brand_name,
        "hd_thumb_url": hd_thumb_url,
        "group_price": group_price,
        "origin_price": origin_price,
        "price_reduce": price_reduce,
        "sales_tip": sales_tip,
        "tags": tags,
        "total_people": total_people,
        "joined_people": joined_people,
        "remain_people": remain_people,
        "raw_group_status": raw_group_status,
        "expire_time": expire_time,
    }


def _safe_file_stem(group_order_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(group_order_id or "").strip())
    return clean or f"tok_{hashlib.sha1(str(group_order_id).encode('utf-8')).hexdigest()[:10]}"


def _load_local_record(
    records_dir: Optional[Path],
    db_group_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[Path]]:
    """安全读取单条拼团的历史采集 JSON；主键不一致或损坏时 Fail-Closed 返回 None。"""
    if records_dir is None or not str(db_group_id or "").strip():
        return None, None
    rec_path = Path(records_dir) / f"{_safe_file_stem(db_group_id)}.json"
    if not rec_path.is_file():
        return None, None
    try:
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    if not isinstance(rec, dict):
        return None, None
    if str(rec.get("group_order_id") or "").strip() != str(db_group_id).strip():
        return None, None
    return rec, rec_path


def _extract_cached_pdd_group_id(
    rec: Optional[Dict[str, Any]],
    *,
    share_code: str = "",
) -> str:
    """从历史采集记录提取已实锤的 15-24 位拼多多数字团单号；口令码冲突时绝不复用。"""
    if not isinstance(rec, dict):
        return ""
    clean_sc = str(share_code or "").strip()
    if clean_sc:
        rec_sc = str(rec.get("share_code") or "").strip()
        if rec_sc and rec_sc != clean_sc:
            return ""
    if rec.get("ok") is True:
        gid = str(rec.get("pdd_group_order_id") or "").strip()
        if _GROUP_ID_RE.fullmatch(gid):
            return gid
    cached = str(rec.get("cached_pdd_group_order_id") or "").strip()
    if _GROUP_ID_RE.fullmatch(cached):
        return cached
    return ""


def _enrich_task_with_cached_pdd_gid(
    task: Dict[str, Any],
    records_dir: Optional[Path],
) -> Dict[str, Any]:
    """若纯口令任务已缓存官方拼多多数字团单号，则无感升级为 `direct_gid` 直连查卡（保留原 DB 主键）。"""
    if not isinstance(task, dict):
        return {}
    enriched = dict(task)
    raw_gid = str(enriched.get("group_order_id") or "").strip()
    if _GROUP_ID_RE.fullmatch(raw_gid):
        return enriched

    existing_pdd_gid = str(
        enriched.get("pdd_group_order_id") or enriched.get("cached_pdd_group_order_id") or ""
    ).strip()
    if _GROUP_ID_RE.fullmatch(existing_pdd_gid):
        enriched["pdd_group_order_id"] = existing_pdd_gid
        enriched["cached_pdd_group_order_id"] = existing_pdd_gid
        enriched["inspect_mode"] = "direct_gid"
        return enriched

    share_text = str(enriched.get("share_text") or "").strip()
    share_code = str(enriched.get("share_code") or "").strip() or extract_share_code(share_text)
    if not (share_code or share_text or raw_gid):
        return enriched
    db_gid = derive_db_group_id(share_code, share_text, raw_gid)
    prev_rec, _ = _load_local_record(records_dir, db_gid)
    cached_gid = _extract_cached_pdd_group_id(prev_rec, share_code=share_code)
    if cached_gid:
        enriched["pdd_group_order_id"] = cached_gid
        enriched["cached_pdd_group_order_id"] = cached_gid
        enriched["inspect_mode"] = "direct_gid"
    return enriched


def inspect_single_token_on_page(
    page: Any,
    task: Dict[str, Any],
    *,
    screenshots_dir: Optional[Path] = None,
    records_dir: Optional[Path] = None,
    nav_timeout_ms: int = 25_000,
    wait_jump_ms: int = 8_000,
    render_settle_ms: int = 1_200,
    raw_wait_ms: int = 4_000,
) -> Dict[str, Any]:
    """巡检单条多人团（口令搜索跳转或数字团单号直达）：提取结构化+原始数据、按原 DB 主键保存截图与 JSON。"""
    if records_dir is not None:
        task = _enrich_task_with_cached_pdd_gid(task, records_dir)
    share_text = str(task.get("share_text") or "").strip()
    share_code = str(task.get("share_code") or "").strip() or extract_share_code(share_text)
    inspect_mode, target_url, db_group_id = _resolve_task_target(task)
    if not db_group_id:
        db_group_id = derive_db_group_id(
            share_code,
            share_text,
            str(task.get("group_order_id") or ""),
        )
    raw_cached_gid = str(task.get("cached_pdd_group_order_id") or "").strip()
    cached_pdd_gid = raw_cached_gid if _GROUP_ID_RE.fullmatch(raw_cached_gid) else ""
    default_entry_type = (
        "token"
        if str(db_group_id).startswith("tok_")
        else ("link" if inspect_mode == "direct_gid" else "token")
    )
    eff_entry_type = str(task.get("entry_type") or default_entry_type).strip()
    stem = _safe_file_stem(db_group_id)
    cloud_meta = dict(task.get("cloud_meta") or {})
    captured_raw: List[Dict[str, Any]] = []

    def _has_group_info(obj: Any) -> bool:
        return isinstance(extract_compact_pdd_raw(obj).get("groupInfo"), dict)

    def _on_response(resp: Any) -> None:
        try:
            url = str(getattr(resp, "url", "") or "")
            if not ("pincard_ask.html" in url or "group7.html" in url or "group_order_id=" in url):
                return
            headers = getattr(resp, "headers", None) or {}
            ct = str(headers.get("content-type") or "").lower()
            if ct and "html" not in ct:
                return
            parsed_raw = extract_raw_data_from_html(resp.text())
            if parsed_raw is not None:
                captured_raw.append(parsed_raw)
        except Exception:
            pass

    def _persist_record(record: Dict[str, Any]) -> Dict[str, Any]:
        if cached_pdd_gid:
            record["cached_pdd_group_order_id"] = cached_pdd_gid
        if record.get("ok") is True:
            resolved_gid = str(record.get("pdd_group_order_id") or "").strip()
            if _GROUP_ID_RE.fullmatch(resolved_gid):
                record["cached_pdd_group_order_id"] = resolved_gid
        if records_dir is not None:
            record_path = records_dir / f"{stem}.json"
            record["record_file"] = str(record_path)
            atomic_write_json(record_path, record)
        return record

    if not target_url:
        return _persist_record({
            "ok": False,
            "group_order_id": db_group_id,
            "entry_type": eff_entry_type,
            "inspect_mode": inspect_mode,
            "share_code": share_code,
            "share_text": share_text,
            "status": "unresolved",
            "error_code": "UNSUPPORTED_TASK",
            "message": "缺少可用的拼团口令或拼多多数字团单号",
            "cloud_meta": cloud_meta,
            "final_url": "",
            "screenshot_file": "",
            "record_file": "",
            "checked_at": _now_iso(),
        })

    page.on("response", _on_response)
    try:
        page.goto(target_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)

        elapsed_ms = 0
        slice_ms = 300
        max_wait_ms = max(1000, int(wait_jump_ms))
        while elapsed_ms <= max_wait_ms:
            cur_url = str(getattr(page, "url", "") or "")
            if is_login_url(cur_url):
                return _persist_record({
                    "ok": False,
                    "group_order_id": db_group_id,
                    "entry_type": eff_entry_type,
                    "inspect_mode": inspect_mode,
                    "share_code": share_code,
                    "share_text": share_text,
                    "status": "offline",
                    "error_code": "ACCOUNT_OFFLINE",
                    "message": "拼多多登录态已失效，跳转到了登录页",
                    "cloud_meta": cloud_meta,
                    "final_url": cur_url,
                    "screenshot_file": "",
                    "record_file": "",
                    "checked_at": _now_iso(),
                })
            if is_risk_or_block_url(cur_url):
                return _persist_record({
                    "ok": False,
                    "group_order_id": db_group_id,
                    "entry_type": eff_entry_type,
                    "inspect_mode": inspect_mode,
                    "share_code": share_code,
                    "share_text": share_text,
                    "status": "risk_blocked",
                    "error_code": "RISK_BLOCKED",
                    "message": "检测到拼多多安全验证或风控拦截页，已立即中止保护账号",
                    "cloud_meta": cloud_meta,
                    "final_url": cur_url,
                    "screenshot_file": "",
                    "record_file": "",
                    "checked_at": _now_iso(),
                })
            if is_group_page_url(cur_url):
                max_raw_wait = max(0, int(raw_wait_ms))
                raw_waited_ms = 0
                raw_step_ms = 200
                while not any(_has_group_info(item) for item in captured_raw):
                    dom_obj = None
                    if callable(getattr(page, "content", None)):
                        try:
                            dom_obj = extract_raw_data_from_html(page.content())
                        except Exception:
                            dom_obj = None
                    if _has_group_info(dom_obj):
                        captured_raw.append(dom_obj)
                        break
                    if raw_waited_ms >= max_raw_wait:
                        break
                    page.wait_for_timeout(raw_step_ms)
                    raw_waited_ms += raw_step_ms
                    post_wait_url = str(getattr(page, "url", "") or "")
                    if is_login_url(post_wait_url) or is_risk_or_block_url(post_wait_url):
                        break
                if screenshots_dir is not None and render_settle_ms > 0:
                    page.wait_for_timeout(render_settle_ms)
                break
            if "search_result.html" in cur_url.lower() and elapsed_ms >= 4_500:
                break
            page.wait_for_timeout(slice_ms)
            elapsed_ms += slice_ms

        final_url = str(getattr(page, "url", "") or "")
        if is_login_url(final_url):
            return _persist_record({
                "ok": False,
                "group_order_id": db_group_id,
                "entry_type": eff_entry_type,
                "inspect_mode": inspect_mode,
                "share_code": share_code,
                "share_text": share_text,
                "status": "offline",
                "error_code": "ACCOUNT_OFFLINE",
                "message": "拼多多登录态已失效，跳转到了登录页",
                "cloud_meta": cloud_meta,
                "final_url": final_url,
                "screenshot_file": "",
                "record_file": "",
                "checked_at": _now_iso(),
            })
        if is_risk_or_block_url(final_url):
            return _persist_record({
                "ok": False,
                "group_order_id": db_group_id,
                "entry_type": eff_entry_type,
                "inspect_mode": inspect_mode,
                "share_code": share_code,
                "share_text": share_text,
                "status": "risk_blocked",
                "error_code": "RISK_BLOCKED",
                "message": "检测到拼多多安全验证或风控拦截页，已立即中止保护账号",
                "cloud_meta": cloud_meta,
                "final_url": final_url,
                "screenshot_file": "",
                "record_file": "",
                "checked_at": _now_iso(),
            })

        if not is_group_page_url(final_url):
            return _persist_record({
                "ok": False,
                "group_order_id": db_group_id,
                "entry_type": eff_entry_type,
                "inspect_mode": inspect_mode,
                "share_code": share_code,
                "share_text": share_text,
                "status": "unresolved",
                "error_code": "NOT_JUMPED_TO_GROUP",
                "message": "未跳转到拼多多拼团页（可能口令/团单号无效、已失效或格式不支持）",
                "cloud_meta": cloud_meta,
                "final_url": final_url,
                "screenshot_file": "",
                "record_file": "",
                "checked_at": _now_iso(),
            })

        raw_obj = next(
            (item for item in reversed(captured_raw) if _has_group_info(item)),
            None,
        )
        dom_fallback = None
        if raw_obj is None and callable(getattr(page, "content", None)):
            try:
                dom_fallback = extract_raw_data_from_html(page.content())
            except Exception:
                dom_fallback = None
        if raw_obj is None:
            if _has_group_info(dom_fallback):
                raw_obj = dom_fallback
            elif captured_raw:
                raw_obj = captured_raw[-1]
            else:
                raw_obj = dom_fallback
        parsed = parse_pdd_group_payload(raw_obj, final_url=final_url)
        if is_unreadable_group_page(raw_obj, parsed):
            return _persist_record({
                "ok": False,
                "group_order_id": db_group_id,
                "entry_type": eff_entry_type,
                "inspect_mode": inspect_mode,
                "share_code": share_code,
                "share_text": share_text,
                "status": "risk_blocked",
                "error_code": "RISK_BLOCKED",
                "message": "无法获取多人团信息（页面未返回团状态与商品详情，账号疑似被拼多多限权/屏蔽），已立即中止保护账号",
                "cloud_meta": cloud_meta,
                "pdd_raw": extract_compact_pdd_raw(raw_obj),
                "final_url": final_url,
                "screenshot_file": "",
                "record_file": "",
                "checked_at": _now_iso(),
            })
        pdd_raw = extract_compact_pdd_raw(raw_obj)
        url_pcode = extract_pcode_from_url(final_url)
        url_group_order_id = extract_group_order_id_from_url(final_url)

        shot_file_str = ""
        if screenshots_dir is not None:
            screenshots_dir.mkdir(parents=True, exist_ok=True)
            shot_path = screenshots_dir / f"{stem}.png"
            page.screenshot(path=str(shot_path))
            shot_file_str = str(shot_path)
        elif records_dir is not None:
            prev_rec, _ = _load_local_record(records_dir, db_group_id)
            prev_shot = str((prev_rec or {}).get("screenshot_file") or "").strip()
            if prev_shot and Path(prev_shot).is_file():
                shot_file_str = prev_shot

        return _persist_record({
            "ok": True,
            "error_code": "",
            "message": "",
            "group_order_id": db_group_id,
            "entry_type": eff_entry_type,
            "inspect_mode": inspect_mode,
            "share_code": share_code,
            "share_text": share_text,
            "url_pcode": url_pcode,
            "url_group_order_id": url_group_order_id,
            "cloud_meta": cloud_meta,
            **parsed,
            "pdd_raw": pdd_raw,
            "final_url": final_url,
            "screenshot_file": shot_file_str,
            "record_file": "",
            "checked_at": _now_iso(),
        })
    finally:
        remove_fn = getattr(page, "remove_listener", None)
        if callable(remove_fn):
            try:
                remove_fn("response", _on_response)
            except Exception:
                pass


# ==============================================================================
# 四.5、云端 MongoDB 自动下架同步（Fail-Closed，仅由 --sync-takedown 显式开启）
# ==============================================================================
def _import_pymongo_client() -> Any:
    """安全导入 MongoClient；仅当系统 OpenSSL/pyOpenSSL 损坏报非 ImportError 时屏蔽之。"""
    try:
        import OpenSSL.SSL  # noqa: F401
    except ImportError:
        pass
    except Exception:
        for mod_name in list(sys.modules):
            if mod_name == "OpenSSL" or mod_name.startswith("OpenSSL."):
                sys.modules.pop(mod_name, None)
        sys.modules["OpenSSL"] = None  # type: ignore[assignment]
    from pymongo import MongoClient

    return MongoClient


def mask_mongo_uri(uri: str) -> str:
    raw = str(uri or "").strip()
    if not raw:
        return ""
    return re.sub(r"(mongodb(?:\+srv)?://[^:/@]+:)([^@]+)(@)", r"\1***\3", raw)


def resolve_cloud_mongo_config(
    config_file: Optional[Path | str] = None,
    explicit_uri: str = "",
) -> Tuple[str, str]:
    """解析云端 MongoDB URI 与库名（配置优先级与 product_cloud_sync 一致）。"""
    env_cfg = os.environ.get("WEB_CONFIG_FILE", "").strip()
    cfg_path = Path(config_file or env_cfg or DEFAULT_CONFIG_FILE).expanduser().resolve()
    values: Dict[str, Any] = {}
    if cfg_path.is_file():
        loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        if isinstance(loaded, dict):
            values = loaded

    default_db = str(
        values.get("cloud_mongo_db_name")
        or values.get("local_mongo_db_name")
        or "crawler_data"
    ).strip()
    uri = str(explicit_uri or values.get("cloud_mongo_uri") or "").strip()

    if not uri:
        remote_host = str(values.get("remote_mongo_host") or "").strip()
        if not remote_host:
            raise ValueError(
                f"未找到云端数据库配置：请在 {cfg_path} 中配置 cloud_mongo_uri，或通过 --cloud-mongo-uri 传入"
            )
        port = int(values.get("cloud_mongo_port") or values.get("local_mongo_port") or 27017)
        user = str(values.get("cloud_mongo_user") or values.get("local_mongo_user") or "").strip()
        password = str(values.get("cloud_mongo_password") or values.get("local_mongo_password") or "")
        auth_source = str(values.get("mongo_auth_source") or "admin").strip()
        if user and password:
            uri = (
                f"mongodb://{urllib.parse.quote_plus(user)}:{urllib.parse.quote_plus(password)}"
                f"@{remote_host}:{port}/{default_db}?authSource={urllib.parse.quote_plus(auth_source)}"
            )
        else:
            uri = f"mongodb://{remote_host}:{port}/{default_db}"

    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme not in ("mongodb", "mongodb+srv") or not parsed.hostname:
        raise ValueError(f"非法的云端 MongoDB URI 格式: {mask_mongo_uri(uri)}")

    path_db = (parsed.path or "").strip("/")
    db_name = path_db if path_db and path_db != "admin" else default_db
    return uri, db_name


def _has_verified_pdd_proof(record: Dict[str, Any]) -> bool:
    """
    Fail-Closed 核验单条巡检记录是否具有拼多多真实页面证据且无串单/串页风险：
    1. 必须 ok=True、原数据库主键非空且真实跳入拼多多 15-24 位数字拼团单号；
    2. 必须实时抓到有效 pdd_raw（goodsInfo + groupInfo）且商品名非空；
    3. 页面 groupInfo.groupOrderId 与 URL group_order_id、数字主键团单号以及 URL pcode 必须一致。
    """
    if not isinstance(record, dict) or record.get("ok") is not True:
        return False
    gid = str(record.get("group_order_id") or "").strip()
    pdd_gid = str(record.get("pdd_group_order_id") or "").strip()
    if not gid or not _GROUP_ID_RE.fullmatch(pdd_gid):
        return False

    pdd_raw = record.get("pdd_raw")
    if not isinstance(pdd_raw, dict):
        return False
    goods_info = pdd_raw.get("goodsInfo")
    group_info = pdd_raw.get("groupInfo")
    if not isinstance(group_info, dict):
        return False
    eff_goods, is_subject_goods = _resolve_effective_goods_info(
        goods_info if isinstance(goods_info, dict) else {},
        group_info,
    )
    if not str(eff_goods.get("goodsName") or "").strip():
        return False

    raw_gid = str(group_info.get("groupOrderId") or "").strip()
    if is_subject_goods:
        users = group_info.get("groupUserList")
        if not raw_gid or not isinstance(users, list) or len(users) == 0:
            return False
    url_gid = str(record.get("url_group_order_id") or "").strip()
    if raw_gid and url_gid and raw_gid != url_gid:
        return False
    if _GROUP_ID_RE.fullmatch(gid):
        if pdd_gid != gid:
            return False
        if raw_gid and raw_gid != gid:
            return False
        if url_gid and url_gid != gid:
            return False

    expected_cached_gid = str(record.get("cached_pdd_group_order_id") or "").strip()
    if _GROUP_ID_RE.fullmatch(expected_cached_gid) and pdd_gid != expected_cached_gid:
        return False

    share_code = str(record.get("share_code") or "").strip()
    url_pcode = str(record.get("url_pcode") or "").strip()
    if share_code and url_pcode and share_code != url_pcode:
        return False

    return True


def is_verified_takedown_candidate(
    record: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
) -> Tuple[bool, str, str]:
    """Fail-Closed 判定单条巡检结果是否允许自动下架云端记录（仅实锤满员/过期放行）。"""
    if not _has_verified_pdd_proof(record):
        return False, "", ""

    status = str(record.get("status") or "").strip()
    raw_status = _to_int_or_none(record.get("raw_group_status"))
    expire_time = _to_int_or_none(record.get("expire_time"))
    now_val = int(now_ts if now_ts is not None else time.time())

    if status == "full" and raw_status == 1:
        return True, "full", "pdd_verified_full"
    if status == "expired" and (
        raw_status == 2
        or (
            raw_status == 0
            and expire_time is not None
            and expire_time <= now_val - _EXPIRE_CLOCK_SKEW_SEC
        )
    ):
        return True, "expired", "pdd_verified_expired"
    return False, "", ""


def is_verified_remain_update_candidate(
    record: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
) -> Tuple[bool, int]:
    """Fail-Closed 判定仍在拼的记录是否需要精确同步剩余人数 `remain_people`。"""
    if not _has_verified_pdd_proof(record):
        return False, 0

    status = str(record.get("status") or "").strip()
    raw_status = _to_int_or_none(record.get("raw_group_status"))
    if status != "active" or raw_status != 0:
        return False, 0

    expire_time = _to_int_or_none(record.get("expire_time"))
    now_val = int(now_ts if now_ts is not None else time.time())
    if expire_time is not None and expire_time <= now_val + _EXPIRE_CLOCK_SKEW_SEC:
        return False, 0

    group_info = record["pdd_raw"]["groupInfo"]
    rem_from_raw = _to_int_or_none(group_info.get("groupRemainCount"))
    rec_remain = _to_int_or_none(record.get("remain_people"))
    if rem_from_raw is None or rec_remain is None or rem_from_raw != rec_remain:
        return False, 0
    if rem_from_raw < 1 or rem_from_raw > 20:
        return False, 0

    cloud_meta = record.get("cloud_meta")
    if isinstance(cloud_meta, dict) and "remain_people" in cloud_meta:
        cloud_rem = _to_int_or_none(cloud_meta.get("remain_people"))
        if cloud_rem == rem_from_raw:
            return False, 0

    return True, rem_from_raw


def _load_auto_verify_helpers() -> Tuple[Any, Any]:
    mw_str = str(MOBILE_WEB_DIR)
    if mw_str not in sys.path:
        sys.path.insert(0, mw_str)
    from repositories.group_help_auto_verify import (
        auto_verify_group_claims_from_pdd_members,
        refund_unreserved_escrow_on_close,
    )

    return auto_verify_group_claims_from_pdd_members, refund_unreserved_escrow_on_close


def _load_ledger_helpers() -> Tuple[Any, Any, Any]:
    mw_str = str(MOBILE_WEB_DIR)
    if mw_str not in sys.path:
        sys.path.insert(0, mw_str)
    from repositories.group_help_ledger import (
        close_group_status,
        save_verified_pdd_metadata,
        sync_verified_remain_people,
    )

    return close_group_status, sync_verified_remain_people, save_verified_pdd_metadata


def _resolve_aux_collection(db_obj: Any, col_name: str) -> Any:
    if isinstance(db_obj, dict):
        return db_obj.get(col_name)
    try:
        return db_obj[col_name]
    except Exception:
        return None


def sync_cloud_takedowns(
    records: Sequence[Dict[str, Any]],
    *,
    config_file: Optional[Path | str] = None,
    cloud_mongo_uri: str = "",
    dry_run: bool = False,
    auto_verify_claims: bool = True,
    client_factory: Optional[Callable[[str], Any]] = None,
    log: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """将拼多多实测确认已满/过期的拼团记录安全下架、同步剩余人数，并顺手并行自动核对领卡申请。"""
    emit_info = log.info if log is not None else print
    emit_warn = log.warning if log is not None else print
    eligible: List[Tuple[Dict[str, Any], str, str]] = []
    remain_eligible: List[Tuple[Dict[str, Any], int]] = []
    verify_candidates: List[Dict[str, Any]] = []
    metadata_candidates: List[Tuple[str, str, str, str]] = []
    for rec in records:
        verified_proof = _has_verified_pdd_proof(rec)
        if auto_verify_claims and verified_proof:
            group_info = (rec.get("pdd_raw") or {}).get("groupInfo") or {}
            users_list = group_info.get("groupUserList") if isinstance(group_info, dict) else None
            if isinstance(users_list, list) and users_list:
                verify_candidates.append(rec)
        if not dry_run and verified_proof:
            gid_meta = str(rec.get("group_order_id") or "").strip()
            pdd_gid = str(rec.get("pdd_group_order_id") or "").strip()
            hd_thumb = str(rec.get("hd_thumb_url") or "").strip()
            h5_url = str(rec.get("h5_join_url") or "").strip()
            cmeta = rec.get("cloud_meta") if isinstance(rec.get("cloud_meta"), dict) else {}
            new_pdd_gid = pdd_gid if (pdd_gid and pdd_gid != str(cmeta.get("pdd_group_order_id") or "").strip()) else ""
            new_thumb = hd_thumb if (hd_thumb and hd_thumb != str(cmeta.get("hd_thumb_url") or "").strip()) else ""
            new_h5 = h5_url if (h5_url and h5_url != str(cmeta.get("h5_join_url") or "").strip()) else ""
            if gid_meta and (new_pdd_gid or new_thumb or new_h5):
                metadata_candidates.append((gid_meta, new_pdd_gid, new_thumb, new_h5))
        ok_cand, target_status, reason = is_verified_takedown_candidate(rec)
        if ok_cand:
            eligible.append((rec, target_status, reason))
            continue
        ok_rem, new_remain = is_verified_remain_update_candidate(rec)
        if ok_rem:
            remain_eligible.append((rec, new_remain))

    report: Dict[str, Any] = {
        "enabled": True,
        "dry_run": bool(dry_run),
        "candidates": len(eligible),
        "updated": 0,
        "would_update": 0,
        "already_offline": 0,
        "not_found": 0,
        "remain_candidates": len(remain_eligible),
        "remain_updated": 0,
        "remain_would_update": 0,
        "metadata_updated": 0,
        "auto_verify_candidates": len(verify_candidates),
        "auto_verify_verified": 0,
        "auto_verify_would_verify": 0,
        "auto_verify_rejected": 0,
        "auto_verify_would_reject": 0,
        "auto_verify_details": [],
        "details": [],
    }
    if not eligible and not remain_eligible and not verify_candidates and not metadata_candidates:
        emit_info("云端同步检查: 本轮没有需要下架或更新剩余人数的拼团")
        return report

    uri, db_name = resolve_cloud_mongo_config(config_file=config_file, explicit_uri=cloud_mongo_uri)
    if client_factory is not None:
        client = client_factory(uri)
    else:
        MongoClient = _import_pymongo_client()
        client = MongoClient(
            uri,
            serverSelectionTimeoutMS=8000,
            connectTimeoutMS=8000,
            socketTimeoutMS=15000,
        )

    try:
        db_obj = client[db_name]
        col = db_obj[CLOUD_GROUP_COLLECTION]
        claims_col = _resolve_aux_collection(db_obj, CLOUD_CLAIMS_COLLECTION)
        users_col = _resolve_aux_collection(db_obj, CLOUD_USERS_COLLECTION)
        close_group_status_fn, sync_remain_fn, save_meta_fn = _load_ledger_helpers()
        auto_verify_fn = None
        refund_escrow_fn = None
        if (verify_candidates or eligible) and claims_col is not None and users_col is not None:
            try:
                auto_verify_fn, refund_escrow_fn = _load_auto_verify_helpers()
            except Exception as exc:
                emit_warn(f"自动审核辅助模块加载失败，已降级跳过并行核对: {exc}")

        if auto_verify_claims and verify_candidates and auto_verify_fn is not None:
            for rec in verify_candidates:
                gid = str(rec.get("group_order_id") or "").strip()
                group_info = ((rec.get("pdd_raw") or {}).get("groupInfo")) or {}
                try:
                    v_res = auto_verify_fn(
                        col,
                        claims_col,
                        users_col,
                        group_order_id=gid,
                        group_info=group_info,
                        dry_run=dry_run,
                        decrement_remain=False,
                    )
                    report["auto_verify_verified"] += int(v_res.get("verified") or 0)
                    report["auto_verify_would_verify"] += int(v_res.get("would_verify") or 0)
                    report["auto_verify_rejected"] += int(v_res.get("rejected") or 0)
                    report["auto_verify_would_reject"] += int(v_res.get("would_reject") or 0)
                    if v_res.get("details"):
                        report["auto_verify_details"].append(v_res)
                        for det in v_res.get("details") or []:
                            if (
                                isinstance(det, dict)
                                and det.get("action") in ("verified", "would_verify")
                                and det.get("audit_flags")
                            ):
                                emit_info(
                                    f"[审卡审计观察] gid={gid} uid={det.get('helper_uid')} nick={det.get('helper_pdd_nick')} "
                                    f"pay_time={det.get('matched_pay_time')} delta_claim={det.get('pay_delta_from_claim_sec')}s "
                                    f"delta_click={det.get('pay_delta_from_click_sec')}s week_nicks={det.get('weekly_distinct_nicks_count')} "
                                    f"flags={','.join(det.get('audit_flags') or [])}"
                                )
                        rec["cloud_auto_verify"] = v_res
                        record_file = str(rec.get("record_file") or "").strip()
                        if record_file and Path(record_file).is_file():
                            atomic_write_json(record_file, rec)
                    if (
                        not dry_run
                        and int(v_res.get("verified") or 0) > 0
                        and refund_escrow_fn is not None
                        and claims_col is not None
                        and users_col is not None
                    ):
                        g_cur = col.find_one({"group_order_id": gid}, {"_id": 0, "group_status": 1})
                        if isinstance(g_cur, dict) and str(g_cur.get("group_status") or "") in ("full", "expired"):
                            try:
                                refund_escrow_fn(
                                    col,
                                    claims_col,
                                    users_col,
                                    group_order_id=gid,
                                    now_ts=time.time(),
                                )
                            except Exception as exc_ref:
                                emit_warn(f"已结束团单 {gid} 自动核对后退回多余托管卡异常: {exc_ref}")
                except Exception as exc:
                    emit_warn(f"并行自动核对团单 {gid} 异常，已留待团长人工核对: {exc}")

        for rec, target_status, reason in eligible:
            gid = str(rec["group_order_id"]).strip()
            if dry_run:
                doc = col.find_one(
                    {"group_order_id": gid},
                    {"_id": 0, "group_status": 1, "remain_people": 1},
                )
                if doc is None:
                    action = "not_found"
                    report["not_found"] += 1
                elif str(doc.get("group_status") or "") == "active":
                    action = "would_update"
                    report["would_update"] += 1
                else:
                    action = "already_offline"
                    report["already_offline"] += 1
            else:
                now_ts = time.time()
                action, _refunded = close_group_status_fn(
                    col,
                    claims_col,
                    users_col,
                    group_order_id=gid,
                    target_status=target_status,
                    offline_reason=reason,
                    now_ts=now_ts,
                )
                if action == "updated":
                    report["updated"] += 1
                elif action == "not_found":
                    report["not_found"] += 1
                else:
                    report["already_offline"] += 1

            takedown_info = {
                "action": action,
                "target_status": target_status,
                "offline_reason": reason,
                "dry_run": bool(dry_run),
            }
            rec["cloud_takedown"] = takedown_info
            record_file = str(rec.get("record_file") or "").strip()
            if record_file and Path(record_file).is_file():
                atomic_write_json(record_file, rec)

            report["details"].append({
                "group_order_id": gid,
                "pdd_group_order_id": str(rec.get("pdd_group_order_id") or ""),
                **takedown_info,
            })

        for rec, new_remain in remain_eligible:
            gid = str(rec["group_order_id"]).strip()
            if dry_run:
                doc = col.find_one(
                    {"group_order_id": gid},
                    {"_id": 0, "group_status": 1, "remain_people": 1},
                )
                if doc is None:
                    rem_action = "not_found"
                elif str(doc.get("group_status") or "") == "active" and _to_int_or_none(doc.get("remain_people")) != new_remain:
                    rem_action = "would_update_remain"
                    report["remain_would_update"] += 1
                else:
                    rem_action = "remain_unchanged"
            else:
                rem_action = sync_remain_fn(
                    col,
                    group_order_id=gid,
                    new_remain=new_remain,
                    now_ts=time.time(),
                )
                if rem_action == "remain_updated":
                    report["remain_updated"] += 1
                else:
                    rem_action = "remain_unchanged"

            rem_info = {
                "action": rem_action,
                "target_remain_people": new_remain,
                "dry_run": bool(dry_run),
            }
            if rem_action in ("remain_updated", "would_update_remain"):
                rec["cloud_takedown"] = rem_info
                record_file = str(rec.get("record_file") or "").strip()
                if record_file and Path(record_file).is_file():
                    atomic_write_json(record_file, rec)

            report["details"].append({
                "group_order_id": gid,
                "pdd_group_order_id": str(rec.get("pdd_group_order_id") or ""),
                **rem_info,
            })

        if not dry_run and metadata_candidates:
            meta_now = time.time()
            for gid_meta, new_pdd_gid, new_thumb, new_h5 in metadata_candidates:
                try:
                    if save_meta_fn(
                        col,
                        group_order_id=gid_meta,
                        pdd_group_order_id=new_pdd_gid,
                        hd_thumb_url=new_thumb,
                        h5_join_url=new_h5,
                        now_ts=meta_now,
                    ):
                        report["metadata_updated"] += 1
                except Exception as exc_meta:
                    emit_warn(f"回写团单 {gid_meta} 拼多多元数据异常: {exc_meta}")
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    rem_suffix = ""
    if report["remain_candidates"] > 0:
        rem_suffix = (
            f" | 剩余人数将更新 {report['remain_would_update']}"
            if dry_run
            else f" | 剩余人数已更新 {report['remain_updated']}"
        )
    verify_parts: List[str] = []
    if dry_run:
        if report["auto_verify_would_verify"] > 0:
            verify_parts.append(f"并行自动审卡将通过 {report['auto_verify_would_verify']}")
        if report["auto_verify_would_reject"] > 0:
            verify_parts.append(f"并行自动审卡将驳回 {report['auto_verify_would_reject']}")
    else:
        if report["auto_verify_verified"] > 0:
            verify_parts.append(f"并行自动审卡已通过 {report['auto_verify_verified']}")
        if report["auto_verify_rejected"] > 0:
            verify_parts.append(f"并行自动审卡已驳回 {report['auto_verify_rejected']}")
    verify_suffix = (" | " + " / ".join(verify_parts)) if verify_parts else ""
    if dry_run:
        emit_info(
            f"[演练 dry-run] 云端同步预览: 候选下架 {report['candidates']} / "
            f"将下架 {report['would_update']} / 已离线 {report['already_offline']} / 未找到 {report['not_found']}"
            + rem_suffix
            + verify_suffix
        )
    else:
        emit_info(
            f"云端自动同步完成: 候选下架 {report['candidates']} / "
            f"已下架 {report['updated']} / 已离线 {report['already_offline']} / 未找到 {report['not_found']}"
            + rem_suffix
            + verify_suffix
        )
    return report


def _parse_record_checked_ts(
    rec: Dict[str, Any],
    rec_path: Optional[Path] = None,
) -> Optional[float]:
    raw_iso = str(rec.get("checked_at") or "").strip()
    if raw_iso:
        try:
            norm_iso = raw_iso[:-1] + "+00:00" if raw_iso.endswith("Z") else raw_iso
            dt = datetime.fromisoformat(norm_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    meta = rec.get("cloud_meta")
    if isinstance(meta, dict):
        meta_ts = _to_float_or_none(meta.get("checked_at"))
        if meta_ts is not None and meta_ts > 0:
            return meta_ts
    if rec_path is not None and rec_path.is_file():
        try:
            return float(rec_path.stat().st_mtime)
        except OSError:
            pass
    return None


def _is_in_quiet_hours(now_ts: float, start_hour: int, end_hour: int) -> bool:
    """判断给定时间戳（北京时间）是否处于夜间低频静默窗口 `[start, end)`。"""
    s_hr = int(start_hour) % 24
    e_hr = int(end_hour) % 24
    if s_hr == e_hr:
        return False
    cur_hr = datetime.fromtimestamp(float(now_ts), tz=_BEIJING_TZ).hour
    if s_hr < e_hr:
        return s_hr <= cur_hr < e_hr
    return cur_hr >= s_hr or cur_hr < e_hr


def evaluate_cloud_task_due(
    task: Dict[str, Any],
    *,
    records_dir: Optional[Path],
    now_ts: Optional[float] = None,
    idle_recheck_sec: int = int(INSPECTOR_CONFIG["idle_recheck_sec"]),
    pending_claim_recheck_sec: int = int(INSPECTOR_CONFIG["pending_claim_recheck_sec"]),
    activity_cooldown_sec: int = int(INSPECTOR_CONFIG["activity_cooldown_sec"]),
    quiet_hours_start: int = int(INSPECTOR_CONFIG["quiet_hours_start"]),
    quiet_hours_end: int = int(INSPECTOR_CONFIG["quiet_hours_end"]),
) -> Tuple[bool, str]:
    """
    极低频事件驱动保号门禁：判断单个云端活跃团在本轮常规巡检中是否值得请求拼多多。
    仅在发现新团、前次掉线/风控恢复后首轮、有新增点击/反馈/待审领卡申请、刚跨过拼多多真实过期线，
    或非夜间静默时段达到兜底复查阈值时放行；其余一律跳过且绝不启动浏览器。
    """
    _, _, db_group_id = _resolve_task_target(task)
    if not db_group_id:
        db_group_id = str(task.get("group_order_id") or "").strip()

    prev_rec, prev_path = _load_local_record(records_dir, db_group_id)
    if prev_rec is None:
        return True, "new_group"

    prev_err = str(prev_rec.get("error_code") or "").strip()
    if prev_err in ("ACCOUNT_OFFLINE", "RISK_BLOCKED"):
        return True, "retry_after_abort"

    last_ts = _parse_record_checked_ts(prev_rec, prev_path)
    if last_ts is None:
        return True, "no_checked_ts"

    now = float(now_ts if now_ts is not None else time.time())
    age_sec = max(0.0, now - last_ts)

    cur_meta = task.get("cloud_meta") if isinstance(task.get("cloud_meta"), dict) else {}
    prev_meta = prev_rec.get("cloud_meta") if isinstance(prev_rec.get("cloud_meta"), dict) else {}

    cur_clicks = int(cur_meta.get("click_count") or 0)
    clicks_increased = ("click_count" in prev_meta) and (
        cur_clicks > int(prev_meta.get("click_count") or 0)
    )
    cur_feedback = int(cur_meta.get("feedback_count") or 0)
    feedback_increased = ("feedback_count" in prev_meta) and (
        cur_feedback > int(prev_meta.get("feedback_count") or 0)
    )
    cur_pending = int(cur_meta.get("pending_claim_count") or 0)
    pending_increased = ("pending_claim_count" in prev_meta) and (
        cur_pending > int(prev_meta.get("pending_claim_count") or 0)
    )

    prev_exp = _to_int_or_none(prev_rec.get("expire_time")) if prev_rec.get("ok") is True else None
    expiry_crossed = bool(
        prev_exp is not None and last_ts < float(prev_exp + _EXPIRE_CLOCK_SKEW_SEC) <= now
    )

    if age_sec < max(0, int(activity_cooldown_sec)):
        return False, "cooldown_debounce"
    if pending_increased:
        return True, "new_claim"
    if clicks_increased or feedback_increased:
        return True, "user_activity"
    if expiry_crossed:
        return True, "expiry_crossed"
    if _is_in_quiet_hours(now, quiet_hours_start, quiet_hours_end):
        return False, "quiet_hours"
    if cur_pending > 0:
        if age_sec >= max(60, int(pending_claim_recheck_sec)):
            return True, "pending_claim_recheck"
        return False, "pending_cooldown"
    if age_sec >= max(60, int(idle_recheck_sec)):
        return True, "idle_recheck"
    return False, "idle_cooldown"


def filter_due_cloud_tasks(
    tasks: Sequence[Dict[str, Any]],
    *,
    data_dir: Optional[Path | str],
    force: bool = False,
    now_ts: Optional[float] = None,
    idle_recheck_sec: int = int(INSPECTOR_CONFIG["idle_recheck_sec"]),
    pending_claim_recheck_sec: int = int(INSPECTOR_CONFIG["pending_claim_recheck_sec"]),
    activity_cooldown_sec: int = int(INSPECTOR_CONFIG["activity_cooldown_sec"]),
    quiet_hours_start: int = int(INSPECTOR_CONFIG["quiet_hours_start"]),
    quiet_hours_end: int = int(INSPECTOR_CONFIG["quiet_hours_end"]),
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """过滤本轮常规巡检任务列表：返回 `(due_tasks, skipped_list)`。`force=True` 时全量放行。"""
    if force or data_dir is None:
        return [dict(t) for t in tasks], []

    records_dir = Path(data_dir).expanduser().resolve() / "records"
    now = float(now_ts if now_ts is not None else time.time())
    due_tasks: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []

    for raw_t in tasks:
        task = dict(raw_t)
        is_due, reason = evaluate_cloud_task_due(
            task,
            records_dir=records_dir,
            now_ts=now,
            idle_recheck_sec=idle_recheck_sec,
            pending_claim_recheck_sec=pending_claim_recheck_sec,
            activity_cooldown_sec=activity_cooldown_sec,
            quiet_hours_start=quiet_hours_start,
            quiet_hours_end=quiet_hours_end,
        )
        if is_due:
            task["due_reason"] = reason
            due_tasks.append(task)
        else:
            skipped.append({
                "group_order_id": str(task.get("group_order_id") or ""),
                "reason": reason,
            })
    return due_tasks, skipped


def run_inspection(
    tasks: Sequence[Dict[str, Any]],
    *,
    profile_dir: Path | str = DEFAULT_PROFILE_DIR,
    profile_dirs: Optional[Sequence[Path | str]] = None,
    data_dir: Optional[Path | str] = DEFAULT_DATA_DIR,
    headless: bool = True,
    channel: str = "chrome",
    save_screenshot: bool = True,
    interval_sec: float = 2.5,
    lock_timeout_sec: float = 15.0,
    pull_stats: Optional[Dict[str, int]] = None,
    sync_takedown: bool = False,
    dry_run_takedown: bool = False,
    auto_verify_claims: bool = True,
    write_summary: bool = True,
    notify_on_account_issue: bool = False,
    alert_fn: Optional[Callable[..., bool]] = None,
    config_file: Optional[Path | str] = None,
    cloud_mongo_uri: str = "",
    mongo_client_factory: Optional[Callable[[str], Any]] = None,
    log: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """复用已登录浏览器目录列表批量巡检口令，支持多账号掉线/风控自动无缝切换。"""
    t0 = time.monotonic()
    emit_info = log.info if log is not None else print
    emit_warn = log.warning if log is not None else print

    if profile_dirs is not None:
        configured_profiles = _dedup_resolved_paths(profile_dirs)
        if not configured_profiles:
            configured_profiles = [Path(profile_dir).expanduser().resolve()]
    else:
        configured_profiles = [Path(profile_dir).expanduser().resolve()]

    is_multi_pool = len(configured_profiles) > 1
    primary_profile = configured_profiles[0]
    out_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else None
    summary_path = (out_dir / "latest_summary.json") if (out_dir is not None and write_summary) else None

    def _finalize_summary(payload: Dict[str, Any]) -> Dict[str, Any]:
        if summary_path is not None:
            payload["summary_file"] = str(summary_path)
            atomic_write_json(summary_path, payload)
        return payload

    if sync_playwright is None:
        return {
            "ok": False,
            "error_code": "PLAYWRIGHT_MISSING",
            "message": "未安装 patchright 或 playwright，无法启动浏览器",
            "profile_dir": str(primary_profile),
            "data_dir": str(out_dir) if out_dir else "",
            "summary_file": "",
            "pull_stats": dict(pull_stats or {}),
            "total": len(tasks),
            "resolved": 0,
            "active": 0,
            "full": 0,
            "expired": 0,
            "unresolved": 0,
            "offline": False,
            "generated_at": _now_iso(),
            "items": [],
        }

    if not any(p.is_dir() and any(p.iterdir()) for p in configured_profiles):
        return {
            "ok": False,
            "error_code": "PROFILE_EMPTY",
            "message": (
                "所有配置的拼多多浏览器目录均不存在或为空，请先加 --login 完成扫码登录"
                if is_multi_pool
                else "拼多多浏览器目录不存在或为空，请先加 --login 完成扫码登录"
            ),
            "profile_dir": str(primary_profile),
            "data_dir": str(out_dir) if out_dir else "",
            "summary_file": "",
            "pull_stats": dict(pull_stats or {}),
            "total": len(tasks),
            "resolved": 0,
            "active": 0,
            "full": 0,
            "expired": 0,
            "unresolved": 0,
            "offline": True,
            "generated_at": _now_iso(),
            "items": [],
        }

    screenshots_dir = (out_dir / "screenshots") if (out_dir is not None and save_screenshot) else None
    records_dir = (out_dir / "records") if out_dir is not None else None

    task_list: List[Dict[str, Any]] = []
    cached_direct_count = 0
    for raw_t in tasks:
        t = _enrich_task_with_cached_pdd_gid(raw_t, records_dir)
        mode, _, _ = _resolve_task_target(t)
        if not mode:
            continue
        if (
            mode == "direct_gid"
            and not _GROUP_ID_RE.fullmatch(str(t.get("group_order_id") or "").strip())
            and _GROUP_ID_RE.fullmatch(str(t.get("cached_pdd_group_order_id") or ""))
        ):
            cached_direct_count += 1
        task_list.append(t)

    if not task_list:
        return _finalize_summary({
            "ok": True,
            "error_code": "",
            "message": "当前没有需要巡检的拼多多多人团",
            "profile_dir": str(primary_profile),
            "data_dir": str(out_dir) if out_dir else "",
            "summary_file": "",
            "pull_stats": dict(pull_stats or {}),
            "total": 0,
            "resolved": 0,
            "active": 0,
            "full": 0,
            "expired": 0,
            "unresolved": 0,
            "offline": False,
            "generated_at": _now_iso(),
            "items": [],
        })

    if cached_direct_count > 0:
        emit_info(f"命中本地缓存团单号直连 {cached_direct_count}/{len(task_list)} 条（免走搜索页）")

    pool_state = load_account_pool_state(out_dir) if (is_multi_pool or notify_on_account_issue) else {}
    candidates = (
        order_candidate_profiles(configured_profiles, pool_state)
        if is_multi_pool
        else list(configured_profiles)
    )
    cooldown_sec = float(INSPECTOR_CONFIG.get("account_cooldown_sec", ACCOUNT_COOLDOWN_SEC))

    completed_results: List[Dict[str, Any]] = []
    pending_tasks = list(task_list)
    total = len(task_list)
    used_profile = candidates[0]
    used_user_id = ""
    used_nickname = ""
    tried_accounts: List[Dict[str, Any]] = []
    any_offline = False
    any_risk = False
    failed_item_record: Optional[Dict[str, Any]] = None
    prev_profiles_map = (
        pool_state.get("profiles")
        if isinstance(pool_state.get("profiles"), dict)
        else {}
    )

    for cand_idx, cand_profile in enumerate(candidates):
        acct_no = _account_number_of(configured_profiles, cand_profile)
        acct_prefix = f"[账号#{acct_no}] " if is_multi_pool else ""
        has_next_candidate = (cand_idx + 1) < len(candidates)
        prev_cand_info = prev_profiles_map.get(_norm_profile_key(cand_profile))

        if not cand_profile.is_dir() or not any(cand_profile.iterdir()):
            tried_accounts.append({
                "account": acct_no,
                "profile_dir": str(cand_profile),
                "status": "empty",
                "error_code": "PROFILE_EMPTY",
            })
            if is_multi_pool:
                emit_info(f"{acct_prefix}目录尚未登录，跳过 ({cand_profile.name})")
            continue

        batch_ok_results: List[Dict[str, Any]] = []
        batch_abort_code = ""
        batch_abort_item: Optional[Dict[str, Any]] = None
        batch_uid = ""
        batch_nickname = ""
        next_start_idx = 0

        try:
            with acquire_profile_lock(cand_profile, timeout_sec=lock_timeout_sec):
                with sync_playwright() as p:
                    context = None
                    try:
                        context = launch_pdd_context(
                            p,
                            cand_profile,
                            headless=headless,
                            channel=channel,
                        )
                        context.set_default_timeout(25_000)
                        context.set_default_navigation_timeout(25_000)

                        cookies = read_pdd_cookies(context)
                        batch_uid = extract_pdd_user_id(cookies)
                        batch_nickname = _resolve_cached_nickname(prev_cand_info, batch_uid)
                        if not cookies.get("PDDAccessToken"):
                            batch_abort_code = "ACCOUNT_OFFLINE"
                            emit_warn(
                                f"{acct_prefix}浏览器目录缺少拼多多登录凭证 (PDDAccessToken)，请加 --login"
                                + (f" --account {acct_no}" if is_multi_pool else "")
                                + " 重新登录"
                            )
                        else:
                            page = context.pages[0] if context.pages else context.new_page()
                            done_before = len(completed_results)
                            for offset_idx, task in enumerate(pending_tasks):
                                global_idx = done_before + offset_idx + 1
                                item_res = inspect_single_token_on_page(
                                    page,
                                    task,
                                    screenshots_dir=screenshots_dir,
                                    records_dir=records_dir,
                                )
                                gid_label = (
                                    item_res.get("group_order_id")
                                    or item_res.get("share_code")
                                    or f"item_{global_idx}"
                                )
                                if item_res.get("error_code") == "ACCOUNT_OFFLINE":
                                    batch_abort_code = "ACCOUNT_OFFLINE"
                                    batch_abort_item = item_res
                                    next_start_idx = offset_idx
                                    emit_warn(f"{acct_prefix}[{global_idx}/{total}] {gid_label} | 账号掉线，已中止当前账号后续巡检")
                                    break
                                if item_res.get("error_code") == "RISK_BLOCKED":
                                    batch_abort_code = "RISK_BLOCKED"
                                    batch_abort_item = item_res
                                    next_start_idx = offset_idx
                                    abort_msg = str(
                                        item_res.get("message")
                                        or "触发拼多多风控/安全验证，已立即中止当前账号保护账号"
                                    )
                                    emit_warn(f"{acct_prefix}[{global_idx}/{total}] {gid_label} | {abort_msg}")
                                    break

                                batch_ok_results.append(item_res)
                                next_start_idx = offset_idx + 1

                                if item_res.get("ok"):
                                    st = item_res.get("status") or "unknown"
                                    rem = item_res.get("remain_people")
                                    rem_str = f"还差{rem}人" if rem is not None else "-"
                                    price = item_res.get("group_price")
                                    price_str = f"¥{price}" if price is not None else "-"
                                    title = str(item_res.get("goods_name") or "")[:26]
                                    saved_tag = "截图+JSON已存" if item_res.get("screenshot_file") else "JSON已存"
                                    emit_info(f"{acct_prefix}[{global_idx}/{total}] {gid_label} | {st}({rem_str}) | {price_str} | {title} | {saved_tag}")
                                else:
                                    emit_warn(f"{acct_prefix}[{global_idx}/{total}] {gid_label} | 未跳入拼团页: {item_res.get('message')}")

                                if global_idx < total and interval_sec > 0:
                                    time.sleep(float(interval_sec) + random.uniform(0.0, 0.8))

                            if not batch_abort_code and not batch_nickname:
                                prof_info = fetch_pdd_account_profile(context, page)
                                batch_nickname = str(prof_info.get("nickname") or "").strip()
                    finally:
                        if context is not None:
                            try:
                                context.close()
                            except Exception:
                                pass
        except ProfileLockTimeoutError:
            if is_multi_pool and has_next_candidate:
                tried_accounts.append({
                    "account": acct_no,
                    "profile_dir": str(cand_profile),
                    "status": "busy",
                    "error_code": "PROFILE_LOCKED",
                })
                emit_warn(f"{acct_prefix}目录正被占用，临时切换下一个备用账号继续巡检...")
                continue
            raise

        completed_results.extend(batch_ok_results)
        pending_tasks = pending_tasks[next_start_idx:]
        used_profile = cand_profile

        if not batch_abort_code:
            used_user_id = batch_uid
            used_nickname = batch_nickname
            tried_accounts.append({
                "account": acct_no,
                "profile_dir": str(cand_profile),
                "user_id": batch_uid,
                "nickname": batch_nickname,
                "status": "ok",
                "checked": len(batch_ok_results),
            })
            if is_multi_pool or notify_on_account_issue:
                update_account_pool_state(
                    out_dir,
                    cand_profile,
                    status="ok",
                    user_id=batch_uid,
                    nickname=batch_nickname,
                    cooldown_sec=0.0,
                    set_active=is_multi_pool,
                )
            break

        failed_item_record = batch_abort_item
        if batch_abort_code == "RISK_BLOCKED":
            any_risk = True
        else:
            any_offline = True

        tried_accounts.append({
            "account": acct_no,
            "profile_dir": str(cand_profile),
            "user_id": batch_uid,
            "nickname": batch_nickname,
            "status": "risk_blocked" if batch_abort_code == "RISK_BLOCKED" else "offline",
            "error_code": batch_abort_code,
            "detail": str((batch_abort_item or {}).get("message") or ""),
            "checked": len(batch_ok_results),
        })
        if is_multi_pool or notify_on_account_issue:
            update_account_pool_state(
                out_dir,
                cand_profile,
                status="risk_blocked" if batch_abort_code == "RISK_BLOCKED" else "offline",
                user_id=batch_uid,
                nickname=batch_nickname,
                error=batch_abort_code,
                cooldown_sec=cooldown_sec,
                set_active=False,
            )
            if is_multi_pool and has_next_candidate:
                prev_uid = str(prev_cand_info.get("user_id") or "").strip() if isinstance(prev_cand_info, dict) else ""
                fail_tag = format_account_display_tag(
                    nickname=batch_nickname,
                    user_id=batch_uid or prev_uid,
                    profile_dir=cand_profile,
                )
                emit_warn(
                    f"[账号自动切换] 账号#{acct_no} ({fail_tag}) 异常 ({batch_abort_code})，"
                    f"自动切换下一个备用账号继续巡检剩余 {len(pending_tasks)} 条..."
                )

    results = list(completed_results)
    if pending_tasks:
        if failed_item_record is not None:
            results.append(failed_item_record)
        aborted_risk = bool(any_risk)
        aborted_offline = bool(not aborted_risk)
    else:
        aborted_offline = False
        aborted_risk = False

    desktop_alert_sent = False
    if notify_on_account_issue and (any_offline or any_risk):
        desktop_alert_sent = _notify_account_issues_if_needed(
            out_dir=out_dir,
            configured_profiles=configured_profiles,
            tried_accounts=tried_accounts,
            prev_pool_state=pool_state,
            all_failed=bool(aborted_offline or aborted_risk),
            used_profile=used_profile,
            used_user_id=used_user_id,
            used_nickname=used_nickname,
            cooldown_sec=cooldown_sec,
            alert_fn=alert_fn,
            log=log,
        )

    resolved_count = sum(1 for r in results if r.get("ok"))
    active_count = sum(1 for r in results if r.get("status") == "active")
    full_count = sum(1 for r in results if r.get("status") == "full")
    expired_count = sum(1 for r in results if r.get("status") == "expired")
    unresolved_count = sum(
        1 for r in results if not r.get("ok") and r.get("status") not in ("offline", "risk_blocked")
    )

    takedown_report: Optional[Dict[str, Any]] = None
    if sync_takedown and not aborted_offline and not aborted_risk:
        takedown_report = sync_cloud_takedowns(
            results,
            config_file=config_file,
            cloud_mongo_uri=cloud_mongo_uri,
            dry_run=dry_run_takedown,
            auto_verify_claims=auto_verify_claims,
            client_factory=mongo_client_factory,
            log=log,
        )

    elapsed = round(time.monotonic() - t0, 2)

    if aborted_risk:
        err_code = "RISK_BLOCKED"
        msg = (
            f"全部 {len(tried_accounts)} 个拼多多账号均不可用（触发安全验证/风控拦截），已立即中止本轮巡检"
            if is_multi_pool
            else "触发拼多多安全验证/风控拦截，已立即中止本轮巡检"
        )
    elif aborted_offline:
        if any_offline:
            err_code = "ACCOUNT_OFFLINE"
            msg = (
                f"全部 {len(tried_accounts)} 个拼多多账号均已掉线或未登录，请加 --login --account 1/2 重新扫码"
                if is_multi_pool
                else "拼多多登录态已失效，请加 --login 重新扫码"
            )
        else:
            err_code = "PROFILE_EMPTY"
            msg = "拼多多浏览器目录不存在或为空，请先加 --login 完成扫码登录"
    else:
        err_code = ""
        switched_tag = (
            f" | 已自动切换至账号#{_account_number_of(configured_profiles, used_profile)}"
            if (is_multi_pool and len(tried_accounts) > 1)
            else ""
        )
        msg = (
            f"完成 {resolved_count}/{len(task_list)} | 可拼 {active_count} / 已满 {full_count} / "
            f"过期 {expired_count} / 未跳入 {unresolved_count} | 耗时 {elapsed}s{switched_tag}"
        )
    summary_payload: Dict[str, Any] = {
        "ok": (not aborted_offline) and (not aborted_risk),
        "error_code": err_code,
        "message": msg,
        "profile_dir": str(used_profile),
        "user_id": used_user_id,
        "nickname": used_nickname,
        "data_dir": str(out_dir) if out_dir else "",
        "summary_file": "",
        "pull_stats": dict(pull_stats or {}),
        "cloud_takedown": takedown_report,
        "total": len(task_list),
        "resolved": resolved_count,
        "active": active_count,
        "full": full_count,
        "expired": expired_count,
        "unresolved": unresolved_count,
        "offline": aborted_offline,
        "risk_blocked": aborted_risk,
        "elapsed_sec": elapsed,
        "generated_at": _now_iso(),
        "items": [
            {
                "group_order_id": r.get("group_order_id", ""),
                "entry_type": r.get("entry_type", ""),
                "pdd_group_order_id": r.get("pdd_group_order_id", ""),
                "share_code": r.get("share_code", ""),
                "ok": bool(r.get("ok")),
                "status": r.get("status", ""),
                "goods_name": r.get("goods_name", ""),
                "group_price": r.get("group_price"),
                "remain_people": r.get("remain_people"),
                "h5_join_url": r.get("h5_join_url", ""),
                "screenshot_file": r.get("screenshot_file", ""),
                "record_file": r.get("record_file", ""),
                "cloud_takedown_action": (r.get("cloud_takedown") or {}).get("action", ""),
                "error_code": r.get("error_code", ""),
            }
            for r in results
        ],
    }
    if is_multi_pool:
        summary_payload["tried_accounts"] = tried_accounts
    if desktop_alert_sent:
        summary_payload["desktop_alert_sent"] = True
    summary = _finalize_summary(summary_payload)
    emit_info(f"{msg} | 汇总: {summary.get('summary_file') or '-'}")
    return summary


# ==============================================================================
# 四.6、本地产物有界清理与 10 分钟定时守护循环
# ==============================================================================
def prune_old_artifacts(
    data_dir: Path | str,
    *,
    retention_days: int = 7,
    now_ts: Optional[float] = None,
) -> int:
    """清理超过 retention_days 天的历史截图与单条 JSON 记录，防止磁盘无限增长。"""
    days = int(retention_days or 0)
    if days <= 0:
        return 0
    root = Path(data_dir)
    cutoff = float(now_ts if now_ts is not None else time.time()) - days * 86400.0
    removed = 0
    for sub, pattern in (("records", "*.json"), ("screenshots", "*.png")):
        folder = root / sub
        if not folder.is_dir():
            continue
        for item in folder.glob(pattern):
            try:
                if item.is_file() and item.stat().st_mtime < cutoff:
                    item.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def _install_shutdown_signals(stop_event: threading.Event, log: logging.Logger) -> None:
    def _handler(signum: int, _frame: Any) -> None:
        if not stop_event.is_set():
            log.info(f"收到退出信号 ({signum})，正在安全结束定时任务...")
            stop_event.set()

    signal.signal(signal.SIGINT, _handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handler)


def _record_daemon_stop_reason(
    data_dir: Optional[Path],
    summary: Dict[str, Any],
    reason: str,
) -> None:
    if data_dir is None:
        return
    summary_path = data_dir / "latest_summary.json"
    payload = dict(summary) if isinstance(summary, dict) else {}
    payload["daemon_stopped_reason"] = reason
    payload["summary_file"] = str(summary_path)
    atomic_write_json(summary_path, payload)


class FastClaimAutoVerifier:
    """
    待审核领卡申请「快车道」极速核对器（单进程轻轮询 + 退避防风控）。
    - 每隔几秒轻查云端 `pdd_group_claims` 中的 `status="pending"` 记录；无待审申请时直接返回，绝不拉起浏览器。
    - 有待审团单时按团单聚合，带两道护城河保护拼多多账号：
      1. 同团未变动申请签名采用渐进退避（即时 -> 45s -> 180s 后交回 10 分钟常规巡检）；一旦有新申请或改昵称重交，立刻打破冷却。
      2. 滑动 1 小时总抓取预算上限（默认 60 次/小时），防止突发刷单打爆号池。
    """

    def __init__(
        self,
        *,
        run_inspect_fn: Callable[[List[Dict[str, Any]]], Dict[str, Any]],
        config_file: Optional[Path | str] = None,
        cloud_mongo_uri: str = "",
        max_per_hour: int = int(INSPECTOR_CONFIG["fast_claim_max_per_hour"]),
        retry_delays: Sequence[int] = tuple(INSPECTOR_CONFIG["fast_claim_retry_delays"]),
        max_batch: int = 5,
        state_file: Optional[Path | str] = None,
        dry_run: bool = False,
        client_factory: Optional[Callable[[str], Any]] = None,
        now_fn: Callable[[], float] = time.time,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self._run_inspect_fn = run_inspect_fn
        self._config_file = config_file
        self._cloud_mongo_uri = cloud_mongo_uri
        self._max_per_hour = max(1, int(max_per_hour or 60))
        self._retry_delays = tuple(max(1, int(d)) for d in retry_delays) if retry_delays else (45, 180)
        self._max_batch = max(1, int(max_batch or 5))
        self._state_file = Path(state_file) if state_file else None
        self._dry_run = bool(dry_run)
        self._client_factory = client_factory
        self._now_fn = now_fn
        self._log = log
        self._group_state: Dict[str, Dict[str, Any]] = {}
        self._recent_checks: deque[float] = deque()

    def _load_state(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        loaded_state: Dict[str, Dict[str, Any]] = {}
        raw_gs = raw.get("group_state")
        if isinstance(raw_gs, dict):
            for gid, item in raw_gs.items():
                if not isinstance(item, dict):
                    continue
                sig_raw = item.get("sig") or []
                sig_tup = tuple(
                    (str(pair[0]), int(pair[1]))
                    for pair in sig_raw
                    if isinstance(pair, (list, tuple)) and len(pair) == 2
                )
                loaded_state[str(gid)] = {
                    "sig": sig_tup,
                    "attempts": int(item.get("attempts") or 0),
                    "transient_retries": int(item.get("transient_retries") or 0),
                    "next_allowed_ts": float(item.get("next_allowed_ts") or 0.0),
                    "last_ts": float(item.get("last_ts") or 0.0),
                }
        self._group_state = loaded_state
        recent_raw = raw.get("recent_checks") or []
        self._recent_checks = deque(
            float(ts) for ts in recent_raw if isinstance(ts, (int, float))
        )

    def _save_state(self) -> None:
        if self._state_file is None or self._dry_run:
            return
        payload = {
            "group_state": {
                gid: {
                    "sig": [[pair[0], pair[1]] for pair in st.get("sig") or ()],
                    "attempts": int(st.get("attempts") or 0),
                    "transient_retries": int(st.get("transient_retries") or 0),
                    "next_allowed_ts": float(st.get("next_allowed_ts") or 0.0),
                    "last_ts": float(st.get("last_ts") or 0.0),
                }
                for gid, st in self._group_state.items()
            },
            "recent_checks": [float(ts) for ts in self._recent_checks],
        }
        try:
            atomic_write_json(self._state_file, payload)
        except Exception:
            pass

    def _emit_info(self, msg: str) -> None:
        if self._log is not None:
            self._log.info(msg)
        else:
            print(msg)

    def _emit_warn(self, msg: str) -> None:
        if self._log is not None:
            self._log.warning(msg)
        else:
            print(msg)

    def _open_mongo_client(self) -> Tuple[Any, str]:
        uri, db_name = resolve_cloud_mongo_config(
            config_file=self._config_file,
            explicit_uri=self._cloud_mongo_uri,
        )
        if self._client_factory is not None:
            return self._client_factory(uri), db_name
        MongoClient = _import_pymongo_client()
        client = MongoClient(
            uri,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=10000,
        )
        return client, db_name

    def poll_once(self) -> Optional[Dict[str, Any]]:
        now = float(self._now_fn())
        self._load_state()
        state_dirty = False
        client, db_name = self._open_mongo_client()
        tasks_to_run: List[Dict[str, Any]] = []
        picked_sigs: Dict[str, Tuple[Tuple[str, int], ...]] = {}

        try:
            db_obj = client[db_name]
            groups_col = _resolve_aux_collection(db_obj, CLOUD_GROUP_COLLECTION)
            claims_col = _resolve_aux_collection(db_obj, CLOUD_CLAIMS_COLLECTION)
            if groups_col is None or claims_col is None:
                return None

            pending_cursor = claims_col.find({"status": "pending"}, {"_id": 0})
            limit_fn = getattr(pending_cursor, "limit", None)
            if callable(limit_fn):
                pending_cursor = limit_fn(300)
            pending_rows = [
                dict(doc)
                for doc in list(pending_cursor)[:300]
                if isinstance(doc, dict) and str(doc.get("group_order_id") or "").strip()
            ]
            if not pending_rows:
                if self._group_state:
                    self._group_state.clear()
                    state_dirty = True
                if state_dirty:
                    self._save_state()
                return None

            pending_by_gid: Dict[str, List[Dict[str, Any]]] = {}
            earliest_ts: Dict[str, float] = {}
            for row in pending_rows:
                gid = str(row["group_order_id"]).strip()
                pending_by_gid.setdefault(gid, []).append(row)
                c_at = float(row.get("created_at") or 0)
                if gid not in earliest_ts or c_at < earliest_ts[gid]:
                    earliest_ts[gid] = c_at

            # 清理已核完的团缓存，防止字典无界增长
            for stale_gid in [k for k in self._group_state if k not in pending_by_gid]:
                self._group_state.pop(stale_gid, None)
                state_dirty = True
            if len(self._group_state) > 500:
                oldest = sorted(
                    self._group_state.items(),
                    key=lambda kv: float(kv[1].get("last_ts") or 0),
                )
                for k_drop, _ in oldest[: len(self._group_state) - 500]:
                    self._group_state.pop(k_drop, None)
                state_dirty = True

            cutoff_hour = now - 3600.0
            while self._recent_checks and self._recent_checks[0] < cutoff_hour:
                self._recent_checks.popleft()
                state_dirty = True
            budget = max(0, self._max_per_hour - len(self._recent_checks))
            if budget <= 0:
                self._emit_warn(
                    f"[快车道] 过去 1 小时已达巡检上限 ({self._max_per_hour} 次)，本次暂缓抓取以保护拼多多账号"
                )
                if state_dirty:
                    self._save_state()
                return None

            ordered_gids = sorted(pending_by_gid.keys(), key=lambda g: earliest_ts.get(g, 0.0))
            max_pick = min(self._max_batch, budget)
            max_attempts = 1 + len(self._retry_delays)

            for gid in ordered_gids:
                if len(tasks_to_run) >= max_pick:
                    break
                arr = pending_by_gid[gid]
                sig = tuple(
                    sorted(
                        (
                            str(c.get("claim_id") or ""),
                            int(c.get("resubmit_count") or 0) * 100 + int(c.get("nick_edit_count") or 0),
                        )
                        for c in arr
                    )
                )
                st = self._group_state.get(gid)
                if st is not None and st.get("sig") == sig:
                    if int(st.get("attempts") or 0) >= max_attempts:
                        continue
                    if now < float(st.get("next_allowed_ts") or 0):
                        continue

                gdoc = groups_col.find_one({"group_order_id": gid}, {"_id": 0})
                if not isinstance(gdoc, dict):
                    continue
                if str(gdoc.get("parse_status") or "") != "parsed":
                    continue
                if str(gdoc.get("group_status") or "") not in ("active", "full"):
                    continue
                has_starter_pending = any(bool(c.get("is_starter_bonus")) for c in arr)
                if int(gdoc.get("escrow_cards") or 0) <= 0 and not has_starter_pending:
                    continue

                task = _build_task_from_cloud_group_doc(gdoc, now_ts=now)
                if task is None:
                    continue
                if isinstance(task.get("cloud_meta"), dict):
                    task["cloud_meta"]["pending_claim_count"] = max(
                        int(task["cloud_meta"].get("pending_claim_count") or 0),
                        len(arr),
                    )
                tasks_to_run.append(task)
                picked_sigs[gid] = sig
        finally:
            try:
                client.close()
            except Exception:
                pass

        if not tasks_to_run:
            if state_dirty:
                self._save_state()
            return None

        prev_states: Dict[str, Optional[Dict[str, Any]]] = {}
        prev_recent_len = len(self._recent_checks)
        for task in tasks_to_run:
            gid = str(task["group_order_id"])
            sig = picked_sigs[gid]
            prev = self._group_state.get(gid)
            prev_states[gid] = dict(prev) if isinstance(prev, dict) else None
            same_sig = bool(prev and prev.get("sig") == sig)
            attempts = (int(prev.get("attempts") or 0) + 1) if same_sig else 1
            t_retries = int(prev.get("transient_retries") or 0) if same_sig else 0
            delay_idx = min(max(0, attempts - 1), len(self._retry_delays) - 1)
            delay = self._retry_delays[delay_idx]
            self._group_state[gid] = {
                "sig": sig,
                "attempts": attempts,
                "transient_retries": t_retries,
                "next_allowed_ts": now + delay,
                "last_ts": now,
            }
            self._recent_checks.append(now)

        def _rollback_unexecuted() -> None:
            for gid_k, old_st in prev_states.items():
                if old_st is None:
                    self._group_state.pop(gid_k, None)
                else:
                    self._group_state[gid_k] = old_st
            while len(self._recent_checks) > prev_recent_len:
                self._recent_checks.pop()
            self._save_state()

        self._save_state()
        self._emit_info(
            f"[快车道] 发现 {len(tasks_to_run)} 个有待审申请的拼团，立即拉取成员页极速自动核对..."
        )
        try:
            summary = self._run_inspect_fn(tasks_to_run)
        except Exception:
            _rollback_unexecuted()
            raise
        if isinstance(summary, dict) and (
            summary.get("offline")
            or summary.get("risk_blocked")
            or str(summary.get("error_code") or "").strip()
            in ("PROFILE_EMPTY", "ACCOUNT_OFFLINE", "RISK_BLOCKED")
        ):
            _rollback_unexecuted()
            return summary
        if (
            isinstance(summary, dict)
            and not summary.get("offline")
            and not summary.get("risk_blocked")
            and isinstance(summary.get("items"), list)
        ):
            items_by_gid = {
                str(it.get("group_order_id") or "").strip(): it
                for it in summary["items"]
                if isinstance(it, dict)
            }
            adjusted = False
            for task in tasks_to_run:
                gid = str(task["group_order_id"])
                item = items_by_gid.get(gid)
                if item and str(item.get("status") or "").strip() in ("unknown", "unresolved"):
                    cur_st = self._group_state.get(gid)
                    cur_tr = int(cur_st.get("transient_retries") or 0) if cur_st else 0
                    if cur_st and cur_tr < 2:
                        cur_st["attempts"] = max(0, int(cur_st.get("attempts") or 1) - 1)
                        cur_st["transient_retries"] = cur_tr + 1
                        cur_st["next_allowed_ts"] = now + 12.0
                        adjusted = True
            if adjusted:
                self._save_state()
        return summary


def run_daemon_loop(
    *,
    run_once_fn: Callable[[int], Dict[str, Any]],
    cycle_seconds: int = 600,
    max_cycles: int = 0,
    max_consecutive_errors: int = 3,
    stop_event: Optional[threading.Event] = None,
    data_dir: Optional[Path] = None,
    retention_days: int = 7,
    fast_poll_fn: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
    fast_poll_seconds: int = 0,
    fast_only: bool = False,
    log: Optional[logging.Logger] = None,
) -> int:
    """简洁可靠的定时守护循环：支持 10 分钟常规巡检 + 数秒级待审快车道双轨协同，掉线或风控立即停机。"""
    emit_info = log.info if log is not None else print
    emit_warn = log.warning if log is not None else print
    emit_err = log.error if log is not None else print

    evt = stop_event or threading.Event()
    interval = max(1, int(cycle_seconds or 600))
    fast_step = max(0, int(fast_poll_seconds or 0))
    err_limit = max(1, int(max_consecutive_errors or 3))
    consecutive_errors = 0
    cycle = 0

    def _check_fatal_stop(summary: Optional[Dict[str, Any]]) -> Optional[int]:
        if not isinstance(summary, dict):
            return None
        err_code = str(summary.get("error_code") or "").strip()
        if err_code in ("PROFILE_EMPTY", "ACCOUNT_OFFLINE"):
            reason = f"{err_code}: {summary.get('message') or '拼多多账号未登录或已掉线'}"
            _record_daemon_stop_reason(data_dir, summary, reason)
            emit_err(
                "\n" + "!" * 68 + "\n"
                "【账号异常停机告警】检测到拼多多账号未登录或已掉线，定时任务已立即停止！\n"
                f"原因: {summary.get('message')}\n"
                "恢复方法: 请先运行 `python mobile_web/scripts/group_help_pdd_inspector.py --login` 重新扫码登录。\n"
                + "!" * 68
            )
            return 2
        if err_code == "RISK_BLOCKED":
            reason = f"{err_code}: {summary.get('message') or '触发拼多多安全验证/风控拦截'}"
            _record_daemon_stop_reason(data_dir, summary, reason)
            emit_err(
                "\n" + "!" * 68 + "\n"
                "【风控拦截停机告警】检测到拼多多安全验证/风控页，定时任务已立即停止以保护账号！\n"
                f"原因: {summary.get('message')}\n"
                "建议: 请暂停自动巡检，必要时用 `--login` 手动打开浏览器查看账号状态。\n"
                + "!" * 68
            )
            return 3
        if err_code == "PLAYWRIGHT_MISSING":
            emit_err(f"环境缺少 Playwright/Patchright，无法继续: {summary.get('message')}")
            return 1
        return None

    def _run_fast_tick() -> Optional[int]:
        if fast_poll_fn is None:
            return None
        try:
            fast_summary = fast_poll_fn()
        except Exception as exc:
            emit_warn(f"[快车道异常] 本次轻轮询跳过，待下一轮重试: {exc}")
            return None
        return _check_fatal_stop(fast_summary)

    if fast_only and fast_poll_fn is not None:
        wait_sec = max(1, fast_step or 8)
        while not evt.is_set():
            cycle += 1
            fatal_rc = _run_fast_tick()
            if fatal_rc is not None:
                return fatal_rc
            if max_cycles > 0 and cycle >= max_cycles:
                break
            if evt.wait(timeout=wait_sec):
                break
        return 0

    while not evt.is_set():
        cycle += 1
        try:
            summary = run_once_fn(cycle)
        except Exception as exc:
            consecutive_errors += 1
            emit_warn(f"[第 {cycle} 轮异常 ({consecutive_errors}/{err_limit})] 本轮已跳过，不写入云端: {exc}")
            if consecutive_errors >= err_limit:
                emit_err(
                    "\n" + "=" * 68 + "\n"
                    f"【定时任务已自动停止】连续 {consecutive_errors} 轮运行异常，请检查网络、云端接口或数据库配置。\n"
                    + "=" * 68
                )
                return 1
        else:
            consecutive_errors = 0
            fatal_rc = _check_fatal_stop(summary)
            if fatal_rc is not None:
                return fatal_rc

            if data_dir is not None and retention_days > 0:
                pruned = prune_old_artifacts(data_dir, retention_days=retention_days)
                if pruned > 0:
                    emit_info(f"自动清理超过 {retention_days} 天的历史产物 {pruned} 个")

        if max_cycles > 0 and cycle >= max_cycles:
            break

        if fast_poll_fn is None or fast_step <= 0:
            emit_info(f"第 {cycle} 轮结束，{interval} 秒后进入下一轮（按 Ctrl+C 安全退出）")
            if evt.wait(timeout=interval):
                break
        else:
            emit_info(
                f"第 {cycle} 轮结束，{interval} 秒后进入下一轮（期间每 {fast_step} 秒快查待审帮拼申请，按 Ctrl+C 安全退出）"
            )
            next_full_at = time.monotonic() + float(interval)
            while not evt.is_set():
                rem = next_full_at - time.monotonic()
                if rem <= 0:
                    break
                if evt.wait(timeout=min(float(fast_step), rem)):
                    break
                if evt.is_set() or time.monotonic() >= next_full_at:
                    break
                fatal_rc = _run_fast_tick()
                if fatal_rc is not None:
                    return fatal_rc

    return 0


# ==============================================================================
# 五、统一命令行入口
# ==============================================================================
def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    _configure_console_utf8()

    parser = argparse.ArgumentParser(
        description="拼多多多人团云端定时巡检与安全下架维护脚本（默认每 10 分钟运行一轮）"
    )
    parser.add_argument(
        "tokens",
        nargs="*",
        help="可选：手动指定一条或多条口令/链接/19位团单号单次只读测试；不传时默认进入云端定时维护模式",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="仅执行一轮巡检后立即退出（不传时默认每 10 分钟循环运行）",
    )
    parser.add_argument(
        "--every",
        type=int,
        default=int(INSPECTOR_CONFIG["cycle_seconds"]),
        help=f"定时巡检周期秒数（默认 {INSPECTOR_CONFIG['cycle_seconds']} 秒 = 10 分钟）",
    )
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=0,
        help="可选限制最多运行多少轮后退出（默认 0=持续运行）",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="打开可视化浏览器窗口登录拼多多并保存目录（关闭窗口即落盘）",
    )
    parser.add_argument(
        "--url",
        type=str,
        default="",
        help="配合 --login 使用：可选指定打开的初始网址",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="仅检测浏览器目录拼多多登录状态（在线退出码 0，未登录/失效退出码 2）",
    )
    parser.add_argument(
        "-d",
        "--dir",
        "--user-data-dir",
        "--profile-dir",
        dest="profile_dir",
        type=str,
        default="",
        help=f"指定单个拼多多浏览器目录（覆盖默认多账号列表；默认 {DEFAULT_PROFILE_DIR}）",
    )
    parser.add_argument(
        "--profile-dirs",
        dest="profile_dirs",
        type=str,
        default="",
        help="可选：用分号或逗号分隔的多账号浏览器目录列表（默认使用 INSPECTOR_CONFIG['profile_dirs']）",
    )
    parser.add_argument(
        "--account",
        type=int,
        default=None,
        help="可选：按 1-based 序号选择多账号列表中的指定账号（如 --login --account 2 登录第 2 个备用号）",
    )
    parser.add_argument(
        "-o",
        "--data-dir",
        "--output-dir",
        dest="data_dir",
        type=str,
        default=str(INSPECTOR_CONFIG["data_dir"]),
        help=f"截图、JSON 数据与日志存放目录（默认 {DEFAULT_DATA_DIR}）",
    )
    parser.add_argument(
        "--api-base",
        type=str,
        default=str(INSPECTOR_CONFIG["api_base"]),
        help=f"云端服务地址（默认 {DEFAULT_API_BASE}）",
    )
    parser.add_argument(
        "--source",
        choices=("local", "all"),
        default=str(INSPECTOR_CONFIG["source"]),
        help="云端多人团来源：local=仅真实用户上传（默认，含口令/链接/海报），all=含外部采集源",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=int(INSPECTOR_CONFIG["limit"]),
        help="每轮最多拉取并巡检多少条云端多人团（默认 0=全部）",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="巡检或检测时显示浏览器窗口（默认无头静默运行）",
    )
    parser.add_argument(
        "--no-screenshot",
        action="store_true",
        help="跳过保存截图 PNG，仅保存 JSON 数据",
    )
    parser.add_argument(
        "--sync-takedown",
        action="store_true",
        help="显式开启云端自动下架（云端维护模式默认已开启，手动传口令时需加此参数才写云端库）",
    )
    parser.add_argument(
        "--no-takedown",
        action="store_true",
        help="禁用云端自动下架，仅本地保存截图与 JSON 数据",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：只读对比云端将被下架的记录，不实际写入修改",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略低频保号冷却与夜间静默策略，强制立即巡检本轮全部云端活跃团",
    )
    parser.add_argument(
        "--no-auto-verify",
        action="store_true",
        help="关闭顺手并行自动核对帮拼领卡申请，仅做状态巡检与下架同步",
    )
    parser.add_argument(
        "--fast-poll",
        type=int,
        default=int(INSPECTOR_CONFIG["fast_claim_poll_seconds"]),
        help=f"待审申请快车道轻轮询间隔秒数（默认 {INSPECTOR_CONFIG['fast_claim_poll_seconds']} 秒；设为 0 关闭）",
    )
    parser.add_argument(
        "--no-fast-poll",
        action="store_true",
        help="关闭待审申请快车道（仅保留 10 分钟常规全量巡检）",
    )
    parser.add_argument(
        "--fast-only",
        action="store_true",
        help="仅运行极速待审快车道（只盯有待核对领卡申请的拼团，不跑全量下架巡检）",
    )
    parser.add_argument(
        "--config-file",
        type=str,
        default="",
        help=f"可选指定包含云端 MongoDB 配置的 JSON 文件（默认 {DEFAULT_CONFIG_FILE}）",
    )
    parser.add_argument(
        "--cloud-mongo-uri",
        type=str,
        default="",
        help="可选直接覆盖云端 MongoDB URI（优先级高于 --config-file）",
    )
    parser.add_argument(
        "--clean-cache",
        action="store_true",
        help="配合 --login 使用：启动前清理冗余缓存（严格保留登录凭证）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=float(INSPECTOR_CONFIG["interval_sec"]),
        help="单轮内相邻口令之间的等待秒数（默认 2.5）",
    )
    parser.add_argument(
        "--channel",
        type=str,
        default=str(INSPECTOR_CONFIG["channel"]),
        help="浏览器内核渠道：chrome（默认）或 chromium",
    )
    parser.add_argument(
        "--no-alert",
        action="store_true",
        help="禁用账号掉线/风控时的 Windows 桌面弹窗提醒",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="立即弹出一条测试桌面提醒框（验证弹窗效果后自动退出）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="在标准输出打印结构化 JSON 摘要",
    )
    args = parser.parse_args(argv)

    all_profiles = resolve_profile_dirs(args.profile_dir, args.profile_dirs)
    data_dir = Path(args.data_dir).expanduser().resolve()
    log = setup_logger(
        None if (args.check or args.login) else (data_dir / "inspector.log"),
        stream=sys.stderr if args.json else sys.stdout,
    )
    target_profile = all_profiles[0]

    try:
        if args.test_alert:
            ok_pop = launch_desktop_alert(
                "拼多多巡检账号提醒（测试）",
                "这是一条测试提醒弹窗：实际有拼多多账号掉线或触发风控时，会弹出类似窗口并停留在桌面/任务栏，直到你点击「确定」或「×」关闭，且绝不阻塞备用账号继续巡检。",
                urgent=False,
                log=log,
            )
            if args.json:
                print(json.dumps({"ok": ok_pop}, ensure_ascii=False))
            else:
                log.info("已弹出测试桌面提醒窗口" if ok_pop else "当前环境未弹出桌面提醒窗口")
            return 0 if ok_pop else 1

        if args.account is not None:
            acct_no, selected_profile = select_profile_by_account(all_profiles, args.account)
            target_profiles = [selected_profile]
        else:
            acct_no = 1
            target_profiles = list(all_profiles)
        target_profile = target_profiles[0]
        if args.check:
            prev_state = load_account_pool_state(data_dir)
            prev_profiles = prev_state.get("profiles") if isinstance(prev_state.get("profiles"), dict) else {}

            def _enrich_check_row(prof: Path, res: Dict[str, Any]) -> Dict[str, Any]:
                prev_info = prev_profiles.get(_norm_profile_key(prof))
                prev_uid = str(prev_info.get("user_id") or "").strip() if isinstance(prev_info, dict) else ""
                eff_uid = str(res.get("user_id") or "").strip() or prev_uid
                eff_nick = str(res.get("nickname") or "").strip() or _resolve_cached_nickname(prev_info, str(res.get("user_id") or ""))
                if res.get("online"):
                    prev_status = str(prev_info.get("status") or "").strip() if isinstance(prev_info, dict) else ""
                    prev_cd = float(prev_info.get("cooldown_until") or 0) if isinstance(prev_info, dict) else 0.0
                    if not (prev_status == "risk_blocked" and prev_cd > time.time()):
                        update_account_pool_state(
                            data_dir,
                            prof,
                            status="ok",
                            user_id=str(res.get("user_id") or ""),
                            nickname=eff_nick,
                            cooldown_sec=0.0,
                        )
                enriched = dict(res)
                enriched["nickname"] = eff_nick
                if not enriched.get("user_id") and prev_uid:
                    enriched["last_known_user_id"] = prev_uid
                enriched["display_tag"] = format_account_display_tag(
                    nickname=eff_nick,
                    user_id=eff_uid,
                    profile_dir=prof,
                )
                return enriched

            if len(target_profiles) == 1:
                res = _enrich_check_row(
                    target_profile,
                    check_pdd_login_status(
                        target_profile,
                        headless=not bool(args.headed),
                        channel=args.channel,
                    ),
                )
                if args.json:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                else:
                    log.info(
                        f"登录态检测: {'在线' if res['online'] else '离线'} | "
                        f"账号={res['display_tag']} | {res['message']} | 目录={res['profile_dir']}"
                    )
                return 0 if res["online"] else 2

            account_reports: List[Dict[str, Any]] = []
            online_count = 0
            for idx, prof in enumerate(target_profiles, start=1):
                res = _enrich_check_row(
                    prof,
                    check_pdd_login_status(
                        prof,
                        headless=not bool(args.headed),
                        channel=args.channel,
                    ),
                )
                res_row = {"account": idx, **res}
                account_reports.append(res_row)
                if res.get("online"):
                    online_count += 1
                if not args.json:
                    log.info(
                        f"账号#{idx} ({res['display_tag']}) 登录态检测: {'在线' if res['online'] else '离线'} | "
                        f"{res['message']} | 目录={res['profile_dir']}"
                    )
            multi_res = {
                "ok": online_count > 0,
                "online": online_count > 0,
                "online_count": online_count,
                "total": len(target_profiles),
                "accounts": account_reports,
            }
            if args.json:
                print(json.dumps(multi_res, ensure_ascii=False, indent=2))
            else:
                log.info(f"多账号池总览: 在线 {online_count}/{len(target_profiles)} 个")
            return 0 if online_count > 0 else 2

        if args.login:
            login_no, login_profile = select_profile_by_account(all_profiles, args.account)
            if len(all_profiles) > 1 and not str(args.profile_dir or "").strip():
                log.info(f"准备登录账号 #{login_no}/{len(all_profiles)} | 目录={login_profile}")
            res = open_pdd_login_browser(
                login_profile,
                start_url=args.url,
                channel=args.channel,
                window_width=int(INSPECTOR_CONFIG["window_width"]),
                window_height=int(INSPECTOR_CONFIG["window_height"]),
                clean_cache=bool(args.clean_cache),
                log=log,
            )
            if res.get("logged_in"):
                uid = str(res.get("user_id") or "").strip()
                nick = str(res.get("nickname") or "").strip()
                prev_state = load_account_pool_state(data_dir)
                login_key = _norm_profile_key(login_profile)
                if uid:
                    for other_key, other_info in (prev_state.get("profiles") or {}).items():
                        if (
                            other_key != login_key
                            and isinstance(other_info, dict)
                            and str(other_info.get("user_id") or "").strip() == uid
                        ):
                            dup_tag = format_account_display_tag(
                                nickname=nick or str(other_info.get("nickname") or ""),
                                user_id=uid,
                            )
                            log.warning(
                                f"注意：账号 #{login_no} 登录的拼多多账号 ({dup_tag}) 与另一个备用目录相同，"
                                "建议改用不同的拼多多账号，才能避免两个目录同时失效。"
                            )
                            break
                update_account_pool_state(
                    data_dir,
                    login_profile,
                    status="ok",
                    user_id=uid,
                    nickname=nick,
                    cooldown_sec=0.0,
                )
            if args.json:
                print(json.dumps({"account": login_no, **res}, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

        save_shot = bool(INSPECTOR_CONFIG["save_screenshot"] and not args.no_screenshot)
        eff_auto_verify = (not bool(args.no_auto_verify)) and bool(
            INSPECTOR_CONFIG.get("auto_verify_claims", True)
        )
        eff_desktop_alert = (not bool(args.no_alert)) and bool(
            INSPECTOR_CONFIG.get("desktop_alert", True)
        )

        if args.tokens:
            tasks: List[Dict[str, Any]] = []
            seen: set[str] = set()
            for raw_tok in args.tokens:
                clean_tok = str(raw_tok or "").strip()
                if not clean_tok:
                    continue
                if _GROUP_ID_RE.fullmatch(clean_tok):
                    db_id = clean_tok
                    code = ""
                    entry_type = "link"
                    inspect_mode = "direct_gid"
                    share_text = ""
                else:
                    url_gid = extract_group_order_id_from_url(clean_tok)
                    if url_gid:
                        db_id = url_gid
                        code = ""
                        entry_type = "link"
                        inspect_mode = "direct_gid"
                        share_text = clean_tok
                    else:
                        code = extract_share_code(clean_tok)
                        db_id = derive_db_group_id(code, clean_tok)
                        entry_type = "token"
                        inspect_mode = "token"
                        share_text = clean_tok
                if db_id in seen:
                    continue
                seen.add(db_id)
                tasks.append({
                    "group_order_id": db_id,
                    "entry_type": entry_type,
                    "inspect_mode": inspect_mode,
                    "share_code": code,
                    "share_text": share_text,
                    "cloud_meta": {"group_order_id": db_id, "entry_type": entry_type, "source": "cli"},
                })
            log.info(
                f"启动手动拼团巡检 | 数量={len(tasks)} | "
                + (
                    f"账号池={len(target_profiles)}个"
                    if len(target_profiles) > 1
                    else f"目录={target_profile}"
                )
            )
            summary = run_inspection(
                tasks,
                profile_dir=target_profile,
                profile_dirs=target_profiles if len(target_profiles) > 1 else None,
                data_dir=data_dir,
                headless=not bool(args.headed),
                channel=args.channel,
                save_screenshot=save_shot,
                interval_sec=float(args.interval),
                sync_takedown=bool(args.sync_takedown and not args.no_takedown),
                dry_run_takedown=bool(args.dry_run),
                auto_verify_claims=eff_auto_verify,
                notify_on_account_issue=eff_desktop_alert,
                config_file=args.config_file or None,
                cloud_mongo_uri=args.cloud_mongo_uri,
                log=log,
            )
            if args.json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            err_code = str(summary.get("error_code") or "")
            if err_code in ("PROFILE_EMPTY", "ACCOUNT_OFFLINE"):
                return 2
            if err_code == "RISK_BLOCKED":
                return 3
            return 0 if summary.get("ok") else 1

        eff_sync_takedown = (not bool(args.no_takedown)) and (
            bool(INSPECTOR_CONFIG.get("sync_takedown")) or bool(args.sync_takedown) or bool(args.dry_run)
        )

        def _run_cloud_round(cycle_num: int = 1) -> Dict[str, Any]:
            cloud_tasks, pull_stats = fetch_cloud_active_tokens(
                api_base=args.api_base,
                source=args.source,
                limit=args.limit,
            )
            log.info(
                f"[第 {cycle_num} 轮] 云端拉取完成 | 扫描={pull_stats['scanned']} | "
                f"命中真实用户未下架拼团={len(cloud_tasks)} "
                f"(口令 {pull_stats.get('matched_token', 0)} / 链接海报 {pull_stats.get('matched_direct', 0)}, source={args.source})"
            )
            due_tasks, skipped_tasks = filter_due_cloud_tasks(
                cloud_tasks,
                data_dir=data_dir,
                force=bool(args.force),
            )
            reason_counts: Dict[str, int] = {}
            for sk in skipped_tasks:
                r = str(sk.get("reason") or "skipped")
                reason_counts[r] = reason_counts.get(r, 0) + 1
            reason_summary = ", ".join(f"{k}:{v}" for k, v in sorted(reason_counts.items()))

            if cloud_tasks and not due_tasks:
                msg = (
                    f"本轮 {len(cloud_tasks)} 条活跃团均未到复查时机 ({reason_summary})，"
                    "已跳过启动浏览器（0 次请求拼多多）"
                )
                log.info(f"[第 {cycle_num} 轮] {msg}")
                return {
                    "ok": True,
                    "error_code": "",
                    "message": msg,
                    "profile_dir": str(target_profile),
                    "data_dir": str(data_dir),
                    "summary_file": "",
                    "pull_stats": dict(pull_stats or {}),
                    "total": 0,
                    "resolved": 0,
                    "active": 0,
                    "full": 0,
                    "expired": 0,
                    "unresolved": 0,
                    "skipped_idle": len(skipped_tasks),
                    "skipped_reasons": reason_counts,
                    "offline": False,
                    "risk_blocked": False,
                    "generated_at": _now_iso(),
                    "items": [],
                }
            if skipped_tasks:
                due_reasons = ", ".join(
                    str(t.get("due_reason") or "due") for t in due_tasks[:6]
                )
                log.info(
                    f"[第 {cycle_num} 轮] 事件驱动过滤: 需巡检 {len(due_tasks)} 条 [{due_reasons}] | "
                    f"保号跳过 {len(skipped_tasks)} 条 ({reason_summary})"
                )

            return run_inspection(
                due_tasks,
                profile_dir=target_profile,
                profile_dirs=target_profiles if len(target_profiles) > 1 else None,
                data_dir=data_dir,
                headless=not bool(args.headed),
                channel=args.channel,
                save_screenshot=save_shot,
                interval_sec=float(args.interval),
                pull_stats=pull_stats,
                sync_takedown=eff_sync_takedown,
                dry_run_takedown=bool(args.dry_run),
                auto_verify_claims=eff_auto_verify,
                notify_on_account_issue=eff_desktop_alert,
                config_file=args.config_file or None,
                cloud_mongo_uri=args.cloud_mongo_uri,
                log=log,
            )

        def _run_fast_claim_round(fast_tasks: List[Dict[str, Any]]) -> Dict[str, Any]:
            return run_inspection(
                fast_tasks,
                profile_dir=target_profile,
                profile_dirs=target_profiles if len(target_profiles) > 1 else None,
                data_dir=data_dir,
                headless=not bool(args.headed),
                channel=args.channel,
                save_screenshot=False,
                write_summary=False,
                interval_sec=min(1.5, float(args.interval)),
                sync_takedown=True,
                dry_run_takedown=bool(args.dry_run),
                auto_verify_claims=True,
                notify_on_account_issue=eff_desktop_alert,
                config_file=args.config_file or None,
                cloud_mongo_uri=args.cloud_mongo_uri,
                log=log,
            )

        eff_fast_poll = (
            max(0, int(args.fast_poll))
            if (eff_auto_verify and not bool(args.no_fast_poll))
            else 0
        )
        fast_verifier = (
            FastClaimAutoVerifier(
                run_inspect_fn=_run_fast_claim_round,
                config_file=args.config_file or None,
                cloud_mongo_uri=args.cloud_mongo_uri,
                max_per_hour=int(INSPECTOR_CONFIG["fast_claim_max_per_hour"]),
                retry_delays=tuple(INSPECTOR_CONFIG["fast_claim_retry_delays"]),
                state_file=data_dir / "fast_verify_state.json",
                dry_run=bool(args.dry_run),
                log=log,
            )
            if eff_fast_poll > 0
            else None
        )

        if args.once:
            if args.fast_only:
                if fast_verifier is None:
                    return 0
                fast_res = fast_verifier.poll_once()
                if fast_res is None:
                    if args.json:
                        print(json.dumps({"ok": True, "total": 0, "resolved": 0, "items": []}, ensure_ascii=False, indent=2))
                    return 0
                summary = fast_res
            else:
                summary = _run_cloud_round(1)
            if args.json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            err_code = str(summary.get("error_code") or "")
            if err_code in ("PROFILE_EMPTY", "ACCOUNT_OFFLINE"):
                return 2
            if err_code == "RISK_BLOCKED":
                return 3
            return 0 if summary.get("ok") else 1

        cycle_sec = max(10, int(args.every))
        mode_tag = (
            "仅待审极速快车道"
            if args.fast_only
            else (
                "演练(dry-run)"
                if args.dry_run
                else ("仅采集不下架" if not eff_sync_takedown else "自动核验并安全下架")
            )
        )
        fast_tag = f" + 待审快车道({eff_fast_poll}s)" if (fast_verifier is not None and not args.fast_only) else ""
        pool_desc = (
            f"账号池={len(target_profiles)}个 ({', '.join(p.name for p in target_profiles)})"
            if len(target_profiles) > 1
            else f"目录={target_profile}"
        )
        log.info(
            f"启动拼多多多人团定时维护守护 | 周期=每 {eff_fast_poll if args.fast_only else cycle_sec} 秒 | "
            f"模式={mode_tag}{fast_tag} | {pool_desc} | 数据={data_dir}"
        )
        stop_event = threading.Event()
        _install_shutdown_signals(stop_event, log)
        return run_daemon_loop(
            run_once_fn=_run_cloud_round,
            cycle_seconds=cycle_sec,
            max_cycles=max(0, int(args.max_cycles)),
            max_consecutive_errors=int(INSPECTOR_CONFIG["max_consecutive_errors"]),
            stop_event=stop_event,
            data_dir=data_dir,
            retention_days=int(INSPECTOR_CONFIG["retention_days"]),
            fast_poll_fn=fast_verifier.poll_once if fast_verifier is not None else None,
            fast_poll_seconds=eff_fast_poll,
            fast_only=bool(args.fast_only),
            log=log,
        )
    except Exception as exc:
        err = {
            "ok": False,
            "profile_dir": str(target_profile),
            "error_code": type(exc).__name__,
            "message": str(exc),
        }
        if args.json:
            print(json.dumps(err, ensure_ascii=False, indent=2))
        else:
            log.error(f"执行失败: {exc}")
        return 1


if __name__ == "__main__":
    if len(sys.argv) <= 1:
        raise SystemExit(main(["--login", "--account", "1", "--url", PDD_LOGIN_URL]))
    raise SystemExit(main())
