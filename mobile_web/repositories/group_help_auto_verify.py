# -*- coding: utf-8 -*-
"""
拼多多多人团帮拼申请「并行自动核对」与「退卡防漏」独立 SSOT 结算模块 (`repositories.group_help_auto_verify`)。
================================================================================
- 轻量独立设计：仅依赖标准库、`pymongo.ReturnDocument` 与 `models.group_help` 契约，不引入 `config`/OpenCV/FastAPI；
  因而服务端 `GroupHelpService` 与独立离线巡检脚本 `scripts/group_help_pdd_inspector.py` 复用同一份原子账务实现。
- 严格 Fail-Closed 正向确认与新手局精确防薅铁律：
  1. 仅当 `groupUserList` 中存在非团长（`isOwner!=True`）且非促销占位（`promote!=True`）的匹配昵称，
     且其 `payTime` 不早于团单发布前 300 秒、且还有未配对名额时，才原子将 `pending` 申请流转为 `confirmed` 并划转托管卡；
  2. 团长悬赏卡单（`is_starter_bonus=False`）永远不做“自动驳回”：未匹配到一律保持 `pending`，交由团长人工核对或 24h 兜底；
  3. 仅针对「0 托管新手平台出卡单（`is_starter_bonus=True`）」：一旦拿到包含有效成员记录的 `groupUserList` 且未匹配到，立即（首次 ~8s 巡检即执行）自动原子驳回；
  4. 作为旁路增强“雪中送炭”能力，外部巡检停跑或未查到数据时不影响主链路正常运行。
================================================================================
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from pymongo import ReturnDocument

from models.group_help import (
    CLAIM_STATUS_CONFIRMED,
    CLAIM_STATUS_PENDING,
    CLAIM_STATUS_REJECTED,
    HELPER_SOURCE_PDD_AUTO_REJECT,
    HELPER_SOURCE_PDD_AUTO_VERIFY,
    INITIAL_HELP_CARD_BALANCE,
    MAX_HELP_CARD_BALANCE,
    extract_verified_pdd_helper_members,
    normalize_pdd_nick_for_match,
    score_pdd_nick_match,
)

_PRE_PUBLISH_PAY_GRACE_SECONDS = 300
_STARTER_AUTO_REJECT_GRACE_SECONDS = 45.0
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


def _unfreeze_or_consume_owner_cards(
    users_col: Any,
    owner_uid: str,
    amount: int,
    *,
    refund_to_balance: bool,
) -> None:
    """消费团长冻结额度；若 `refund_to_balance=True` 同时退回可用余额（受持卡上限保护）。"""
    clean_uid = str(owner_uid or "").strip()
    amt = max(0, int(amount or 0))
    if not clean_uid or amt <= 0:
        return
    owner_doc = users_col.find_one({"uid": clean_uid}, {"_id": 0})
    if not isinstance(owner_doc, dict):
        return
    cur_frozen = max(0, int(owner_doc.get("help_card_frozen") or 0))
    actual = min(amt, cur_frozen)
    if actual <= 0:
        return
    inc_fields: Dict[str, int] = {"help_card_frozen": -actual}
    if refund_to_balance:
        if owner_doc.get("help_card_balance") is None:
            users_col.update_one(
                {"uid": clean_uid, "help_card_balance": None},
                {"$set": {"help_card_balance": INITIAL_HELP_CARD_BALANCE}},
            )
        inc_fields["help_card_balance"] = actual
    users_col.find_one_and_update(
        {"uid": clean_uid, "help_card_frozen": {"$gte": actual}},
        {"$inc": inc_fields},
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )


def _grant_helper_cards(users_col: Any, helper_uid: str, amount: int) -> None:
    clean_uid = str(helper_uid or "").strip()
    amt = max(0, int(amount or 0))
    if not clean_uid or amt <= 0:
        return
    helper_doc = users_col.find_one({"uid": clean_uid}, {"_id": 0})
    if not isinstance(helper_doc, dict):
        return
    if helper_doc.get("help_card_balance") is None:
        users_col.update_one(
            {"uid": clean_uid, "help_card_balance": None},
            {
                "$set": {
                    "help_card_balance": INITIAL_HELP_CARD_BALANCE,
                    "help_card_frozen": max(0, int(helper_doc.get("help_card_frozen") or 0)),
                }
            },
        )
        cur_bal = INITIAL_HELP_CARD_BALANCE
    else:
        cur_bal = max(0, int(helper_doc.get("help_card_balance") or 0))
    delta = max(0, min(amt, int(MAX_HELP_CARD_BALANCE) - cur_bal))
    if delta <= 0:
        return
    users_col.find_one_and_update(
        {"uid": clean_uid},
        {"$inc": {"help_card_balance": delta}},
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )


def _record_confirmed_helper_entry(
    groups_col: Any,
    group_order_id: str,
    *,
    pdd_nick: str,
    helper_uid: str,
    now: float,
    decrement_remain: bool,
    pay_time: int = 0,
) -> None:
    group_doc = groups_col.find_one({"group_order_id": group_order_id}, {"_id": 0})
    if not isinstance(group_doc, dict):
        return
    helpers = list(group_doc.get("confirmed_helpers") or [])
    clean_uid = str(helper_uid or "").strip()
    norm_nick = normalize_pdd_nick_for_match(pdd_nick)
    exists = False
    for h in helpers:
        if not isinstance(h, dict):
            continue
        existing_uid = str(h.get("uid") or h.get("helper_uid") or "").strip()
        if clean_uid and existing_uid:
            if existing_uid == clean_uid:
                exists = True
                break
        elif normalize_pdd_nick_for_match(h.get("pdd_nick")) == norm_nick:
            exists = True
            break
    if not exists:
        entry: Dict[str, Any] = {
            "pdd_nick": pdd_nick,
            "uid": clean_uid,
            "source": HELPER_SOURCE_PDD_AUTO_VERIFY,
            "confirmed_at": int(now),
        }
        if int(pay_time or 0) > 0:
            entry["pay_time"] = int(pay_time)
        helpers.append(entry)
        helpers = helpers[-20:]
    set_fields: Dict[str, Any] = {
        "confirmed_helpers": helpers,
        "updated_at": float(now),
    }
    if decrement_remain and str(group_doc.get("group_status") or "") == "active":
        cur_rem = max(0, int(group_doc.get("remain_people") or 0))
        new_rem = max(0, cur_rem - 1)
        set_fields["remain_people"] = new_rem
        if new_rem <= 0:
            set_fields["group_status"] = "full"
            cur_rph = max(
                int(group_doc.get("reward_per_helper") or 0),
                int(group_doc.get("last_reward_per_helper") or 0),
            )
            if cur_rph > 0:
                set_fields["last_reward_per_helper"] = cur_rph
            set_fields["reward_per_helper"] = 0
            set_fields["pre_takedown_remain"] = max(1, cur_rem)
            if not group_doc.get("closed_at"):
                set_fields["closed_at"] = float(now)
    groups_col.update_one({"group_order_id": group_order_id}, {"$set": set_fields})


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
    """根据拼多多真实 `groupUserList` 对待核对领卡申请执行 Fail-Closed 正向审核，并对未匹配的新手 0 托管单在拿到有效名单后立即自动驳回。"""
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
    owner_uid = str(group_doc.get("owner_uid") or "").strip()
    sim_escrow = max(0, int(group_doc.get("escrow_cards") or 0))

    for cl in pending_claims:
        cid = str(cl.get("claim_id") or "").strip()
        helper_uid = str(cl.get("helper_uid") or "").strip()
        helper_nick = str(cl.get("helper_pdd_nick") or "").strip()
        reward_cards = max(1, int(cl.get("reward_cards") or 1))
        is_starter_bonus = bool(cl.get("is_starter_bonus"))
        needs_owner_escrow = not is_starter_bonus
        assigned = assignments.get(cid)
        if not cid:
            report["skipped"] += 1
            continue
        if assigned is None:
            if not is_starter_bonus:
                if not dry_run and str(cl.get("auto_check_hint") or "") != "not_found_in_pdd":
                    claims_col.update_one(
                        {"claim_id": cid, "status": CLAIM_STATUS_PENDING},
                        {"$set": {"auto_check_hint": "not_found_in_pdd", "auto_checked_at": now}},
                    )
                report["skipped"] += 1
                continue
            claim_ref_ts = max(float(cl.get("created_at") or 0), float(cl.get("updated_at") or 0))
            if (
                not pdd_group_closed
                and claim_ref_ts > 0
                and (now - claim_ref_ts) < _STARTER_AUTO_REJECT_GRACE_SECONDS
            ):
                if not dry_run and str(cl.get("auto_check_hint") or "") != "not_found_in_pdd":
                    claims_col.update_one(
                        {"claim_id": cid, "status": CLAIM_STATUS_PENDING},
                        {"$set": {"auto_check_hint": "not_found_in_pdd", "auto_checked_at": now}},
                    )
                report["skipped"] += 1
                continue
            reject_reason = (
                "pdd_group_closed"
                if pdd_group_closed
                else "starter_unmatched_in_pdd_roster"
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
                        "is_starter_bonus": True,
                        "reject_reason": reject_reason,
                        "action": "would_reject",
                    }
                )
                continue
            rejected_doc = claims_col.find_one_and_update(
                {"claim_id": cid, "status": CLAIM_STATUS_PENDING},
                {
                    "$set": {
                        "status": CLAIM_STATUS_REJECTED,
                        "resolved_at": now,
                        "resolve_by_uid": "pdd_inspector",
                        "resolve_source": HELPER_SOURCE_PDD_AUTO_REJECT,
                    }
                },
                projection={"_id": 0},
                return_document=ReturnDocument.AFTER,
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
                    "is_starter_bonus": True,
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
            if needs_owner_escrow:
                if sim_escrow < reward_cards:
                    report["skipped"] += 1
                    continue
                sim_escrow -= reward_cards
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

        escrow_after = None
        if needs_owner_escrow:
            escrow_after = groups_col.find_one_and_update(
                {"group_order_id": gid, "escrow_cards": {"$gte": reward_cards}},
                {"$inc": {"escrow_cards": -reward_cards}, "$set": {"updated_at": now}},
                projection={"_id": 0},
                return_document=ReturnDocument.AFTER,
            )
            if escrow_after is None:
                report["skipped"] += 1
                continue

        transitioned = claims_col.find_one_and_update(
            {"claim_id": cid, "status": CLAIM_STATUS_PENDING},
            {
                "$set": {
                    "status": CLAIM_STATUS_CONFIRMED,
                    "resolved_at": now,
                    "resolve_by_uid": "pdd_inspector",
                    "resolve_source": HELPER_SOURCE_PDD_AUTO_VERIFY,
                    "matched_pdd_nick": audit_info["matched_pdd_nick"],
                    "matched_pay_time": audit_info["matched_pay_time"],
                    "pay_delta_from_click_sec": audit_info["pay_delta_from_click_sec"],
                    "pay_delta_from_claim_sec": audit_info["pay_delta_from_claim_sec"],
                    "audit_flags": audit_info["audit_flags"],
                    "auto_check_hint": "",
                    "auto_checked_at": now,
                }
            },
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        if transitioned is None:
            if needs_owner_escrow:
                groups_col.update_one(
                    {"group_order_id": gid},
                    {"$inc": {"escrow_cards": reward_cards}, "$set": {"updated_at": now}},
                )
            report["skipped"] += 1
            continue

        if needs_owner_escrow and escrow_after is not None:
            rem_escrow = max(0, int(escrow_after.get("escrow_cards") or 0))
            rph = max(0, int(escrow_after.get("reward_per_helper") or 0))
            rem_people = int(
                escrow_after.get("remain_people") if escrow_after.get("remain_people") is not None else 1
            )
            if rph > 0 and (rem_escrow < rph or rem_people <= 0):
                last_rph = max(rph, int(escrow_after.get("last_reward_per_helper") or 0))
                groups_col.update_one(
                    {"group_order_id": gid},
                    {"$set": {"reward_per_helper": 0, "last_reward_per_helper": last_rph, "updated_at": now}},
                )
            eff_owner_uid = str(escrow_after.get("owner_uid") or owner_uid or "").strip()
            if eff_owner_uid:
                _unfreeze_or_consume_owner_cards(
                    users_col, eff_owner_uid, reward_cards, refund_to_balance=False
                )

        if helper_uid:
            _grant_helper_cards(users_col, helper_uid, reward_cards)

        _record_confirmed_helper_entry(
            groups_col,
            gid,
            pdd_nick=helper_nick,
            helper_uid=helper_uid,
            now=now,
            decrement_remain=decrement_remain,
            pay_time=matched_pay_time,
        )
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

    if (report["verified"] > 0 or report["rejected"] > 0) and not dry_run:
        remaining_pending = int(
            claims_col.count_documents({"group_order_id": gid, "status": CLAIM_STATUS_PENDING})
        )
        groups_col.update_one(
            {"group_order_id": gid},
            {"$set": {"pending_claim_count": remaining_pending}},
        )

    return report


def refund_unreserved_escrow_on_close(
    groups_col: Any,
    claims_col: Any,
    users_col: Any,
    *,
    group_order_id: str,
    now_ts: Optional[float] = None,
) -> int:
    """拼团被巡检核实满员/过期下架时，保留待核对申请占用的托管额度，多余卡数退回团长余额。"""
    gid = str(group_order_id or "").strip()
    if not gid or groups_col is None or claims_col is None or users_col is None:
        return 0
    group_doc = groups_col.find_one({"group_order_id": gid}, {"_id": 0})
    if not isinstance(group_doc, dict):
        return 0
    now = float(now_ts if now_ts is not None else time.time())
    cur_escrow = max(0, int(group_doc.get("escrow_cards") or 0))
    if cur_escrow <= 0:
        if int(group_doc.get("reward_per_helper") or 0) > 0:
            groups_col.update_one(
                {"group_order_id": gid},
                {"$set": {"reward_per_helper": 0, "updated_at": now}},
            )
        return 0

    pending_claims = _collect_pending_claims(claims_col, gid)
    keep_reserved = sum(
        max(1, int(c.get("reward_cards") or 1))
        for c in pending_claims
        if not c.get("is_starter_bonus")
    )
    keep_cards = min(cur_escrow, max(0, int(keep_reserved)))
    release = max(0, cur_escrow - keep_cards)
    if release <= 0:
        if int(group_doc.get("reward_per_helper") or 0) > 0:
            groups_col.update_one(
                {"group_order_id": gid},
                {"$set": {"reward_per_helper": 0, "updated_at": now}},
            )
        return 0

    set_fields: Dict[str, Any] = {
        "escrow_cards": keep_cards,
        "reward_per_helper": 0,
        "updated_at": now,
    }
    updated = groups_col.find_one_and_update(
        {"group_order_id": gid, "escrow_cards": cur_escrow},
        {"$set": set_fields},
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        return 0
    owner_uid = str(updated.get("owner_uid") or "").strip()
    if owner_uid:
        _unfreeze_or_consume_owner_cards(
            users_col, owner_uid, release, refund_to_balance=True
        )
    return release
