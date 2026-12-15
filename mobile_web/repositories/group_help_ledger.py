# -*- coding: utf-8 -*-
"""
拼多多多人团互助「必成卡账本与结算」唯一轻量真源 (`repositories.group_help_ledger`)。
================================================================================
- 零重依赖设计：仅依赖标准库、`pymongo.ReturnDocument` 与 `models.group_help` 纯模型契约，
  不引入 FastAPI / OpenCV / `config`；因此服务端 `GroupHelpService` 与离线巡检脚本
  `scripts/group_help_pdd_inspector.py` 共享同一份原子账务与关团实现。
- 单账本解耦铁律：
  1. `users` 表只维护单一钱包余额 `help_card_balance` 与 `has_used_help_card`，不再维护
     跨表双账本 `users.help_card_frozen`（前端「已放 N 张」由本模块从团表实时聚合计算）；
  2. `pdd_multi_groups.reward_per_helper` 设档后绝不在满员/过期/发完时清零（彻底取消
     `last_reward_per_helper` 影子字段）；大厅是否置顶仅由活跃状态与余量动态决定；
  3. 审核发卡（手动确认 / 24h 超时 / 拼多多实名自动核验）统一走 `settle_claim_confirmed`，
     只管扣团卡池并给帮拼人加卡，**绝不反向触碰团长账号**；
  4. 结团/过期退卡统一走 `refund_unreserved_escrow`，保留待核对申请所需卡数，将未发出的余量直接退回团长余额；
  5. 关团/更新剩余人数统一走 `close_group_status` / `sync_verified_remain_people`，确保服务端与
     巡检脚本写入完全一致的状态字段。
================================================================================
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from pymongo import ReturnDocument

from models.group_help import (
    CLAIM_STATUS_CLOSED,
    CLAIM_STATUS_CONFIRMED,
    CLAIM_STATUS_PENDING,
    CLAIM_STATUS_REJECTED,
    FULL_CLAIM_GRACE_SECONDS,
    GROUP_STATUS_ACTIVE,
    GROUP_STATUS_EXPIRED,
    GROUP_STATUS_FULL,
    HELPER_SOURCE_AUTO_SETTLE,
    HELPER_SOURCE_OWNER_CONFIRM,
    HELPER_SOURCE_PDD_AUTO_VERIFY,
    INITIAL_HELP_CARD_BALANCE,
    normalize_pdd_nick_for_match,
)

MAX_CONFIRMED_HELPERS_STORED = 20


def debit_user_help_cards(users_col: Any, uid: str, amount: int) -> Optional[Dict[str, Any]]:
    """原子扣减用户可用必成卡并标记 has_used_help_card=True（余额不足返回 None，不写冻结双账本）。"""
    clean_uid = str(uid or "").strip()
    amt = int(amount or 0)
    if not clean_uid or users_col is None:
        return None
    if amt <= 0:
        return users_col.find_one({"uid": clean_uid}, {"_id": 0})
    return users_col.find_one_and_update(
        {"uid": clean_uid, "help_card_balance": {"$gte": amt}},
        {
            "$inc": {"help_card_balance": -amt},
            "$set": {"has_used_help_card": True},
        },
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )


def credit_user_help_cards(
    users_col: Any,
    uid: str,
    amount: int,
    *,
    max_balance: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """原子向用户可用必成卡余额加卡（默认全额到账不截断，避免帮拼实得卡被悄悄吞掉）。"""
    clean_uid = str(uid or "").strip()
    amt = max(0, int(amount or 0))
    if not clean_uid or users_col is None:
        return None
    user_doc = users_col.find_one({"uid": clean_uid}, {"_id": 0})
    if not isinstance(user_doc, dict):
        return None
    if user_doc.get("help_card_balance") is None:
        users_col.update_one(
            {"uid": clean_uid, "help_card_balance": None},
            {"$set": {"help_card_balance": INITIAL_HELP_CARD_BALANCE}},
        )
        cur_bal = INITIAL_HELP_CARD_BALANCE
    else:
        cur_bal = max(0, int(user_doc.get("help_card_balance") or 0))
    if amt <= 0:
        return user_doc
    delta = amt if max_balance is None else max(0, min(amt, int(max_balance) - cur_bal))
    if delta <= 0:
        return user_doc
    return (
        users_col.find_one_and_update(
            {"uid": clean_uid},
            {"$inc": {"help_card_balance": delta}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        or user_doc
    )


def calc_owner_escrowed_cards(groups_col: Any, owner_uid: str) -> int:
    """从团表唯一真源实时汇总该团长当前压在各团中的卡数（用于展示「已放 N 张」，彻底替代双账本）。"""
    clean_uid = str(owner_uid or "").strip()
    if not clean_uid or groups_col is None:
        return 0
    total = 0
    cursor = groups_col.find(
        {"owner_uid": clean_uid, "escrow_cards": {"$gt": 0}},
        {"_id": 0, "escrow_cards": 1},
    )
    for doc in cursor:
        if not isinstance(doc, dict):
            continue
        total += max(0, int(doc.get("escrow_cards") or 0))
    return total


def record_confirmed_helper(
    groups_col: Any,
    group_order_id: str,
    *,
    pdd_nick: str,
    helper_uid: str = "",
    source: str = HELPER_SOURCE_OWNER_CONFIRM,
    decrement_remain: bool = False,
    pay_time: int = 0,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """统一向团的 confirmed_helpers 写入已拼人员并按需递减剩余人数（满员时不清空 reward_per_helper）。"""
    gid = str(group_order_id or "").strip()
    clean_nick = str(pdd_nick or "").strip()
    if not gid or not clean_nick or groups_col is None:
        return None
    existing = groups_col.find_one({"group_order_id": gid}, {"_id": 0})
    if not isinstance(existing, dict):
        return None

    current_ts = float(now if now is not None else time.time())
    clean_uid = str(helper_uid or "").strip()
    clean_source = str(source or HELPER_SOURCE_OWNER_CONFIRM).strip()
    norm_nick = normalize_pdd_nick_for_match(clean_nick)

    helpers: List[Dict[str, Any]] = [
        dict(item) for item in (existing.get("confirmed_helpers") or []) if isinstance(item, dict)
    ]
    already_exists = False
    for item in helpers:
        item_uid = str(item.get("uid") or item.get("helper_uid") or "").strip()
        if clean_uid and item_uid:
            if item_uid == clean_uid:
                already_exists = True
                break
        elif norm_nick and normalize_pdd_nick_for_match(item.get("pdd_nick")) == norm_nick:
            already_exists = True
            break

    if not already_exists:
        entry: Dict[str, Any] = {
            "pdd_nick": clean_nick,
            "uid": clean_uid,
            "source": clean_source,
            "confirmed_at": int(current_ts),
        }
        if int(pay_time or 0) > 0:
            entry["pay_time"] = int(pay_time)
        helpers.append(entry)
        helpers = helpers[-MAX_CONFIRMED_HELPERS_STORED:]

    set_fields: Dict[str, Any] = {
        "confirmed_helpers": helpers,
        "updated_at": current_ts,
    }
    if decrement_remain and str(existing.get("group_status") or "") == GROUP_STATUS_ACTIVE:
        cur_rem = int(existing.get("remain_people") if existing.get("remain_people") is not None else 1)
        if cur_rem > 0:
            new_rem = max(0, cur_rem - 1)
            set_fields["remain_people"] = new_rem
            if new_rem == 0:
                set_fields["group_status"] = GROUP_STATUS_FULL
                set_fields["pre_takedown_remain"] = max(1, cur_rem)
                if not existing.get("closed_at"):
                    set_fields["closed_at"] = current_ts

    return groups_col.find_one_and_update(
        {"group_order_id": gid},
        {"$set": set_fields},
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )


def settle_claim_confirmed(
    groups_col: Any,
    claims_col: Any,
    users_col: Any,
    *,
    claim: Dict[str, Any],
    group_doc: Dict[str, Any],
    resolve_by_uid: str,
    resolve_source: str,
    now: Optional[float] = None,
    decrement_remain: bool = False,
    pay_time: int = 0,
    extra_claim_fields: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    唯一发卡结算入口（服务端团长确认 / 24h超时结算 / 拼多多自动核验三路共用）：
    - 绝不反向触碰团长用户表；
    - 非新手奖励必须从真实团卡池 `escrow_cards` 原子扣减，绝不无池凭空发卡（满员团托管卡会在 30 分钟宽限期内保留，保障真实帮拼人足额到账）。
    返回 `{"ok": bool, "reason": str, "claim": dict|None, "group": dict|None, "granted_cards": int}`。
    """
    current_ts = float(now if now is not None else time.time())
    cid = str(claim.get("claim_id") or "").strip()
    gid = str(claim.get("group_order_id") or group_doc.get("group_order_id") or "").strip()
    helper_uid = str(claim.get("helper_uid") or "").strip()
    helper_nick = str(claim.get("helper_pdd_nick") or "").strip()
    reward_cards = max(1, int(claim.get("reward_cards") or 1))
    is_starter = bool(claim.get("is_starter_bonus"))
    if not cid or not gid:
        return {"ok": False, "reason": "invalid_claim", "claim": None, "group": group_doc, "granted_cards": 0}
    owner_uid = str(group_doc.get("owner_uid") or "").strip()
    if helper_uid and owner_uid and helper_uid == owner_uid:
        return {"ok": False, "reason": "self_claim_forbidden", "claim": None, "group": group_doc, "granted_cards": 0}

    deducted_escrow = 0
    escrow_after = None
    if not is_starter:
        escrow_after = groups_col.find_one_and_update(
            {"group_order_id": gid, "escrow_cards": {"$gte": reward_cards}},
            {"$inc": {"escrow_cards": -reward_cards}, "$set": {"updated_at": current_ts}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        if escrow_after is not None:
            deducted_escrow = reward_cards
        else:
            return {
                "ok": False,
                "reason": "insufficient_escrow",
                "claim": None,
                "group": group_doc,
                "granted_cards": 0,
            }

    claim_set: Dict[str, Any] = {
        "status": CLAIM_STATUS_CONFIRMED,
        "resolved_at": current_ts,
        "resolve_by_uid": str(resolve_by_uid or "").strip(),
        "resolve_source": str(resolve_source or "").strip(),
    }
    if isinstance(extra_claim_fields, dict):
        claim_set.update(extra_claim_fields)

    transitioned = claims_col.find_one_and_update(
        {"claim_id": cid, "status": CLAIM_STATUS_PENDING},
        {"$set": claim_set},
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )
    if transitioned is None:
        if deducted_escrow > 0:
            groups_col.update_one(
                {"group_order_id": gid},
                {"$inc": {"escrow_cards": deducted_escrow}, "$set": {"updated_at": current_ts}},
            )
        return {"ok": False, "reason": "already_processed", "claim": None, "group": group_doc, "granted_cards": 0}

    if helper_uid:
        credit_user_help_cards(users_col, helper_uid, reward_cards, max_balance=None)

    updated_group = (
        record_confirmed_helper(
            groups_col,
            gid,
            pdd_nick=helper_nick,
            helper_uid=helper_uid,
            source=resolve_source,
            decrement_remain=decrement_remain,
            pay_time=pay_time,
            now=current_ts,
        )
        or escrow_after
        or group_doc
    )
    return {
        "ok": True,
        "reason": "",
        "claim": transitioned,
        "group": updated_group,
        "granted_cards": reward_cards,
    }


def settle_claim_rejected(
    claims_col: Any,
    *,
    claim_id: str,
    resolve_by_uid: str,
    resolve_source: str,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """唯一驳回入口：原子将 pending 申请流转为 rejected。"""
    cid = str(claim_id or "").strip()
    if not cid or claims_col is None:
        return None
    current_ts = float(now if now is not None else time.time())
    return claims_col.find_one_and_update(
        {"claim_id": cid, "status": CLAIM_STATUS_PENDING},
        {
            "$set": {
                "status": CLAIM_STATUS_REJECTED,
                "resolved_at": current_ts,
                "resolve_by_uid": str(resolve_by_uid or "").strip(),
                "resolve_source": str(resolve_source or "").strip(),
            }
        },
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )


def settle_claim_closed(
    claims_col: Any,
    *,
    claim_id: str,
    resolve_by_uid: str = "system",
    resolve_source: str = HELPER_SOURCE_AUTO_SETTLE,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """原子将无余量可发卡的超时 pending 申请流转为 closed。"""
    cid = str(claim_id or "").strip()
    if not cid or claims_col is None:
        return None
    current_ts = float(now if now is not None else time.time())
    return claims_col.find_one_and_update(
        {"claim_id": cid, "status": CLAIM_STATUS_PENDING},
        {
            "$set": {
                "status": CLAIM_STATUS_CLOSED,
                "resolved_at": current_ts,
                "resolve_by_uid": str(resolve_by_uid or "").strip(),
                "resolve_source": str(resolve_source or "").strip(),
            }
        },
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )


def is_escrow_refundable_now(group_doc: Dict[str, Any], now_ts: Optional[float] = None) -> bool:
    """单一真源：仅当团已失效/超期，或满员已超过 30 分钟宽限期时，才允许退回未预留托管卡。"""
    if not isinstance(group_doc, dict):
        return False
    now = float(now_ts if now_ts is not None else time.time())
    status = str(group_doc.get("group_status") or "").strip()
    expires_at = float(group_doc.get("expires_at") or 0)
    if status == GROUP_STATUS_EXPIRED or (expires_at > 0 and expires_at <= now):
        return True
    if status == GROUP_STATUS_FULL:
        closed_at = float(group_doc.get("closed_at") or 0)
        return closed_at <= 0 or (now - closed_at) >= FULL_CLAIM_GRACE_SECONDS
    return False


def refund_unreserved_escrow(
    groups_col: Any,
    claims_col: Any,
    users_col: Any,
    *,
    group_order_id: str,
    now_ts: Optional[float] = None,
) -> int:
    """
    唯一结团/过期退卡入口（服务端与巡检脚本共用）：
    - 满员团在 30 分钟补领宽限期内暂留托管卡，宽限期满后或团失效/超期时自动退回未预留卡池；
    - 保留仍处于 pending 的非新手申请所需卡数，将多余未发出的卡池全部直接退回团长可用余额；
    - 新人首单补齐的卡在开卡瞬间即一次性奖励归属团长，退卡流程与普通团 100% 统一；
    - 绝不清零 `reward_per_helper`，绝不写 `users.help_card_frozen`。
    """
    gid = str(group_order_id or "").strip()
    if not gid or groups_col is None or claims_col is None or users_col is None:
        return 0
    group_doc = groups_col.find_one({"group_order_id": gid}, {"_id": 0})
    if not isinstance(group_doc, dict):
        return 0
    now = float(now_ts if now_ts is not None else time.time())
    if not is_escrow_refundable_now(group_doc, now):
        return 0
    cur_escrow = max(0, int(group_doc.get("escrow_cards") or 0))
    if cur_escrow <= 0:
        return 0

    pending_cursor = claims_col.find(
        {"group_order_id": gid, "status": CLAIM_STATUS_PENDING},
        {"_id": 0, "reward_cards": 1, "is_starter_bonus": 1},
    )
    keep_reserved = sum(
        max(1, int(c.get("reward_cards") or 1))
        for c in pending_cursor
        if isinstance(c, dict) and not c.get("is_starter_bonus")
    )
    keep_cards = min(cur_escrow, max(0, int(keep_reserved)))
    release = max(0, cur_escrow - keep_cards)
    if release <= 0:
        return 0

    updated = groups_col.find_one_and_update(
        {"group_order_id": gid, "escrow_cards": cur_escrow},
        {
            "$set": {
                "escrow_cards": keep_cards,
                "updated_at": now,
            }
        },
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        return 0
    owner_uid = str(updated.get("owner_uid") or "").strip()
    if owner_uid and release > 0:
        credit_user_help_cards(users_col, owner_uid, release, max_balance=None)
    return release


def close_group_status(
    groups_col: Any,
    claims_col: Any,
    users_col: Any,
    *,
    group_order_id: str,
    target_status: str,
    offline_reason: str = "",
    now_ts: Optional[float] = None,
) -> Tuple[str, int]:
    """
    唯一云端关团入口（巡检脚本实证满员/失效下架共用）：
    - 统一保留 `pre_takedown_remain` 与 `reward_per_helper`，仅 `full` 时将 `remain_people` 置 0；
    - 成功关团后立即触发统一退卡入口 `refund_unreserved_escrow`。
    返回 `(action: 'updated'|'not_found'|'already_offline', refunded_cards)`。
    """
    gid = str(group_order_id or "").strip()
    if not gid or groups_col is None:
        return "not_found", 0
    if target_status not in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED):
        return "already_offline", 0
    doc = groups_col.find_one({"group_order_id": gid}, {"_id": 0})
    if not isinstance(doc, dict):
        return "not_found", 0
    if str(doc.get("group_status") or "") != GROUP_STATUS_ACTIVE:
        return "already_offline", 0

    now = float(now_ts if now_ts is not None else time.time())
    prev_rem = max(0, int(doc.get("remain_people") or 0))
    set_fields: Dict[str, Any] = {
        "group_status": target_status,
        "matched_group_order_id": "",
        "closed_at": now,
        "updated_at": now,
    }
    if target_status == GROUP_STATUS_FULL:
        set_fields["remain_people"] = 0
    if prev_rem > 0:
        set_fields["pre_takedown_remain"] = prev_rem
    if offline_reason:
        set_fields["offline_reason"] = str(offline_reason)

    res = groups_col.update_one(
        {"group_order_id": gid, "group_status": GROUP_STATUS_ACTIVE},
        {"$set": set_fields},
    )
    if int(getattr(res, "modified_count", 0) or 0) <= 0:
        return "already_offline", 0

    refunded = 0
    if claims_col is not None and users_col is not None:
        refunded = refund_unreserved_escrow(
            groups_col,
            claims_col,
            users_col,
            group_order_id=gid,
            now_ts=now,
        )
    return "updated", refunded


def sync_verified_remain_people(
    groups_col: Any,
    *,
    group_order_id: str,
    new_remain: int,
    now_ts: Optional[float] = None,
) -> str:
    """统一同步拼多多实证剩余差额人数，仅作用于仍在活跃期的拼团。"""
    gid = str(group_order_id or "").strip()
    if not gid or groups_col is None:
        return "not_found"
    val = max(1, int(new_remain))
    now = float(now_ts if now_ts is not None else time.time())
    res = groups_col.update_one(
        {
            "group_order_id": gid,
            "group_status": GROUP_STATUS_ACTIVE,
            "remain_people": {"$ne": val},
        },
        {"$set": {"remain_people": val, "updated_at": now}},
    )
    if int(getattr(res, "modified_count", 0) or 0) > 0:
        return "remain_updated"
    exists = groups_col.find_one({"group_order_id": gid}, {"_id": 0, "group_order_id": 1})
    return "remain_unchanged" if exists is not None else "not_found"


def save_verified_pdd_metadata(
    groups_col: Any,
    *,
    group_order_id: str,
    pdd_group_order_id: str = "",
    hd_thumb_url: str = "",
    h5_join_url: str = "",
    now_ts: Optional[float] = None,
) -> bool:
    """将巡检解析到的拼多多真实数字团号与商品缩略图回写云端团表，消除佩奇等脚本跨目录读本地文件的耦合。"""
    gid = str(group_order_id or "").strip()
    if not gid or groups_col is None:
        return False
    set_fields: Dict[str, Any] = {}
    if str(pdd_group_order_id or "").strip():
        set_fields["pdd_group_order_id"] = str(pdd_group_order_id).strip()
    if str(hd_thumb_url or "").strip():
        set_fields["hd_thumb_url"] = str(hd_thumb_url).strip()
    if str(h5_join_url or "").strip():
        set_fields["h5_join_url"] = str(h5_join_url).strip()
    if not set_fields:
        return False
    set_fields["updated_at"] = float(now_ts if now_ts is not None else time.time())
    res = groups_col.update_one({"group_order_id": gid}, {"$set": set_fields})
    return int(getattr(res, "matched_count", 0) or 0) > 0
