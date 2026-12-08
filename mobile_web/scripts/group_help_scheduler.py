# -*- coding: utf-8 -*-
"""
拼多多多人团互助独立多任务定时调度器 (`group_help_scheduler.py`)。
================================================================================
- 零业务耦合 + 严格故障域隔离：
  1. 本调度器绝不 import `group_help_pdd_inspector`、`group_help_wechat_publisher` 或 `group_help_shanzhuli_publisher`；
     每轮任务都在独立 OS 子进程中运行 `--once` / 单轮命令，彼此状态文件、浏览器目录、
     日志目录完全隔离，唯一衔接媒介是云端数据库。
  2. 每个任务可独立配置执行周期（默认：极速自动审核 8 秒、拼多多核验更新 10 分钟、拉我拼团发布 20 分钟、闪助力发布 20 分钟）。
  3. 两套互斥组严格避免本地资源争抢，且跨组完全独立、互不连累：
     - `mutex_group="pdd_browser"`：「极速自动审核」与「拼多多核验更新」串行复用浏览器目录，拼多多掉线(2)/风控(3) 仅暂停拼多多侧任务；
     - `mutex_group="wechat_ui"`：「拉我拉我拼团」与「闪助力」串行占用桌面焦点/鼠标/剪贴板，绝不并行抢焦点；
       且一方报错、超时或窗口未开(退出码 3/4)，绝不暂停另一方小程序或拼多多侧任务。
- 常用命令：
    python mobile_web/scripts/group_help_scheduler.py
    python mobile_web/scripts/group_help_scheduler.py --verify-every 5 --inspect-min 10 --publish-min 20 --shanzhuli-min 20
    python mobile_web/scripts/group_help_scheduler.py --once --dry-run
    python mobile_web/scripts/group_help_scheduler.py --status
================================================================================
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Generator, List, Optional, Sequence

if os.name == "nt":
    import msvcrt
else:
    import fcntl

# ==============================================================================
# 路径与默认配置区（均可在不改代码的情况下通过 CLI 参数覆盖）
# ==============================================================================
SCRIPTS_DIR = Path(__file__).resolve().parent
MOBILE_WEB_DIR = SCRIPTS_DIR.parent
REPO_ROOT = MOBILE_WEB_DIR.parent
INSPECTOR_SCRIPT = SCRIPTS_DIR / "group_help_pdd_inspector.py"
PUBLISHER_SCRIPT = SCRIPTS_DIR / "group_help_wechat_publisher.py"
SHANZHULI_SCRIPT = SCRIPTS_DIR / "group_help_shanzhuli_publisher.py"
PEIQI_SCRIPT = SCRIPTS_DIR / "group_help_peiqi_publisher.py"
POSTER_SCRIPT = SCRIPTS_DIR / "group_help_poster_generator.py"
DEFAULT_DATA_DIR = MOBILE_WEB_DIR / "runtime" / "group_help_pdd"
DEFAULT_DATA_DIR = MOBILE_WEB_DIR / "runtime" / "group_help_scheduler"

SCHEDULER_CONFIG: Dict[str, Any] = {
    "verify_interval_sec": 8,          # 极速自动审核待审申请周期（默认 8 秒，有单才启动浏览器）
    "inspector_interval_sec": 60,      # 拼多多核验更新周期（默认 1 分钟，无新团 0 请求拼多多）
    "poster_interval_sec": 30,         # 本地海报补齐周期（默认 30 秒，无新团纯扫本地 0 消耗）
    "publisher_interval_sec": 120,     # 微信「拉我拉我拼团」自动发布周期（默认 2 分钟，无新团不抢焦点）
    "shanzhuli_interval_sec": 120,     # 微信「闪助力」自动发布周期（默认 2 分钟，无新团不抢焦点）
    "peiqi_interval_sec": 60,          # 佩奇拼团（网页端 HTTP）自动发布周期（默认 1 分钟，免焦点独立并行）
    "poster_start_delay_sec": 10,      # 启动后海报补齐首次延后秒数（等巡检先拉一轮 records）
    "publisher_start_delay_sec": 15,   # 启动后「拉我拉我拼团」首次延后秒数（先让巡检下架已满团）
    "shanzhuli_start_delay_sec": 15,   # 启动后「闪助力」首次延后秒数（与拉我拼团同属 wechat_ui 互斥组，自动串行）
    "peiqi_start_delay_sec": 15,       # 启动后「佩奇拼团」首次延后秒数（免桌面焦点，独立并行）
    "verify_timeout_sec": 120,         # 极速自动审核单轮超时上限（秒）
    "inspector_timeout_sec": 240,      # 拼多多核验单轮超时上限（秒）
    "poster_timeout_sec": 180,         # 本地海报补齐单轮超时上限（秒）
    "publisher_timeout_sec": 300,      # 微信「拉我拉我拼团」单轮超时上限（秒）
    "shanzhuli_timeout_sec": 300,      # 微信「闪助力」单轮超时上限（秒）
    "peiqi_timeout_sec": 180,          # 佩奇拼团单轮超时上限（秒）
    "max_consecutive_errors": 3,       # 单任务连续意外异常达 N 次仅暂停该任务
    "enable_verify": True,
    "enable_inspector": True,
    "enable_poster": True,
    "enable_publisher": True,
    "enable_shanzhuli": True,
    "enable_peiqi": True,
    "data_dir": str(DEFAULT_DATA_DIR),
}


def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _now_iso(epoch_ts: Optional[float] = None) -> str:
    ts = time.time() if epoch_ts is None else float(epoch_ts)
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _fmt_local(epoch_ts: float) -> str:
    if epoch_ts <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch_ts))


def setup_logger(
    log_path: Optional[Path] = None,
    *,
    stream: Any = None,
) -> logging.Logger:
    """配置有界轮转调度日志（2MB x 3），不污染 root logger。"""
    log = logging.getLogger("group_help_scheduler")
    log.setLevel(logging.INFO)
    log.propagate = False

    for old in list(log.handlers):
        log.removeHandler(old)
        try:
            old.close()
        except Exception:
            pass

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(stream if stream is not None else sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)

    if log_path is not None:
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


def atomic_write_json(path: Path | str, data: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


@contextmanager
def acquire_scheduler_lock(data_dir: Path | str) -> Generator[bool, None, None]:
    """调度器单实例非阻塞文件锁，防止误开两个调度器重复拉起子任务。"""
    root = Path(data_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / "scheduler.lock"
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


# ==============================================================================
# 任务定义与故障隔离调度器
# ==============================================================================
@dataclass
class TaskSpec:
    """单个被调度子任务的声明（纯命令边界，不共享 Python 进程内存）。"""

    name: str
    label: str
    command: List[str]
    interval_sec: int
    start_delay_sec: int = 0
    timeout_sec: int = 240
    max_consecutive_errors: int = 3
    mutex_group: str = ""
    quiet_when_idle: bool = False
    fatal_exit_codes: Dict[int, str] = field(default_factory=dict)
    soft_skip_exit_codes: Dict[int, str] = field(default_factory=dict)
    cwd: str = str(REPO_ROOT)


@dataclass
class TaskRuntime:
    """单个子任务的运行态隔离槽。"""

    spec: TaskSpec
    next_run_mono: float
    next_run_epoch: float
    proc: Any = None
    log_fp: Any = None
    log_file: Optional[Path] = None
    started_mono: float = 0.0
    run_count: int = 0
    consecutive_errors: int = 0
    last_exit_code: Optional[int] = None
    last_duration_sec: float = 0.0
    last_summary: str = ""
    last_finished_at: str = ""
    paused: bool = False
    paused_reason: str = ""


def build_default_tasks(
    *,
    enable_verify: bool = True,
    enable_inspector: bool = True,
    enable_poster: bool = True,
    enable_publisher: bool = True,
    enable_shanzhuli: bool = True,
    enable_peiqi: bool = True,
    verify_interval_sec: int = 8,
    inspector_interval_sec: int = 60,
    poster_interval_sec: int = 30,
    publisher_interval_sec: int = 120,
    shanzhuli_interval_sec: int = 120,
    peiqi_interval_sec: int = 60,
    poster_start_delay_sec: int = 10,
    publisher_start_delay_sec: int = 15,
    shanzhuli_start_delay_sec: int = 15,
    peiqi_start_delay_sec: int = 15,
    verify_timeout_sec: int = 120,
    inspector_timeout_sec: int = 240,
    poster_timeout_sec: int = 180,
    publisher_timeout_sec: int = 300,
    shanzhuli_timeout_sec: int = 300,
    peiqi_timeout_sec: int = 180,
    max_consecutive_errors: int = 3,
    dry_run: bool = False,
    inspector_python: str = "",
    publisher_python: str = "",
    shanzhuli_python: str = "",
    peiqi_python: str = "",
) -> List[TaskSpec]:
    """构建互不耦合的独立子任务规格：审卡 + 巡检 + 海报 + 拉我拼团 + 闪助力 + 佩奇拼团。"""
    tasks: List[TaskSpec] = []
    insp_py = str(inspector_python or sys.executable).strip()
    pub_py = str(publisher_python or sys.executable).strip()
    szl_py = str(shanzhuli_python or publisher_python or sys.executable).strip()
    pq_py = str(peiqi_python or publisher_python or sys.executable).strip()
    pdd_fatal_codes = {
        2: "拼多多账号未登录或已掉线，请先运行 `group_help_pdd_inspector.py --login` 重新扫码",
        3: "触发拼多多安全验证或风控拦截，已立即暂停拼多多侧任务以保护账号",
    }

    if enable_verify:
        ver_cmd = [insp_py, str(INSPECTOR_SCRIPT), "--fast-only", "--once"]
        if dry_run:
            ver_cmd.append("--dry-run")
        tasks.append(
            TaskSpec(
                name="claim_auto_verify",
                label="极速自动审核",
                command=ver_cmd,
                interval_sec=max(3, int(verify_interval_sec)),
                start_delay_sec=0,
                timeout_sec=max(15, int(verify_timeout_sec)),
                max_consecutive_errors=max(1, int(max_consecutive_errors)),
                mutex_group="pdd_browser",
                quiet_when_idle=True,
                fatal_exit_codes=dict(pdd_fatal_codes),
                soft_skip_exit_codes={},
            )
        )

    if enable_inspector:
        insp_cmd = [insp_py, str(INSPECTOR_SCRIPT), "--once"]
        if dry_run:
            insp_cmd.append("--dry-run")
        tasks.append(
            TaskSpec(
                name="pdd_inspector",
                label="拼多多核验更新",
                command=insp_cmd,
                interval_sec=max(10, int(inspector_interval_sec)),
                start_delay_sec=0,
                timeout_sec=max(15, int(inspector_timeout_sec)),
                max_consecutive_errors=max(1, int(max_consecutive_errors)),
                mutex_group="pdd_browser",
                fatal_exit_codes=dict(pdd_fatal_codes),
                soft_skip_exit_codes={},
            )
        )

    if enable_poster:
        poster_cmd = [insp_py, str(POSTER_SCRIPT)]
        if dry_run:
            poster_cmd.append("--dry-run")
        tasks.append(
            TaskSpec(
                name="poster_generator",
                label="本地海报补齐",
                command=poster_cmd,
                interval_sec=max(10, int(poster_interval_sec)),
                start_delay_sec=max(0, int(poster_start_delay_sec)),
                timeout_sec=max(15, int(poster_timeout_sec)),
                max_consecutive_errors=max(1, int(max_consecutive_errors)),
                mutex_group="",
                fatal_exit_codes={},
                soft_skip_exit_codes={},
            )
        )

    if enable_publisher:
        pub_cmd = [pub_py, str(PUBLISHER_SCRIPT)]
        if dry_run:
            pub_cmd.append("--dry-run")
        tasks.append(
            TaskSpec(
                name="wechat_publisher",
                label="微信自动发布(拉我拼团)",
                command=pub_cmd,
                interval_sec=max(10, int(publisher_interval_sec)),
                start_delay_sec=max(0, int(publisher_start_delay_sec)),
                timeout_sec=max(15, int(publisher_timeout_sec)),
                max_consecutive_errors=max(1, int(max_consecutive_errors)),
                mutex_group="wechat_ui",
                fatal_exit_codes={},
                soft_skip_exit_codes={
                    3: "微信/小程序窗口暂不可用（可能未打开或已锁屏），跳过本轮，下周期自动重试",
                    4: "已有另一个微信发布进程正在运行，跳过本轮避免抢占窗口",
                },
            )
        )

    if enable_shanzhuli:
        szl_cmd = [szl_py, str(SHANZHULI_SCRIPT)]
        if dry_run:
            szl_cmd.append("--dry-run")
        tasks.append(
            TaskSpec(
                name="shanzhuli_publisher",
                label="微信自动发布(闪助力)",
                command=szl_cmd,
                interval_sec=max(10, int(shanzhuli_interval_sec)),
                start_delay_sec=max(0, int(shanzhuli_start_delay_sec)),
                timeout_sec=max(15, int(shanzhuli_timeout_sec)),
                max_consecutive_errors=max(1, int(max_consecutive_errors)),
                mutex_group="wechat_ui",
                fatal_exit_codes={},
                soft_skip_exit_codes={
                    3: "「闪助力」小程序窗口暂不可用（可能未打开或已锁屏），跳过本轮，下周期自动重试",
                    4: "已有另一个闪助力发布进程正在运行，跳过本轮避免抢占窗口",
                },
            )
        )

    if enable_peiqi:
        pq_cmd = [pq_py, str(PEIQI_SCRIPT)]
        if dry_run:
            pq_cmd.append("--dry-run")
        tasks.append(
            TaskSpec(
                name="peiqi_publisher",
                label="佩奇拼团自动发布",
                command=pq_cmd,
                interval_sec=max(10, int(peiqi_interval_sec)),
                start_delay_sec=max(0, int(peiqi_start_delay_sec)),
                timeout_sec=max(15, int(peiqi_timeout_sec)),
                max_consecutive_errors=max(1, int(max_consecutive_errors)),
                mutex_group="",
                fatal_exit_codes={},
                soft_skip_exit_codes={
                    3: "佩奇拼团触发今日上限或限频，跳过本轮，下周期自动重试",
                },
            )
        )

    return tasks


def _read_log_tail(log_file: Optional[Path], max_lines: int = 4) -> List[str]:
    if log_file is None or not log_file.is_file():
        return []
    try:
        raw = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return lines[-max_lines:] if lines else []


def _default_popen_factory(
    cmd: Sequence[str],
    *,
    cwd: str,
    stdout: Any,
    stderr: Any,
    env: Dict[str, str],
) -> Any:
    return subprocess.Popen(
        list(cmd),
        cwd=cwd,
        stdout=stdout,
        stderr=stderr,
        env=env,
    )


class IsolatedTaskScheduler:
    """单线程非阻塞子进程调度器：各自计时、各自写日志、严格按故障域隔离。"""

    def __init__(
        self,
        tasks: Sequence[TaskSpec],
        *,
        data_dir: Path | str = DEFAULT_DATA_DIR,
        once: bool = False,
        poll_interval_sec: float = 0.5,
        shutdown_grace_sec: float = 10.0,
        popen_factory: Optional[Callable[..., Any]] = None,
        clock_fn: Optional[Callable[[], float]] = None,
        wall_fn: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.status_path = self.data_dir / "status.json"
        self.once = bool(once)
        self.poll_interval_sec = max(0.01, float(poll_interval_sec))
        self.shutdown_grace_sec = max(0.2, float(shutdown_grace_sec))
        self._popen = popen_factory or _default_popen_factory
        self._clock = clock_fn or time.monotonic
        self._wall = wall_fn or time.time
        self._sleep = sleep_fn or time.sleep
        self._log = log

        now_mono = self._clock()
        now_wall = self._wall()
        self._last_status_write_mono = now_mono
        self.runtimes: List[TaskRuntime] = []
        for spec in tasks:
            delay = 0 if self.once else max(0, int(spec.start_delay_sec))
            self.runtimes.append(
                TaskRuntime(
                    spec=spec,
                    next_run_mono=now_mono + delay,
                    next_run_epoch=now_wall + delay,
                )
            )

    def _emit(self, level: str, msg: str) -> None:
        if self._log is not None:
            getattr(self._log, level)(msg)
        else:
            print(f"[{level.upper()}] {msg}", flush=True)

    def _close_log_handle(self, rt: TaskRuntime) -> None:
        if rt.log_fp is not None:
            try:
                rt.log_fp.close()
            except Exception:
                pass
            rt.log_fp = None

    def _write_status(self, state_label: str = "running") -> None:
        now_wall = self._wall()
        payload = {
            "scheduler_state": state_label,
            "once": self.once,
            "updated_at": _now_iso(now_wall),
            "updated_at_local": _fmt_local(now_wall),
            "tasks": {
                rt.spec.name: {
                    "label": rt.spec.label,
                    "mutex_group": rt.spec.mutex_group,
                    "interval_sec": rt.spec.interval_sec,
                    "running": rt.proc is not None,
                    "paused": rt.paused,
                    "paused_reason": rt.paused_reason,
                    "run_count": rt.run_count,
                    "consecutive_errors": rt.consecutive_errors,
                    "last_exit_code": rt.last_exit_code,
                    "last_duration_sec": rt.last_duration_sec,
                    "last_summary": rt.last_summary,
                    "last_finished_at": rt.last_finished_at,
                    "next_run_local": "" if (rt.paused or self.once) else _fmt_local(rt.next_run_epoch),
                    "log_file": str(rt.log_file) if rt.log_file is not None else "",
                }
                for rt in self.runtimes
            },
        }
        atomic_write_json(self.status_path, payload)
        self._last_status_write_mono = self._clock()

    def _handle_unexpected_failure(self, rt: TaskRuntime, summary_msg: str, exit_code: Optional[int]) -> None:
        now_mono = self._clock()
        now_wall = self._wall()
        rt.consecutive_errors += 1
        rt.last_exit_code = exit_code
        rt.last_summary = summary_msg
        rt.last_finished_at = _fmt_local(now_wall)

        if rt.consecutive_errors >= rt.spec.max_consecutive_errors:
            rt.paused = True
            rt.paused_reason = f"连续异常 {rt.consecutive_errors} 次: {summary_msg}"
            self._emit(
                "error",
                "\n"
                + "!" * 68
                + f"\n【单任务异常暂停】[{rt.spec.label}] 连续 {rt.consecutive_errors} 次异常，已仅暂停该任务（其它任务不受影响继续运行）！\n"
                + f"原因: {summary_msg}\n"
                + (f"日志: {rt.log_file}\n" if rt.log_file else "")
                + "!" * 68,
            )
        else:
            rt.next_run_mono = now_mono + rt.spec.interval_sec
            rt.next_run_epoch = now_wall + rt.spec.interval_sec
            self._emit(
                "warning",
                f"[{rt.spec.label}] 本轮异常 ({rt.consecutive_errors}/{rt.spec.max_consecutive_errors})，"
                f"{rt.spec.interval_sec}s 后重试 | {summary_msg}",
            )

    def _start_due_tasks(self) -> bool:
        changed = False
        now_mono = self._clock()
        now_wall = self._wall()

        for rt in self.runtimes:
            if rt.paused or rt.proc is not None:
                continue
            if self.once and rt.run_count > 0:
                continue
            if now_mono < rt.next_run_mono:
                continue
            if rt.spec.mutex_group and any(
                other is not rt
                and other.proc is not None
                and other.spec.mutex_group == rt.spec.mutex_group
                for other in self.runtimes
            ):
                continue

            self.data_dir.mkdir(parents=True, exist_ok=True)
            log_file = self.data_dir / f"last_{rt.spec.name}.log"
            rt.log_file = log_file
            log_fp = None
            try:
                log_fp = log_file.open("wb")
                env = dict(os.environ)
                env["PYTHONUTF8"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"
                rt.proc = self._popen(
                    rt.spec.command,
                    cwd=rt.spec.cwd,
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
                rt.log_fp = log_fp
                rt.started_mono = now_mono
                if not rt.spec.quiet_when_idle:
                    self._emit("info", f"[{rt.spec.label}] 启动第 {rt.run_count + 1} 轮 (间隔 {rt.spec.interval_sec}s)")
                    changed = True
            except Exception as exc:
                if log_fp is not None:
                    try:
                        log_fp.close()
                    except Exception:
                        pass
                rt.proc = None
                rt.log_fp = None
                rt.run_count += 1
                self._handle_unexpected_failure(rt, f"启动子进程失败: {exc}", None)
                changed = True

        return changed

    def _terminate_proc(self, rt: TaskRuntime) -> None:
        proc = rt.proc
        if proc is None:
            return
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                pass

    def _poll_running_tasks(self) -> bool:
        changed = False
        now_mono = self._clock()
        now_wall = self._wall()

        for rt in self.runtimes:
            proc = rt.proc
            if proc is None:
                continue

            rc = proc.poll()
            if rc is None:
                if now_mono - rt.started_mono >= rt.spec.timeout_sec:
                    self._emit(
                        "warning",
                        f"[{rt.spec.label}] 运行超时 (>{rt.spec.timeout_sec}s)，正在终止本轮子进程...",
                    )
                    self._terminate_proc(rt)
                    self._close_log_handle(rt)
                    rt.proc = None
                    rt.run_count += 1
                    rt.last_duration_sec = round(max(0.0, now_mono - rt.started_mono), 2)
                    self._handle_unexpected_failure(rt, f"单轮超时 >{rt.spec.timeout_sec}s 已强杀", -1)
                    changed = True
                continue

            self._close_log_handle(rt)
            rt.proc = None
            rt.run_count += 1
            rt.last_exit_code = int(rc)
            rt.last_duration_sec = round(max(0.0, now_mono - rt.started_mono), 2)
            rt.last_finished_at = _fmt_local(now_wall)

            tail = _read_log_tail(rt.log_file, max_lines=4)
            tail_summary = tail[-1] if tail else f"exit={rc}"

            if rc == 0:
                rt.consecutive_errors = 0
                rt.next_run_mono = now_mono + rt.spec.interval_sec
                rt.next_run_epoch = now_wall + rt.spec.interval_sec
                if rt.spec.quiet_when_idle and not tail:
                    rt.last_summary = "空闲（无待审或冷却中）"
                    if now_mono - self._last_status_write_mono >= 60.0:
                        changed = True
                else:
                    rt.last_summary = tail_summary
                    self._emit(
                        "info",
                        f"[{rt.spec.label}] 第 {rt.run_count} 轮完成 ({rt.last_duration_sec}s) | {tail_summary}",
                    )
                    changed = True
            elif rc in rt.spec.fatal_exit_codes:
                reason = rt.spec.fatal_exit_codes[rc]
                rt.paused = True
                rt.paused_reason = reason
                rt.last_summary = reason
                if rt.spec.mutex_group:
                    for peer in self.runtimes:
                        if peer is not rt and not peer.paused and peer.spec.mutex_group == rt.spec.mutex_group:
                            peer.paused = True
                            peer.last_exit_code = int(rc)
                            peer.paused_reason = f"同账号任务 [{rt.spec.label}] 联动暂停: {reason}"
                scope_note = (
                    f"已仅暂停同组任务({rt.spec.mutex_group})"
                    if rt.spec.mutex_group
                    else "已仅暂停该任务"
                )
                self._emit(
                    "error",
                    "\n"
                    + "!" * 68
                    + f"\n【关键告警停机】[{rt.spec.label}] 退出码={rc}，{scope_note}（其它任务不受影响继续运行）！\n"
                    + f"原因: {reason}\n"
                    + (f"日志: {rt.log_file}\n" if rt.log_file else "")
                    + "!" * 68,
                )
                changed = True
            elif rc in rt.spec.soft_skip_exit_codes:
                reason = rt.spec.soft_skip_exit_codes[rc]
                rt.last_summary = reason
                rt.next_run_mono = now_mono + rt.spec.interval_sec
                rt.next_run_epoch = now_wall + rt.spec.interval_sec
                self._emit(
                    "warning",
                    f"[{rt.spec.label}] 跳过本轮 (退出码={rc}) | {reason}",
                )
                changed = True
            else:
                detail = " | ".join(tail[-2:]) if tail else f"进程异常退出 (code={rc})"
                self._handle_unexpected_failure(rt, detail, int(rc))
                changed = True

        return changed

    def _compute_exit_code(self) -> int:
        has_fatal = any(rt.paused and rt.last_exit_code in rt.spec.fatal_exit_codes for rt in self.runtimes)
        if has_fatal:
            return 2
        if self.once:
            has_err = any(
                rt.paused
                or (
                    rt.last_exit_code not in (0, None)
                    and rt.last_exit_code not in rt.spec.soft_skip_exit_codes
                )
                for rt in self.runtimes
            )
            return 1 if has_err else 0
        if self.runtimes and all(rt.paused for rt in self.runtimes):
            return 1
        return 0

    def _shutdown_running_children(self) -> None:
        running = [rt for rt in self.runtimes if rt.proc is not None]
        if not running:
            return
        self._emit("info", f"等待 {len(running)} 个运行中子任务安全收尾 (最多 {self.shutdown_grace_sec:.0f}s)...")
        deadline = self._clock() + self.shutdown_grace_sec
        while self._clock() < deadline:
            still_alive = False
            for rt in running:
                if rt.proc is None:
                    continue
                rc = rt.proc.poll()
                if rc is None:
                    still_alive = True
                else:
                    self._close_log_handle(rt)
                    rt.proc = None
                    rt.last_exit_code = int(rc)
                    rt.last_finished_at = _fmt_local(self._wall())
            if not still_alive:
                return
            self._sleep(min(0.2, self.poll_interval_sec))

        for rt in running:
            if rt.proc is not None:
                self._emit("warning", f"[{rt.spec.label}] 退出等待超时，正在结束子进程...")
                self._terminate_proc(rt)
                self._close_log_handle(rt)
                rt.proc = None

    def run(self, stop_event: Optional[threading.Event] = None) -> int:
        evt = stop_event or threading.Event()
        if not self.runtimes:
            self._emit("warning", "没有启用任何子任务，调度器退出")
            return 0

        self._write_status("running")
        try:
            while not evt.is_set():
                started = self._start_due_tasks()
                finished = self._poll_running_tasks()
                if started or finished:
                    self._write_status("running")

                if self.once:
                    all_done = all((rt.run_count >= 1 or rt.paused) and rt.proc is None for rt in self.runtimes)
                    if all_done:
                        rc = self._compute_exit_code()
                        self._write_status("finished")
                        return rc
                else:
                    if all(rt.paused and rt.proc is None for rt in self.runtimes):
                        rc = self._compute_exit_code()
                        self._emit("error", "所有已启用任务均已因异常或关键告警暂停，调度器自动退出")
                        self._write_status("all_paused")
                        return rc

                self._sleep(self.poll_interval_sec)

            self._shutdown_running_children()
            self._write_status("stopped")
            return 0
        finally:
            for rt in self.runtimes:
                if rt.proc is not None:
                    self._terminate_proc(rt)
                    rt.proc = None
                self._close_log_handle(rt)


def _install_shutdown_signals(stop_event: threading.Event, log: logging.Logger) -> None:
    def _handler(signum: int, _frame: Any) -> None:
        if not stop_event.is_set():
            log.info(f"收到退出信号 ({signum})，正在安全停止调度器（不强杀正在收尾的子任务）...")
            stop_event.set()

    signal.signal(signal.SIGINT, _handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handler)


def _resolve_interval_seconds(
    override_sec: Optional[int],
    minutes: Optional[float],
    default_sec: int,
    *,
    min_sec: int = 10,
) -> int:
    floor = max(1, int(min_sec))
    if override_sec is not None:
        return max(floor, int(override_sec))
    if minutes is not None:
        return max(floor, int(round(float(minutes) * 60)))
    return max(floor, int(default_sec))


def _print_status(status_path: Path) -> int:
    if not status_path.is_file():
        print(f"尚未生成调度状态文件: {status_path}")
        return 0
    try:
        data = json.loads(status_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"读取状态文件失败 ({status_path}): {exc}", file=sys.stderr)
        return 1

    print(f"调度器状态: {data.get('scheduler_state')} | 更新时间: {data.get('updated_at_local')}")
    tasks = data.get("tasks") or {}
    for name, info in tasks.items():
        if not isinstance(info, dict):
            continue
        state_str = (
            f"已暂停 ({info.get('paused_reason')})"
            if info.get("paused")
            else ("运行中" if info.get("running") else "等待下轮")
        )
        print(
            f"- {info.get('label') or name} ({name}) | 周期={info.get('interval_sec')}s | "
            f"状态={state_str} | 已跑={info.get('run_count')}轮 | 最近退出={info.get('last_exit_code')} | "
            f"上次={info.get('last_finished_at') or '-'} | 下次={info.get('next_run_local') or '-'}"
        )
        if info.get("last_summary"):
            print(f"  摘要: {info.get('last_summary')}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    _configure_console_utf8()

    parser = argparse.ArgumentParser(
        description="极速自动审核 + 拼多多核验更新 + 微信(拉我拼团 / 闪助力)发布 零耦合独立四任务定时调度器"
    )
    parser.add_argument(
        "--verify-every",
        type=int,
        default=None,
        help=f"极速自动审核待审申请周期（秒，默认 {SCHEDULER_CONFIG['verify_interval_sec']} 秒，最小 3 秒）",
    )
    parser.add_argument(
        "--verify-timeout",
        type=int,
        default=int(SCHEDULER_CONFIG["verify_timeout_sec"]),
        help=f"极速自动审核单轮超时秒数（默认 {SCHEDULER_CONFIG['verify_timeout_sec']}）",
    )
    parser.add_argument("--no-verify", action="store_true", help="暂不调度极速自动审核（仅跑巡检+发布）")
    parser.add_argument(
        "--inspect-min",
        type=float,
        default=None,
        help=f"拼多多核验更新周期（分钟，默认 {int(SCHEDULER_CONFIG['inspector_interval_sec']) // 60} 分钟）",
    )
    parser.add_argument(
        "--inspect-every",
        type=int,
        default=None,
        help="拼多多核验更新周期（秒，优先于 --inspect-min）",
    )
    parser.add_argument(
        "--publish-min",
        type=float,
        default=None,
        help=f"微信自动发布周期（分钟，默认 {int(SCHEDULER_CONFIG['publisher_interval_sec']) // 60} 分钟）",
    )
    parser.add_argument(
        "--publish-every",
        type=int,
        default=None,
        help="微信自动发布周期（秒，优先于 --publish-min）",
    )
    parser.add_argument(
        "--publish-delay",
        type=int,
        default=None,
        help=f"守护启动后微信发布首次延后秒数（默认 {SCHEDULER_CONFIG['publisher_start_delay_sec']}s；--once 默认 0s）",
    )
    parser.add_argument(
        "--inspect-timeout",
        type=int,
        default=int(SCHEDULER_CONFIG["inspector_timeout_sec"]),
        help=f"拼多多核验单轮超时秒数（默认 {SCHEDULER_CONFIG['inspector_timeout_sec']}）",
    )
    parser.add_argument(
        "--publish-timeout",
        type=int,
        default=int(SCHEDULER_CONFIG["publisher_timeout_sec"]),
        help=f"微信「拉我拉我拼团」单轮超时秒数（默认 {SCHEDULER_CONFIG['publisher_timeout_sec']}）",
    )
    parser.add_argument(
        "--shanzhuli-min",
        type=float,
        default=None,
        help=f"微信「闪助力」自动发布周期（分钟，默认 {int(SCHEDULER_CONFIG['shanzhuli_interval_sec']) // 60} 分钟）",
    )
    parser.add_argument(
        "--shanzhuli-every",
        type=int,
        default=None,
        help="微信「闪助力」自动发布周期（秒，优先于 --shanzhuli-min）",
    )
    parser.add_argument(
        "--shanzhuli-delay",
        type=int,
        default=None,
        help=f"守护启动后「闪助力」首次延后秒数（默认 {SCHEDULER_CONFIG['shanzhuli_start_delay_sec']}s；--once 默认 0s）",
    )
    parser.add_argument(
        "--shanzhuli-timeout",
        type=int,
        default=int(SCHEDULER_CONFIG["shanzhuli_timeout_sec"]),
        help=f"微信「闪助力」单轮超时秒数（默认 {SCHEDULER_CONFIG['shanzhuli_timeout_sec']}）",
    )
    parser.add_argument(
        "--poster-min",
        type=float,
        default=None,
        help=f"本地海报补齐周期（分钟，默认 {SCHEDULER_CONFIG['poster_interval_sec']} 秒）",
    )
    parser.add_argument(
        "--poster-every",
        type=int,
        default=None,
        help="本地海报补齐周期（秒，优先于 --poster-min）",
    )
    parser.add_argument(
        "--peiqi-min",
        type=float,
        default=None,
        help=f"佩奇拼团自动发布周期（分钟，默认 {int(SCHEDULER_CONFIG['peiqi_interval_sec']) // 60} 分钟）",
    )
    parser.add_argument(
        "--peiqi-every",
        type=int,
        default=None,
        help="佩奇拼团自动发布周期（秒，优先于 --peiqi-min）",
    )
    parser.add_argument(
        "--peiqi-delay",
        type=int,
        default=None,
        help=f"守护启动后佩奇拼团首次延后秒数（默认 {SCHEDULER_CONFIG['peiqi_start_delay_sec']}s；--once 默认 0s）",
    )
    parser.add_argument(
        "--peiqi-timeout",
        type=int,
        default=int(SCHEDULER_CONFIG["peiqi_timeout_sec"]),
        help=f"佩奇拼团单轮超时秒数（默认 {SCHEDULER_CONFIG['peiqi_timeout_sec']}）",
    )
    parser.add_argument("--no-inspect", action="store_true", help="暂不调度拼多多核验更新")
    parser.add_argument("--no-poster", action="store_true", help="暂不调度本地海报补齐")
    parser.add_argument("--no-publish", action="store_true", help="暂不调度微信「拉我拉我拼团」自动发布")
    parser.add_argument("--no-shanzhuli", action="store_true", help="暂不调度微信「闪助力」自动发布")
    parser.add_argument("--no-peiqi", action="store_true", help="暂不调度佩奇拼团自动发布")
    parser.add_argument("--once", action="store_true", help="所有已启用任务各执行一轮后立即退出")
    parser.add_argument("--dry-run", action="store_true", help="演练模式（向子任务传 --dry-run，不写云端也不操作微信）")
    parser.add_argument("--status", action="store_true", help="仅查看当前调度状态与最近各任务结果")
    parser.add_argument("--inspector-python", type=str, default="", help="可选指定运行拼多多巡检的 Python 路径")
    parser.add_argument("--publisher-python", type=str, default="", help="可选指定运行微信发布的 Python 路径")
    parser.add_argument("--shanzhuli-python", type=str, default="", help="可选指定运行闪助力发布的 Python 路径（默认复用 --publisher-python）")
    parser.add_argument("--peiqi-python", type=str, default="", help="可选指定运行佩奇发布的 Python 路径（默认复用 --publisher-python）")
    parser.add_argument(
        "--data-dir",
        type=str,
        default=str(SCHEDULER_CONFIG["data_dir"]),
        help=f"调度状态与日志目录（默认 {DEFAULT_DATA_DIR}）",
    )
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).expanduser().resolve()
    if args.status:
        return _print_status(data_dir / "status.json")

    verify_sec = _resolve_interval_seconds(
        args.verify_every,
        None,
        int(SCHEDULER_CONFIG["verify_interval_sec"]),
        min_sec=3,
    )
    insp_sec = _resolve_interval_seconds(
        args.inspect_every,
        args.inspect_min,
        int(SCHEDULER_CONFIG["inspector_interval_sec"]),
    )
    poster_sec = _resolve_interval_seconds(
        args.poster_every,
        args.poster_min,
        int(SCHEDULER_CONFIG["poster_interval_sec"]),
    )
    pub_sec = _resolve_interval_seconds(
        args.publish_every,
        args.publish_min,
        int(SCHEDULER_CONFIG["publisher_interval_sec"]),
    )
    szl_sec = _resolve_interval_seconds(
        args.shanzhuli_every,
        args.shanzhuli_min,
        int(SCHEDULER_CONFIG["shanzhuli_interval_sec"]),
    )
    peiqi_sec = _resolve_interval_seconds(
        args.peiqi_every,
        args.peiqi_min,
        int(SCHEDULER_CONFIG["peiqi_interval_sec"]),
    )
    if args.publish_delay is not None:
        pub_delay = max(0, int(args.publish_delay))
    elif args.once:
        pub_delay = 0
    else:
        pub_delay = int(SCHEDULER_CONFIG["publisher_start_delay_sec"])

    poster_delay = 0 if args.once else int(SCHEDULER_CONFIG["poster_start_delay_sec"])
    if args.shanzhuli_delay is not None:
        szl_delay = max(0, int(args.shanzhuli_delay))
    elif args.once:
        szl_delay = 0
    else:
        szl_delay = int(SCHEDULER_CONFIG["shanzhuli_start_delay_sec"])
    if args.peiqi_delay is not None:
        pq_delay = max(0, int(args.peiqi_delay))
    elif args.once:
        pq_delay = 0
    else:
        pq_delay = int(SCHEDULER_CONFIG["peiqi_start_delay_sec"])

    tasks = build_default_tasks(
        enable_verify=bool(SCHEDULER_CONFIG["enable_verify"] and not args.no_verify),
        enable_inspector=bool(SCHEDULER_CONFIG["enable_inspector"] and not args.no_inspect),
        enable_poster=bool(SCHEDULER_CONFIG["enable_poster"] and not args.no_poster),
        enable_publisher=bool(SCHEDULER_CONFIG["enable_publisher"] and not args.no_publish),
        enable_shanzhuli=bool(SCHEDULER_CONFIG["enable_shanzhuli"] and not args.no_shanzhuli),
        enable_peiqi=bool(SCHEDULER_CONFIG["enable_peiqi"] and not args.no_peiqi),
        verify_interval_sec=verify_sec,
        inspector_interval_sec=insp_sec,
        poster_interval_sec=poster_sec,
        publisher_interval_sec=pub_sec,
        shanzhuli_interval_sec=szl_sec,
        peiqi_interval_sec=peiqi_sec,
        poster_start_delay_sec=poster_delay,
        publisher_start_delay_sec=pub_delay,
        shanzhuli_start_delay_sec=szl_delay,
        peiqi_start_delay_sec=pq_delay,
        verify_timeout_sec=args.verify_timeout,
        inspector_timeout_sec=args.inspect_timeout,
        poster_timeout_sec=int(SCHEDULER_CONFIG["poster_timeout_sec"]),
        publisher_timeout_sec=args.publish_timeout,
        shanzhuli_timeout_sec=args.shanzhuli_timeout,
        peiqi_timeout_sec=args.peiqi_timeout,
        max_consecutive_errors=int(SCHEDULER_CONFIG["max_consecutive_errors"]),
        dry_run=bool(args.dry_run),
        inspector_python=args.inspector_python,
        publisher_python=args.publisher_python,
        shanzhuli_python=args.shanzhuli_python,
        peiqi_python=args.peiqi_python,
    )

    log = setup_logger(data_dir / "scheduler.log")
    try:
        with acquire_scheduler_lock(data_dir) as locked:
            if not locked:
                log.error(f"已有另一个调度器实例正在运行，已退出避免重复调度 ({data_dir / 'scheduler.lock'})")
                return 4

            stop_event = threading.Event()
            if not args.once:
                _install_shutdown_signals(stop_event, log)

            desc = ", ".join(f"{t.label}=每{t.interval_sec}s" for t in tasks)
            mode = "单轮演练" if (args.once and args.dry_run) else ("单轮执行" if args.once else ("演练守护" if args.dry_run else "常驻独立守护"))
            log.info(f"启动多任务隔离调度器 | 模式={mode} | 任务=[{desc}] | 状态目录={data_dir}")

            scheduler = IsolatedTaskScheduler(tasks, data_dir=data_dir, once=bool(args.once), log=log)
            return scheduler.run(stop_event=stop_event)
    finally:
        for h in list(log.handlers):
            log.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
