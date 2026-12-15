# -*- coding: utf-8 -*-
"""
拼多多多人团帮拼申请「成员名单匹配与自动核对」模块 (`repositories.group_help_auto_verify`)。
================================================================================
- 单一职责：仅负责解析并比对拼多多真实 `groupUserList` 与待审帮拼申请（含两轮择优配对与审计观察指标）；
- 全部发卡、驳回、已拼登记、退卡写库操作统一委托给唯一账本入口 `repositories.group_help_ledger`，
  彻底消除跨文件重复写库与账务漂移。
- 严格 Fail-Closed 铁律：
  1. 仅当拼多多接口返回有效 `groupUserList`（至少包含 1 条带昵称记录如团长）时才执行自动核对；
  2. 命中非团长（`isOwner!=True`）且非促销占位（`promote!=True`）的匹配昵称，且其 `payTime` 不早于
     团单发布前 300 秒、且还有未配对名额时，立刻确认发卡；
  3. 有效名单内未命中时，不分团长放卡还是平台新人卡、不做 45 秒延迟，一律立刻原子驳回（若拼错名字
     帮拼人可直接改名重交）。
================================================================================
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from models.group_help import (
    CLAIM_STATUS_PENDING,
    GROUP_STATUS_EXPIRED,
    GROUP_STATUS_FULL,
    HELPER_SOURCE_PDD_AUTO_REJECT,
    HELPER_SOURCE_PDD_AUTO_VERIFY,
    extract_verified_pdd_helper_members,
    score_pdd_nick_match,
)
from repositories.group_help_ledger import (
    refund_unreserved_escrow as refund_unreserved_escrow_on_close,
    settle_claim_confirmed,
    settle_claim_rejected,
)

_PRE_PUBLISH_PAY_GRACE_SECONDS = 300
_AUDIT_CLICK_BEFORE_GRACE_SEC = 300
_AUDIT_CLAIM_LONG_BEFORE_SEC = 1800
_AUDIT_MULTI_NICKS_THRESHOLD = 3


def _build_verify_audit_record(
    claim: Dict[str, Any], matched_nick: str, matched_pay_time: int
) -> Dict[str, Any]:
    """生成纯记录不拦截的审卡审计指标，留作后台异常排查依据。"""
    server_clicked = float(claim.get("server_clicked_at") or 0.0)
    anchor_ts = float(claim.get("first_created_at") or claim.get("created_at") or 0.0)
    distinct_nicks = int(claim.get("weekly_distinct_nicks_count") or 0)
    pt = int(matched_pay_time or 0)
    delta_click = (int(pt) - int(server_clicked)) if (pt > 0 and server_clicked > 0) else None
    delta_claim = (int(pt) - int(anchor_ts)) if (pt > 0 and anchor_ts > 0) else None
    flags: List[str] = []
    if delta_click is not None and delta_click < -_AUDIT_CLICK_BEFORE_GRACE_SEC:
        flags.append("pay_before_server_click")
    if delta_claim is not None and delta_claim < -_AUDIT_CLAIM_LONG_BEFORE_SEC:
        flags.append("pay_long_before_claim")
    if distinct_nicks >= _AUDIT_MULTI_NICKS_THRESHOLD:
        flags.append("multi_distinct_nicks_week")
    return {
        "matched_pdd_nick": str(matched_nick or ""),
        "matched_pay_time": pt,
        "pay_delta_from_click_sec": delta_click,
        "pay_delta_from_claim_sec": delta_claim,
        "weekly_distinct_nicks_count": distinct_nicks,
        "audit_flags": flags,
    }


def _has_valid_pdd_group_roster(group_info: Any) -> bool:
    """Fail-Closed 检查拼多多 `groupUserList` 是否返回了有效成员名单（至少包含 1 条带昵称记录，如团长）。"""
    if not isinstance(group_info, dict):
        return False
    raw_list = group_info.get("groupUserList")
    if not isinstance(raw_list, list) or not raw_list:
        return False
    return any(
        isinstance(item, dict) and bool(str(item.get("nickName") or "").strip())
        for item in raw_list
    )


def _match_tier_label(score: int) -> str:
    if score >= 100:
        return "exact"
    if score >= 90:
        return "core"
    if score >= 85:
        return "masked_phone"
    return "fuzzy"


def _collect_pending_claims(claims_col: Any, group_order_id: str) -> List[Dict[str, Any]]:
    cursor = claims_col.find(
        {"group_order_id": group_order_id, "status": CLAIM_STATUS_PENDING},
        {"_id": 0},
    )
    items = [dict(c) for c in list(cursor) if isinstance(c, dict)]
    items.sort(key=lambda c: float(c.get("created_at") or 0))
    return items


def auto_verify_group_claims_from_pdd_members(
    groups_col: Any,
    claims_col: Any,
    users_col: Any,
    *,
    group_order_id: str,
    group_info: Dict[str, Any],
    now_ts: Optional[float] = None,
    dry_run: bool = False,
    decrement_remain: bool = False,
) -> Dict[str, Any]:
    """根据拼多多真实 `groupUserList` 对待核对领卡申请执行正向匹配并委托统一账本发卡/驳回。"""
    now = float(now_ts if now_ts is not None else time.time())
    gid = str(group_order_id or "").strip()
    report: Dict[str, Any] = {
        "group_order_id": gid,
        "candidates": 0,
        "verified": 0,
        "would_verify": 0,
        "rejected": 0,
        "would_reject": 0,
        "skipped": 0,
        "details": [],
    }
    if not gid or groups_col is None or claims_col is None or users_col is None:
        return report

    if not _has_valid_pdd_group_roster(group_info):
        return report

    pending_claims = _collect_pending_claims(claims_col, gid)
    if not pending_claims:
        return report

    group_doc = groups_col.find_one({"group_order_id": gid}, {"_id": 0})
    if not isinstance(group_doc, dict):
        return report

    members = extract_verified_pdd_helper_members(group_info)
    group_created_at = float(group_doc.get("created_at") or 0)
    eligible_members: List[Dict[str, Any]] = []
    for member in members:
        pay_time = int(member.get("pay_time") or 0)
        if (
            pay_time > 0
            and group_created_at > 0
            and pay_time < group_created_at - _PRE_PUBLISH_PAY_GRACE_SECONDS
        ):
            continue
        if str(member.get("norm_nick") or ""):
            eligible_members.append(member)

    pdd_status_raw = group_info.get("groupStatus") if isinstance(group_info, dict) else None
    pdd_group_closed = (
        str(pdd_status_raw).strip() in ("1", "2")
        if pdd_status_raw is not None
        else False
    )

    used_indices: set[int] = set()

    def _pick_best_member(
        helper_nick: Any,
        min_score: int,
        *,
        exact_pay_time: int = 0,
    ) -> Tuple[Optional[int], int]:
        best_idx: Optional[int] = None
        best_score = 0
        best_pay = 10**18
        for idx, member in enumerate(eligible_members):
            if idx in used_indices:
                continue
            pt = int(member.get("pay_time") or 0)
            if exact_pay_time > 0 and pt != exact_pay_time:
                continue
            sc = score_pdd_nick_match(helper_nick, member.get("nick_name"))
            if sc < min_score:
                continue
            if sc > best_score or (sc == best_score and pt < best_pay):
                best_idx = idx
                best_score = sc
                best_pay = pt
        return best_idx, best_score

    for ch in group_doc.get("confirmed_helpers") or []:
        if isinstance(ch, dict):
            ch_pt = int(ch.get("pay_time") or 0)
            idx = None
            if ch_pt > 0:
                idx, _sc = _pick_best_member(
                    ch.get("pdd_nick"), min_score=60, exact_pay_time=ch_pt
                )
            if idx is None:
                idx, _sc = _pick_best_member(ch.get("pdd_nick"), min_score=60)
            if idx is not None:
                used_indices.add(idx)

    # 两轮择优配对：第一轮优先精确/核心骨架/脱敏手机号(>=85)，第二轮再分配轻微笔误容错(>=60)
    assignments: Dict[str, Tuple[int, int]] = {}
    for min_sc in (85, 60):
        for cl in pending_claims:
            cid = str(cl.get("claim_id") or "").strip()
            helper_nick = str(cl.get("helper_pdd_nick") or "").strip()
            if not cid or not helper_nick or cid in assignments:
                continue
            idx, sc = _pick_best_member(helper_nick, min_score=min_sc)
            if idx is not None:
                used_indices.add(idx)
                assignments[cid] = (idx, sc)

    report["candidates"] = len(pending_claims)
    sim_escrow = max(0, int(group_doc.get("escrow_cards") or 0))
    group_has_reward_tier = int(group_doc.get("reward_per_helper") or 0) > 0

    for cl in pending_claims:
        cid = str(cl.get("claim_id") or "").strip()
        helper_uid = str(cl.get("helper_uid") or "").strip()
        helper_nick = str(cl.get("helper_pdd_nick") or "").strip()
        reward_cards = max(1, int(cl.get("reward_cards") or 1))
        is_starter_bonus = bool(cl.get("is_starter_bonus"))
        assigned = assignments.get(cid)
        if not cid:
            report["skipped"] += 1
            continue
        if assigned is None:
            reject_reason = (
                "pdd_group_closed"
                if pdd_group_closed
                else "unmatched_in_pdd_roster"
            )
            if dry_run:
                report["would_reject"] += 1
                report["details"].append(
                    {
                        "claim_id": cid,
                        "helper_uid": helper_uid,
                        "helper_pdd_nick": helper_nick,
                        "matched_pdd_nick": "",
                        "match_tier": "",
                        "reward_cards": reward_cards,
                        "is_starter_bonus": is_starter_bonus,
                        "reject_reason": reject_reason,
                        "action": "would_reject",
                    }
                )
                continue
            rejected_doc = settle_claim_rejected(
                claims_col,
                claim_id=cid,
                resolve_by_uid="pdd_inspector",
                resolve_source=HELPER_SOURCE_PDD_AUTO_REJECT,
                now=now,
            )
            if rejected_doc is None:
                report["skipped"] += 1
                continue
            report["rejected"] += 1
            report["details"].append(
                {
                    "claim_id": cid,
                    "helper_uid": helper_uid,
                    "helper_pdd_nick": helper_nick,
                    "matched_pdd_nick": "",
                    "match_tier": "",
                    "reward_cards": reward_cards,
                    "is_starter_bonus": is_starter_bonus,
                    "reject_reason": reject_reason,
                    "action": "rejected",
                }
            )
            continue

        member_idx, match_score = assigned
        matched_nick = str(eligible_members[member_idx].get("nick_name") or "")
        matched_pay_time = int(eligible_members[member_idx].get("pay_time") or 0)
        match_tier = _match_tier_label(match_score)
        audit_info = _build_verify_audit_record(cl, matched_nick, matched_pay_time)

        if dry_run:
            if not is_starter_bonus:
                if sim_escrow >= reward_cards:
                    sim_escrow -= reward_cards
                elif not group_has_reward_tier:
                    report["skipped"] += 1
                    continue
            report["would_verify"] += 1
            report["details"].append(
                {
                    "claim_id": cid,
                    "helper_uid": helper_uid,
                    "helper_pdd_nick": helper_nick,
                    "matched_pdd_nick": matched_nick,
                    "matched_pay_time": audit_info["matched_pay_time"],
                    "pay_delta_from_click_sec": audit_info["pay_delta_from_click_sec"],
                    "pay_delta_from_claim_sec": audit_info["pay_delta_from_claim_sec"],
                    "weekly_distinct_nicks_count": audit_info["weekly_distinct_nicks_count"],
                    "audit_flags": audit_info["audit_flags"],
                    "match_tier": match_tier,
                    "reward_cards": reward_cards,
                    "is_starter_bonus": is_starter_bonus,
                    "action": "would_verify",
                }
            )
            continue

        settle_res = settle_claim_confirmed(
            groups_col,
            claims_col,
            users_col,
            claim=cl,
            group_doc=group_doc,
            resolve_by_uid="pdd_inspector",
            resolve_source=HELPER_SOURCE_PDD_AUTO_VERIFY,
            now=now,
            decrement_remain=decrement_remain,
            pay_time=matched_pay_time,
            extra_claim_fields={
                "matched_pdd_nick": audit_info["matched_pdd_nick"],
                "matched_pay_time": audit_info["matched_pay_time"],
                "pay_delta_from_click_sec": audit_info["pay_delta_from_click_sec"],
                "pay_delta_from_claim_sec": audit_info["pay_delta_from_claim_sec"],
                "audit_flags": audit_info["audit_flags"],
            },
        )
        if not settle_res["ok"]:
            report["skipped"] += 1
            continue
        if isinstance(settle_res.get("group"), dict):
            group_doc = settle_res["group"]

        report["verified"] += 1
        report["details"].append(
            {
                "claim_id": cid,
                "helper_uid": helper_uid,
                "helper_pdd_nick": helper_nick,
                "matched_pdd_nick": matched_nick,
                "matched_pay_time": audit_info["matched_pay_time"],
                "pay_delta_from_click_sec": audit_info["pay_delta_from_click_sec"],
                "pay_delta_from_claim_sec": audit_info["pay_delta_from_claim_sec"],
                "weekly_distinct_nicks_count": audit_info["weekly_distinct_nicks_count"],
                "audit_flags": audit_info["audit_flags"],
                "match_tier": match_tier,
                "reward_cards": reward_cards,
                "is_starter_bonus": is_starter_bonus,
                "action": "verified",
            }
        )

    if (
        not dry_run
        and report["rejected"] > 0
        and str(group_doc.get("group_status") or "") in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED)
    ):
        refund_unreserved_escrow_on_close(
            groups_col, claims_col, users_col, group_order_id=gid, now_ts=now
        )

    return report


__all__ = [
    "auto_verify_group_claims_from_pdd_members",
    "refund_unreserved_escrow_on_close",
]
