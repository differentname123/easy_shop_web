# -*- coding: utf-8 -*-
"""零耦合多任务调度器 + 微信发布可靠性改进离线单元测试。"""
from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path
import sys
import threading
from typing import Any, Callable, Dict, List, Optional

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"


def _load_script(name: str):
    path = _SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sched_mod = _load_script("group_help_scheduler")
pull_mod = _load_script("group_help_cloud_pull")
pub_mod = _load_script("group_help_wechat_publisher")


@pytest.fixture(autouse=True)
def _cleanup_loggers():
    yield
    for name in ("group_help_scheduler", "group_help_wechat_publisher"):
        log = logging.getLogger(name)
        for h in list(log.handlers):
            log.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass


def test_scheduler_does_not_import_business_scripts() -> None:
    src = (_SCRIPTS_DIR / "group_help_scheduler.py").read_text(encoding="utf-8")
    assert "import group_help_pdd_inspector" not in src
    assert "import group_help_wechat_publisher" not in src
    assert "import group_help_shanzhuli_publisher" not in src
    assert "import group_help_peiqi_publisher" not in src
    assert "group_help_poster_generator" not in src
    assert "import group_help_cloud_pull" not in src


def test_cloud_pull_request_json_disables_trust_env_and_closes_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: List[Any] = []

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> Dict[str, Any]:
            return {"status": "success", "data": {"items": []}}

    class _Sess:
        def __init__(self) -> None:
            self.trust_env = True
            self.closed = False
            created.append(self)

        def get(self, _url: str, **_kwargs: Any) -> _Resp:
            return _Resp()

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(pull_mod.requests, "Session", _Sess)
    out = pull_mod._request_json("https://www.shop.easyeverything.cn", "/api/group_help/list", {"limit": 1})
    assert out["status"] == "success"
    assert created[-1].trust_env is False
    assert created[-1].closed is True


def test_pull_cloud_groups_uses_active_filter_and_stops_at_external_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req_params: List[Dict[str, Any]] = []
    page1 = [
        {"group_order_id": "tok_LOC1", "entry_type": "token", "is_local_user": True, "source": "user_text", "parse_status": "parsed", "group_status": "active", "remain_people": 1, "remaining_seconds": 3600, "share_text": "1:/⇥LOC1⇤ 玉米", "share_code": "LOC1", "goods_name": "玉米"},
    ] + [
        {"group_order_id": f"ext_{i}", "entry_type": "link", "is_local_user": False, "source": "peiqi", "parse_status": "parsed", "group_status": "active", "remain_people": 1, "remaining_seconds": 3600}
        for i in range(49)
    ]

    def _fake_req(_base: str, _path: str, params: Dict[str, Any], **_kw: Any) -> Dict[str, Any]:
        req_params.append(dict(params))
        return {"status": "success", "data": {"items": page1, "total": 1500, "has_more": True}}

    monkeypatch.setattr(pull_mod, "_request_json", _fake_req)
    items, stats = pull_mod.pull_cloud_groups(limit=50)
    assert len(items) == 1
    assert len(req_params) == 1
    assert req_params[0]["filter_mode"] == "active"
    assert stats["pages"] == 1


def test_wechat_publisher_skips_ui_when_zero_actionable_and_rotates_dated_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_dir = tmp_path / "wechat_rt"
    state_path = runtime_dir / "state.json"
    state = pub_mod.StateStore(state_path)
    state.mark(
        "NEEDLINK1",
        "needs_product_link",
        {"share_code": "NEEDLINK1", "group_order_id": "tok_NEEDLINK1", "goods_name": "橙汁"},
        "小程序要求补充商品链接",
    )

    items = [
        {
            "group_order_id": "tok_NEEDLINK1",
            "share_code": "NEEDLINK1",
            "share_text": "1:/⇥NEEDLINK1⇤ 橙汁",
            "goods_name": "橙汁",
            "group_price": 9.6,
        }
    ]
    actionable, skipped = pub_mod.filter_actionable_items(items, state)
    assert actionable == []
    assert skipped == [("NEEDLINK1", "needs_product_link")]

    monkeypatch.setattr(
        pub_mod,
        "pull_cloud_groups",
        lambda **_kw: (items, {"total_reported": 10, "scanned": 10, "local_user": 1, "local_token": 1, "reasons": {}}),
    )

    class _ShouldNotBind:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            raise AssertionError("没有可发新口令时绝不应该绑定或抢占微信窗口")

    monkeypatch.setattr(pub_mod, "WeChatMiniProgram", _ShouldNotBind)
    before_root = list(logging.getLogger().handlers)

    rc = pub_mod.main(["--runtime-dir", str(runtime_dir)])
    assert rc == 0
    assert logging.getLogger().handlers == before_root
    log_text = (runtime_dir / "publisher.log").read_text(encoding="utf-8")
    assert "不打扰微信窗口" in log_text
    assert pub_mod.re.search(r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]", log_text)

    # 验证单实例文件锁（通过另一线程模拟外部占用同一锁文件路径）
    # 注意 Windows 下同一进程不同句柄用 msvcrt 也会互斥，这里直接测第二次进入同一锁上下文
    with pub_mod.acquire_publisher_lock(runtime_dir) as locked1:
        assert locked1 is True
        with pub_mod.acquire_publisher_lock(runtime_dir) as locked2:
            assert locked2 is False


