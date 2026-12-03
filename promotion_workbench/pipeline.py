# -*- coding: utf-8 -*-
"""
`promotion_workbench` 全链路推广与观测者闭环编排引擎。
=============================================================
串联 5 个低耦合阶段，每个阶段都可独立运行或组合调度：
1. sync_catalog   : 从供给插件同步高可靠好价标的到 SQLite
2. scout_xhs      : 用拉取号搜帖 + 拉详情/评论区（含楼中楼）抽高意向机会入库
3. analyze_pending: 纯离线两步漏斗（规则初筛 → AI 生成客观算价 → SafetyGate 硬门禁）
4. dispatch_approved: 发前双闸门（Observer 熔断检查 + SafetyGate）低频发评
5. observe_and_verify: 用独立视角回查公开可见性、收集追问信号并触发早停熔断
"""
from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from .brain.matcher import (
    extract_opportunities_from_detail,
    generate_objective_draft,
    prefilter_and_rank_targets,
)
from .catalog.base import CatalogProvider
from .observer.monitor import HealthObserver
from .platforms.base import PublicPlatformActions
from .platforms.xhs import XhsActions
from .safety_gate import check_comment_safety
from .storage.repo import WorkbenchRepo, account_key_for_dir


class PromotionPipeline:
    """全链路推广编排引擎（强绑定观测者早停保护）。"""

    def __init__(
        self,
        *,
        repo: Optional[WorkbenchRepo] = None,
        observer: Optional[HealthObserver] = None,
        actions: Optional[PublicPlatformActions] = None,
    ) -> None:
        self.repo = repo or WorkbenchRepo()
        self.observer = observer or HealthObserver(self.repo)
        self.actions = actions or XhsActions()

    # ------------------------------------------------------------------
    # 1. 同步标的目录
    # ------------------------------------------------------------------
    def sync_catalog(self, provider: CatalogProvider, limit: int = 30) -> Dict[str, Any]:
        targets = provider.load_targets(limit=limit)
        written = self.repo.upsert_catalog_targets([t.to_dict() for t in targets])
        return {
            "ok": True,
            "source": getattr(provider, "source_name", "unknown"),
            "synced_count": written,
            "sample_keywords": [kw for t in targets[:5] for kw in t.search_keywords[:1]],
        }

    # ------------------------------------------------------------------
    # 2. 拉取端：搜帖 + 拉完整评论区（发现高意向楼层机会）
    # ------------------------------------------------------------------
    def _collect_search_keywords(self, max_keywords: int) -> List[str]:
        kws: List[str] = []
        for t in self.repo.list_active_targets(limit=50):
            for kw in t.get("search_keywords") or []:
                clean = str(kw or "").strip()
                if clean and clean not in kws:
                    kws.append(clean)
                    if len(kws) >= max_keywords:
                        return kws
        return kws

    def scout_xhs(
        self,
        reader_dir: Union[str, Path],
        *,
        keywords: Optional[Sequence[str]] = None,
        max_keywords: int = 3,
        notes_per_keyword: int = 5,
        max_comments_per_note: int = 20,
        sort: str = "latest",
        note_type: str = "image",
        headless: bool = True,
    ) -> Dict[str, Any]:
        platform = self.actions.platform_code or "xhs"
        reader_key = account_key_for_dir(reader_dir, platform=platform)
        gate = self.observer.preflight_check(
            reader_key,
            platform=platform,
            action_type="scout",
            user_data_dir=str(reader_dir),
        )
        if not gate.allowed:
            return {
                "ok": False,
                "aborted": True,
                "gate": gate.to_dict(),
                "message": gate.reason,
            }

        kw_list = [str(k).strip() for k in (keywords or []) if str(k).strip()]
        if not kw_list:
            kw_list = self._collect_search_keywords(max(1, int(max_keywords)))
        if not kw_list:
            return {
                "ok": False,
                "message": "没有可用的搜索关键词，请先 sync_catalog 或显式传入 keywords",
            }

        searched_notes = 0
        fetched_details = 0
        new_opps = 0
        note_opps = 0
        comment_opps = 0
        early_stopped = False
        stop_reason = ""

        for kw in kw_list[: max(1, int(max_keywords))]:
            sr = self.actions.search_notes(
                keyword=kw,
                user_data_dir=reader_dir,
                limit=notes_per_keyword,
                sort=sort,
                note_type=note_type,
                headless=headless,
            )
            health = self.observer.record_scout_outcome(
                reader_key,
                platform=platform,
                ok=sr.ok,
                items_count=len(sr.items),
                error_code=sr.error_code,
                message=sr.message,
                is_offline=sr.is_offline,
                is_risk_blocked=sr.is_risk_blocked,
            )
            if sr.is_risk_blocked or sr.is_offline or health.get("health_state") in ("tripped", "offline"):
                early_stopped = True
                stop_reason = sr.message or f"拉取账号触发保护中止: {health.get('health_state')}"
                break
            if not sr.ok:
                continue

            searched_notes += len(sr.items)
            for item in sr.items:
                dr = self.actions.get_note_detail(
                    note_url=item.note_url,
                    user_data_dir=reader_dir,
                    fetch_comments=True,
                    max_comments=max_comments_per_note,
                    headless=headless,
                )
                if dr.is_risk_blocked or dr.is_offline:
                    self.observer.record_scout_outcome(
                        reader_key,
                        platform=platform,
                        ok=False,
                        error_code=dr.error_code,
                        message=dr.message,
                        is_offline=dr.is_offline,
                        is_risk_blocked=dr.is_risk_blocked,
                    )
                    early_stopped = True
                    stop_reason = dr.message
                    break
                if not dr.ok or dr.detail is None:
                    continue

                fetched_details += 1
                opps = extract_opportunities_from_detail(dr.detail, matched_keyword=kw)
                for opp in opps:
                    created = self.repo.upsert_opportunity(opp)
                    if created:
                        new_opps += 1
                    if opp["opp_type"] == "comment":
                        comment_opps += 1
                    else:
                        note_opps += 1

            if early_stopped:
                break

        return {
            "ok": not early_stopped,
            "early_stopped": early_stopped,
            "stop_reason": stop_reason,
            "keywords_used": kw_list[: max(1, int(max_keywords))],
            "searched_notes": searched_notes,
            "fetched_details": fetched_details,
            "new_opportunities": new_opps,
            "comment_opportunities_seen": comment_opps,
            "note_opportunities_seen": note_opps,
        }

    # ------------------------------------------------------------------
    # 3. 分析端：离线两步漏斗 + SafetyGate 生成草稿
    # ------------------------------------------------------------------
    def analyze_pending(
        self,
        *,
        limit: int = 10,
        auto_approve: bool = False,
        min_match_score: int = 75,
        llm_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        targets = self.repo.list_active_targets(limit=80)
        if not targets:
            return {"ok": False, "message": "本地标的目录为空，请先执行 sync_catalog"}

        pending_opps = self.repo.list_pending_opportunities(limit=limit)
        stats = {
            "ok": True,
            "scanned": len(pending_opps),
            "filtered_out": 0,
            "ai_skipped": 0,
            "safety_rejected": 0,
            "drafted_pending_review": 0,
            "drafted_approved": 0,
            "draft_ids": [],
        }

        for opp in pending_opps:
            opp_id = opp["opp_id"]
            passed_prefilter, reason, candidates = prefilter_and_rank_targets(opp, targets, top_k=3)
            if not passed_prefilter:
                self.repo.mark_opportunity_status(opp_id, "filtered_out", reason)
                stats["filtered_out"] += 1
                continue

            decision = generate_objective_draft(opp, candidates, llm_fn=llm_fn)
            violations = decision.get("safety_violations") or []
            if not decision.get("should_reply"):
                if violations and decision.get("content"):
                    # AI 生成了文案但未通过硬门禁，留存拒绝审计记录
                    did = self.repo.upsert_draft(
                        {
                            "opp_id": opp_id,
                            "target_id": decision.get("target_id") or "",
                            "platform": opp["platform"],
                            "note_id": opp["note_id"],
                            "note_url": opp["note_url"],
                            "reply_to_comment_id": opp.get("target_comment_id") or "",
                            "content": decision["content"],
                            "ai_reason": decision.get("reason") or "",
                            "match_score": decision.get("match_score") or 0,
                            "safety_passed": False,
                            "safety_violations": violations,
                            "status": "rejected",
                        }
                    )
                    self.repo.mark_opportunity_status(opp_id, "safety_rejected", "; ".join(violations))
                    stats["safety_rejected"] += 1
                    stats["draft_ids"].append(did)
                else:
                    self.repo.mark_opportunity_status(opp_id, "skipped", decision.get("reason") or "AI 判定跳过")
                    stats["ai_skipped"] += 1
                continue

            match_score = int(decision.get("match_score") or 0)
            draft_status = "approved" if (auto_approve and match_score >= int(min_match_score)) else "pending_review"
            did = self.repo.upsert_draft(
                {
                    "opp_id": opp_id,
                    "target_id": decision["target_id"],
                    "platform": opp["platform"],
                    "note_id": opp["note_id"],
                    "note_url": opp["note_url"],
                    "reply_to_comment_id": opp.get("target_comment_id") or "",
                    "content": decision["content"],
                    "ai_reason": decision.get("reason") or "",
                    "match_score": match_score,
                    "safety_passed": True,
                    "safety_violations": [],
                    "status": draft_status,
                }
            )
            self.repo.mark_opportunity_status(opp_id, "drafted", "")
            if draft_status == "approved":
                stats["drafted_approved"] += 1
            else:
                stats["drafted_pending_review"] += 1
            stats["draft_ids"].append(did)

        return stats

    def list_drafts(self, status: str = "pending_review", limit: int = 20) -> List[Dict[str, Any]]:
        return self.repo.list_drafts(status=status, limit=limit)

    def approve_drafts(self, draft_ids: Sequence[str]) -> int:
        return self.repo.approve_drafts(draft_ids)

    def reject_drafts(self, draft_ids: Sequence[str], reason: str = "") -> int:
        return self.repo.reject_drafts(draft_ids, reason=reason)

    # ------------------------------------------------------------------
    # 4. 动作端：双闸门保护下的低频发送
    # ------------------------------------------------------------------
    def dispatch_approved(
        self,
        poster_dir: Union[str, Path],
        *,
        dry_run: bool = True,
        max_posts: int = 1,
        headless: bool = False,
    ) -> Dict[str, Any]:
        platform = self.actions.platform_code or "xhs"
        poster_key = account_key_for_dir(poster_dir, platform=platform)
        approved = self.repo.list_drafts(status="approved", limit=max(1, int(max_posts)))

        summary: Dict[str, Any] = {
            "ok": True,
            "dry_run": bool(dry_run),
            "account_key": poster_key,
            "queued_approved": len(approved),
            "attempted": 0,
            "sent_ok": 0,
            "failed": 0,
            "early_stopped": False,
            "stop_reason": "",
            "results": [],
        }
        if not approved:
            summary["stop_reason"] = "当前没有状态为 approved 的待发草稿"
            return summary

        for draft in approved:
            did = draft["draft_id"]
            gate = self.observer.preflight_check(
                poster_key,
                platform=platform,
                action_type="post",
                user_data_dir=str(poster_dir),
            )
            if not gate.allowed:
                summary["early_stopped"] = True
                summary["stop_reason"] = gate.reason
                summary["gate"] = gate.to_dict()
                if not dry_run:
                    self.observer._write_alert(
                        platform=platform,
                        account_key=poster_key,
                        event_type="dispatch_aborted",
                        severity="warn",
                        message=f"观测者拦截发评: {gate.reason}",
                        note_id=draft["note_id"],
                        draft_id=did,
                    )
                break

            safety = check_comment_safety(draft["content"])
            if not safety.passed:
                self.repo.update_draft_post_result(
                    did,
                    status="rejected",
                    account_key=poster_key,
                    error_code="SAFETY_GATE_BLOCKED",
                    error_message="; ".join(safety.violations),
                )
                summary["failed"] += 1
                summary["results"].append({"draft_id": did, "ok": False, "error_code": "SAFETY_GATE_BLOCKED", "violations": safety.violations})
                continue

            summary["attempted"] += 1
            res = self.actions.post_comment(
                note_url=draft["note_url"],
                content=draft["content"],
                user_data_dir=poster_dir,
                reply_to_comment_id=draft.get("reply_to_comment_id") or "",
                dry_run=dry_run,
                headless=headless,
            )
            summary["results"].append(res.to_dict())

            if dry_run:
                if res.ok:
                    summary["sent_ok"] += 1
                else:
                    summary["failed"] += 1
                continue

            health = self.observer.record_post_outcome(
                poster_key,
                platform=platform,
                ok=res.ok,
                draft_id=did,
                note_id=draft["note_id"],
                error_code=res.error_code,
                message=res.message,
                is_offline=res.is_offline,
                is_risk_blocked=res.is_risk_blocked,
            )

            if res.ok:
                self.repo.update_draft_post_result(
                    did,
                    status="posted_unverified",
                    account_key=poster_key,
                    posted_comment_id=res.comment_id,
                )
                summary["sent_ok"] += 1
            else:
                self.repo.update_draft_post_result(
                    did,
                    status="post_failed",
                    account_key=poster_key,
                    error_code=res.error_code,
                    error_message=res.message,
                )
                summary["failed"] += 1

            if health.get("health_state") in ("tripped", "cooling", "offline"):
                summary["early_stopped"] = True
                summary["stop_reason"] = f"触发观测者保护（{health.get('health_state')}）: {health.get('trip_reason')}"
                break

        summary["ok"] = not summary["early_stopped"]
        return summary

    # ------------------------------------------------------------------
    # 5. 观测验存端：独立视角回查暗吞 + 收集追问 + 熔断收手
    # ------------------------------------------------------------------
    def observe_and_verify(
        self,
        viewer_dir: Union[str, Path] = "",
        *,
        poster_dir: Union[str, Path] = "",
        min_age_sec: int = 180,
        max_checks: int = 5,
        max_comments: int = 30,
        headless: bool = True,
    ) -> Dict[str, Any]:
        platform = self.actions.platform_code or "xhs"
        v_raw = str(viewer_dir or "").strip()
        p_raw = str(poster_dir or "").strip()
        if v_raw and p_raw:
            v_norm = os.path.normcase(os.path.abspath(str(Path(v_raw).expanduser())))
            p_norm = os.path.normcase(os.path.abspath(str(Path(p_raw).expanduser())))
            if v_norm == p_norm:
                return {
                    "ok": False,
                    "error_code": "SAME_ACCOUNT_VERIFY_FORBIDDEN",
                    "message": "禁止使用发评账号自己验存（避免“仅自己可见”自检幻觉），请传入独立读号或留空使用无痕视角",
                }

        cutoff = int(time.time()) - max(0, int(min_age_sec))
        pending = self.repo.list_unverified_drafts(max_posted_before=cutoff, limit=max(1, int(max_checks)))
        out: Dict[str, Any] = {
            "ok": True,
            "checked": 0,
            "visible": 0,
            "not_visible": 0,
            "inconclusive": 0,
            "circuit_tripped": False,
            "early_stopped": False,
            "items": [],
        }
        if not pending:
            out["message"] = "当前没有满足等待时间窗口的待验存评论"
            return out

        for draft in pending:
            did = draft["draft_id"]
            akey = draft.get("account_key") or account_key_for_dir(poster_dir or "unknown", platform=platform)
            vr = self.actions.verify_comment_visible(
                note_url=draft["note_url"],
                comment_id=draft.get("posted_comment_id") or "",
                expected_text=draft["content"],
                viewer_user_data_dir=v_raw,
                max_comments=max_comments,
                headless=headless,
            )
            out["checked"] += 1
            out["items"].append({"draft_id": did, **vr.to_dict()})

            if vr.verdict == "visible":
                out["visible"] += 1
                self.repo.update_draft_verify_result(
                    did,
                    status="verified_alive",
                    verify_verdict="visible",
                    like_count=vr.like_count,
                    replies=[r.to_dict() for r in vr.replies],
                )
            elif vr.verdict == "not_visible":
                out["not_visible"] += 1
                self.repo.update_draft_verify_result(
                    did,
                    status="shadowbanned",
                    verify_verdict="not_visible",
                    error_code="SHADOWBANNED",
                    error_message=vr.message,
                )
            else:
                out["inconclusive"] += 1

            health = self.observer.record_verify_outcome(
                akey,
                platform=platform,
                verdict=vr.verdict,
                draft_id=did,
                note_id=draft["note_id"],
                like_count=vr.like_count,
                replies_count=len(vr.replies),
                error_code=vr.error_code,
                message=vr.message,
                is_risk_blocked=vr.is_risk_blocked,
            )
            if health.get("health_state") == "tripped":
                out["circuit_tripped"] = True
                out["early_stopped"] = True
            elif health.get("health_state") == "cooling":
                out["early_stopped"] = True

        return out

    # ------------------------------------------------------------------
    # 6. 报告与人工重置
    # ------------------------------------------------------------------
    def health_report(self, platform: str = "xhs") -> Dict[str, Any]:
        return self.observer.build_health_report(platform=platform)

    def reset_account_circuit(
        self,
        user_data_dir: Union[str, Path],
        *,
        platform: str = "xhs",
        note: str = "人工确认排查后恢复",
    ) -> Dict[str, Any]:
        akey = account_key_for_dir(user_data_dir, platform=platform)
        return self.observer.reset_circuit(akey, note=note)
