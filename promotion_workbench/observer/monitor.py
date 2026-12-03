# -*- coding: utf-8 -*-
"""
公域推广「观测者」早停感知与熔断系统（HealthObserver）。
=============================================================
核心使命：在平台封号之前提前嗅出苗头（暗吞、滑块/验证码、频控提示、异常空搜、存活率下滑），
第一时间降速、冷却或硬熔断收手，并把原因、证据和恢复建议写入审计账本与告警日志。

五级健康状态机：
  healthy  -> 正常按保守节律运行
  caution  -> 出现首次暗吞/异常信号，发评最小间隔自动翻倍（发 1 验 1）
  cooling  -> 进入定时冷却窗口（例如 6h / 12h），到期自动降级为 caution 试探恢复
  offline  -> 账号掉线/未登录，拦截执行直到人工重新扫码或人工重置
  tripped  -> 硬熔断红灯（验证码/禁言/连续2次暗吞），彻底锁死直到人工确认 reset_circuit
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
from typing import Any, Dict, List, Optional

from ..storage.repo import WorkbenchRepo

_BJ_TZ = timezone(timedelta(hours=8))
DEFAULT_ALERT_LOG_PATH = Path(__file__).resolve().parents[1] / "data" / "observer_alerts.log"

_HARD_TRIP_KEYWORDS = ("禁言", "违规", "封禁", "账号异常", "禁止评论", "权限限制", "captcha", "安全验证")
_FREQ_COOLING_KEYWORDS = ("频繁", "太快", "休息", "稍后再试", "上限")


@dataclass
class ObserverPolicy:
    respect_quiet_hours: bool = True
    quiet_hours_start: float = 0.5   # 00:30 北京时间
    quiet_hours_end: float = 7.5     # 07:30 北京时间
    max_posts_per_hour: int = 2
    max_posts_per_day: int = 8
    min_post_interval_sec: int = 480
    caution_interval_multiplier: float = 2.0
    max_unverified_backlog: int = 1
    shadowban_trip_threshold: int = 2
    failure_cooldown_threshold: int = 2
    failure_cooldown_sec: int = 6 * 3600
    survival_cooldown_sec: int = 12 * 3600
    min_survival_rate_24h: float = 0.5
    min_survival_samples_24h: int = 3
    empty_search_warn_threshold: int = 2
    alert_log_path: Optional[Path] = DEFAULT_ALERT_LOG_PATH
    alert_log_max_bytes: int = 512 * 1024


@dataclass
class GateDecision:
    allowed: bool
    health_state: str
    risk_score: int
    reason: str
    advice: str = ""
    wait_seconds: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _bj_hour_float(ts: int) -> float:
    dt = datetime.fromtimestamp(ts, tz=_BJ_TZ)
    return dt.hour + dt.minute / 60.0


def _is_in_quiet_hours(ts: int, start_h: float, end_h: float) -> bool:
    cur = _bj_hour_float(ts)
    if start_h <= end_h:
        return start_h <= cur < end_h
    return cur >= start_h or cur < end_h


class HealthObserver:
    """观测者早停熔断器：所有搜帖/发评/验存动作前置闸门与事后反馈中枢。"""

    def __init__(
        self,
        repo: WorkbenchRepo,
        policy: Optional[ObserverPolicy] = None,
    ) -> None:
        self.repo = repo
        self.policy = policy or ObserverPolicy()

    def _write_alert(
        self,
        *,
        platform: str,
        account_key: str,
        event_type: str,
        severity: str,
        message: str,
        note_id: str = "",
        draft_id: str = "",
        detail: Optional[Dict[str, Any]] = None,
        ts: Optional[int] = None,
    ) -> None:
        event_ts = int(ts if ts is not None else time.time())
        self.repo.append_observer_event(
            platform=platform,
            account_key=account_key,
            event_type=event_type,
            severity=severity,
            message=message,
            note_id=note_id,
            draft_id=draft_id,
            detail=detail,
            ts=event_ts,
        )
        if severity in ("warn", "critical") and self.policy.alert_log_path is not None:
            self._append_alert_file(event_ts, severity, platform, account_key, event_type, message)

    def _append_alert_file(
        self,
        ts: int,
        severity: str,
        platform: str,
        account_key: str,
        event_type: str,
        message: str,
    ) -> None:
        log_path = Path(self.policy.alert_log_path)  # type: ignore[arg-type]
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # 文件超过上限时保留后半部分，防止无限膨胀
            max_bytes = max(32 * 1024, int(self.policy.alert_log_max_bytes))
            if log_path.exists() and log_path.stat().st_size > max_bytes:
                raw_lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                log_path.write_text("\n".join(raw_lines[-200:]) + "\n", encoding="utf-8")

            dt_str = datetime.fromtimestamp(ts, tz=_BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
            icon = "🚨" if severity == "critical" else "⚠️"
            line = f"[{dt_str}] {icon} [{severity.upper()}] [{platform}:{account_key}] ({event_type}) {message}\n"
            with log_path.open("a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

    def _trip_account(
        self,
        account_key: str,
        platform: str,
        *,
        reason: str,
        event_type: str,
        note_id: str = "",
        draft_id: str = "",
        detail: Optional[Dict[str, Any]] = None,
        ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        updated = self.repo.update_account_health(
            account_key,
            health_state="tripped",
            risk_score=100,
            trip_reason=reason,
        )
        self._write_alert(
            platform=platform,
            account_key=account_key,
            event_type=event_type,
            severity="critical",
            message=f"触发硬熔断收手: {reason}",
            note_id=note_id,
            draft_id=draft_id,
            detail=detail,
            ts=ts,
        )
        return updated

    def _enter_cooling(
        self,
        account_key: str,
        platform: str,
        *,
        duration_sec: int,
        reason: str,
        event_type: str,
        risk_score: int,
        note_id: str = "",
        draft_id: str = "",
        detail: Optional[Dict[str, Any]] = None,
        ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        now = int(ts if ts is not None else time.time())
        until = now + max(60, int(duration_sec))
        updated = self.repo.update_account_health(
            account_key,
            health_state="cooling",
            risk_score=min(95, max(50, int(risk_score))),
            cooldown_until=until,
            trip_reason=reason,
        )
        hours = duration_sec / 3600.0
        self._write_alert(
            platform=platform,
            account_key=account_key,
            event_type=event_type,
            severity="critical",
            message=f"自动进入冷却 {hours:.1f} 小时: {reason}",
            note_id=note_id,
            draft_id=draft_id,
            detail=detail,
            ts=now,
        )
        return updated

    # ------------------------------------------------------------------
    # 1. 发前 / 搜前闸门检查（Preflight Check）
    # ------------------------------------------------------------------
    def preflight_check(
        self,
        account_key: str,
        platform: str = "xhs",
        action_type: str = "post",
        now_ts: Optional[int] = None,
        user_data_dir: str = "",
    ) -> GateDecision:
        """在搜帖(`scout`)或发评(`post`)前检查是否允许继续执行。"""
        now = int(now_ts if now_ts is not None else time.time())
        role = "poster" if action_type == "post" else "reader"
        health = self.repo.get_or_create_account_health(
            account_key,
            platform=platform,
            role=role,
            user_data_dir=user_data_dir,
        )
        if user_data_dir and health.get("user_data_dir") != user_data_dir:
            health = self.repo.update_account_health(account_key, user_data_dir=user_data_dir)

        state = str(health.get("health_state") or "healthy")
        risk = int(health.get("risk_score") or 0)
        trip_reason = str(health.get("trip_reason") or "")

        if state == "tripped":
            return GateDecision(
                allowed=False,
                health_state="tripped",
                risk_score=risk,
                reason=f"账号已硬熔断收手: {trip_reason or '存在高危风控或连续暗吞'}",
                advice="请先人工打开该账号在小红书 App/Web 确认无禁言与异常，排查原因后再调用 reset_circuit 解除熔断",
            )

        if state == "offline":
            return GateDecision(
                allowed=False,
                health_state="offline",
                risk_score=risk,
                reason=f"账号处于未登录/掉线状态: {trip_reason or 'Cookie 已失效'}",
                advice="请先用 login 动作重新扫码登录并保存凭证，再恢复运行",
            )

        if state == "cooling":
            cooldown_until = int(health.get("cooldown_until") or 0)
            if now < cooldown_until:
                wait_sec = cooldown_until - now
                return GateDecision(
                    allowed=False,
                    health_state="cooling",
                    risk_score=risk,
                    reason=f"账号处于自动冷却保护期（{trip_reason or '风控降温'}），剩余约 {wait_sec // 60 + 1} 分钟",
                    advice="等待冷却期结束或排查后人工 reset_circuit",
                    wait_seconds=wait_sec,
                )
            # 冷却期已满，自动切入 caution 试探恢复（刷新 recovery_at，避免旧样本再次立刻触发冷却死循环）
            health = self.repo.update_account_health(
                account_key,
                health_state="caution",
                risk_score=max(20, risk - 20),
                cooldown_until=0,
                recovery_at=now,
                trip_reason="",
            )
            state = "caution"
            risk = int(health["risk_score"])
            self._write_alert(
                platform=platform,
                account_key=account_key,
                event_type="cooling_ended",
                severity="info",
                message="冷却期结束，已自动降级为 caution 谨慎试探状态",
                ts=now,
            )

        if action_type != "post":
            return GateDecision(
                allowed=True,
                health_state=state,
                risk_score=risk,
                reason="拉取账号健康状态允许继续",
            )

        # 以下仅对发评 (`post`) 做强约束节律与验存门禁
        if self.policy.respect_quiet_hours and _is_in_quiet_hours(
            now, self.policy.quiet_hours_start, self.policy.quiet_hours_end
        ):
            return GateDecision(
                allowed=False,
                health_state=state,
                risk_score=risk,
                reason="当前处于深夜静默时段（00:30–07:30），为贴近真人作息禁止自动发评",
                advice="待白天正常活跃时段自动恢复",
            )

        unverified = self.repo.count_unverified_for_account(account_key)
        if unverified >= self.policy.max_unverified_backlog:
            return GateDecision(
                allowed=False,
                health_state=state,
                risk_score=risk,
                reason=f"已有 {unverified} 条已发评论尚未完成公开可见性验存（上限 {self.policy.max_unverified_backlog}）",
                advice="必须先运行 observe 动作确认上一条评论没有被暗吞，才允许继续发下一条",
            )

        survival_since = max(now - 86400, int(health.get("recovery_at") or 0))
        stats_24h = self.repo.get_verify_stats_since(account_key, survival_since)
        if (
            stats_24h["total"] >= self.policy.min_survival_samples_24h
            and stats_24h["survival_rate"] is not None
            and stats_24h["survival_rate"] < self.policy.min_survival_rate_24h
        ):
            rate_pct = int(round(stats_24h["survival_rate"] * 100))
            self._enter_cooling(
                account_key,
                platform,
                duration_sec=self.policy.survival_cooldown_sec,
                reason=f"近24小时评论公开存活率仅 {rate_pct}%（{stats_24h['alive']}/{stats_24h['total']}），低于 {int(self.policy.min_survival_rate_24h * 100)}%",
                event_type="low_survival_rate",
                risk_score=risk + 30,
                detail=stats_24h,
                ts=now,
            )
            return GateDecision(
                allowed=False,
                health_state="cooling",
                risk_score=min(95, risk + 30),
                reason=f"近24小时存活率仅 {rate_pct}% 触发自动冷却停手",
                advice="请检查近期评论是否包含平台敏感词或账号已被隐性限流",
                wait_seconds=self.policy.survival_cooldown_sec,
            )

        posts_1h = self.repo.count_posts_since(account_key, now - 3600)
        if posts_1h >= self.policy.max_posts_per_hour:
            return GateDecision(
                allowed=False,
                health_state=state,
                risk_score=risk,
                reason=f"近 1 小时已发评 {posts_1h} 条，已达每小时上限 ({self.policy.max_posts_per_hour})",
                advice="放慢节奏，稍后再试",
            )

        posts_24h = self.repo.count_posts_since(account_key, now - 86400)
        if posts_24h >= self.policy.max_posts_per_day:
            return GateDecision(
                allowed=False,
                health_state=state,
                risk_score=risk,
                reason=f"近 24 小时已发评 {posts_24h} 条，已达每日安全上限 ({self.policy.max_posts_per_day})",
                advice="今日发评额度已用完，明日再继续",
            )

        last_post_at = int(health.get("last_post_at") or 0)
        required_interval = int(self.policy.min_post_interval_sec)
        if state == "caution":
            required_interval = int(required_interval * self.policy.caution_interval_multiplier)
        elapsed = now - last_post_at
        if last_post_at > 0 and elapsed < required_interval:
            wait_sec = required_interval - elapsed
            return GateDecision(
                allowed=False,
                health_state=state,
                risk_score=risk,
                reason=f"距离上一条发评仅 {elapsed}s（当前要求至少间隔 {required_interval}s）",
                advice=f"请等待 {wait_sec}s 后再发",
                wait_seconds=wait_sec,
            )

        return GateDecision(
            allowed=True,
            health_state=state,
            risk_score=risk,
            reason="观测者放行：账号健康、节律与验存积压均处于安全区",
        )

    # ------------------------------------------------------------------
    # 2. 动作结果回流监控（Post / Verify / Scout）
    # ------------------------------------------------------------------
    def record_post_outcome(
        self,
        account_key: str,
        platform: str = "xhs",
        *,
        ok: bool,
        draft_id: str = "",
        note_id: str = "",
        error_code: str = "",
        message: str = "",
        is_offline: bool = False,
        is_risk_blocked: bool = False,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """记录发评结果，如遇验证码/禁言/频控/连续失败立刻早停降级或硬熔断。"""
        now = int(now_ts if now_ts is not None else time.time())
        health = self.repo.get_or_create_account_health(account_key, platform=platform, role="poster")
        msg_lower = str(message or "").lower()

        if ok:
            updated = self.repo.update_account_health(
                account_key,
                consecutive_failures=0,
                last_post_at=now,
            )
            self._write_alert(
                platform=platform,
                account_key=account_key,
                event_type="post_ok",
                severity="info",
                message="发评已提交成功，等待公开可见性验存",
                note_id=note_id,
                draft_id=draft_id,
                ts=now,
            )
            return updated

        if is_risk_blocked or error_code == "RISK_CONTROL_BLOCKED" or any(k in msg_lower for k in _HARD_TRIP_KEYWORDS):
            hits = int(health.get("consecutive_risk_hits") or 0) + 1
            self.repo.update_account_health(account_key, consecutive_risk_hits=hits)
            return self._trip_account(
                account_key,
                platform,
                reason=f"发评触发高危风控或禁言提示 ({error_code}: {message})",
                event_type="post_risk_tripped",
                note_id=note_id,
                draft_id=draft_id,
                detail={"error_code": error_code, "message": message},
                ts=now,
            )

        if is_offline or error_code == "ACCOUNT_OFFLINE":
            updated = self.repo.update_account_health(
                account_key,
                health_state="offline",
                trip_reason=message or "发评账号掉线",
            )
            self._write_alert(
                platform=platform,
                account_key=account_key,
                event_type="post_offline",
                severity="critical",
                message=f"发评账号掉线: {message}",
                note_id=note_id,
                draft_id=draft_id,
                ts=now,
            )
            return updated

        if any(k in msg_lower for k in _FREQ_COOLING_KEYWORDS):
            risk = int(health.get("risk_score") or 0) + 35
            return self._enter_cooling(
                account_key,
                platform,
                duration_sec=self.policy.failure_cooldown_sec,
                reason=f"触发平台频控提示 ({error_code}: {message})",
                event_type="post_rate_limited",
                risk_score=risk,
                note_id=note_id,
                draft_id=draft_id,
                ts=now,
            )

        failures = int(health.get("consecutive_failures") or 0) + 1
        risk = min(90, int(health.get("risk_score") or 0) + 20)
        if failures >= self.policy.failure_cooldown_threshold:
            self.repo.update_account_health(account_key, consecutive_failures=failures)
            return self._enter_cooling(
                account_key,
                platform,
                duration_sec=self.policy.failure_cooldown_sec,
                reason=f"连续 {failures} 次发评失败 ({error_code}: {message})",
                event_type="post_consecutive_failures",
                risk_score=risk,
                note_id=note_id,
                draft_id=draft_id,
                ts=now,
            )

        updated = self.repo.update_account_health(
            account_key,
            consecutive_failures=failures,
            risk_score=risk,
            health_state="caution" if health.get("health_state") == "healthy" else health.get("health_state"),
        )
        self._write_alert(
            platform=platform,
            account_key=account_key,
            event_type="post_failed",
            severity="warn",
            message=f"发评失败（第 {failures} 次）[{error_code}]: {message}",
            note_id=note_id,
            draft_id=draft_id,
            ts=now,
        )
        return updated

    def record_verify_outcome(
        self,
        account_key: str,
        platform: str = "xhs",
        *,
        verdict: str,
        draft_id: str = "",
        note_id: str = "",
        like_count: int = 0,
        replies_count: int = 0,
        error_code: str = "",
        message: str = "",
        is_risk_blocked: bool = False,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """记录公开可见性验存结果：连续暗吞立刻硬熔断收手；`inconclusive` 绝不误杀。"""
        now = int(now_ts if now_ts is not None else time.time())
        health = self.repo.get_or_create_account_health(account_key, platform=platform, role="poster")

        if verdict == "visible":
            new_risk = max(0, int(health.get("risk_score") or 0) - 10)
            new_state = str(health.get("health_state") or "healthy")
            if new_state == "caution" and new_risk <= 15:
                new_state = "healthy"
            updated = self.repo.update_account_health(
                account_key,
                health_state=new_state,
                risk_score=new_risk,
                consecutive_shadowbans=0,
                last_verify_at=now,
                trip_reason="",
            )
            self._write_alert(
                platform=platform,
                account_key=account_key,
                event_type="verify_alive",
                severity="info",
                message=f"验存确认公开可见（赞={like_count}，子回复={replies_count}）",
                note_id=note_id,
                draft_id=draft_id,
                ts=now,
            )
            if replies_count > 0:
                self._write_alert(
                    platform=platform,
                    account_key=account_key,
                    event_type="buyer_reply_detected",
                    severity="info",
                    message=f"评论下收到 {replies_count} 条新追问/回复，可准备二次承接",
                    note_id=note_id,
                    draft_id=draft_id,
                    detail={"replies_count": replies_count, "like_count": like_count},
                    ts=now,
                )
            return updated

        if verdict == "not_visible":
            sb_cnt = int(health.get("consecutive_shadowbans") or 0) + 1
            risk = min(100, int(health.get("risk_score") or 0) + 40)
            self.repo.update_account_health(
                account_key,
                consecutive_shadowbans=sb_cnt,
                risk_score=risk,
                last_verify_at=now,
            )
            if sb_cnt >= self.policy.shadowban_trip_threshold:
                return self._trip_account(
                    account_key,
                    platform,
                    reason=f"连续 {sb_cnt} 条评论在公开视角不可见（疑似系统暗吞）",
                    event_type="shadowban_tripped",
                    note_id=note_id,
                    draft_id=draft_id,
                    detail={"consecutive_shadowbans": sb_cnt},
                    ts=now,
                )

            survival_since = max(now - 86400, int(health.get("recovery_at") or 0))
            stats_24h = self.repo.get_verify_stats_since(account_key, survival_since)
            if (
                stats_24h["total"] >= self.policy.min_survival_samples_24h
                and stats_24h["survival_rate"] is not None
                and stats_24h["survival_rate"] < self.policy.min_survival_rate_24h
            ):
                return self._enter_cooling(
                    account_key,
                    platform,
                    duration_sec=self.policy.survival_cooldown_sec,
                    reason=f"单条被暗吞且近24h存活率跌破阈值 ({stats_24h['alive']}/{stats_24h['total']})",
                    event_type="shadowban_low_survival_cooling",
                    risk_score=risk,
                    note_id=note_id,
                    draft_id=draft_id,
                    detail=stats_24h,
                    ts=now,
                )

            updated = self.repo.update_account_health(
                account_key,
                health_state="caution",
                trip_reason="出现单次评论公开不可见，已自动降速为 caution",
            )
            self._write_alert(
                platform=platform,
                account_key=account_key,
                event_type="shadowban_warn",
                severity="warn",
                message=f"疑似暗吞告警（第 {sb_cnt} 次）：公开视角未找到刚发评论，已自动切换 caution 降速",
                note_id=note_id,
                draft_id=draft_id,
                ts=now,
            )
            return updated

        # verdict == "inconclusive" -> Fail-Closed，绝不计入暗吞
        updated = self.repo.update_account_health(account_key, last_verify_at=now)
        self._write_alert(
            platform=platform,
            account_key=account_key,
            event_type="verify_inconclusive",
            severity="warn" if is_risk_blocked else "info",
            message=f"验存未决（不计入暗吞）[{error_code}]: {message}",
            note_id=note_id,
            draft_id=draft_id,
            ts=now,
        )
        return updated

    def record_scout_outcome(
        self,
        account_key: str,
        platform: str = "xhs",
        *,
        ok: bool,
        items_count: int = 0,
        error_code: str = "",
        message: str = "",
        is_offline: bool = False,
        is_risk_blocked: bool = False,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """监控拉取（搜帖/看详情）健康状态，防止读号触发滑块或持续空搜。"""
        now = int(now_ts if now_ts is not None else time.time())
        health = self.repo.get_or_create_account_health(account_key, platform=platform, role="reader")

        if is_risk_blocked or error_code == "RISK_CONTROL_BLOCKED":
            return self._trip_account(
                account_key,
                platform,
                reason=f"拉取号触发风控验证码 ({error_code}: {message})",
                event_type="scout_risk_tripped",
                ts=now,
            )

        if is_offline or error_code == "ACCOUNT_OFFLINE":
            updated = self.repo.update_account_health(
                account_key,
                health_state="offline",
                trip_reason=message or "拉取号掉线",
            )
            self._write_alert(
                platform=platform,
                account_key=account_key,
                event_type="scout_offline",
                severity="critical",
                message=f"拉取号掉线: {message}",
                ts=now,
            )
            return updated

        if ok and items_count > 0:
            return self.repo.update_account_health(
                account_key,
                consecutive_empty_searches=0,
                risk_score=max(0, int(health.get("risk_score") or 0) - 5),
            )

        empty_cnt = int(health.get("consecutive_empty_searches") or 0) + 1
        next_state = str(health.get("health_state") or "healthy")
        if empty_cnt >= self.policy.empty_search_warn_threshold and next_state == "healthy":
            next_state = "caution"
            self._write_alert(
                platform=platform,
                account_key=account_key,
                event_type="scout_empty_anomaly",
                severity="warn",
                message=f"拉取号连续 {empty_cnt} 次空结果或异常 ({error_code}: {message})，已升级 caution",
                ts=now,
            )
        return self.repo.update_account_health(
            account_key,
            consecutive_empty_searches=empty_cnt,
            health_state=next_state,
        )

    # ------------------------------------------------------------------
    # 3. 人工恢复与健康总览报告
    # ------------------------------------------------------------------
    def reset_circuit(self, account_key: str, note: str = "人工确认排查后恢复") -> Dict[str, Any]:
        now = int(time.time())
        health = self.repo.get_or_create_account_health(account_key)
        updated = self.repo.update_account_health(
            account_key,
            health_state="healthy",
            risk_score=0,
            consecutive_failures=0,
            consecutive_shadowbans=0,
            consecutive_risk_hits=0,
            consecutive_empty_searches=0,
            cooldown_until=0,
            recovery_at=now,
            trip_reason="",
        )
        self._write_alert(
            platform=str(health.get("platform") or "xhs"),
            account_key=account_key,
            event_type="circuit_reset",
            severity="info",
            message=f"人工重置熔断/冷却状态: {note}",
        )
        return updated

    def build_health_report(self, platform: str = "xhs", now_ts: Optional[int] = None) -> Dict[str, Any]:
        now = int(now_ts if now_ts is not None else time.time())
        accounts = self.repo.list_account_health(platform=platform)
        enriched_accounts: List[Dict[str, Any]] = []
        for acc in accounts:
            akey = acc["account_key"]
            stats_24h = self.repo.get_verify_stats_since(akey, now - 86400)
            posts_1h = self.repo.count_posts_since(akey, now - 3600)
            posts_24h = self.repo.count_posts_since(akey, now - 86400)
            unverified = self.repo.count_unverified_for_account(akey)
            enriched_accounts.append(
                {
                    **acc,
                    "posts_1h": posts_1h,
                    "posts_24h": posts_24h,
                    "remaining_today": max(0, self.policy.max_posts_per_day - posts_24h),
                    "unverified_backlog": unverified,
                    "verify_stats_24h": stats_24h,
                }
            )

        alerts = self.repo.list_observer_events(limit=10, severity_in=("warn", "critical"))
        buyer_replies = [
            ev
            for ev in self.repo.list_observer_events(limit=20, severity_in=("info",))
            if ev.get("event_type") == "buyer_reply_detected"
        ][:5]

        pending_review_cnt = len(self.repo.list_drafts(status="pending_review", limit=100))
        approved_cnt = len(self.repo.list_drafts(status="approved", limit=100))
        unverified_cnt = len(self.repo.list_unverified_drafts(limit=100))

        return {
            "platform": platform,
            "checked_at": datetime.fromtimestamp(now, tz=_BJ_TZ).isoformat(timespec="seconds"),
            "accounts": enriched_accounts,
            "queues": {
                "pending_review_drafts": pending_review_cnt,
                "approved_drafts": approved_cnt,
                "unverified_posts": unverified_cnt,
            },
            "recent_alerts": alerts,
            "recent_buyer_replies": buyer_replies,
        }