class _VirtualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.wall = 1_800_000_000.0

    def mono(self) -> float:
        return self.now

    def epoch(self) -> float:
        return self.wall

    def advance(self, sec: float) -> None:
        self.now += sec
        self.wall += sec


class _FakeSubprocess:
    def __init__(
        self,
        clock: _VirtualClock,
        *,
        duration_sec: float,
        exit_code: int,
        log_fp: Any,
        output_text: str = "",
        hang: bool = False,
    ) -> None:
        self._clock = clock
        self._finish_at = clock.now + duration_sec
        self._exit_code = exit_code
        self._hang = hang
        self.terminated = False
        self.killed = False
        if output_text:
            log_fp.write((output_text + "\n").encode("utf-8"))
            log_fp.flush()

    def poll(self) -> Optional[int]:
        if self.killed:
            return -9
        if self.terminated:
            return -15
        if self._hang:
            return None
        if self._clock.now >= self._finish_at:
            return self._exit_code
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: Optional[float] = None) -> int:
        return -15 if self.terminated else 0


def test_scheduler_independent_intervals_and_crash_isolation(tmp_path: Path) -> None:
    clock = _VirtualClock()
    stop_evt = threading.Event()
    launches: List[str] = []
    a_calls = {"n": 0}
    b_calls = {"n": 0}

    def _popen(cmd: List[str], *, stdout: Any, **_kw: Any) -> _FakeSubprocess:
        tag = cmd[0]
        launches.append(tag)
        if tag == "task_a":
            a_calls["n"] += 1
            return _FakeSubprocess(clock, duration_sec=5.0, exit_code=1, log_fp=stdout, output_text="Task A crashed")
        b_calls["n"] += 1
        return _FakeSubprocess(clock, duration_sec=5.0, exit_code=0, log_fp=stdout, output_text="Task B ok")

    def _sleep(dt: float) -> None:
        clock.advance(dt)
        if clock.now >= 1000.0 + 1850.0:
            stop_evt.set()

    tasks = [
        sched_mod.TaskSpec(
            name="a",
            label="任务A",
            command=["task_a"],
            interval_sec=600,
            max_consecutive_errors=3,
        ),
        sched_mod.TaskSpec(
            name="b",
            label="任务B",
            command=["task_b"],
            interval_sec=1200,
            start_delay_sec=0,
            max_consecutive_errors=3,
        ),
    ]
    sched = sched_mod.IsolatedTaskScheduler(
        tasks,
        data_dir=tmp_path / "sched_crash",
        poll_interval_sec=10.0,
        popen_factory=_popen,
        clock_fn=clock.mono,
        wall_fn=clock.epoch,
        sleep_fn=_sleep,
    )
    rc = sched.run(stop_event=stop_evt)
    assert rc == 0
    # Task A 连续崩溃 3 次后自动暂停，绝不会运行第 4 次；Task B 不受影响照常跑完 0s 和 1210s 两轮
    assert a_calls["n"] == 3
    assert b_calls["n"] == 2
    assert sched.runtimes[0].paused is True
    assert sched.runtimes[1].paused is False

    status = json.loads((tmp_path / "sched_crash" / "status.json").read_text(encoding="utf-8"))
    assert status["tasks"]["a"]["paused"] is True
    assert status["tasks"]["b"]["paused"] is False
    assert status["tasks"]["b"]["run_count"] == 2


