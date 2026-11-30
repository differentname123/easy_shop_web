# -*- coding: utf-8 -*-
"""
工作台 V2 数据仓储（Repository）：
================================================================================
零历史兼容包袱，按高内聚业务边界划分为 4 张主表 + 账户/任务/日志表：
1. xy_listings      ：选品素材与商品级运营开关（auto_reply_enabled / auto_republish_enabled 默认开）
2. xy_posts         ：闲鱼线上坑位台账（仅保存帖子快照、显式关联、及补架状态，绝不混入聊天或订单）
3. xy_conversations ：买家独立会话表（按消息 ID 覆盖合并，真人已读水位线与 AI 退出标记独立管理）
4. xy_orders        ：交易与履约唯一真相源（闲鱼实付/退款/发货态 + 拼多多单号/运单状态）
5. xy_users / xy_channels / xy_jobs / xy_logs：账户、渠道连接态、串行任务队列、统一复盘日志
只读共享主站表：favorites / products / xianyu_deal_evaluations / xianyu_items / users
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid

from pymongo.errors import DuplicateKeyError

MAX_CONV_MESSAGES = 80

OLD_OPERATIONAL_COLLECTIONS: Tuple[str, ...] = (
    "xy_listings",
    "xy_channel_items",
    "xy_channel_jobs",
    "xy_auto_reply_logs",
    "xy_pdd_fulfillments",
    "xy_posts",
    "xy_conversations",
    "xy_orders",
    "xy_jobs",
    "xy_logs",
)


def normalize_platform(platform: Optional[str], default: str = "pdd") -> str:
    code = str(platform or default).strip().lower()
    return "taobao" if code == "tb" else code


def clean_id(value: Any) -> str:
    if isinstance(value, bool) or (isinstance(value, (int, float)) and value == 0):
        return ""
    text = str(value or "").strip()
    return "" if text in ("", "0", "0.0", "None") else text


def clean_http_url(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.startswith("//"):
        s = "https:" + s
    return s if s.startswith(("http://", "https://")) else ""


def parse_positive_price(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        num = float(raw.to_decimal() if hasattr(raw, "to_decimal") else raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(num, 2) if math.isfinite(num) and num > 0 else None


def parse_optional_nonneg_float(raw: Any, decimals: int = 2) -> Optional[float]:
    """解析非负浮点数（兼容 BSON Decimal128 与数字字符串）；缺失或无效时返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        num = float(raw.to_decimal() if hasattr(raw, "to_decimal") else raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(num, decimals) if math.isfinite(num) and num >= 0 else None


def parse_nonneg_float(raw: Any, default: float = 0.0) -> float:
    val = parse_optional_nonneg_float(raw, decimals=2)
    return val if val is not None else default


def resolve_product_commission(
    product_doc: Optional[Dict[str, Any]],
    fallback_doc: Optional[Dict[str, Any]] = None,
    *,
    ref_price: Optional[float] = None,
) -> Dict[str, Optional[float]]:
    """
    单一真源（SSOT）：从主站商品档案及候选快照解析商品参考佣金金额与佣金比例。
    缺失时如实返回 None，绝不捏造 0 值。
    """
    amt: Optional[float] = None
    rate: Optional[float] = None
    for doc in (product_doc, fallback_doc):
        if not isinstance(doc, dict):
            continue
        cand_amt = parse_optional_nonneg_float(doc.get("commission_amount"), decimals=2)
        if cand_amt is None:
            cand_amt = parse_optional_nonneg_float(doc.get("estimated_commission_yuan"), decimals=2)
        cand_rate = parse_optional_nonneg_float(doc.get("commission_rate"), decimals=2)
        if cand_amt is not None or cand_rate is not None:
            amt, rate = cand_amt, cand_rate
            break

    base_price = (
        parse_positive_price((product_doc or {}).get("activity_price"))
        or parse_positive_price((product_doc or {}).get("price"))
        or parse_positive_price((fallback_doc or {}).get("activity_price"))
        or parse_positive_price(ref_price)
    )
    if amt is None and rate is not None and rate > 0 and base_price:
        amt = round(base_price * rate / 100.0, 2)
    if rate is None and amt is not None and amt > 0 and base_price:
        rate = round((amt / base_price) * 100.0, 1)
    return {"commission_amount": amt, "commission_rate": rate}


def iso_utc(val: Any) -> str:
    if isinstance(val, datetime):
        dt = val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    return str(val or "")


def listing_sell_price(doc: Optional[Dict[str, Any]]) -> float:
    if not isinstance(doc, dict):
        return 0.0
    return parse_positive_price(doc.get("price")) or 0.0


def _parse_utc_dt(value: Any) -> Optional[datetime]:
    """将 datetime、毫秒/秒时间戳或 ISO 时间字符串规范化为 UTC datetime，无效返回 None。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc) if ts > 0 else None
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_order_active(order_doc: Optional[Dict[str, Any]]) -> bool:
    """判断订单是否仍处于未结束生命周期（不含无单、已完成、已关闭）。"""
    if not isinstance(order_doc, dict) or not order_doc:
        return False
    if not str(order_doc.get("order_id") or "").strip():
        return False
    if order_doc.get("has_order") is False:
        return False
    if bool(order_doc.get("is_closed")):
        return False
    trade_state = str(order_doc.get("trade_state") or "").strip().lower()
    return trade_state not in ("completed", "closed", "no_order")


def get_order_upstream_no(order_doc: Optional[Dict[str, Any]]) -> str:
    """获取记录的上游采购订单号（优先通用 upstream_order_no，兼容历史 pdd_order_sn）。"""
    if not isinstance(order_doc, dict) or not order_doc:
        return ""
    return str(order_doc.get("upstream_order_no") or order_doc.get("pdd_order_sn") or "").strip()


def get_order_note(order_doc: Optional[Dict[str, Any]]) -> str:
    """获取订单自定义备注。"""
    if not isinstance(order_doc, dict) or not order_doc:
        return ""
    return str(order_doc.get("order_note") or "").strip()


def get_order_tracking_no(order_doc: Optional[Dict[str, Any]]) -> str:
    """获取物流快递单号（优先通用 tracking_no，兼容历史 pdd_tracking_number）。"""
    if not isinstance(order_doc, dict) or not order_doc:
        return ""
    return str(order_doc.get("tracking_no") or order_doc.get("pdd_tracking_number") or "").strip()


def get_order_courier_name(order_doc: Optional[Dict[str, Any]]) -> str:
    """获取快递公司名称（优先通用 courier_name，兼容 xianyu_cp_name / pdd_courier_name）。"""
    if not isinstance(order_doc, dict) or not order_doc:
        return ""
    return str(order_doc.get("courier_name") or order_doc.get("xianyu_cp_name") or order_doc.get("pdd_courier_name") or "").strip()


def is_order_shipped_verified(order_doc: Optional[Dict[str, Any]]) -> bool:
    """判断订单是否真正已发货：严格以闲鱼实时反馈的 is_shipped / trade_state 为唯一真相，不由本地点击决定。"""
    if not isinstance(order_doc, dict) or not order_doc:
        return False
    trade_state = str(order_doc.get("trade_state") or "").strip().lower()
    return bool(order_doc.get("is_shipped")) or trade_state in ("shipped", "completed")


def is_order_seller_shipped(order_doc: Optional[Dict[str, Any]]) -> bool:
    """兼容别名：统一指向闲鱼真实发货反馈 SSOT。"""
    return is_order_shipped_verified(order_doc)


def is_order_seller_ordered(order_doc: Optional[Dict[str, Any]]) -> bool:
    """判断卖家是否已在工作台确认已下单（闲鱼已实发或已有上游采购单号记录）。"""
    if not isinstance(order_doc, dict) or not order_doc:
        return False
    if is_order_shipped_verified(order_doc):
        return True
    if order_doc.get("seller_ordered") is not None:
        return bool(order_doc.get("seller_ordered"))
    return bool(get_order_upstream_no(order_doc))


def get_order_stage(order_doc: Optional[Dict[str, Any]]) -> str:
    """返回订单统一 3 阶段生命周期标识：to_order / ordered_waiting_ship / shipped（及 unpaid / refunding / closed）。"""
    if not is_order_active(order_doc):
        return str((order_doc or {}).get("trade_state") or "closed").strip().lower()
    assert isinstance(order_doc, dict)
    trade_state = str(order_doc.get("trade_state") or "").strip().lower()
    if bool(order_doc.get("is_refunding")) or trade_state == "refunding":
        return "refunding"
    if trade_state == "unpaid":
        return "unpaid"
    if is_order_shipped_verified(order_doc):
        return "shipped"
    if is_order_seller_ordered(order_doc):
        return "ordered_waiting_ship"
    return "to_order"


def order_needs_forced_reminder(order_doc: Optional[Dict[str, Any]]) -> bool:
    """未结束订单：仅当未退款且闲鱼实时状态已确认为已发货才解除强提醒；未下单与已下单待发货均强提醒。"""
    return get_order_stage(order_doc) in ("refunding", "to_order", "ordered_waiting_ship")


def reset_v2_operational_collections(db: Any) -> Dict[str, int]:
    """
    清零历史运营脏表，严格保留登录账号(xy_users / xy_pdd_accounts)、渠道凭证(xy_channels)及主站共享库。
    """
    deleted_counts: Dict[str, int] = {}
    for col_name in OLD_OPERATIONAL_COLLECTIONS:
        res = db.get_collection(col_name).delete_many({})
        deleted_counts[col_name] = int(getattr(res, "deleted_count", 0) or 0)
    if hasattr(db, "drop_collection"):
        for legacy_col in ("xy_channel_items", "xy_channel_jobs", "xy_auto_reply_logs", "xy_pdd_fulfillments"):
            try:
                db.drop_collection(legacy_col)
            except Exception:
                pass
    db.get_collection("xy_channels").update_many(
        {},
        {
            "$unset": {
                "auto_reply_enabled": "",
                "auto_republish_enabled": "",
                "auto_republish_enabled_at": "",
                "online_items": "",
                "abnormal_items": "",
                "manual_links": "",
                "publications": "",
            }
        },
    )
    return deleted_counts


def _normalize_msg(m: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(m, dict):
        return None
    mid = str(m.get("message_id") or m.get("client_uuid") or "").strip()
    cid_uuid = str(m.get("client_uuid") or "").strip()
    if not mid and not cid_uuid:
        return None
    raw_sender = m.get("sender")
    sender = raw_sender if raw_sender in ("me", "peer", "system") else "peer"
    created_ms = int(m.get("created_at_ms") or 0)
    created_dt = _parse_utc_dt(m.get("created_at"))
    if created_dt is None and created_ms > 0:
        created_dt = _parse_utc_dt(created_ms)
    if created_dt is None:
        created_dt = datetime.now(timezone.utc)
    if created_ms <= 0:
        created_ms = int(created_dt.timestamp() * 1000)
    return {
        "message_id": mid or cid_uuid,
        "client_uuid": cid_uuid,
        "sender": sender,
        "msg_type": str(m.get("msg_type") or "text"),
        "text": str(m.get("text") or ""),
        "image_url": str(m.get("image_url") or ""),
        "created_at_ms": created_ms,
        "created_at": created_dt,
        "delivery_status": str(m.get("delivery_status") or "sent"),
        "reply_source": str(m.get("reply_source") or ""),
        "error": str(m.get("error") or ""),
    }


def _recompute_conversation_flags(conv: Dict[str, Any]) -> Dict[str, Any]:
    msgs = [m for m in (conv.get("messages") or []) if isinstance(m, dict)]
    human_intervened = bool(conv.get("human_intervened", False))
    last_human_me_idx = -1
    last_human_me_ms = 0
    for i, m in enumerate(msgs):
        if m.get("sender") == "me" and m.get("reply_source") != "auto" and m.get("delivery_status") in ("sent", "sending"):
            human_intervened = True
            last_human_me_idx = i
            ts_ms = int(m.get("created_at_ms") or 0)
            if ts_ms > last_human_me_ms:
                last_human_me_ms = ts_ms

    read_id = str(conv.get("human_read_msg_id") or "").strip()
    read_ms = int(conv.get("human_read_at_ms") or 0)
    read_idx = -1
    if read_id:
        for i, m in enumerate(msgs):
            if str(m.get("message_id") or "") == read_id or (read_id and str(m.get("client_uuid") or "") == read_id):
                read_idx = i
                break
    effective_read_idx = max(read_idx, last_human_me_idx)
    effective_read_ms = max(read_ms, last_human_me_ms)
    if effective_read_idx >= 0:
        unread = sum(1 for m in msgs[effective_read_idx + 1 :] if m.get("sender") == "peer")
    elif effective_read_ms > 0:
        unread = sum(1 for m in msgs if m.get("sender") == "peer" and int(m.get("created_at_ms") or 0) > effective_read_ms)
    else:
        unread = sum(1 for m in msgs if m.get("sender") == "peer")

    tail_non_sys = next((m for m in reversed(msgs) if m.get("sender") in ("peer", "me")), None)
    awaiting_reply = bool(unread > 0 and tail_non_sys is not None and tail_non_sys.get("sender") == "peer")
    ai_replied_unread = bool(
        unread > 0
        and tail_non_sys is not None
        and tail_non_sys.get("sender") == "me"
        and tail_non_sys.get("reply_source") == "auto"
    )
    last_msg = msgs[-1] if msgs else None
    last_preview = str((last_msg or {}).get("text") or ("[图片]" if (last_msg or {}).get("image_url") else ""))
    last_at = (last_msg or {}).get("created_at") or conv.get("last_message_at") or datetime.now(timezone.utc)
    conv["human_intervened"] = human_intervened
    conv["unread_count"] = int(unread)
    conv["awaiting_reply"] = awaiting_reply
    conv["ai_replied_unread"] = ai_replied_unread
    conv["last_message_preview"] = last_preview[:120]
    conv["last_message_at"] = last_at
    return conv


class WorkbenchRepository:
    USERS_COL = "xy_users"
    CHANNELS_COL = "xy_channels"
    LISTINGS_COL = "xy_listings"
    POSTS_COL = "xy_posts"
    CONVS_COL = "xy_conversations"
    ORDERS_COL = "xy_orders"
    JOBS_COL = "xy_jobs"
    LOGS_COL = "xy_logs"

    FAVORITES_COL = "favorites"
    PRODUCTS_COL = "products"
    EVALS_COL = "xianyu_deal_evaluations"
    XIANYU_ITEMS_COL = "xianyu_items"
    SHOP_USERS_COL = "users"

    def __init__(self, db: Any, *, site_base_url: str = "") -> None:
        self.db = db
        self._site_base_url = str(site_base_url or "").strip().rstrip("/")
        self._indexes_ready = False

    def build_site_refs(self, platform: Any, product_id: Any, goods_sign: Any = "") -> Dict[str, str]:
        from .bridge import build_product_site_refs

        plat = normalize_platform(platform, default="")
        pid = clean_id(product_id)
        gs = str(goods_sign or "").strip()
        return build_product_site_refs(plat, pid, gs, base_url=self._site_base_url)

    @property
    def users_col(self):
        return self.db.get_collection(self.USERS_COL)

    @property
    def channels_col(self):
        return self.db.get_collection(self.CHANNELS_COL)

    @property
    def listings_col(self):
        return self.db.get_collection(self.LISTINGS_COL)

    @property
    def posts_col(self):
        return self.db.get_collection(self.POSTS_COL)

    @property
    def convs_col(self):
        return self.db.get_collection(self.CONVS_COL)

    @property
    def orders_col(self):
        return self.db.get_collection(self.ORDERS_COL)

    @property
    def jobs_col(self):
        return self.db.get_collection(self.JOBS_COL)

    @property
    def logs_col(self):
        return self.db.get_collection(self.LOGS_COL)

    @property
    def favorites_col(self):
        return self.db.get_collection(self.FAVORITES_COL)

    @property
    def products_col(self):
        return self.db.get_collection(self.PRODUCTS_COL)

    @property
    def evals_col(self):
        return self.db.get_collection(self.EVALS_COL)

    @property
    def xianyu_items_col(self):
        return self.db.get_collection(self.XIANYU_ITEMS_COL)

    @property
    def shop_users_col(self):
        return self.db.get_collection(self.SHOP_USERS_COL)

    def ensure_indexes(self) -> bool:
        if self._indexes_ready or self.db is None:
            return self._indexes_ready
        try:
            self.users_col.create_index([("username", 1)], unique=True)
            self.channels_col.create_index([("owner", 1), ("channel", 1)], unique=True)

            self.listings_col.create_index([("listing_id", 1)], unique=True)
            self.listings_col.create_index([("owner", 1), ("platform", 1), ("product_id", 1)], unique=True)
            self.listings_col.create_index([("owner", 1), ("status", 1), ("updated_at", -1)])

            self.posts_col.create_index([("owner", 1), ("channel", 1), ("external_item_id", 1)], unique=True)
            self.posts_col.create_index([("owner", 1), ("channel", 1), ("status", 1), ("updated_at", -1)])
            self.posts_col.create_index([("owner", 1), ("channel", 1), ("status", 1), ("sold_at", -1)])
            self.posts_col.create_index([("owner", 1), ("channel", 1), ("listing_id", 1)])

            self.convs_col.create_index([("owner", 1), ("channel", 1), ("cid", 1)], unique=True)
            self.convs_col.create_index([("owner", 1), ("channel", 1), ("external_item_id", 1), ("last_message_at", -1)])

            self.orders_col.create_index([("owner", 1), ("channel", 1), ("cid", 1)], unique=True)
            self.orders_col.create_index([("owner", 1), ("channel", 1), ("external_item_id", 1)])
            self.orders_col.create_index([("owner", 1), ("fulfillment_state", 1), ("updated_at", -1)])

            self.jobs_col.create_index([("job_id", 1)], unique=True)
            self.jobs_col.create_index([("owner", 1), ("channel", 1), ("created_at", -1)])

            self.logs_col.create_index([("owner", 1), ("channel", 1), ("created_at", -1)])
            self.logs_col.create_index([("owner", 1), ("channel", 1), ("external_item_id", 1), ("created_at", -1)])
            self._indexes_ready = True
            return True
        except Exception:
            return False

    # =========================================================================
    # 1. 工作台账号 (xy_users)
    # =========================================================================
    def create_user(self, username: str, password_hash: str, bound_shop_uid: str = "") -> Dict[str, Any]:
        self.ensure_indexes()
        clean_user = str(username or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", clean_user):
            raise ValueError("用户名需为 3~32 位字母、数字或 _.-")
        now = datetime.now(timezone.utc)
        doc = {
            "username": clean_user,
            "password_hash": str(password_hash),
            "bound_shop_uid": str(bound_shop_uid or "").strip(),
            "created_at": now,
            "updated_at": now,
        }
        try:
            self.users_col.insert_one(doc)
        except DuplicateKeyError as exc:
            raise ValueError(f"账号 {clean_user} 已存在") from exc
        return {k: v for k, v in doc.items() if k != "_id"}

    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        clean_user = str(username or "").strip()
        if not clean_user:
            return None
        doc = self.users_col.find_one({"username": clean_user}, {"_id": 0})
        return dict(doc) if isinstance(doc, dict) else None

    def list_users(self) -> List[Dict[str, Any]]:
        cursor = self.users_col.find({}, {"_id": 0, "password_hash": 0}).sort([("created_at", 1)])
        return [dict(d) for d in cursor if isinstance(d, dict)]

    def update_password(self, username: str, password_hash: str) -> bool:
        res = self.users_col.update_one(
            {"username": str(username or "").strip()},
            {"$set": {"password_hash": password_hash, "updated_at": datetime.now(timezone.utc)}},
        )
        return int(getattr(res, "matched_count", 0) or 0) > 0

    def update_bound_shop_uid(self, username: str, bound_shop_uid: str) -> bool:
        res = self.users_col.update_one(
            {"username": str(username or "").strip()},
            {"$set": {"bound_shop_uid": str(bound_shop_uid or "").strip(), "updated_at": datetime.now(timezone.utc)}},
        )
        return int(getattr(res, "matched_count", 0) or 0) > 0

    def find_shop_uid_by_phone(self, phone: str) -> Optional[str]:
        clean_phone = str(phone or "").strip()
        if not clean_phone:
            return None
        doc = self.shop_users_col.find_one({"phone": clean_phone}, {"_id": 0, "uid": 1})
        if isinstance(doc, dict) and doc.get("uid"):
            return str(doc["uid"]).strip()
        return None

    # =========================================================================
    # 2. 渠道账号连接态 (xy_channels)
    # =========================================================================
    def get_channel_account(self, owner: str, channel: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        doc = self.channels_col.find_one(
            {"owner": str(owner).strip(), "channel": str(channel).strip().lower()},
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def list_channel_accounts(self, owner: str) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        return [
            dict(d)
            for d in self.channels_col.find({"owner": str(owner).strip()}, {"_id": 0})
            if isinstance(d, dict)
        ]

    def list_all_bound_channel_accounts(self, channel: str) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        return [
            dict(d)
            for d in self.channels_col.find(
                {"channel": str(channel).strip().lower(), "bound": True},
                {"_id": 0},
            )
            if isinstance(d, dict)
        ]

    def upsert_channel_account(self, owner: str, channel: str, set_fields: Dict[str, Any]) -> Dict[str, Any]:
        self.ensure_indexes()
        flt = {"owner": str(owner).strip(), "channel": str(channel).strip().lower()}
        now = datetime.now(timezone.utc)
        full_set = {**set_fields, "updated_at": set_fields.get("updated_at") or now}
        defaults = {
            "owner": flt["owner"],
            "channel": flt["channel"],
            "bound": False,
            "online": False,
            "account_id": "",
            "nickname": "",
            "error_code": "",
            "message": "",
            "last_checked_at": None,
            "im_state": "stopped",
            "im_message": "",
            "im_error_code": "",
            "im_last_sync_at": None,
            "group_counts": {},
            "synced_at": None,
            "created_at": now,
        }
        set_on_insert = {k: v for k, v in defaults.items() if k not in full_set}
        self.channels_col.update_one(flt, {"$set": full_set, "$setOnInsert": set_on_insert}, upsert=True)
        return self.get_channel_account(flt["owner"], flt["channel"]) or {}

    def update_channel_im_state(
        self,
        owner: str,
        channel: str,
        *,
        im_state: str,
        im_message: str = "",
        im_error_code: str = "",
        im_last_sync_at: Any = None,
        account_id: str = "",
        nickname: str = "",
    ) -> Dict[str, Any]:
        fields: Dict[str, Any] = {
            "im_state": str(im_state or "stopped"),
            "im_message": str(im_message or ""),
            "im_error_code": str(im_error_code or ""),
            "updated_at": datetime.now(timezone.utc),
        }
        if im_last_sync_at is not None:
            fields["im_last_sync_at"] = im_last_sync_at
        if im_state in ("offline", "paused_risk"):
            fields["online"] = False
            fields["error_code"] = str(im_error_code or ("RISK_CONTROL_BLOCKED" if im_state == "paused_risk" else "ACCOUNT_OFFLINE"))
            if im_message:
                fields["message"] = str(im_message)
        elif im_state == "online":
            fields["bound"] = True
            fields["online"] = True
            fields["error_code"] = ""
        if account_id:
            fields["account_id"] = str(account_id).strip()
        if nickname:
            fields["nickname"] = str(nickname).strip()
        return self.upsert_channel_account(owner, channel, fields)

    # =========================================================================
    # 3. 选品素材库 (xy_listings)
    # =========================================================================
    def get_listing_by_id(self, owner: str, listing_id: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        doc = self.listings_col.find_one(
            {"owner": str(owner).strip(), "listing_id": str(listing_id or "").strip()},
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def batch_get_listings_by_ids(self, owner: str, listing_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ids = list(dict.fromkeys(str(x or "").strip() for x in listing_ids if str(x or "").strip()))
        if not clean_owner or not clean_ids:
            return {}
        return {
            str(doc["listing_id"]).strip(): dict(doc)
            for doc in self.listings_col.find(
                {"owner": clean_owner, "listing_id": {"$in": clean_ids}},
                {"_id": 0},
            )
            if isinstance(doc, dict) and doc.get("listing_id")
        }

    def get_listing_by_product(self, owner: str, platform: str, product_id: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        doc = self.listings_col.find_one(
            {
                "owner": str(owner).strip(),
                "platform": normalize_platform(platform),
                "product_id": clean_id(product_id),
            },
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def get_listing_map_by_products(
        self, owner: str, keys: Sequence[Tuple[str, str]]
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        by_plat: Dict[str, List[str]] = {}
        for plat, pid in keys:
            np = normalize_platform(plat)
            cp = clean_id(pid)
            if np and cp:
                by_plat.setdefault(np, []).append(cp)
        if not clean_owner or not by_plat:
            return {}
        or_clauses = [{"platform": p, "product_id": {"$in": list(dict.fromkeys(pids))}} for p, pids in by_plat.items()]
        query: Dict[str, Any] = {"owner": clean_owner}
        if len(or_clauses) == 1:
            query.update(or_clauses[0])
        else:
            query["$or"] = or_clauses
        return {
            (normalize_platform(doc.get("platform")), clean_id(doc.get("product_id"))): dict(doc)
            for doc in self.listings_col.find(query, {"_id": 0})
            if isinstance(doc, dict)
        }

    def upsert_listing(
        self,
        owner: str,
        platform: str,
        product_id: str,
        *,
        set_fields: Dict[str, Any],
        set_on_insert: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        flt = {
            "owner": str(owner).strip(),
            "platform": normalize_platform(platform),
            "product_id": clean_id(product_id),
        }
        clean_set = dict(set_fields or {})
        refs = self.build_site_refs(
            flt["platform"],
            flt["product_id"],
            clean_set.get("goods_sign") or (set_on_insert or {}).get("goods_sign") or "",
        )
        if refs["main_item_code"]:
            if "main_item_code" not in (set_on_insert or {}):
                clean_set.setdefault("main_item_code", refs["main_item_code"])
            if "cloud_detail_url" not in (set_on_insert or {}):
                clean_set.setdefault("cloud_detail_url", refs["cloud_detail_url"])
        clean_on_insert = {k: v for k, v in (set_on_insert or {}).items() if k not in clean_set}
        upd: Dict[str, Any] = {"$set": clean_set}
        if clean_on_insert:
            upd["$setOnInsert"] = clean_on_insert
        self.listings_col.update_one(flt, upd, upsert=True)
        return self.get_listing_by_product(flt["owner"], flt["platform"], flt["product_id"])

    def update_listing_by_id(self, owner: str, listing_id: str, set_fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        flt = {"owner": str(owner).strip(), "listing_id": str(listing_id or "").strip()}
        res = self.listings_col.update_one(flt, {"$set": set_fields})
        if int(getattr(res, "matched_count", 0) or 0) == 0:
            return None
        return self.get_listing_by_id(flt["owner"], flt["listing_id"])

    def finish_listing_copy_generation(
        self,
        owner: str,
        listing_id: str,
        *,
        token: str,
        set_fields: Dict[str, Any],
    ) -> bool:
        self.ensure_indexes()
        clean_tok = str(token or "").strip()
        if not clean_tok:
            return False
        res = self.listings_col.update_one(
            {"owner": str(owner).strip(), "listing_id": str(listing_id or "").strip(), "copy_gen_token": clean_tok},
            {"$set": set_fields},
        )
        return int(getattr(res, "matched_count", 0) or 0) > 0

    def _build_listings_query(self, owner: str, status: Optional[str] = None) -> Dict[str, Any]:
        query: Dict[str, Any] = {"owner": str(owner or "").strip()}
        eff = str(status or "active").strip().lower()
        if eff == "active":
            query["status"] = {"$in": ["ready", "draft"]}
        elif eff != "all":
            query["status"] = eff
        return query

    @staticmethod
    def _filter_listings_by_query(docs: Sequence[Dict[str, Any]], q: str) -> List[Dict[str, Any]]:
        clean_q = str(q or "").strip().lower()
        if not clean_q:
            return [dict(d) for d in docs if isinstance(d, dict)]
        return [
            dict(d)
            for d in docs
            if isinstance(d, dict)
            and any(
                clean_q in str(d.get(k) or "").lower()
                for k in ("title", "product_id", "main_item_code", "listing_id")
            )
        ]

    def list_listings(
        self,
        owner: str,
        *,
        status: Optional[str] = None,
        q: str = "",
        page: int = 1,
        page_size: int = 30,
    ) -> Tuple[List[Dict[str, Any]], int]:
        self.ensure_indexes()
        query = self._build_listings_query(owner, status=status)
        safe_page = max(1, int(page or 1))
        safe_size = max(1, min(100, int(page_size or 30)))
        if str(q or "").strip():
            matched = self._filter_listings_by_query(
                self.listings_col.find(query, {"_id": 0}).sort([("updated_at", -1)]),
                q,
            )
            total = len(matched)
            skip = (safe_page - 1) * safe_size
            return matched[skip : skip + safe_size], total

        total = int(self.listings_col.count_documents(query))
        if total == 0:
            return [], 0
        skip = (safe_page - 1) * safe_size
        if skip >= total:
            return [], total
        docs = list(self.listings_col.find(query, {"_id": 0}).sort([("updated_at", -1)]).skip(skip).limit(safe_size))
        return [dict(d) for d in docs if isinstance(d, dict)], total

    def list_all_matching_listings(
        self,
        owner: str,
        *,
        status: Optional[str] = None,
        q: str = "",
        limit: int = 2000,
    ) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        query = self._build_listings_query(owner, status=status)
        cursor = self.listings_col.find(query, {"_id": 0}).sort([("updated_at", -1)]).limit(max(1, int(limit)))
        return self._filter_listings_by_query(cursor, q)

    def list_all_active_listings(self, owner: str, limit: int = 300) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        docs = self.listings_col.find(
            {"owner": str(owner or "").strip(), "status": {"$in": ["ready", "draft"]}},
            {"_id": 0},
        ).sort([("updated_at", -1)]).limit(max(1, int(limit)))
        return [dict(d) for d in docs if isinstance(d, dict)]

    def get_item_counts(self, owner: str) -> Dict[str, int]:
        self.ensure_indexes()
        counts = {"draft": 0, "ready": 0, "dismissed": 0}
        for doc in self.listings_col.find({"owner": str(owner or "").strip()}, {"_id": 0, "status": 1}):
            st = str((doc or {}).get("status") or "").strip().lower()
            if st in counts:
                counts[st] += 1
        counts["active"] = counts["draft"] + counts["ready"]
        return counts

    def batch_update_listing_upstream_caches(self, owner: str, caches_by_lid: Dict[str, Dict[str, Any]]) -> int:
        clean_owner = str(owner or "").strip()
        if not clean_owner or not caches_by_lid:
            return 0
        self.ensure_indexes()
        updated = 0
        for lid, cache_doc in caches_by_lid.items():
            clean_lid = str(lid or "").strip()
            if not clean_lid or not isinstance(cache_doc, dict):
                continue
            res = self.listings_col.update_one(
                {"owner": clean_owner, "listing_id": clean_lid},
                {"$set": {"upstream_cache": dict(cache_doc)}},
            )
            updated += int(getattr(res, "matched_count", 0) or 0)
        return updated

    # =========================================================================
    # 4. 闲鱼坑位台账 (xy_posts)
    # =========================================================================
    def get_post(self, owner: str, channel: str, external_item_id: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        doc = self.posts_col.find_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "external_item_id": str(external_item_id or "").strip(),
            },
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def list_posts(
        self,
        owner: str,
        channel: str,
        *,
        status: Optional[str] = None,
        listing_id: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        q: Dict[str, Any] = {
            "owner": str(owner or "").strip(),
            "channel": str(channel or "").strip().lower(),
        }
        eff_status = str(status or "").strip().lower()
        if eff_status and eff_status != "all":
            q["status"] = eff_status
        if listing_id:
            q["listing_id"] = str(listing_id).strip()
        sort_spec = [("sold_at", -1), ("updated_at", -1)] if eff_status == "sold" else [("updated_at", -1)]
        return [
            dict(d)
            for d in self.posts_col.find(q, {"_id": 0}).sort(sort_spec).limit(max(1, int(limit)))
            if isinstance(d, dict)
        ]

    def batch_get_online_posts_by_listing_ids(
        self,
        owner: str,
        listing_ids: Sequence[str],
        *,
        channel: str = "xianyu",
    ) -> Dict[str, Dict[str, Any]]:
        """按 listing_id 批量查询当前在售帖子（取最新一条），供商品库与编辑页共享统一在线状态真源。"""
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "xianyu").strip().lower()
        clean_ids = list(dict.fromkeys(str(x or "").strip() for x in listing_ids if str(x or "").strip()))
        if not clean_owner or not clean_ch or not clean_ids:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for doc in self.posts_col.find(
            {
                "owner": clean_owner,
                "channel": clean_ch,
                "status": "online",
                "listing_id": {"$in": clean_ids},
            },
            {"_id": 0},
        ).sort([("updated_at", -1)]):
            if not isinstance(doc, dict):
                continue
            lid = str(doc.get("listing_id") or "").strip()
            if lid and lid not in out:
                out[lid] = dict(doc)
        return out

    def upsert_post(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        *,
        set_fields: Dict[str, Any],
        set_on_insert: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        ext_id = str(external_item_id or "").strip()
        if not (clean_owner and clean_ch and ext_id):
            return None
        now = datetime.now(timezone.utc)
        clean_set = dict(set_fields or {})
        clean_set.setdefault("updated_at", now)
        defaults: Dict[str, Any] = {
            "owner": clean_owner,
            "channel": clean_ch,
            "external_item_id": ext_id,
            "listing_id": "",
            "title": "",
            "price": "",
            "pic_url": "",
            "item_url": "",
            "post_info": "",
            "want_info": "",
            "status": "online",
            "republish_claimed": False,
            "republish_state": "",
            "republish_reason": "",
            "republish_new_item_id": "",
            "republish_job_id": "",
            "first_seen_at": now,
            "sold_at": None,
            **(set_on_insert or {}),
        }
        on_ins = {k: v for k, v in defaults.items() if k not in clean_set}
        upd: Dict[str, Any] = {"$set": clean_set}
        if on_ins:
            upd["$setOnInsert"] = on_ins
        self.posts_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "external_item_id": ext_id},
            upd,
            upsert=True,
        )
        return self.get_post(clean_owner, clean_ch, ext_id)

    def upsert_synced_posts(
        self,
        owner: str,
        channel: str,
        *,
        online_entries: Sequence[Dict[str, Any]],
        sold_entries: Sequence[Dict[str, Any]],
        abnormal_entries: Sequence[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """将全店抓包结果干净同步至 xy_posts：保留显式 listing_id（不猜标题），返回新变成 sold 的帖子 ID。"""
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        now = datetime.now(timezone.utc)
        existing_map = {
            str(d.get("external_item_id") or ""): d
            for d in self.list_posts(clean_owner, clean_ch, status="all", limit=2000)
        }
        seen_ids: set[str] = set()
        newly_sold_ids: List[str] = []

        for target_status, entries in (
            ("online", online_entries),
            ("sold", sold_entries),
            ("abnormal", abnormal_entries),
        ):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                ext_id = str(entry.get("item_id") or entry.get("external_item_id") or "").strip()
                if not ext_id or ext_id in seen_ids:
                    continue
                seen_ids.add(ext_id)
                prev = existing_map.get(ext_id) or {}
                was_online = prev.get("status") == "online"
                new_title = str(entry.get("title") or prev.get("title") or "")
                new_price = str(entry.get("price") or prev.get("price") or "")
                new_pic = str(entry.get("pic_url") or prev.get("pic_url") or "")
                new_url = str(entry.get("item_url") or prev.get("item_url") or "")
                new_post_info = str(entry.get("post_info") or prev.get("post_info") or "")
                new_want_info = str(entry.get("want_info") or prev.get("want_info") or "")
                unchanged_sold = (
                    target_status == "sold"
                    and prev.get("status") == "sold"
                    and prev.get("sold_at") is not None
                    and new_title == str(prev.get("title") or "")
                    and new_price == str(prev.get("price") or "")
                    and new_pic == str(prev.get("pic_url") or "")
                    and new_url == str(prev.get("item_url") or "")
                    and new_post_info == str(prev.get("post_info") or "")
                    and new_want_info == str(prev.get("want_info") or "")
                )
                fields: Dict[str, Any] = {
                    "status": target_status,
                    "title": new_title,
                    "price": new_price,
                    "pic_url": new_pic,
                    "item_url": new_url,
                    "post_info": new_post_info,
                    "want_info": new_want_info,
                    "updated_at": prev.get("updated_at") or now if unchanged_sold else now,
                }
                if target_status == "sold" and prev.get("sold_at") is None:
                    fields["sold_at"] = now
                if target_status == "sold" and was_online:
                    newly_sold_ids.append(ext_id)
                # 首次同步时本身已卖掉的历史单默认标 skipped_historical，绝不回溯补架
                on_ins: Dict[str, Any] = {}
                if not prev and target_status == "sold":
                    on_ins = {
                        "republish_claimed": True,
                        "republish_state": "skipped_historical",
                        "republish_reason": "历史已售帖子不追溯自动补架",
                    }
                self.upsert_post(clean_owner, clean_ch, ext_id, set_fields=fields, set_on_insert=on_ins)

        # 线上同步未出现的原本在售帖 -> 标为 downshelf
        for ext_id, prev in existing_map.items():
            if prev.get("status") == "online" and ext_id not in seen_ids:
                self.posts_col.update_one(
                    {"owner": clean_owner, "channel": clean_ch, "external_item_id": ext_id},
                    {"$set": {"status": "downshelf", "updated_at": now}},
                )

        return {"newly_sold_item_ids": newly_sold_ids}

    def mark_post_downshelf(self, owner: str, channel: str, external_item_id: str) -> None:
        self.ensure_indexes()
        self.posts_col.update_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "external_item_id": str(external_item_id or "").strip(),
            },
            {"$set": {"status": "downshelf", "last_downshelf_error": None, "updated_at": datetime.now(timezone.utc)}},
        )

    def mark_post_sold(self, owner: str, channel: str, external_item_id: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        ext_id = str(external_item_id or "").strip()
        now = datetime.now(timezone.utc)
        self.posts_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "external_item_id": ext_id},
            {"$set": {"status": "sold", "sold_at": now, "updated_at": now}},
        )
        return self.get_post(clean_owner, clean_ch, ext_id)

    def set_post_listing_link(self, owner: str, channel: str, external_item_id: str, listing_id: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        ext_id = str(external_item_id or "").strip()
        clean_lid = str(listing_id or "").strip()
        res = self.posts_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "external_item_id": ext_id},
            {"$set": {"listing_id": clean_lid, "updated_at": datetime.now(timezone.utc)}},
        )
        if int(getattr(res, "matched_count", 0) or 0) == 0:
            return None
        # 同步回写该帖子下现有订单的 listing_id 与 platform
        lst = self.get_listing_by_id(clean_owner, clean_lid) if clean_lid else None
        plat = normalize_platform(lst.get("platform"), default="") if lst else ""
        self.orders_col.update_many(
            {"owner": clean_owner, "channel": clean_ch, "external_item_id": ext_id},
            {"$set": {"listing_id": clean_lid, "platform": plat, "updated_at": datetime.now(timezone.utc)}},
        )
        return self.get_post(clean_owner, clean_ch, ext_id)

    def claim_post_republish(self, owner: str, channel: str, external_item_id: str) -> bool:
        self.ensure_indexes()
        res = self.posts_col.update_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "external_item_id": str(external_item_id or "").strip(),
                "republish_claimed": {"$in": [False, None]},
            },
            {
                "$set": {
                    "republish_claimed": True,
                    "republish_state": "queued",
                    "republish_reason": "准备执行自动补架",
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
        return int(getattr(res, "matched_count", 0) or 0) > 0

    def update_post_republish(
        self,
        owner: str,
        channel: str,
        external_item_id: str,
        *,
        state: str,
        reason: str = "",
        new_item_id: str = "",
        job_id: str = "",
    ) -> None:
        self.ensure_indexes()
        fields: Dict[str, Any] = {
            "republish_state": str(state or ""),
            "republish_reason": str(reason or ""),
            "updated_at": datetime.now(timezone.utc),
        }
        if new_item_id:
            fields["republish_new_item_id"] = str(new_item_id).strip()
        if job_id:
            fields["republish_job_id"] = str(job_id).strip()
        self.posts_col.update_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "external_item_id": str(external_item_id or "").strip(),
            },
            {"$set": fields},
        )

    def reset_post_republish_for_retry(self, owner: str, channel: str, external_item_id: str) -> bool:
        self.ensure_indexes()
        res = self.posts_col.update_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "external_item_id": str(external_item_id or "").strip(),
                "republish_state": {"$in": ["blocked", "failed", "skipped_disabled", "skipped_unlinked"]},
            },
            {
                "$set": {
                    "republish_claimed": False,
                    "republish_state": "",
                    "republish_reason": "",
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
        return int(getattr(res, "matched_count", 0) or 0) > 0

    def clear_republish_alerts_for_listing(
        self,
        owner: str,
        channel: str,
        listing_id: str,
        *,
        reason: str = "已关闭自动补架",
    ) -> int:
        """关闭某商品自动补架开关后，同步清理其遗留已售帖的受阻/失败提醒。"""
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        clean_lid = str(listing_id or "").strip()
        if not (clean_owner and clean_ch and clean_lid):
            return 0
        res = self.posts_col.update_many(
            {
                "owner": clean_owner,
                "channel": clean_ch,
                "listing_id": clean_lid,
                "status": "sold",
                "republish_state": {"$in": ["blocked", "failed"]},
            },
            {
                "$set": {
                    "republish_claimed": True,
                    "republish_state": "skipped_disabled",
                    "republish_reason": str(reason or "已关闭自动补架"),
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
        return int(getattr(res, "modified_count", 0) or getattr(res, "matched_count", 0) or 0)

    # =========================================================================
    # 5. 买家独立会话表 (xy_conversations)
    # =========================================================================
    def get_conversation(self, owner: str, channel: str, cid: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        doc = self.convs_col.find_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "cid": str(cid or "").strip(),
            },
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def list_conversations(
        self,
        owner: str,
        channel: str,
        *,
        external_item_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        q: Dict[str, Any] = {
            "owner": str(owner or "").strip(),
            "channel": str(channel or "").strip().lower(),
        }
        if external_item_id:
            q["external_item_id"] = str(external_item_id).strip()
        return [
            dict(d)
            for d in self.convs_col.find(q, {"_id": 0}).sort([("last_message_at", -1)]).limit(max(1, int(limit)))
            if isinstance(d, dict)
        ]

    def upsert_conversation_messages(
        self,
        owner: str,
        channel: str,
        *,
        external_item_id: str,
        cid: str,
        peer_user_id: str = "",
        peer_nick: str = "",
        incoming_messages: Sequence[Dict[str, Any]] = (),
        has_gap: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """全量拉取/同步会话消息覆盖合并：已有消息覆盖最新字段、保留本地 reply_source 及未落定草稿，绝不消手机红点。"""
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        clean_cid = str(cid or "").strip()
        ext_id = str(external_item_id or "").strip()
        now = datetime.now(timezone.utc)

        existing = self.get_conversation(clean_owner, clean_ch, clean_cid) or {}
        prev_tail_peer_id = ""
        for pm in reversed(existing.get("messages") or []):
            if isinstance(pm, dict) and pm.get("sender") == "peer":
                prev_tail_peer_id = str(pm.get("message_id") or pm.get("client_uuid") or "").strip()
                break

        by_key: Dict[str, Dict[str, Any]] = {}
        order_keys: List[str] = []

        # 保留现有消息，优先保留 reply_source / 本地未完成草稿
        for raw_m in existing.get("messages") or []:
            nm = _normalize_msg(raw_m)
            if not nm:
                continue
            k = nm["message_id"]
            if k not in by_key:
                order_keys.append(k)
            by_key[k] = nm

        for raw_m in incoming_messages or ():
            nm = _normalize_msg(raw_m)
            if not nm:
                continue
            k = nm["message_id"]
            prev_m = by_key.get(k)
            if prev_m:
                if prev_m.get("reply_source") and not nm.get("reply_source"):
                    nm["reply_source"] = prev_m["reply_source"]
                by_key[k] = nm
            else:
                # 清理已落盘成功返回的乐观发送中占位条（sender=="me" 且文本一致或 uuid 一致）
                if nm.get("sender") == "me":
                    for ok_k, ok_m in list(by_key.items()):
                        if ok_m.get("delivery_status") == "sending" and ok_m.get("text") == nm.get("text"):
                            nm["reply_source"] = ok_m.get("reply_source") or nm.get("reply_source")
                            by_key.pop(ok_k, None)
                            if ok_k in order_keys:
                                order_keys.remove(ok_k)
                            break
                order_keys.append(k)
                by_key[k] = nm

        merged_msgs = [by_key[k] for k in order_keys if k in by_key]
        merged_msgs.sort(key=lambda m: int(m.get("created_at_ms") or 0))
        if len(merged_msgs) > MAX_CONV_MESSAGES:
            merged_msgs = merged_msgs[-MAX_CONV_MESSAGES:]

        new_tail_peer_id = ""
        for pm in reversed(merged_msgs):
            if pm.get("sender") == "peer":
                new_tail_peer_id = str(pm.get("message_id") or pm.get("client_uuid") or "").strip()
                break

        resolved_nick = str(peer_nick or existing.get("peer_nick") or "").strip()
        resolved_peer_uid = str(peer_user_id or existing.get("peer_user_id") or "").strip()
        conv_doc: Dict[str, Any] = {
            "owner": clean_owner,
            "channel": clean_ch,
            "cid": clean_cid,
            "external_item_id": ext_id or str(existing.get("external_item_id") or ""),
            "peer_user_id": resolved_peer_uid,
            "peer_nick": resolved_nick,
            "messages": merged_msgs,
            "has_gap": bool(existing.get("has_gap", False) if has_gap is None else has_gap),
            "human_read_msg_id": str(existing.get("human_read_msg_id") or ""),
            "human_read_at_ms": int(existing.get("human_read_at_ms") or 0),
            "human_intervened": bool(existing.get("human_intervened", False)),
            "ai_handled_msg_id": str(existing.get("ai_handled_msg_id") or ""),
            "created_at": existing.get("created_at") or now,
            "updated_at": now,
        }
        _recompute_conversation_flags(conv_doc)
        self.convs_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
            {"$set": conv_doc},
            upsert=True,
        )
        conv_doc["peer_latest_changed"] = bool(new_tail_peer_id and new_tail_peer_id != prev_tail_peer_id)
        return conv_doc

    def append_local_message(
        self,
        owner: str,
        channel: str,
        cid: str,
        message: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        clean_cid = str(cid or "").strip()
        existing = self.get_conversation(clean_owner, clean_ch, clean_cid)
        if not existing:
            return None
        nm = _normalize_msg(message)
        if not nm:
            return existing
        msgs = list(existing.get("messages") or [])
        msgs.append(nm)
        existing["messages"] = msgs[-MAX_CONV_MESSAGES:]
        if nm.get("sender") == "me" and nm.get("reply_source") != "auto":
            existing["human_intervened"] = True
            existing["human_read_msg_id"] = nm["message_id"]
            existing["human_read_at_ms"] = int(nm["created_at_ms"] or 0)
        existing["updated_at"] = datetime.now(timezone.utc)
        _recompute_conversation_flags(existing)
        self.convs_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
            {"$set": existing},
        )
        return existing

    def update_local_message_status(
        self,
        owner: str,
        channel: str,
        cid: str,
        client_uuid: str,
        *,
        delivery_status: str,
        message_id: str = "",
        image_url: str = "",
        created_at: Any = None,
        created_at_ms: int = 0,
        error: str = "",
    ) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        clean_cid = str(cid or "").strip()
        existing = self.get_conversation(clean_owner, clean_ch, clean_cid)
        if not existing:
            return None
        msgs = [dict(m) for m in (existing.get("messages") or []) if isinstance(m, dict)]
        target = None
        for m in msgs:
            if str(m.get("client_uuid") or "") == client_uuid or str(m.get("message_id") or "") == client_uuid:
                target = m
                break
        if target is not None:
            target["delivery_status"] = str(delivery_status or "sent")
            if message_id:
                target["message_id"] = str(message_id)
            if image_url:
                target["image_url"] = str(image_url)
            if created_at is not None:
                target["created_at"] = created_at
            if created_at_ms > 0:
                target["created_at_ms"] = int(created_at_ms)
            target["error"] = str(error or "")
            if target.get("sender") == "me" and target.get("reply_source") != "auto" and delivery_status == "sent":
                existing["human_read_msg_id"] = str(target.get("message_id") or client_uuid)
                existing["human_read_at_ms"] = int(target.get("created_at_ms") or 0)
        existing["messages"] = msgs[-MAX_CONV_MESSAGES:]
        existing["updated_at"] = datetime.now(timezone.utc)
        _recompute_conversation_flags(existing)
        self.convs_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
            {"$set": existing},
        )
        return existing

    def mark_conversation_human_read(self, owner: str, channel: str, cid: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        clean_cid = str(cid or "").strip()
        existing = self.get_conversation(clean_owner, clean_ch, clean_cid)
        if not existing:
            return None
        msgs = [m for m in (existing.get("messages") or []) if isinstance(m, dict)]
        last_m = msgs[-1] if msgs else None
        existing["human_read_msg_id"] = str((last_m or {}).get("message_id") or (last_m or {}).get("client_uuid") or "")
        existing["human_read_at_ms"] = int((last_m or {}).get("created_at_ms") or (datetime.now(timezone.utc).timestamp() * 1000))
        existing["updated_at"] = datetime.now(timezone.utc)
        _recompute_conversation_flags(existing)
        self.convs_col.update_one(
            {"owner": clean_owner, "channel": clean_ch, "cid": clean_cid},
            {"$set": existing},
        )
        return existing

    def mark_conversation_ai_handled(self, owner: str, channel: str, cid: str, msg_id: str) -> None:
        self.ensure_indexes()
        self.convs_col.update_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "cid": str(cid or "").strip(),
            },
            {"$set": {"ai_handled_msg_id": str(msg_id or "").strip(), "updated_at": datetime.now(timezone.utc)}},
        )

    # =========================================================================
    # 6. 独立订单与拼多多履约唯一真相源 (xy_orders)
    # =========================================================================
    def get_order(self, owner: str, channel: str, cid: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        doc = self.orders_col.find_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "cid": str(cid or "").strip(),
            },
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def get_order_by_id(self, owner: str, order_key: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_key = str(order_key or "").strip()
        if not clean_key:
            return None
        doc = self.orders_col.find_one(
            {
                "owner": clean_owner,
                "$or": [{"cid": clean_key}, {"order_id": clean_key}, {"fulfillment_id": clean_key}],
            },
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def list_orders(
        self,
        owner: str,
        channel: Optional[str] = None,
        *,
        external_item_id: Optional[str] = None,
        fulfillment_states: Optional[Sequence[str]] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        q: Dict[str, Any] = {"owner": str(owner or "").strip()}
        if channel:
            q["channel"] = str(channel).strip().lower()
        if external_item_id:
            q["external_item_id"] = str(external_item_id).strip()
        if fulfillment_states:
            q["fulfillment_state"] = {"$in": list(fulfillment_states)}
        return [
            dict(d)
            for d in self.orders_col.find(q, {"_id": 0}).sort([("updated_at", -1)]).limit(max(1, int(limit)))
            if isinstance(d, dict)
        ]

    def find_active_pdd_order_conflict(
        self,
        owner: str,
        pdd_order_sn: str,
        *,
        exclude_cid: str = "",
    ) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        for d in self.orders_col.find(
            {
                "owner": str(owner or "").strip(),
                "pdd_order_sn": str(pdd_order_sn or "").strip(),
                "fulfillment_state": {"$in": ["waiting_pdd_ship", "shipping_xianyu", "shipped"]},
            },
            {"_id": 0},
        ):
            if isinstance(d, dict) and str(d.get("cid") or "") != str(exclude_cid or ""):
                return dict(d)
        return None

    def claim_order_paid_event(self, owner: str, channel: str, cid: str) -> bool:
        self.ensure_indexes()
        res = self.orders_col.update_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "cid": str(cid or "").strip(),
                "is_paid": True,
                "is_refunding": False,
                "is_closed": False,
                "is_shipped": False,
                "paid_event_emitted": {"$in": [False, None]},
            },
            {"$set": {"paid_event_emitted": True, "updated_at": datetime.now(timezone.utc)}},
        )
        return int(getattr(res, "matched_count", 0) or 0) > 0

    def mark_order_paid_notice_sent(
        self,
        owner: str,
        channel: str,
        cid: str,
        *,
        order_id: str = "",
        text: str = "",
    ) -> bool:
        self.ensure_indexes()
        now = datetime.now(timezone.utc)
        res = self.orders_col.update_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "cid": str(cid or "").strip(),
            },
            {
                "$set": {
                    "paid_notice_sent": True,
                    "paid_notice_sent_at": now,
                    "paid_notice_order_id": str(order_id or "").strip(),
                    "paid_notice_text": str(text or "")[:500],
                    "updated_at": now,
                }
            },
        )
        return int(getattr(res, "matched_count", 0) or 0) > 0

    def claim_order_shipping(self, owner: str, channel: str, cid: str, set_fields: Dict[str, Any]) -> bool:
        self.ensure_indexes()
        res = self.orders_col.update_one(
            {
                "owner": str(owner or "").strip(),
                "channel": str(channel or "").strip().lower(),
                "cid": str(cid or "").strip(),
                "fulfillment_state": "waiting_pdd_ship",
            },
            {"$set": {**set_fields, "fulfillment_state": "shipping_xianyu", "updated_at": datetime.now(timezone.utc)}},
        )
        return int(getattr(res, "matched_count", 0) or 0) > 0

    def recover_stale_shipping_orders(self) -> int:
        self.ensure_indexes()
        now = datetime.now(timezone.utc)
        res = self.orders_col.update_many(
            {"fulfillment_state": "shipping_xianyu"},
            {
                "$set": {
                    "fulfillment_state": "paused_error",
                    "fulfillment_error_code": "RESTART_INTERRUPTED",
                    "fulfillment_message": "服务重启前正在提交闲鱼发货，为防重发已暂停，请核对闲鱼订单后点重试",
                    "updated_at": now,
                }
            },
        )
        return int(getattr(res, "modified_count", 0) or 0)

    def resume_pdd_offline_orders(self, owner: str) -> int:
        self.ensure_indexes()
        now = datetime.now(timezone.utc)
        res = self.orders_col.update_many(
            {
                "owner": str(owner or "").strip(),
                "fulfillment_state": "paused_error",
                "fulfillment_error_code": "ACCOUNT_OFFLINE",
            },
            {
                "$set": {
                    "fulfillment_state": "waiting_pdd_ship",
                    "fulfillment_error_code": "",
                    "fulfillment_message": "拼多多账号已重新在线，已恢复后台静默查单",
                    "next_poll_at": now,
                    "updated_at": now,
                }
            },
        )
        return int(getattr(res, "modified_count", 0) or 0)

    # =========================================================================
    # 7. 渠道串行任务表 (xy_jobs)
    # =========================================================================
    def create_channel_job(self, job_doc: Dict[str, Any]) -> Dict[str, Any]:
        self.ensure_indexes()
        stored = dict(job_doc)
        self.jobs_col.insert_one(stored)
        stored.pop("_id", None)
        return stored

    def get_channel_job(self, owner: str, channel: str, job_id: str) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        doc = self.jobs_col.find_one(
            {"owner": str(owner or "").strip(), "channel": str(channel or "").strip().lower(), "job_id": str(job_id or "").strip()},
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def update_channel_job(self, job_id: str, set_fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        self.ensure_indexes()
        clean_jid = str(job_id or "").strip()
        if not clean_jid:
            return None
        res = self.jobs_col.update_one({"job_id": clean_jid}, {"$set": dict(set_fields or {})})
        if int(getattr(res, "matched_count", 0) or 0) == 0:
            return None
        doc = self.jobs_col.find_one({"job_id": clean_jid}, {"_id": 0})
        return dict(doc) if isinstance(doc, dict) else None

    def list_channel_jobs(self, owner: str, channel: str, limit: int = 20) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        return [
            dict(d)
            for d in self.jobs_col.find(
                {"owner": str(owner or "").strip(), "channel": str(channel or "").strip().lower()},
                {"_id": 0},
            )
            .sort([("created_at", -1)])
            .limit(max(1, int(limit)))
            if isinstance(d, dict)
        ]

    def prune_channel_jobs(self, owner: str, channel: str, keep: int = 20) -> int:
        self.ensure_indexes()
        clean_owner = str(owner or "").strip()
        clean_ch = str(channel or "").strip().lower()
        cursor = self.jobs_col.find(
            {
                "owner": clean_owner,
                "channel": clean_ch,
                "status": {"$in": ["completed", "partial", "failed", "cancelled"]},
            },
            {"_id": 0, "job_id": 1},
        ).sort([("created_at", -1)])
        stale_ids = [
            str(d.get("job_id") or "")
            for idx, d in enumerate(cursor)
            if idx >= max(1, int(keep)) and isinstance(d, dict) and d.get("job_id")
        ]
        if not stale_ids:
            return 0
        res = self.jobs_col.delete_many({"owner": clean_owner, "channel": clean_ch, "job_id": {"$in": stale_ids}})
        return int(getattr(res, "deleted_count", 0) or 0)

    def mark_stale_channel_jobs_failed(self, active_job_ids: Sequence[str] = ()) -> int:
        self.ensure_indexes()
        now = datetime.now(timezone.utc)
        flt: Dict[str, Any] = {"status": {"$in": ["queued", "running"]}}
        keep_ids = [str(x or "").strip() for x in active_job_ids if str(x or "").strip()]
        if keep_ids:
            flt["job_id"] = {"$nin": keep_ids}
        updated = 0
        for doc in list(self.jobs_col.find(flt, {"_id": 0, "job_id": 1})):
            jid = str((doc or {}).get("job_id") or "").strip()
            if not jid:
                continue
            res = self.jobs_col.update_one(
                {"job_id": jid, "status": {"$in": ["queued", "running"]}},
                {
                    "$set": {
                        "status": "failed",
                        "error_code": "SERVER_RESTARTED",
                        "error": "服务已重启，后台任务中断",
                        "aborted_reason": "服务已重启，后台任务中断",
                        "finished_at": now,
                        "updated_at": now,
                    }
                },
            )
            updated += int(getattr(res, "matched_count", 0) or 0)
        return updated

    # =========================================================================
    # 8. 统一执行复盘日志 (xy_logs)
    # =========================================================================
    def append_log(self, entry: Dict[str, Any], *, keep_per_owner: int = 500) -> Dict[str, Any]:
        self.ensure_indexes()
        now = datetime.now(timezone.utc)
        doc = deepcopy(dict(entry or {}))
        doc.setdefault("log_id", f"log_{uuid.uuid4().hex[:14]}")
        doc.setdefault("created_at", now)
        self.logs_col.insert_one(doc)
        doc.pop("_id", None)
        clean_owner = str(doc.get("owner") or "").strip()
        if clean_owner and keep_per_owner > 0:
            cursor = self.logs_col.find({"owner": clean_owner}, {"_id": 0, "log_id": 1}).sort([("created_at", -1)])
            stale = [
                str(d.get("log_id") or "")
                for idx, d in enumerate(cursor)
                if idx >= keep_per_owner and isinstance(d, dict) and d.get("log_id")
            ]
            if stale:
                self.logs_col.delete_many({"owner": clean_owner, "log_id": {"$in": stale}})
        return doc

    def list_logs(
        self,
        owner: str,
        channel: str = "xianyu",
        *,
        kind: str = "all",
        external_item_id: str = "",
        outcome: str = "all",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        self.ensure_indexes()
        q: Dict[str, Any] = {
            "owner": str(owner or "").strip(),
            "channel": str(channel or "xianyu").strip().lower(),
        }
        if kind and kind != "all":
            q["kind"] = str(kind).strip()
        if external_item_id:
            q["external_item_id"] = str(external_item_id).strip()
        if outcome and outcome != "all":
            q["outcome"] = str(outcome).strip()
        return [
            dict(d)
            for d in self.logs_col.find(q, {"_id": 0}).sort([("created_at", -1)]).limit(max(1, min(200, int(limit))))
            if isinstance(d, dict)
        ]

    # =========================================================================
    # 9. 上游只读数据源 (favorites / products / xianyu_deal_evaluations / xianyu_items)
    # =========================================================================
    def list_favorites_by_uid(self, uid: str) -> List[Dict[str, Any]]:
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return []
        return [
            dict(d)
            for d in self.favorites_col.find({"uid": clean_uid}, {"_id": 0}).sort([("created_at", -1)]).limit(500)
            if isinstance(d, dict)
        ]

    def find_favorite_one(self, uid: str, platform: str, product_id: str) -> Optional[Dict[str, Any]]:
        clean_uid = str(uid or "").strip()
        if not clean_uid:
            return None
        doc = self.favorites_col.find_one(
            {"uid": clean_uid, "platform": normalize_platform(platform), "product_id": clean_id(product_id)},
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def batch_get_products(self, keys: Sequence[Tuple[str, str]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
        by_plat: Dict[str, List[str]] = {}
        for plat, pid in keys:
            np = normalize_platform(plat)
            cp = clean_id(pid)
            if np and cp:
                by_plat.setdefault(np, []).append(cp)
        if not by_plat:
            return {}
        or_clauses = [{"platform": p, "product_id": {"$in": list(dict.fromkeys(pids))}} for p, pids in by_plat.items()]
        query = or_clauses[0] if len(or_clauses) == 1 else {"$or": or_clauses}
        return {
            (normalize_platform(doc.get("platform")), clean_id(doc.get("product_id"))): dict(doc)
            for doc in self.products_col.find(query, {"_id": 0})
            if isinstance(doc, dict)
        }

    def get_product_one(self, platform: str, product_id: str) -> Optional[Dict[str, Any]]:
        doc = self.products_col.find_one(
            {"platform": normalize_platform(platform), "product_id": clean_id(product_id)},
            {"_id": 0},
        )
        return dict(doc) if isinstance(doc, dict) else None

    def list_evaluations(self, query: Dict[str, Any], sort_spec: Sequence[Tuple[str, int]], limit: int = 500) -> List[Dict[str, Any]]:
        return [
            dict(d)
            for d in self.evals_col.find(query, {"_id": 0}).sort(list(sort_spec)).limit(max(1, int(limit)))
            if isinstance(d, dict)
        ]

    def find_best_evaluation_for_product(self, platform: str, product_id: str) -> Optional[Dict[str, Any]]:
        docs = [
            dict(d)
            for d in self.evals_col.find(
                {"platform": normalize_platform(platform), "product_id": clean_id(product_id)},
                {"_id": 0},
            )
            .sort([("is_my_product_better", -1), ("cost_performance_ratio", -1), ("evaluated_at", -1)])
            .limit(1)
            if isinstance(d, dict)
        ]
        return docs[0] if docs else None

    def batch_get_best_evaluations(self, keys: Sequence[Tuple[str, str]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
        by_plat: Dict[str, List[str]] = {}
        for plat, pid in keys:
            np = normalize_platform(plat)
            cp = clean_id(pid)
            if np and cp:
                by_plat.setdefault(np, []).append(cp)
        if not by_plat:
            return {}
        or_clauses = [{"platform": p, "product_id": {"$in": list(dict.fromkeys(pids))}} for p, pids in by_plat.items()]
        query = or_clauses[0] if len(or_clauses) == 1 else {"$or": or_clauses}
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for doc in self.evals_col.find(
            query,
            {
                "_id": 0,
                "platform": 1,
                "product_id": 1,
                "is_my_product_better": 1,
                "cost_performance_ratio": 1,
                "evaluated_at": 1,
                "best_xianyu_product": 1,
                "candidate_product": 1,
            },
        ).sort([("is_my_product_better", -1), ("cost_performance_ratio", -1), ("evaluated_at", -1)]):
            if isinstance(doc, dict):
                k = (normalize_platform(doc.get("platform")), clean_id(doc.get("product_id")))
                out.setdefault(k, dict(doc))
        return out

    def batch_get_xianyu_items(self, item_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        clean_ids = list(dict.fromkeys(str(i or "").strip() for i in item_ids if str(i or "").strip()))
        if not clean_ids:
            return {}
        return {
            str(doc["item_id"]).strip(): dict(doc)
            for doc in self.xianyu_items_col.find({"item_id": {"$in": clean_ids}}, {"_id": 0})
            if isinstance(doc, dict) and doc.get("item_id")
        }
