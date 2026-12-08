# -*- coding: utf-8 -*-
"""
用户数据仓储模块 (MongoDB: users 集合)
管理推手用户的手机号认证、密码哈希、专属 UID、邀请码及渠道授权状态。
"""
import uuid
import random
import re
import string
import secrets
import threading
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from models.user import normalize_promoter_id
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from repositories.base_repo import BaseRepository
from infrastructure.logging_utils import format_exc_summary
from auth import hash_password, verify_password, mask_phone
from config import logger
from models.product import normalize_platform
from models.group_help import (
    INITIAL_HELP_CARD_BALANCE,
    MAX_HELP_CARD_BALANCE,
    PERMANENT_BAN_STRIKES,
)
from models.deal_constants import DEFAULT_RELIABLE_SCORE

DEFAULT_AVATAR = ""


class UserRepository(BaseRepository):
    COLLECTION_NAME = "users"

    def __init__(self, db_instance=None):
        self._promoter_index_ready = False
        self._promoter_index_lock = threading.Lock()
        self._ensured_identity_indexes = set()
        super().__init__(db_instance)

    def _init_indexes(self):
        try:
            self.col.create_index([("promoter_id", 1)], unique=True, name="promoter_id_unique",
                                  partialFilterExpression={"promoter_id": {"$type": "string"}})
            self._promoter_index_ready = True
            self.col.create_index([("uid", 1)], unique=True)
            self.col.create_index([("phone", 1)], unique=True, sparse=True)
            self.col.create_index([("invite_code", 1)], unique=True, sparse=True)
            self.col.create_index([("created_at", -1)])
            return True
        except Exception as e:
            logger.warning(
                "❌ 【数据库索引告警】创建用户集合索引时发生异常 | 集合[users] 异常<%s> 排查方向<请检查MongoDB连接状态或users集合唯一键(uid/phone/promoter_id)数据冲突>",
                format_exc_summary(e),
            )
            return False

    def _ensure_promoter_index(self):
        # 普通查询允许索引初始化重试；分配归因 ID 则必须确认唯一约束成立。
        with self._promoter_index_lock:
            if not self._promoter_index_ready:
                self.col.create_index([("promoter_id", 1)], unique=True, name="promoter_id_unique",
                                      partialFilterExpression={"promoter_id": {"$type": "string"}})
                self._promoter_index_ready = True

    def _ensure_identity_index(self, path: str) -> None:
        cache_key = (self.COLLECTION_NAME, path)
        if cache_key in self._ensured_identity_indexes:
            return
        with self._promoter_index_lock:
            if cache_key not in self._ensured_identity_indexes:
                self.col.create_index(
                    [(path, 1)],
                    unique=True,
                    partialFilterExpression={path: {"$type": "string"}},
                )
                self._ensured_identity_indexes.add(cache_key)

    @staticmethod
    def _unassigned_promoter(uid):
        return {"uid": uid, "$or": [{"promoter_id": {"$exists": False}},
                                   {"promoter_id": None}, {"promoter_id": ""}]}

    def ensure_promoter_id(self, uid: str, reserved_ids=()) -> str:
        """首次数字生链时分配；唯一索引防碰撞，CAS 防同一账户被并发换号。"""
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            raise ValueError("推手用户不存在")
        reserved = {normalize_promoter_id(value) for value in reserved_ids if value not in (None, "")}
        self._ensure_promoter_index()
        for _ in range(12):
            user = self.col.find_one({"uid": clean_uid}, {"promoter_id": 1})
            if not user:
                raise ValueError("推手用户不存在")
            existing = user.get("promoter_id")
            if existing not in (None, ""):
                canonical = normalize_promoter_id(existing)
                if existing != canonical:
                    raise ValueError("已保存的推广 ID 格式无效，不能自动换号")
                return canonical
            candidate = str(100_000_000 + secrets.randbelow(900_000_000))
            if candidate in reserved:
                continue
            try:
                result = self.col.update_one(self._unassigned_promoter(clean_uid),
                                             {"$set": {"promoter_id": candidate}})
            except DuplicateKeyError:
                continue
            if not result.acknowledged:
                raise RuntimeError("推广 ID 写入未确认")
            if result.matched_count:
                return candidate
        raise RuntimeError("暂时无法分配唯一推广 ID，请稍后重试")

    def get_uid_by_promoter_id(self, promoter_id) -> Optional[str]:
        """数字归因不依赖任何平台授权；历史歧义也不能猜选一个用户。"""
        try:
            promoter_id = normalize_promoter_id(promoter_id)
        except ValueError:
            return None
        rows = list(self.col.find({"promoter_id": promoter_id}, {"uid": 1, "_id": 0}).limit(2))
        return str(rows[0]["uid"]) if len(rows) == 1 and rows[0].get("uid") else None

    @staticmethod
    def generate_uid() -> str:
        """生成带前缀的高可读性推手唯一标识，如 u_9b2e61a4"""
        token = uuid.uuid4().hex[:8]
        return f"u_{token}"

    def generate_unique_invite_code(self) -> str:
        """生成唯一的 6 位大写字母/数字邀请码"""
        chars = string.ascii_uppercase + "23456789"
        for _ in range(10):
            code = "INV_" + "".join(random.choices(chars, k=6))
            if not self.col.find_one({"invite_code": code}):
                return code
        return f"INV_{uuid.uuid4().hex[:6].upper()}"

    def get_user_by_uid(self, uid: str) -> Optional[Dict[str, Any]]:
        """按 uid 查询用户"""
        if not uid:
            return None
        doc = self.col.find_one({"uid": str(uid).strip()})
        if doc and "_id" in doc:
            doc["_id"] = str(doc["_id"])
        return doc

    def get_user_by_phone(self, phone: str) -> Optional[Dict[str, Any]]:
        """按手机号查询用户"""
        if not phone:
            return None
        doc = self.col.find_one({"phone": str(phone).strip()})
        if doc and "_id" in doc:
            doc["_id"] = str(doc["_id"])
        return doc

    def get_user_by_invite_code(self, invite_code: str) -> Optional[Dict[str, Any]]:
        """按邀请码查询用户"""
        if not invite_code:
            return None
        doc = self.col.find_one({"invite_code": str(invite_code).strip().upper()})
        if doc and "_id" in doc:
            doc["_id"] = str(doc["_id"])
        return doc

    def register_or_login(
        self,
        phone: str,
        password: str,
        nickname: Optional[str] = None,
        invite_code: Optional[str] = None,
        mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        手机号注册登录一体化：
        - 若手机号已存在：校验密码，成功则登录；
        - 若手机号未存在：当 mode == 'login' 时明确报错拦截，避免输错手机号静默注册空白新账号；否则注册新账号并登录。
        """
        phone = str(phone).strip()
        now = datetime.now(timezone.utc)

        existing = self.get_user_by_phone(phone)
        if existing:
            stored_hash = existing.get("password_hash")
            if not verify_password(password, stored_hash):
                raise ValueError("手机号已注册，输入的密码不正确")
        elif mode == "login":
            raise ValueError("该手机号尚未注册，请核对手机号或切换至「新用户注册」")

        if existing:

            update_fields: Dict[str, Any] = {"last_login_at": now, "last_active_at": now}
            if existing.get("help_card_balance") is None:
                update_fields["help_card_balance"] = INITIAL_HELP_CARD_BALANCE
                update_fields["help_card_frozen"] = 0
                existing["help_card_balance"] = INITIAL_HELP_CARD_BALANCE
                existing["help_card_frozen"] = 0
            self.col.update_one({"phone": phone}, {"$set": update_fields})
            existing["last_login_at"] = now
            existing["last_active_at"] = now
            existing.pop("password_hash", None)
            return existing

        # 新用户注册
        pwd_hash = hash_password(password)
        new_uid = self.generate_uid()
        my_invite_code = self.generate_unique_invite_code()
        final_nickname = nickname.strip() if (nickname and nickname.strip()) else f"好价买家_{phone[-4:]}"

        invited_by = None
        if invite_code and invite_code.strip():
            inviter = self.get_user_by_invite_code(invite_code.strip())
            if inviter:
                invited_by = inviter.get("uid")

        user_doc = {
            "uid": new_uid,
            "phone": phone,
            "password_hash": pwd_hash,
            "nickname": final_nickname,
            "avatar": DEFAULT_AVATAR,
            "invite_code": my_invite_code,
            "invited_by": invited_by,
            "created_at": now,
            "last_login_at": now,
            "last_active_at": now,
            "promoter_mode": False,
            "reliability_score": DEFAULT_RELIABLE_SCORE,
            "help_card_balance": INITIAL_HELP_CARD_BALANCE,
            "help_card_frozen": 0,
            "has_used_help_card": False,
            "pdd_nick": "",
            "auth_status": {
                "pdd": {"is_authorized": False, "bind": 0, "updated_at": None},
                "taobao": {"is_authorized": False, "bind": 0, "updated_at": None},
                "jd": {"is_authorized": False, "bind": 0, "updated_at": None},
            },
        }

        try:
            self.col.insert_one(user_doc)
        except DuplicateKeyError:
            raced = self.get_user_by_phone(phone)
            if raced:
                if not verify_password(password, raced.get("password_hash")):
                    raise ValueError("手机号已注册，输入的密码不正确")
                self.col.update_one({"phone": phone}, {"$set": {"last_login_at": now, "last_active_at": now}})
                raced["last_login_at"] = now
                raced["last_active_at"] = now
                raced.pop("password_hash", None)
                return raced
            user_doc.pop("_id", None)
            user_doc["uid"] = self.generate_uid()
            user_doc["invite_code"] = self.generate_unique_invite_code()
            self.col.insert_one(user_doc)

        user_doc.pop("_id", None)
        user_doc.pop("password_hash", None)
        user_doc["_is_new_user"] = True
        return user_doc

    @staticmethod
    def clean_platform_identity(identity: dict) -> dict:
        if not isinstance(identity, dict):
            raise ValueError("平台渠道身份必须为对象")
        result = {}
        for key, value in identity.items():
            if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", key):
                raise ValueError("无效的平台渠道身份字段")
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ValueError("平台渠道标识必须为非空字符串")
            result[key] = value.strip()
        return result

    def get_uid_by_platform_identity(self, platform: str, identity: dict) -> Optional[str]:
        """只反查已由服务端核实的身份；历史重复关系不能猜选其中一个用户。"""
        clean_identity = self.clean_platform_identity(identity)
        if not clean_identity:
            return None
        plat = normalize_platform(platform)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", plat):
            raise ValueError("无效的平台代码")
        prefix = f"auth_status.{plat}"
        query = {f"{prefix}.is_authorized": True}
        query.update({f"{prefix}.identity.{key}": value for key, value in clean_identity.items()})
        rows = list(self.col.find(query, {"uid": 1, "_id": 0}).limit(2))
        return str(rows[0]["uid"]) if len(rows) == 1 and rows[0].get("uid") else None

    def update_auth_status(
        self,
        uid: str,
        platform: str,
        is_authorized: bool,
        bind: int = 0,
        extra: Optional[dict] = None
    ) -> bool:
        """更新推手在指定平台的渠道备案授权状态"""
        now = datetime.now(timezone.utc)
        plat = normalize_platform(platform)
        if len(plat) > 32 or not plat.isascii() or not plat.replace("_", "a").isalnum() or not plat[0].isalpha():
            raise ValueError("无效的平台代码")
        field_prefix = f"auth_status.{plat}"

        update_fields = {
            f"{field_prefix}.is_authorized": bool(is_authorized),
            f"{field_prefix}.bind": int(bind),
            f"{field_prefix}.updated_at": now,
            "last_active_at": now
        }
        if extra and isinstance(extra, dict):
            for key, value in extra.items():
                if not re.fullmatch(r"[a-z][a-z0-9_]*", key) or key in {"is_authorized", "bind", "updated_at"}:
                    raise ValueError("无效的授权扩展字段")
                if key == "identity":
                    value = self.clean_platform_identity(value)
                    for identity_key in value:
                        path = f"{field_prefix}.identity.{identity_key}"
                        # 唯一约束无法建立时拒绝保存，不能退回多用户共享同一渠道。
                        self._ensure_identity_index(path)
                update_fields[f"{field_prefix}.{key}"] = value

        res = self.col.update_one(
            {"uid": str(uid).strip()},
            {"$set": update_fields}
        )
        return res.modified_count > 0 or res.matched_count > 0

    def set_promoter_mode(self, uid: str, enabled: bool) -> Optional[bool]:
        """显式更新用户推手模式状态；默认保守关闭，仅本人可开启。"""
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return None
        now = datetime.now(timezone.utc)
        target = bool(enabled)
        res = self.col.update_one(
            {"uid": clean_uid},
            {"$set": {"promoter_mode": target, "last_active_at": now}},
        )
        if res.matched_count <= 0:
            return None
        return target

    @staticmethod
    def _format_group_help_guard(user: Dict[str, Any]) -> Dict[str, Any]:
        strikes = max(0, int(user.get("gh_false_takedowns") or 0))
        banned = strikes >= PERMANENT_BAN_STRIKES
        raw_bal = user.get("help_card_balance")
        balance = INITIAL_HELP_CARD_BALANCE if raw_bal is None else max(0, int(raw_bal))
        frozen = max(0, int(user.get("help_card_frozen") or 0))
        has_used_help_card = bool(user.get("has_used_help_card") or frozen > 0)
        return {
            "logged_in": True,
            "uid": str(user["uid"]),
            "phone": mask_phone(user.get("phone")),
            "can_takedown": not banned,
            "strikes": strikes,
            "help_card_balance": balance,
            "help_card_frozen": frozen,
            "has_used_help_card": has_used_help_card,
            "pdd_nick": str(user.get("pdd_nick") or "").strip(),
            "can_claim_help_card": not bool(user.get("gh_help_card_banned")),
            "reason": (
                "因多次误标他人拼团下架，暂不可再点「人已满 / 已失效」（浏览、参团、发团都照常使用）"
                if banned
                else ""
            ),
        }

    def _ensure_help_card_initialized(self, user: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """为首次接入必成卡的账号初始化可用卡与冻结字段。"""
        if not user or user.get("help_card_balance") is not None:
            return user
        clean_uid = str(user.get("uid") or "").strip()
        if not clean_uid:
            return user
        self.col.update_one(
            {"uid": clean_uid, "help_card_balance": None},
            {"$set": {"help_card_balance": INITIAL_HELP_CARD_BALANCE, "help_card_frozen": 0}},
        )
        patched = dict(user)
        patched["help_card_balance"] = INITIAL_HELP_CARD_BALANCE
        patched["help_card_frozen"] = 0
        return patched

    def get_group_help_guard(self, uid: str) -> Optional[Dict[str, Any]]:
        """获取用户在多人团互助中的下架权限状态（仅读取单整数字段 gh_false_takedowns）。"""
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return None
        user = self._ensure_help_card_initialized(self.get_user_by_uid(clean_uid))
        if not user:
            return None
        return self._format_group_help_guard(user)

    def update_pdd_nick(self, uid: str, pdd_nick: str) -> Optional[Dict[str, Any]]:
        """更新用户的拼多多账号名称（用于多人团帮拼核对）。"""
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return None
        self._ensure_help_card_initialized(self.get_user_by_uid(clean_uid))
        now = datetime.now(timezone.utc)
        updated = self.col.find_one_and_update(
            {"uid": clean_uid},
            {"$set": {"pdd_nick": str(pdd_nick or "").strip(), "last_active_at": now}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        return self._format_group_help_guard(updated) if updated else None

    def freeze_help_cards(self, uid: str, amount: int) -> Optional[Dict[str, Any]]:
        """原子冻结用户可用帮拼卡至托管中（余额不足返回 None）。"""
        clean_uid = str(uid or "").strip()
        amt = int(amount or 0)
        if not clean_uid:
            return None
        self._ensure_help_card_initialized(self.get_user_by_uid(clean_uid))
        if amt <= 0:
            return self.get_group_help_guard(clean_uid)
        updated = self.col.find_one_and_update(
            {"uid": clean_uid, "help_card_balance": {"$gte": amt}},
            {
                "$inc": {"help_card_balance": -amt, "help_card_frozen": amt},
                "$set": {"has_used_help_card": True},
            },
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        return self._format_group_help_guard(updated) if updated else None

    def unfreeze_help_cards(self, uid: str, amount: int) -> Optional[Dict[str, Any]]:
        """原子将托管中的帮拼卡退回可用余额（防扣成负数）。"""
        clean_uid = str(uid or "").strip()
        amt = int(amount or 0)
        if not clean_uid:
            return None
        if amt <= 0:
            return self.get_group_help_guard(clean_uid)
        updated = self.col.find_one_and_update(
            {"uid": clean_uid, "help_card_frozen": {"$gte": amt}},
            {"$inc": {"help_card_balance": amt, "help_card_frozen": -amt}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        if updated:
            return self._format_group_help_guard(updated)
        user = self.get_user_by_uid(clean_uid)
        if not user:
            return None
        cur_frozen = max(0, int(user.get("help_card_frozen") or 0))
        actual = min(amt, cur_frozen)
        if actual <= 0:
            return self._format_group_help_guard(user)
        updated = self.col.find_one_and_update(
            {"uid": clean_uid, "help_card_frozen": {"$gte": actual}},
            {"$inc": {"help_card_balance": actual, "help_card_frozen": -actual}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        return self._format_group_help_guard(updated) if updated else self.get_group_help_guard(clean_uid)

    def consume_frozen_help_cards(self, uid: str, amount: int) -> bool:
        """原子核销团长冻结中的帮拼卡（确认发卡给帮拼人后扣减冻结数）。"""
        clean_uid = str(uid or "").strip()
        amt = int(amount or 0)
        if not clean_uid or amt <= 0:
            return False
        updated = self.col.find_one_and_update(
            {"uid": clean_uid, "help_card_frozen": {"$gte": amt}},
            {"$inc": {"help_card_frozen": -amt}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        return updated is not None

    def grant_help_cards(
        self,
        uid: str,
        amount: int,
        max_balance: int = MAX_HELP_CARD_BALANCE,
    ) -> Optional[Dict[str, Any]]:
        """原子向用户发放帮拼卡（受单账号持卡上限保护）。"""
        clean_uid = str(uid or "").strip()
        amt = int(amount or 0)
        if not clean_uid:
            return None
        user = self._ensure_help_card_initialized(self.get_user_by_uid(clean_uid))
        if not user:
            return None
        if amt <= 0:
            return self._format_group_help_guard(user)
        cur_bal = max(0, int(user.get("help_card_balance") or 0))
        delta = max(0, min(amt, int(max_balance) - cur_bal))
        if delta <= 0:
            return self._format_group_help_guard(user)
        updated = self.col.find_one_and_update(
            {"uid": clean_uid},
            {"$inc": {"help_card_balance": delta}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        return self._format_group_help_guard(updated) if updated else self._format_group_help_guard(user)

    def inc_false_group_takedown(self, uid: str, group_order_id: str = "") -> Optional[Dict[str, Any]]:
        """当团长恢复上架被他人下架的拼团时，对该下架用户的误标计数原子 +1。"""
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return None
        updated = self.col.find_one_and_update(
            {"uid": clean_uid},
            {"$inc": {"gh_false_takedowns": 1}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            return None
        guard = self._format_group_help_guard(updated)
        logger.warning(
            "【多人团防破坏处罚】用户[%s] 因错误下架团单[%s]被团长恢复上架，累计误标[%s]次",
            clean_uid,
            group_order_id,
            guard["strikes"],
        )
        return guard