def test_scheduler_fatal_risk_and_soft_skip_isolation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    clock = _VirtualClock()
    stop_evt = threading.Event()
    insp_calls = {"n": 0}
    pub_calls = {"n": 0}

    def _popen(cmd: List[str], *, stdout: Any, **_kw: Any) -> _FakeSubprocess:
        tag = cmd[0]
        if tag == "insp":
            insp_calls["n"] += 1
            return _FakeSubprocess(clock, duration_sec=2.0, exit_code=3, log_fp=stdout, output_text="RISK_BLOCKED")
        pub_calls["n"] += 1
        rc = 3 if pub_calls["n"] <= 4 else 0
        return _FakeSubprocess(clock, duration_sec=2.0, exit_code=rc, log_fp=stdout, output_text=f"pub rc={rc}")

    def _sleep(dt: float) -> None:
        clock.advance(dt)
        if pub_calls["n"] >= 5 and sched.runtimes[1].proc is None:
            stop_evt.set()

    tasks = [
        sched_mod.TaskSpec(
            name="pdd_inspector",
            label="拼多多核验更新",
            command=["insp"],
            interval_sec=60,
            fatal_exit_codes={2: "掉线", 3: "风控"},
        ),
        sched_mod.TaskSpec(
            name="wechat_publisher",
            label="微信自动发布",
            command=["pub"],
            interval_sec=60,
            soft_skip_exit_codes={3: "窗口未开"},
            max_consecutive_errors=3,
        ),
    ]
    sched = sched_mod.IsolatedTaskScheduler(
        tasks,
        data_dir=tmp_path / "sched_iso",
        poll_interval_sec=5.0,
        popen_factory=_popen,
        clock_fn=clock.mono,
        wall_fn=clock.epoch,
        sleep_fn=_sleep,
    )
    rc = sched.run(stop_event=stop_evt)
    assert rc == 0
    # 拼多多巡检退出码 3（风控）仅第 1 次就暂停自身；微信窗口关闭(3)连续 4 次不计连错且不暂停，第 5 次恢复成功
    assert insp_calls["n"] == 1
    assert sched.runtimes[0].paused is True
    assert "风控" in sched.runtimes[0].paused_reason
    assert pub_calls["n"] == 5
    assert sched.runtimes[1].paused is False
    assert sched.runtimes[1].consecutive_errors == 0
    assert "窗口未开 | pub rc=3" in capsys.readouterr().out


def test_scheduler_timeout_and_spawn_error_isolation(tmp_path: Path) -> None:
    clock = _VirtualClock()
    procs: List[_FakeSubprocess] = []

    def _popen(cmd: List[str], *, stdout: Any, **_kw: Any) -> _FakeSubprocess:
        if cmd[0] == "missing_exe":
            raise FileNotFoundError("no such python")
        if cmd[0] == "hung":
            p = _FakeSubprocess(clock, duration_sec=999, exit_code=0, log_fp=stdout, hang=True)
            procs.append(p)
            return p
        return _FakeSubprocess(clock, duration_sec=2.0, exit_code=0, log_fp=stdout, output_text="ok")

    def _sleep(dt: float) -> None:
        clock.advance(dt)

    tasks = [
        sched_mod.TaskSpec(name="hung", label="卡死任务", command=["hung"], interval_sec=60, timeout_sec=15, max_consecutive_errors=1),
        sched_mod.TaskSpec(name="missing", label="缺执行文件", command=["missing_exe"], interval_sec=60, max_consecutive_errors=1),
        sched_mod.TaskSpec(name="good", label="正常任务", command=["good"], interval_sec=60, max_consecutive_errors=1),
    ]
    sched = sched_mod.IsolatedTaskScheduler(
        tasks,
        data_dir=tmp_path / "sched_to",
        once=True,
        poll_interval_sec=5.0,
        popen_factory=_popen,
        clock_fn=clock.mono,
        wall_fn=clock.epoch,
        sleep_fn=_sleep,
    )
    rc = sched.run()
    assert rc == 1
    assert procs[0].terminated is True
    assert sched.runtimes[0].paused is True
    assert sched.runtimes[1].paused is True
    assert sched.runtimes[2].paused is False
    assert sched.runtimes[2].last_exit_code == 0


