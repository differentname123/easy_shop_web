# -*- coding: utf-8 -*-
"""观测者（HealthObserver）早停熔断状态机单元测试。"""
from __future__ import annotations

from pathlib import Path
import time

from promotion_workbench.observer.monitor import HealthObserver, ObserverPolicy
from promotion_workbench.storage.repo import WorkbenchRepo


def _make_observer(tmp_path: Path, **policy_overrides) -> tuple[WorkbenchRepo, HealthObserver]:
    repo = WorkbenchRepo(tmp_path / "obs_test.db")
    policy = ObserverPolicy(
        respect_quiet_hours=False,
        alert_log_path=tmp_path / "alerts.log",
        **policy_overrides,
    )
    return repo, HealthObserver(repo, policy=policy)


def test_single_shadowban_enters_caution_and_consecutive_two_trips_circuit(tmp_path: Path):
    repo, obs = _make_observer(tmp_path)
    akey = "xhs:poster:1"
    now = 1_750_000_000

    assert obs.preflight_check(akey, action_type="post", now_ts=now).allowed is True

    # 第一次暗吞 -> caution，告警日志落盘
    h1 = obs.record_verify_outcome(akey, verdict="not_visible", draft_id="d1", note_id="n1", now_ts=now)
    assert h1["health_state"] == "caution"
    assert h1["consecutive_shadowbans"] == 1
    assert (tmp_path / "alerts.log").exists()

    # caution 下最小间隔翻倍（默认 480s * 2 = 960s）
    obs.record_post_outcome(akey, ok=True, draft_id="d1_ok", note_id="n1", now_ts=now)
    g_too_soon = obs.preflight_check(akey, action_type="post", now_ts=now + 600)
    assert g_too_soon.allowed is False
    assert "间隔" in g_too_soon.reason

    # 连续第二次暗吞 -> 硬熔断 tripped！
    h2 = obs.record_verify_outcome(akey, verdict="not_visible", draft_id="d2", note_id="n2", now_ts=now + 1000)
    assert h2["health_state"] == "tripped"
    assert h2["risk_score"] == 100

    g_tripped = obs.preflight_check(akey, action_type="post", now_ts=now + 50000)
    assert g_tripped.allowed is False
    assert g_tripped.health_state == "tripped"

    # 人工显式 reset_circuit 才恢复
    obs.reset_circuit(akey, note="已排查")
    assert obs.preflight_check(akey, action_type="post", now_ts=now + 50001).allowed is True


def test_risk_captcha_or_mute_trips_immediately(tmp_path: Path):
    _, obs = _make_observer(tmp_path)
    akey = "xhs:poster:risk"
    h = obs.record_post_outcome(
        akey,
        ok=False,
        error_code="API_ERROR_300012",
        message="服务端拒绝评论: 账号当前处于禁言状态",
        is_risk_blocked=False,
    )
    assert h["health_state"] == "tripped"
    assert obs.preflight_check(akey, action_type="post").allowed is False


def test_unverified_backlog_forces_verify_before_next_post(tmp_path: Path):
    repo, obs = _make_observer(tmp_path, max_unverified_backlog=1, min_post_interval_sec=10)
    akey = "xhs:poster:backlog"
    now = 1_750_000_000

    repo.upsert_draft(
        {
            "opp_id": "xhs:note:n1",
            "platform": "xhs",
            "note_id": "n1",
            "note_url": "https://www.xiaohongshu.com/explore/n1",
            "account_key": akey,
            "content": "一条实付算价测试评论文案内容",
            "safety_passed": True,
            "status": "approved",
        }
    )
    draft = repo.list_drafts(status="approved")[0]
    repo.update_draft_post_result(draft["draft_id"], status="posted_unverified", account_key=akey, posted_at=now)
    obs.record_post_outcome(akey, ok=True, draft_id=draft["draft_id"], note_id="n1", now_ts=now)

    # 积压 1 条未验存，即使过了间隔也必须先验存！
    g = obs.preflight_check(akey, action_type="post", now_ts=now + 3600)
    assert g.allowed is False
    assert "尚未完成公开可见性验存" in g.reason


def test_inconclusive_verify_never_counts_as_shadowban(tmp_path: Path):
    _, obs = _make_observer(tmp_path)
    akey = "xhs:poster:inc"
    h = obs.record_verify_outcome(
        akey,
        verdict="inconclusive",
        error_code="COMMENTS_NOT_LOADED",
        message="访客登录墙拦截",
    )
    assert h["health_state"] == "healthy"
    assert h["consecutive_shadowbans"] == 0


def test_low_survival_rate_24h_triggers_cooling_and_recovery(tmp_path: Path):
    repo, obs = _make_observer(tmp_path, min_survival_samples_24h=3, min_survival_rate_24h=0.5, shadowban_trip_threshold=10)
    akey = "xhs:poster:surv"
    now = int(time.time())

    # 写入 1 条存活 + 2 条被暗吞（存活率 33% < 50%）
    for idx, st in enumerate(["verified_alive", "shadowbanned", "shadowbanned"]):
        opp_id = f"xhs:note:n_{idx}"
        did = repo.upsert_draft(
            {
                "opp_id": opp_id,
                "platform": "xhs",
                "note_id": f"n_{idx}",
                "note_url": f"https://www.xiaohongshu.com/explore/n_{idx}",
                "account_key": akey,
                "content": "测试评论内容大于十个字符",
                "safety_passed": True,
                "status": "approved",
            }
        )
        repo.update_draft_post_result(did, status="posted_unverified", account_key=akey, posted_at=now - 100)
        repo.update_draft_verify_result(
            did,
            status=st,
            verify_verdict="visible" if st == "verified_alive" else "not_visible",
        )

    g = obs.preflight_check(akey, action_type="post", now_ts=now)
    assert g.allowed is False
    assert g.health_state == "cooling"
    assert g.wait_seconds > 0

    # 模拟冷却期已过，应自动恢复到 caution
    repo.update_account_health(akey, cooldown_until=now - 1)
    g2 = obs.preflight_check(akey, action_type="post", now_ts=now)
    assert g2.allowed is True
    assert g2.health_state == "caution"


def test_quiet_hours_and_report(tmp_path: Path):
    _, obs = _make_observer(tmp_path)
    obs.policy.respect_quiet_hours = True
    # 2026-12-03 03:00:00+08:00 -> 位于 00:30-07:30 静默区间
    quiet_ts = 1796238000
    g = obs.preflight_check("xhs:poster:q", action_type="post", now_ts=quiet_ts)
    assert g.allowed is False
    assert "静默时段" in g.reason

    report = obs.build_health_report(platform="xhs")
    assert "accounts" in report
    assert "queues" in report