def test_scheduler_cli_once_dry_run_status_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "sched_cli"
    recorded_cmds: List[List[str]] = []

    class _InstantProc:
        def __init__(self, log_fp: Any, text: str) -> None:
            log_fp.write((text + "\n").encode("utf-8"))
            log_fp.flush()

        def poll(self) -> int:
            return 0

        def wait(self, timeout: Optional[float] = None) -> int:
            return 0

    def _fake_popen(cmd: List[str], *, stdout: Any, **_kw: Any) -> _InstantProc:
        recorded_cmds.append(list(cmd))
        return _InstantProc(stdout, f"ran {Path(cmd[1]).name}")

    monkeypatch.setattr(sched_mod, "_default_popen_factory", _fake_popen)
    before_root = list(logging.getLogger().handlers)

    rc = sched_mod.main([
        "--data-dir", str(data_dir),
        "--verify-every", "5",
        "--inspect-min", "10",
        "--publish-min", "20",
        "--shanzhuli-min", "15",
        "--peiqi-min", "18",
        "--once",
        "--dry-run",
    ])
    assert rc == 0
    assert logging.getLogger().handlers == before_root
    assert len(recorded_cmds) == 5
    assert any("group_help_pdd_inspector.py" in c[1] and "--fast-only" in c and "--once" in c and "--dry-run" in c for c in recorded_cmds)
    assert any("group_help_pdd_inspector.py" in c[1] and "--fast-only" not in c and "--once" in c and "--dry-run" in c for c in recorded_cmds)
    assert any("group_help_wechat_publisher.py" in c[1] and "--dry-run" in c for c in recorded_cmds)
    assert any("group_help_shanzhuli_publisher.py" in c[1] and "--dry-run" in c for c in recorded_cmds)
    assert any("group_help_peiqi_publisher.py" in c[1] and "--dry-run" in c for c in recorded_cmds)

    status_rc = sched_mod.main(["--data-dir", str(data_dir), "--status"])
    assert status_rc == 0
    out = capsys.readouterr().out
    assert "极速自动审核" in out
    assert "5s" in out
    assert "拼多多核验更新" in out
    assert "微信自动发布(拉我拼团)" in out
    assert "1200s" in out
    assert "微信自动发布(闪助力)" in out
    assert "900s" in out
    assert "佩奇拼团自动发布" in out
    assert "1080s" in out

    # --no-verify --no-shanzhuli --no-peiqi 仅跑 2 个任务
    recorded_cmds.clear()
    assert sched_mod.main([
        "--data-dir", str(data_dir),
        "--no-verify",
        "--no-shanzhuli",
        "--no-peiqi",
        "--once",
        "--dry-run",
    ]) == 0
    assert len(recorded_cmds) == 2
    assert not any("--fast-only" in c for c in recorded_cmds)
    assert not any("group_help_shanzhuli_publisher.py" in c[1] for c in recorded_cmds)
    assert not any("group_help_peiqi_publisher.py" in c[1] for c in recorded_cmds)

    # 验证默认短周期配置（1-2 分钟全链路自动响应，5 项独立任务）
    defaults = {t.name: t for t in sched_mod.build_default_tasks()}
    assert {k: t.interval_sec for k, t in defaults.items()} == {
        "claim_auto_verify": 8,
        "pdd_inspector": 60,
        "wechat_publisher": 120,
        "shanzhuli_publisher": 120,
        "peiqi_publisher": 60,
    }
    assert defaults["peiqi_publisher"].mutex_group == ""
    assert 3 in defaults["peiqi_publisher"].soft_skip_exit_codes
    assert 4 in defaults["peiqi_publisher"].soft_skip_exit_codes

    # 单实例锁验证：已被占用时返回 4
    with sched_mod.acquire_scheduler_lock(data_dir) as locked1:
        assert locked1 is True
        assert sched_mod.main(["--data-dir", str(data_dir), "--once", "--dry-run"]) == 4


def test_scheduler_mutex_group_prevents_overlap_and_propagates_pdd_fatal_only(tmp_path: Path) -> None:
    """验证同浏览器目录任务互斥不抢锁，且拼多多风控/掉线只联动暂停同组任务、绝不连累微信发布。"""
    clock = _VirtualClock()
    stop_evt = threading.Event()
    active_pdd = {"n": 0, "max": 0}
    pub_calls = {"n": 0}
    ver_calls = {"n": 0}
    insp_calls = {"n": 0}

    class _TrackedSubprocess(_FakeSubprocess):
        def __init__(self, group_tag: str, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._group_tag = group_tag
            self._released = False
            if group_tag == "pdd_browser":
                active_pdd["n"] += 1
                active_pdd["max"] = max(active_pdd["max"], active_pdd["n"])

        def poll(self) -> Optional[int]:
            rc = super().poll()
            if rc is not None and not self._released and self._group_tag == "pdd_browser":
                self._released = True
                active_pdd["n"] -= 1
            return rc

    def _popen(cmd: List[str], *, stdout: Any, **_kw: Any) -> _FakeSubprocess:
        tag = cmd[0]
        if tag == "verify":
            ver_calls["n"] += 1
            # 第1轮静默空闲(无输出)，第2轮退出码3触发拼多多风控
            if ver_calls["n"] == 1:
                return _TrackedSubprocess("pdd_browser", clock, duration_sec=3.0, exit_code=0, log_fp=stdout, output_text="")
            return _TrackedSubprocess("pdd_browser", clock, duration_sec=3.0, exit_code=3, log_fp=stdout, output_text="RISK_BLOCKED")
        if tag == "inspect":
            insp_calls["n"] += 1
            return _TrackedSubprocess("pdd_browser", clock, duration_sec=12.0, exit_code=0, log_fp=stdout, output_text="inspect ok")
        pub_calls["n"] += 1
        return _TrackedSubprocess("", clock, duration_sec=12.0, exit_code=0, log_fp=stdout, output_text="publish ok")

    def _sleep(dt: float) -> None:
        clock.advance(dt)
        if clock.now >= 1000.0 + 75.0:
            stop_evt.set()

    pdd_fatal = {2: "掉线", 3: "风控"}
    tasks = [
        sched_mod.TaskSpec(name="claim_auto_verify", label="极速自动审核", command=["verify"], interval_sec=8, mutex_group="pdd_browser", quiet_when_idle=True, fatal_exit_codes=dict(pdd_fatal)),
        sched_mod.TaskSpec(name="pdd_inspector", label="拼多多核验更新", command=["inspect"], interval_sec=60, mutex_group="pdd_browser", fatal_exit_codes=dict(pdd_fatal)),
        sched_mod.TaskSpec(name="wechat_publisher", label="微信自动发布", command=["publish"], interval_sec=25, mutex_group=""),
    ]
    sched = sched_mod.IsolatedTaskScheduler(
        tasks,
        data_dir=tmp_path / "sched_mutex",
        poll_interval_sec=2.0,
        popen_factory=_popen,
        clock_fn=clock.mono,
        wall_fn=clock.epoch,
        sleep_fn=_sleep,
    )
    rc = sched.run(stop_event=stop_evt)
    assert rc == 0
    # 同一时刻绝不可能有两个 pdd_browser 进程并发抢浏览器目录锁
    assert active_pdd["max"] == 1
    assert insp_calls["n"] >= 1
    assert ver_calls["n"] == 2
    # claim_auto_verify 第2轮触发风控(退出码3)后，同组 pdd_inspector 一并联动暂停，但 wechat_publisher 照常跑到至少2轮！
    assert sched.runtimes[0].paused is True
    assert sched.runtimes[1].paused is True
    assert "联动暂停" in sched.runtimes[1].paused_reason
    assert sched.runtimes[2].paused is False
    assert pub_calls["n"] >= 2


def test_scheduler_wechat_ui_mutex_serializes_two_miniprograms_with_fault_isolation(tmp_path: Path) -> None:
    """验证两个微信小程序发布任务严格串行(wechat_ui 互斥)、与拼多多任务可并行、且任一崩溃绝不连累对方。"""
    clock = _VirtualClock()
    stop_evt = threading.Event()
    active = {"wechat_ui": 0, "max_wechat_ui": 0, "pdd_browser": 0}
    saw_pdd_parallel_with_wechat = False
    timeline: List[str] = []
    calls = {"wechat": 0, "shanzhuli": 0, "inspect": 0}

    class _TrackedUiProc(_FakeSubprocess):
        def __init__(self, group: str, label: str, *args: Any, **kwargs: Any) -> None:
            nonlocal saw_pdd_parallel_with_wechat
            super().__init__(*args, **kwargs)
            self._group = group
            self._label = label
            self._released = False
            active[group] += 1
            timeline.append(f"start:{label}@{int(clock.now)}")
            if group == "wechat_ui":
                active["max_wechat_ui"] = max(active["max_wechat_ui"], active["wechat_ui"])
            if active["wechat_ui"] > 0 and active["pdd_browser"] > 0:
                saw_pdd_parallel_with_wechat = True

        def poll(self) -> Optional[int]:
            rc = super().poll()
            if rc is not None and not self._released:
                self._released = True
                active[self._group] -= 1
                timeline.append(f"end:{self._label}:{rc}@{int(clock.now)}")
            return rc

    def _popen(cmd: List[str], *, stdout: Any, **_kw: Any) -> _FakeSubprocess:
        tag = cmd[0]
        if tag == "inspect":
            calls["inspect"] += 1
            return _TrackedUiProc("pdd_browser", "inspect", clock, duration_sec=6.0, exit_code=0, log_fp=stdout, output_text="inspect ok")
        if tag == "wechat":
            calls["wechat"] += 1
            return _TrackedUiProc("wechat_ui", "wechat", clock, duration_sec=10.0, exit_code=1, log_fp=stdout, output_text="wechat crashed")
        calls["shanzhuli"] += 1
        rc = 3 if calls["shanzhuli"] == 1 else 0
        return _TrackedUiProc("wechat_ui", "shanzhuli", clock, duration_sec=10.0, exit_code=rc, log_fp=stdout, output_text=f"szl rc={rc}")

    def _sleep(dt: float) -> None:
        clock.advance(dt)
        if clock.now >= 1000.0 + 180.0:
            stop_evt.set()

    tasks = [
        sched_mod.TaskSpec(
            name="pdd_inspector",
            label="拼多多核验更新",
            command=["inspect"],
            interval_sec=40,
            start_delay_sec=0,
            mutex_group="pdd_browser",
        ),
        sched_mod.TaskSpec(
            name="wechat_publisher",
            label="微信自动发布(拉我拼团)",
            command=["wechat"],
            interval_sec=30,
            start_delay_sec=0,
            max_consecutive_errors=3,
            mutex_group="wechat_ui",
            soft_skip_exit_codes={3: "窗口未开", 4: "锁冲突"},
        ),
        sched_mod.TaskSpec(
            name="shanzhuli_publisher",
            label="微信自动发布(闪助力)",
            command=["shanzhuli"],
            interval_sec=30,
            start_delay_sec=0,
            max_consecutive_errors=3,
            mutex_group="wechat_ui",
            soft_skip_exit_codes={3: "窗口未开", 4: "锁冲突"},
        ),
    ]
    sched = sched_mod.IsolatedTaskScheduler(
        tasks,
        data_dir=tmp_path / "sched_wechat_mutex",
        poll_interval_sec=2.0,
        popen_factory=_popen,
        clock_fn=clock.mono,
        wall_fn=clock.epoch,
        sleep_fn=_sleep,
    )
    rc = sched.run(stop_event=stop_evt)
    assert rc == 0

    # 1. 两个小程序绝不并行（wechat_ui 并发峰值恒为 1），且第1轮 wechat 结束后才启动 shanzhuli
    assert active["max_wechat_ui"] == 1
    first_wechat_end = timeline.index("end:wechat:1@1010")
    first_szl_start = next(i for i, item in enumerate(timeline) if item.startswith("start:shanzhuli@"))
    assert first_szl_start >= first_wechat_end

    # 2. 拼多多巡检与微信发布互不阻塞，可同时运行
    assert saw_pdd_parallel_with_wechat is True
    assert calls["inspect"] >= 3

    # 3. 拉我拼团连续崩溃 3 次仅暂停自身；闪助力第1轮窗口未开(3)后未暂停，后续全部正常成功(0)
    assert calls["wechat"] == 3
    assert sched.runtimes[1].paused is True
    assert sched.runtimes[2].paused is False
    assert sched.runtimes[2].consecutive_errors == 0
    assert sched.runtimes[2].last_exit_code == 0
    assert calls["shanzhuli"] >= 3

    status = json.loads((tmp_path / "sched_wechat_mutex" / "status.json").read_text(encoding="utf-8"))
    assert status["tasks"]["wechat_publisher"]["mutex_group"] == "wechat_ui"
    assert status["tasks"]["shanzhuli_publisher"]["mutex_group"] == "wechat_ui"
    assert status["tasks"]["shanzhuli_publisher"]["paused"] is False
