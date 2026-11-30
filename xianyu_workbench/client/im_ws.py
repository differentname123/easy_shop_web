# -*- coding: utf-8 -*-
"""闲鱼 (Goofish) 轻量级长连接消息中枢与静默无头签发凭证模块。

核心原则（第一性原理 · 最小职责）：
1. 控制面（mtop.taobao.idlemessage.pc.login.token）走真实无头浏览器沙盒签发，零逆向脆弱计算；
2. 数据面（wss://wss-goofish.dingtalk.com/）在单进程轻量协程中多路复用运行：
   - 20s 心跳实时感知在线状态；
   - 主动推送 (/s/sync, /s/vulcan) 先持久化落盘再回 ACK 与 /r/SyncStatus/ackDiff（绝不消手机端未读红点）；
   - 发送回复强制过合规门禁、控速与拟人延时，等待平台真实送达回执（超时则查线上记录二次核验）；
   - 任何滑块/掉线/重连耗尽立即按账号独立 Fail-Closed 熔断，绝不死循环硬撞，也绝不连坐其它账号。
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import inspect
import io
import json
import logging
import os
import random
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.parse

import requests

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None  # type: ignore[assignment]

from .seller import validate_reply_text
from .session import (
    GOOFISH_IM_URL,
    XianyuLockTimeoutError,
    XianyuOfflineError,
    _browser_session_guard,
    _resolve_desktop_user_agent,
    _verify_account_online,
    clean_browser_cache,
)

logger = logging.getLogger("xianyu_workbench.im_ws")

GOOFISH_WS_URL = "wss://wss-goofish.dingtalk.com/"
GOOFISH_IM_IMAGE_UPLOAD_URL = (
    "https://stream-upload.goofish.com/api/upload.api"
    "?floderId=0&appkey=xy_chat&_input_charset=utf-8"
)
GOOFISH_HEADINFO_MTOP_URL = "https://h5api.m.goofish.com/h5/mtop.idle.trade.pc.message.headinfo/1.0/"
GOOFISH_CONSIGN_RENDER_URL = "https://h5api.m.goofish.com/h5/mtop.taobao.idle.logistic.consign.render/1.0/"
GOOFISH_GUESS_MAILNO_URL = "https://h5api.m.goofish.com/h5/mtop.cainiao.tdtradebusiness.guess.mailno/1.0/"
GOOFISH_CONSIGN_OFFLINE_URL = "https://h5api.m.goofish.com/h5/mtop.taobao.idle.logistic.consign.offline/1.0/"
GOOFISH_H5_APP_KEY = "34839810"
DEFAULT_IM_APP_KEY = "444e9908a51d1cb236a27862abc769c9"
DEFAULT_MAX_UINT64_CURSOR = 9007199254740991

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CHROME_MAJOR_RE = re.compile(r"Chrome/(\d+)")
_GENERIC_REMINDER_TITLES = frozenset({"交易消息", "你有一条新消息", "系统消息", "通知消息"})
_SYSTEM_TIP_PHRASES: Tuple[str, ...] = (
    "蚂蚁森林",
    "你已发货",
    "我已拍下",
    "我已付款",
    "我已发货",
    "我完成了评价",
    "买家已确认收货",
    "记得及时确认收货",
    "快给ta一个评价",
    "快给TA一个评价",
    "30分钟内回复",
    "开启不在线回复",
    "当你不在线时",
    "交易成功",
    "快递已完成取件",
    "请支付快递费",
    "已退款",
    "申请退款",
)


def is_valid_peer_nick(title: Any, *, msg_text: str = "", msg_type: str = "text") -> bool:
    """判断 reminderTitle 是否像真实买家昵称，过滤闲鱼订单/评价等系统通知文案。"""
    clean = str(title or "").strip()
    if not clean or msg_type == "system":
        return False
    if clean in _GENERIC_REMINDER_TITLES:
        return False
    if any(phrase in clean for phrase in _SYSTEM_TIP_PHRASES):
        return False
    if clean.startswith("[") and clean.endswith("]"):
        return False
    if msg_text and clean == str(msg_text).strip() and any(
        k in clean for k in ("评价", "发货", "收货", "付款", "拍下", "快递", "退款")
    ):
        return False
    return True


def sanitize_peer_nick(nick: Any, peer_user_id: str) -> str:
    """清洗买家昵称；若检测到曾被系统提示污染，则回退为稳定占位名。"""
    clean = str(nick or "").strip()
    if clean and is_valid_peer_nick(clean):
        return clean
    uid = str(peer_user_id or "").strip()
    if not uid:
        return "闲鱼买家"
    return f"买家{uid[-4:]}" if len(uid) >= 4 else f"买家{uid}"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat().replace("+00:00", "Z")


def _next_mid() -> str:
    return f"{random.randint(100, 999)}{int(time.time() * 1000)} 0"


def _build_ding_ua(desktop_ua: str) -> str:
    m = _CHROME_MAJOR_RE.search(desktop_ua or "")
    major = m.group(1) if m else "134"
    return (
        f"{desktop_ua} DingTalk(2.2.0) OS(Windows/10) "
        f"Browser(Chrome/{major}.0.0.0) DingWeb/2.2.0 IMPaaS DingWeb/2.2.0"
    )


def _strip_domain(uid_or_pair: Any) -> str:
    s = str(uid_or_pair or "").strip()
    if "@" in s:
        s = s.split("@", 1)[0].strip()
    return s


def _parse_peer_user_id(pair_first: Any, pair_second: Any, ext: Dict[str, Any], my_uid: str) -> str:
    p1 = _strip_domain(pair_first)
    p2 = _strip_domain(pair_second)
    me = str(my_uid or "").strip()
    for cand in (p1, p2):
        if cand and cand != me and cand != "0":
            return cand
    return str(ext.get("extUserId") or "").strip()


def _decode_custom_data(custom_data: Any) -> Optional[Dict[str, Any]]:
    raw = str(custom_data or "").strip()
    if not raw:
        return None
    try:
        decoded_bytes = base64.b64decode(raw)
        return json.loads(decoded_bytes.decode("utf-8", errors="replace"))
    except Exception:
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None


def normalize_lwp_message(model_or_wrap: Dict[str, Any], my_user_id: str) -> Optional[Dict[str, Any]]:
    """将单条 LWP userMessageModel 规范化为工作台消息字典。"""
    if not isinstance(model_or_wrap, dict):
        return None
    msg = model_or_wrap.get("message") if isinstance(model_or_wrap.get("message"), dict) else model_or_wrap
    if not isinstance(msg, dict):
        return None

    ext = msg.get("extension") if isinstance(msg.get("extension"), dict) else {}
    content = msg.get("content") if isinstance(msg.get("content"), dict) else {}
    message_id = str(msg.get("messageId") or "").strip()
    client_uuid = str(msg.get("uuid") or "").strip()
    created_at_ms = int(msg.get("createAt") or 0)
    sender_uid = _strip_domain(
        ext.get("senderUserId")
        or (msg.get("sender") or {}).get("uid")
        or msg.get("senderId")
        or ""
    )
    sender = "me" if (my_user_id and sender_uid == str(my_user_id).strip()) else "peer"

    outer_ct = content.get("contentType")
    msg_type = "text"
    text = ""
    image_url = ""

    if outer_ct == 1 and isinstance(content.get("text"), dict):
        text = str(content["text"].get("content") or content["text"].get("text") or "").strip()
    elif isinstance(content.get("custom"), dict):
        cust = content["custom"]
        summary = str(cust.get("summary") or "").strip()
        inner = _decode_custom_data(cust.get("data"))
        if isinstance(inner, dict):
            ict = inner.get("contentType")
            if ict == 1:
                msg_type = "text"
                text_obj = inner.get("text") if isinstance(inner.get("text"), dict) else {}
                text = str(text_obj.get("text") or text_obj.get("content") or summary).strip()
            elif ict == 2:
                msg_type = "image"
                img_obj = inner.get("image") if isinstance(inner.get("image"), dict) else {}
                pics = img_obj.get("pics") if isinstance(img_obj.get("pics"), list) else []
                if pics and isinstance(pics[0], dict):
                    image_url = str(pics[0].get("url") or "").strip()
                text = "[图片]" if not summary else summary
            elif ict == 14:
                msg_type = "system"
                tip_obj = inner.get("tip") if isinstance(inner.get("tip"), dict) else {}
                raw_tip = str(tip_obj.get("tip") or summary or ext.get("reminderContent") or "").strip()
                text = _HTML_TAG_RE.sub("", raw_tip).strip()
            else:
                msg_type = "card"
                text = summary or str(ext.get("reminderContent") or "").strip()
        else:
            msg_type = "card" if summary else "text"
            text = summary or str(ext.get("reminderContent") or "").strip()
    else:
        text = str(ext.get("reminderContent") or "").strip()
        msg_type = "system" if text else "text"

    if not text and not image_url:
        return None

    if (
        msg_type == "system"
        or sender_uid in ("", "0", "system")
        or any(phrase in text for phrase in _SYSTEM_TIP_PHRASES)
        or (text.startswith("[") and text.endswith("]") and text != "[图片]")
    ):
        sender = "system"

    created_dt = (
        datetime.fromtimestamp(created_at_ms / 1000.0, tz=timezone.utc)
        if created_at_ms > 0
        else _now_utc()
    )
    reminder_title = str(ext.get("reminderTitle") or "").strip()
    return {
        "message_id": message_id or client_uuid,
        "client_uuid": client_uuid,
        "sender": sender,
        "sender_uid": sender_uid,
        "msg_type": msg_type,
        "text": text,
        "image_url": image_url,
        "created_at_ms": created_at_ms,
        "created_at": created_dt,
        "delivery_status": "sent",
        "reminder_title": reminder_title,
        "error": "",
    }


def parse_conversations_payload(body_or_list: Any, my_user_id: str) -> List[Dict[str, Any]]:
    """从 /r/Conversation/listNewestPagination 响应体中提取我方商品的买家会话摘要。"""
    if isinstance(body_or_list, dict):
        user_convs = body_or_list.get("userConvs") or []
    elif isinstance(body_or_list, list):
        user_convs = body_or_list
    else:
        user_convs = []

    my_uid = str(my_user_id or "").strip()
    out: List[Dict[str, Any]] = []
    for entry in user_convs:
        if not isinstance(entry, dict):
            continue
        sc = entry.get("singleChatUserConversation")
        if not isinstance(sc, dict) or sc.get("visible") != 1:
            continue
        cm = sc.get("singleChatConversation")
        if not isinstance(cm, dict) or str(cm.get("bizType") or "") != "1":
            continue
        ext = cm.get("extension") if isinstance(cm.get("extension"), dict) else {}
        item_id = str(ext.get("itemId") or "").strip()
        seller_id = str(ext.get("itemSellerId") or "").strip()
        cid = str(cm.get("cid") or "").strip()
        if not cid or not item_id:
            continue
        # 仅监控别人咨询「我方商品」的会话（若 seller_id 存在且不等于自己则属于我去问别人，跳过）
        if seller_id and my_uid and seller_id != my_uid:
            continue

        peer_uid = _parse_peer_user_id(cm.get("pairFirst"), cm.get("pairSecond"), ext, my_uid)
        if not peer_uid:
            continue

        last_msg_raw = sc.get("lastMessage") if isinstance(sc.get("lastMessage"), dict) else None
        last_msg_norm = normalize_lwp_message(last_msg_raw, my_uid) if last_msg_raw else None
        mod_ms = int(sc.get("modifyTime") or (last_msg_norm or {}).get("created_at_ms") or 0)
        mod_dt = datetime.fromtimestamp(mod_ms / 1000.0, tz=timezone.utc) if mod_ms > 0 else _now_utc()

        peer_nick = ""
        if last_msg_norm and last_msg_norm.get("sender") == "peer":
            rt_title = str(last_msg_norm.get("reminder_title") or "").strip()
            if is_valid_peer_nick(
                rt_title,
                msg_text=str(last_msg_norm.get("text") or ""),
                msg_type=str(last_msg_norm.get("msg_type") or "text"),
            ):
                peer_nick = rt_title
        if not peer_nick:
            peer_nick = sanitize_peer_nick("", peer_uid)

        out.append({
            "cid": cid,
            "external_item_id": item_id,
            "item_title": str(ext.get("itemTitle") or "").strip(),
            "item_pic": str(ext.get("itemMainPic") or "").strip(),
            "item_url": f"https://www.goofish.com/item?id={item_id}",
            "peer_user_id": peer_uid,
            "peer_nick": peer_nick,
            "unread_count": int(sc.get("redPoint") or 0),
            "modify_time_ms": mod_ms,
            "last_message_at": mod_dt,
            "last_message_id": str(((last_msg_raw or {}).get("message") or {}).get("messageId") or ""),
            "last_message_preview": str((last_msg_norm or {}).get("text") or ""),
            "last_message": last_msg_norm,
        })
    return out


def parse_messages_payload(body: Any, my_user_id: str) -> Tuple[List[Dict[str, Any]], str]:
    """解析 /r/MessageManager/listUserMessages 返回的完整消息列表并提取买家真实脱敏昵称。"""
    models = (body.get("userMessageModels") or []) if isinstance(body, dict) else []
    msgs: List[Dict[str, Any]] = []
    peer_nick = ""
    for raw in models:
        norm = normalize_lwp_message(raw, my_user_id)
        if norm is None:
            continue
        if not peer_nick and norm.get("sender") == "peer":
            rt_title = str(norm.get("reminder_title") or "").strip()
            if is_valid_peer_nick(
                rt_title,
                msg_text=str(norm.get("text") or ""),
                msg_type=str(norm.get("msg_type") or "text"),
            ):
                peer_nick = rt_title
        norm.pop("reminder_title", None)
        msgs.append(norm)
    msgs.sort(key=lambda m: (int(m.get("created_at_ms") or 0), str(m.get("message_id") or "")))
    return msgs, peer_nick


def _build_lwp_send_envelope(
    *,
    cid: str,
    peer_user_id: str,
    my_user_id: str,
    inner_content: Dict[str, Any],
    client_uuid: str = "",
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    uid_val = client_uuid or f"-{int(time.time() * 1000)}{random.randint(10000, 99999)}"
    b64_data = base64.b64encode(
        json.dumps(inner_content, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    msg_obj: Dict[str, Any] = {
        "uuid": uid_val,
        "cid": cid,
        "conversationType": 1,
        "content": {
            "contentType": 101,
            "custom": {"type": 1, "data": b64_data},
        },
        "redPointPolicy": 0,
        "extension": {"extJson": "{}"},
        "ctx": {"appVersion": "1.0", "platform": "web"},
        "mtags": {},
        "msgReadStatusSetting": 1,
    }
    scope_obj: Dict[str, Any] = {
        "actualReceivers": [
            f"{_strip_domain(peer_user_id)}@goofish",
            f"{_strip_domain(my_user_id)}@goofish",
        ]
    }
    return uid_val, msg_obj, scope_obj


def build_text_send_payload(
    *,
    cid: str,
    peer_user_id: str,
    my_user_id: str,
    text: str,
    client_uuid: str = "",
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """构造实时校验过的 /r/MessageSend/sendByReceiverScope 文本消息参数元组。"""
    return _build_lwp_send_envelope(
        cid=cid,
        peer_user_id=peer_user_id,
        my_user_id=my_user_id,
        inner_content={"contentType": 1, "text": {"text": text}},
        client_uuid=client_uuid,
    )


def build_image_send_payload(
    *,
    cid: str,
    peer_user_id: str,
    my_user_id: str,
    image_url: str,
    width: int = 0,
    height: int = 0,
    client_uuid: str = "",
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """构造闲鱼网页端 IM 图片消息 /r/MessageSend/sendByReceiverScope 参数元组。"""
    return _build_lwp_send_envelope(
        cid=cid,
        peer_user_id=peer_user_id,
        my_user_id=my_user_id,
        inner_content={
            "contentType": 2,
            "image": {
                "pics": [
                    {
                        "height": int(height or 0),
                        "type": 0,
                        "url": str(image_url).strip(),
                        "width": int(width or 0),
                    }
                ]
            },
        },
        client_uuid=client_uuid,
    )


def _image_dimensions(image_bytes: bytes) -> Tuple[int, int]:
    if Image is None:
        return 0, 0
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            return int(w), int(h)
    except Exception:
        return 0, 0


def upload_im_image(
    image_bytes: bytes,
    *,
    filename: str = "chat.jpg",
    mime_type: str = "image/jpeg",
    cookies: Optional[Dict[str, str]] = None,
    desktop_ua: str = "",
) -> Dict[str, Any]:
    """直传聊天图片至闲鱼官方流媒体图床（零浏览器额外启动），返回 CDN URL 与宽高。"""
    if not image_bytes:
        return {"ok": False, "error_code": "EMPTY_IMAGE", "message": "图片内容不能为空"}
    if not cookies:
        return {"ok": False, "auth_expired": True, "error_code": "NO_UPLOAD_COOKIE", "message": "上传凭证尚未就绪"}

    ua = desktop_ua or _resolve_desktop_user_agent()
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.goofish.com",
        "Referer": "https://www.goofish.com/im",
        "User-Agent": ua,
    }
    try:
        resp = requests.post(
            GOOFISH_IM_IMAGE_UPLOAD_URL,
            files={"file": (filename, image_bytes, mime_type)},
            cookies=cookies,
            headers=headers,
            timeout=20,
        )
    except Exception as exc:
        return {"ok": False, "error_code": "UPLOAD_NETWORK_ERROR", "message": f"上传图片网络异常: {exc}"}

    if resp.status_code in (401, 403):
        return {"ok": False, "auth_expired": True, "error_code": "UPLOAD_AUTH_EXPIRED", "message": "上传登录凭证已过期"}

    try:
        body = resp.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        auth_hint = resp.status_code >= 300 or "login" in str(resp.url or "").lower()
        return {
            "ok": False,
            "auth_expired": auth_hint,
            "error_code": "UPLOAD_INVALID_RESPONSE",
            "message": f"图片上传返回异常（HTTP {resp.status_code}）",
        }

    obj = body.get("object") if isinstance(body.get("object"), dict) else {}
    img_url = str(obj.get("url") or "").strip()
    if not img_url:
        msg = str(body.get("message") or body.get("errorMsg") or "").strip()
        lowered = msg.lower()
        auth_exp = any(k in lowered for k in ("login", "session", "auth", "token", "登录", "过期"))
        return {
            "ok": False,
            "auth_expired": auth_exp,
            "error_code": "UPLOAD_FAILED",
            "message": msg or "闲鱼图床未返回图片地址",
        }

    width, height = 0, 0
    pix = str(obj.get("pix") or "").strip()
    if "x" in pix.lower():
        parts = pix.lower().split("x", 1)
        try:
            width, height = int(parts[0]), int(parts[1])
        except ValueError:
            width, height = 0, 0
    if width <= 0 or height <= 0:
        width, height = _image_dimensions(image_bytes)

    return {"ok": True, "url": img_url, "width": width, "height": height}


def parse_trade_headinfo(data: Any) -> Dict[str, Any]:
    """解析 `mtop.idle.trade.pc.message.headinfo` 返回的真实会话订单与售后状态。"""
    if not isinstance(data, dict):
        return {
            "verified": False,
            "has_order": None,
            "order_id": "",
            "order_status_code": "",
            "trade_state": "unknown",
            "status_name": "订单状态未知",
            "tips": "",
            "is_paid": False,
            "is_shipped": False,
            "is_refunding": False,
            "is_closed": False,
            "actions": [],
        }
    common = data.get("commonData") if isinstance(data.get("commonData"), dict) else {}
    ut_args = common.get("utArgs") if isinstance(common.get("utArgs"), dict) else {}
    middle_data = ((data.get("middle") or {}).get("data")) if isinstance(data.get("middle"), dict) else {}
    if not isinstance(middle_data, dict):
        middle_data = {}
    right_data = ((data.get("right") or {}).get("data")) if isinstance(data.get("right"), dict) else {}
    if not isinstance(right_data, dict):
        right_data = {}

    order_id = str(common.get("orderId") or ut_args.get("orderId") or "").strip()
    if order_id in ("0", "None", "null"):
        order_id = ""
    order_status_code = str(ut_args.get("orderStatus") or "").strip()
    order_status_name = str(ut_args.get("orderStatusName") or "").strip()
    actions: List[Dict[str, str]] = []
    for btn in right_data.get("btnList") or []:
        if not isinstance(btn, dict):
            continue
        name = str(btn.get("name") or "").strip()
        action = str(btn.get("tradeAction") or "").strip()
        if name or action:
            actions.append({"name": name, "action": action})

    if not order_id:
        return {
            "verified": True,
            "has_order": False,
            "order_id": "",
            "order_status_code": "",
            "trade_state": "no_order",
            "status_name": "未下单",
            "tips": "",
            "is_paid": False,
            "is_shipped": False,
            "is_refunding": False,
            "is_closed": False,
            "actions": [],
        }

    middle_tips = str(middle_data.get("tips") or "").strip()
    status_label = order_status_name or middle_tips or "已有订单"
    action_names = " ".join(a["name"] for a in actions)
    combined = f"{order_status_name} {middle_tips} {action_names}"

    is_refunding = any(k in combined for k in ("退款", "退货", "售后", "维权", "介入")) or any(
        "REFUND" in a["action"].upper() or "DISPUTE" in a["action"].upper() for a in actions
    )
    is_closed = any(k in f"{order_status_name} {middle_tips}" for k in ("交易关闭", "已关闭", "已取消"))
    is_completed = any(k in f"{order_status_name} {middle_tips}" for k in ("交易成功", "已确认收货"))
    is_unpaid = any(k in f"{order_status_name} {middle_tips}" for k in ("等待买家付款", "待付款", "未付款"))
    is_shipped = is_completed or any(
        k in f"{order_status_name} {middle_tips}"
        for k in ("已发货", "已发出", "等待买家确认收货", "还没确认收货", "未确认收货", "待收货", "已揽收")
    )
    is_paid_to_ship = (not is_unpaid and not is_closed and not is_shipped) and (
        any(k in combined for k in ("等待卖家发货", "待发货", "买家已付款", "去发货"))
        or any("DELIVER" in a["action"].upper() or "SHIP" in a["action"].upper() for a in actions)
    )

    if is_refunding:
        trade_state = "refunding"
    elif is_closed:
        trade_state = "closed"
    elif is_unpaid:
        trade_state = "unpaid"
    elif is_completed:
        trade_state = "completed"
    elif is_shipped:
        trade_state = "shipped"
    elif is_paid_to_ship:
        trade_state = "paid_to_ship"
    else:
        trade_state = "ordered"

    is_paid = (not is_unpaid) and (is_paid_to_ship or is_shipped or is_completed or (is_refunding and not is_closed))
    return {
        "verified": True,
        "has_order": True,
        "order_id": order_id,
        "order_status_code": order_status_code,
        "trade_state": trade_state,
        "status_name": status_label,
        "tips": middle_tips,
        "is_paid": bool(is_paid),
        "is_shipped": bool(is_shipped),
        "is_refunding": bool(is_refunding),
        "is_closed": bool(is_closed),
        "actions": actions,
    }


def _call_goofish_mtop(
    api_name: str,
    url: str,
    req_data: Dict[str, Any],
    *,
    cookies: Optional[Dict[str, str]],
    desktop_ua: str = "",
    method: str = "GET",
    origin: str = "https://www.goofish.com",
    referer: str = "https://www.goofish.com/im",
    err_prefix: str = "MTOP",
    err_label: str = "接口",
    include_session_option: bool = False,
    timeout_sec: float = 10.0,
) -> Dict[str, Any]:
    """共享闲鱼 MTOP HTTP 签名请求、_m_h5_tk 刷新重试与 Fail-Closed 异常分类器。"""
    if not cookies:
        return {"ok": False, "auth_expired": True, "error_code": "NO_MTOP_COOKIE", "message": "查询凭证未就绪"}

    cookie_jar = dict(cookies)
    ua = desktop_ua or _resolve_desktop_user_agent()
    data_str = json.dumps(req_data, separators=(",", ":"), ensure_ascii=False)
    headers = {
        "Accept": "application/json",
        "Origin": origin,
        "Referer": referer,
        "User-Agent": ua,
    }
    upper_method = str(method or "GET").strip().upper()

    for attempt in range(2):
        h5_tk = str(cookie_jar.get("_m_h5_tk") or "").strip()
        token = h5_tk.split("_", 1)[0] if h5_tk else ""
        t_ms = str(int(time.time() * 1000))
        sign = hashlib.md5(f"{token}&{t_ms}&{GOOFISH_H5_APP_KEY}&{data_str}".encode("utf-8")).hexdigest()
        params: Dict[str, str] = {
            "jsv": "2.7.2",
            "appKey": GOOFISH_H5_APP_KEY,
            "t": t_ms,
            "sign": sign,
            "v": "1.0",
            "type": "originaljson",
            "dataType": "json",
            "timeout": "15000",
            "api": api_name,
        }
        if include_session_option:
            params["sessionOption"] = "AutoLoginOnly"

        try:
            if upper_method == "POST":
                resp = requests.post(
                    url,
                    params=params,
                    data={"data": data_str},
                    cookies=cookie_jar,
                    headers=headers,
                    timeout=timeout_sec,
                )
            else:
                params["data"] = data_str
                resp = requests.get(
                    url,
                    params=params,
                    cookies=cookie_jar,
                    headers=headers,
                    timeout=timeout_sec,
                )
            for ck_name in ("_m_h5_tk", "_m_h5_tk_enc"):
                ck_val = resp.cookies.get(ck_name)
                if ck_val:
                    cookie_jar[ck_name] = ck_val
            body = resp.json()
        except Exception as exc:
            return {
                "ok": False,
                "error_code": f"{err_prefix}_NETWORK_ERROR",
                "message": f"{err_label}请求异常: {exc}",
            }

        if not isinstance(body, dict):
            return {
                "ok": False,
                "error_code": f"{err_prefix}_INVALID_BODY",
                "message": f"{err_label}响应格式异常",
            }

        ret_str = " | ".join(str(x) for x in (body.get("ret") or []))
        if "SUCCESS" in ret_str and isinstance(body.get("data"), dict):
            return {"ok": True, "body": body, "updated_cookies": cookie_jar}

        if attempt == 0 and any(k in ret_str for k in ("TOKEN_EXPIRED", "TOKEN_EMPTY")) and resp.cookies.get("_m_h5_tk"):
            continue

        auth_exp = any(
            k in ret_str
            for k in ("SESSION_EXPIRED", "FAIL_SYS_USER_VALIDATE", "RGV587", "TOKEN_EXPIRED", "TOKEN_EMPTY")
        )
        return {
            "ok": False,
            "auth_expired": auth_exp,
            "error_code": f"{err_prefix}_API_ERROR",
            "message": ret_str or f"{err_label}返回失败",
        }

    return {
        "ok": False,
        "auth_expired": True,
        "error_code": f"{err_prefix}_TOKEN_RETRY_FAILED",
        "message": f"{err_label}令牌重试失败",
    }


def fetch_im_trade_headinfo(
    item_id: str,
    cid: str,
    *,
    cookies: Optional[Dict[str, str]] = None,
    desktop_ua: str = "",
    timeout_sec: float = 8.0,
) -> Dict[str, Any]:
    """直连闲鱼官方 `mtop.idle.trade.pc.message.headinfo` 实时核验该会话真实订单与退款状态（零浏览器启动）。"""
    clean_item = str(item_id or "").strip()
    clean_sid = _strip_domain(cid)
    if not clean_item or not clean_sid:
        return {"ok": False, "error_code": "INVALID_TRADE_QUERY", "message": "缺少商品或会话 ID"}
    req_data: Dict[str, Any] = {
        "itemId": int(clean_item) if clean_item.isdigit() else clean_item,
        "sessionId": int(clean_sid) if clean_sid.isdigit() else clean_sid,
        "sessionType": 1,
    }
    res = _call_goofish_mtop(
        "mtop.idle.trade.pc.message.headinfo",
        GOOFISH_HEADINFO_MTOP_URL,
        req_data,
        cookies=cookies,
        desktop_ua=desktop_ua,
        method="GET",
        origin="https://www.goofish.com",
        referer="https://www.goofish.com/im",
        err_prefix="HEADINFO",
        err_label="订单状态核验",
        include_session_option=True,
        timeout_sec=timeout_sec,
    )
    if not res.get("ok"):
        return res
    parsed = parse_trade_headinfo(res["body"]["data"])
    parsed["checked_at"] = _now_utc()
    return {"ok": True, "trade_info": parsed, "updated_cookies": res["updated_cookies"]}


_COURIER_FAMILY_TOKENS: Tuple[Tuple[str, ...], ...] = (
    ("邮政", "ems", "中国邮政"),
    ("中通", "zto"),
    ("圆通", "yto"),
    ("申通", "sto"),
    ("韵达", "yunda"),
    ("极兔", "百世", "j&t", "htky"),
    ("顺丰", "sf"),
    ("德邦", "deppon"),
    ("京东", "jd"),
    ("丹鸟", "菜鸟"),
)


def _normalize_courier_text(name: str) -> str:
    s = str(name or "").strip().lower()
    for pat in ("有限公司", "集团", "股份", "电商标快", "标准快递", "快递包裹", "快递", "速递", "速运", "快运", "物流", "中国", " "):
        s = s.replace(pat, "")
    return s


def match_courier_names(expected_name: str, candidate_name: str) -> bool:
    """比对上下游快递公司名称是否同源；任一为空返回 True 以便采用菜鸟识别权威结果。"""
    exp = str(expected_name or "").strip()
    cand = str(candidate_name or "").strip()
    if not exp or not cand:
        return True
    exp_low, cand_low = exp.lower(), cand.lower()
    exp_fam = next((idx for idx, fam in enumerate(_COURIER_FAMILY_TOKENS) if any(k in exp_low for k in fam)), None)
    cand_fam = next((idx for idx, fam in enumerate(_COURIER_FAMILY_TOKENS) if any(k in cand_low for k in fam)), None)
    if exp_fam is not None or cand_fam is not None:
        return exp_fam == cand_fam
    n1, n2 = _normalize_courier_text(exp), _normalize_courier_text(cand)
    return not n1 or not n2 or n1 in n2 or n2 in n1


def fetch_consign_render(
    order_id: str,
    *,
    cookies: Optional[Dict[str, str]] = None,
    desktop_ua: str = "",
    timeout_sec: float = 10.0,
) -> Dict[str, Any]:
    """查询闲鱼订单发货配置（退货寄件 `addressId` 与是否允许 `OFFLINE_CONSIGN` 自填运单号）。"""
    clean_oid = str(order_id or "").strip()
    if not clean_oid:
        return {"ok": False, "error_code": "INVALID_ORDER_ID", "message": "缺少闲鱼订单号"}
    res = _call_goofish_mtop(
        "mtop.taobao.idle.logistic.consign.render",
        GOOFISH_CONSIGN_RENDER_URL,
        {"orderId": clean_oid, "pageSource": "idleDelivery"},
        cookies=cookies,
        desktop_ua=desktop_ua,
        method="POST",
        origin="https://h5.m.goofish.com",
        referer="https://h5.m.goofish.com/",
        err_prefix="CONSIGN_RENDER",
        err_label="闲鱼发货页配置查询",
        timeout_sec=timeout_sec,
    )
    if not res.get("ok"):
        return res
    inner = (res["body"].get("data") or {}).get("data")
    if not isinstance(inner, dict):
        return {"ok": False, "error_code": "CONSIGN_RENDER_EMPTY", "message": "闲鱼发货配置返回为空"}
    types = [str(x or "").strip() for x in (inner.get("idleLogisticTypes") or []) if str(x or "").strip()]
    if types and "OFFLINE_CONSIGN" not in types:
        return {
            "ok": False,
            "error_code": "OFFLINE_CONSIGN_UNSUPPORTED",
            "message": f"该闲鱼订单不支持自行填写快递单号发货（支持类型: {','.join(types)}）",
        }
    sender = inner.get("senderAddressInfo") if isinstance(inner.get("senderAddressInfo"), dict) else {}
    addr_id = str(sender.get("addressId") or "").strip()
    if not addr_id or addr_id == "0":
        return {
            "ok": False,
            "error_code": "NO_SENDER_ADDRESS",
            "message": "请先在闲鱼配置至少一个默认退货寄件地址，否则无法提交线下发货",
        }
    return {
        "ok": True,
        "address_id": addr_id,
        "idle_logistic_types": types,
        "updated_cookies": res["updated_cookies"],
    }


def guess_mailno_company(
    mail_no: str,
    *,
    cookies: Optional[Dict[str, str]] = None,
    desktop_ua: str = "",
    timeout_sec: float = 10.0,
) -> Dict[str, Any]:
    """调用闲鱼菜鸟单号识别接口 `mtop.cainiao.tdtradebusiness.guess.mailno` 解析标准快递编码。"""
    clean_no = str(mail_no or "").strip()
    if not clean_no:
        return {"ok": False, "error_code": "EMPTY_MAILNO", "message": "快递单号为空"}
    res = _call_goofish_mtop(
        "mtop.cainiao.tdtradebusiness.guess.mailno",
        GOOFISH_GUESS_MAILNO_URL,
        {"mailNo": clean_no},
        cookies=cookies,
        desktop_ua=desktop_ua,
        method="GET",
        origin="https://h5.m.goofish.com",
        referer="https://h5.m.goofish.com/",
        err_prefix="GUESS_MAILNO",
        err_label="快递单号识别",
        timeout_sec=timeout_sec,
    )
    if not res.get("ok"):
        return res
    data = res["body"].get("data") if isinstance(res["body"].get("data"), dict) else {}
    cp_code = str(data.get("cpCode") or "").strip()
    cp_name = str(data.get("cpName") or "").strip()
    brand_code = str(data.get("brandCode") or cp_code).strip()
    if not cp_code:
        return {
            "ok": False,
            "error_code": "COURIER_UNRECOGNIZED",
            "message": f"无法根据运单号 {clean_no} 自动识别快递公司，已暂停等待人工处理",
        }
    return {
        "ok": True,
        "cp_code": cp_code,
        "brand_code": brand_code,
        "cp_name": cp_name,
        "updated_cookies": res["updated_cookies"],
    }


def submit_offline_consign(
    order_id: str,
    *,
    mail_no: str,
    cp_code: str,
    brand_code: str,
    address_id: str,
    cookies: Optional[Dict[str, str]] = None,
    desktop_ua: str = "",
    timeout_sec: float = 12.0,
) -> Dict[str, Any]:
    """调用闲鱼 `mtop.taobao.idle.logistic.consign.offline` 提交线下快递单号完成发货。"""
    clean_oid = str(order_id or "").strip()
    clean_no = str(mail_no or "").strip()
    clean_cp = str(cp_code or "").strip()
    clean_addr = str(address_id or "").strip()
    clean_brand = str(brand_code or clean_cp).strip()
    if not (clean_oid and clean_no and clean_cp and clean_addr):
        return {"ok": False, "error_code": "INVALID_CONSIGN_PARAMS", "message": "闲鱼发货缺少必要参数"}

    res = _call_goofish_mtop(
        "mtop.taobao.idle.logistic.consign.offline",
        GOOFISH_CONSIGN_OFFLINE_URL,
        {
            "orderId": clean_oid,
            "mailNo": clean_no,
            "cpCode": clean_cp,
            "addressId": clean_addr,
            "brandCode": clean_brand,
        },
        cookies=cookies,
        desktop_ua=desktop_ua,
        method="POST",
        origin="https://h5.m.goofish.com",
        referer="https://h5.m.goofish.com/",
        err_prefix="CONSIGN_OFFLINE",
        err_label="闲鱼提交发货",
        timeout_sec=timeout_sec,
    )
    if not res.get("ok"):
        return res
    inner = (res["body"].get("data") or {}).get("data")
    if isinstance(inner, dict) and inner.get("orderId"):
        return {
            "ok": True,
            "order_id": str(inner["orderId"]),
            "updated_cookies": res["updated_cookies"],
        }
    return {
        "ok": True,
        "order_id": clean_oid,
        "updated_cookies": res["updated_cookies"],
    }


def mint_im_credentials(
    user_data_dir: str,
    *,
    lock_timeout_sec: float = 30.0,
    operation_timeout_sec: float = 35.0,
) -> Dict[str, Any]:
    """
    通过真实静默无头 Chrome 打开 goofish.com/im 签发并截获最新 WS 通行证（Zero 逆向自算签名）：
    返回 {"ok": True, "user_id": ..., "nickname": ..., "access_token": ..., "device_id": ..., "app_key": ...}。
    遇掉线或风控滑块严格 Fail-Closed 返回 error_code="ACCOUNT_OFFLINE" / "RISK_CONTROL_BLOCKED"。
    """
    clean_browser_cache(user_data_dir)
    minted: Dict[str, Any] = {}
    desktop_ua = _resolve_desktop_user_agent()
    try:
        with _browser_session_guard(
            user_data_dir=user_data_dir,
            task_name="im_mint_token",
            debug=False,
            lock_timeout_sec=lock_timeout_sec,
            operation_timeout_sec=operation_timeout_sec,
            lock_scope="profile",
        ) as (context, page, auth_tracker):
            def _on_resp(resp: Any) -> None:
                url = getattr(resp, "url", "") or ""
                if "mtop.taobao.idlemessage.pc.login.token" not in url:
                    return
                try:
                    post = urllib.parse.parse_qs(resp.request.post_data or "")
                    req_data = json.loads((post.get("data") or ["{}"])[0])
                    body = resp.json()
                    data = (body.get("data") or {}) if isinstance(body, dict) else {}
                    if data.get("accessToken"):
                        minted["device_id"] = str(req_data.get("deviceId") or "").strip()
                        minted["app_key"] = str(req_data.get("appKey") or DEFAULT_IM_APP_KEY).strip()
                        minted["access_token"] = str(data.get("accessToken") or "").strip()
                        minted["expired_ms"] = int(data.get("accessTokenExpiredTime") or 86400000)
                except Exception:
                    pass

            page.on("response", _on_resp)
            page.goto(GOOFISH_IM_URL, wait_until="domcontentloaded")
            for _ in range(35):
                if (
                    minted.get("access_token")
                    or auth_tracker.get("risk_rets")
                    or auth_tracker.get("expired_rets")
                ):
                    break
                page.wait_for_timeout(250)

            unb = _verify_account_online(
                context, page, auth_tracker, user_data_dir, task_name="im_mint_token"
            )
            nick = str(auth_tracker.get("display_name") or "").strip()
            cookie_map: Dict[str, str] = {}
            try:
                raw_cookies = context.cookies([
                    "https://www.goofish.com",
                    "https://h5api.m.goofish.com",
                    "https://stream-upload.goofish.com",
                ])
                for ck in raw_cookies or []:
                    if isinstance(ck, dict) and ck.get("name"):
                        cookie_map[str(ck["name"])] = str(ck.get("value") or "")
            except Exception:
                cookie_map = {}
            if not minted.get("access_token"):
                return {
                    "ok": False,
                    "error_code": "TOKEN_MINT_TIMEOUT",
                    "message": "未截获到闲鱼消息通行证，请稍后重试",
                    "user_id": unb,
                    "nickname": nick,
                }
            return {
                "ok": True,
                "user_id": unb,
                "nickname": nick,
                "access_token": minted["access_token"],
                "device_id": minted.get("device_id") or "",
                "app_key": minted.get("app_key") or DEFAULT_IM_APP_KEY,
                "expired_ms": int(minted.get("expired_ms") or 86400000),
                "desktop_ua": desktop_ua,
                "ding_ua": _build_ding_ua(desktop_ua),
                "cookies": cookie_map,
            }
    except XianyuOfflineError as exc:
        return {
            "ok": False,
            "error_code": exc.error_code,
            "message": exc.reason,
        }
    except XianyuLockTimeoutError as exc:
        return {
            "ok": False,
            "error_code": "LOCK_TIMEOUT",
            "message": str(exc),
        }
    except Exception as exc:
        return {
            "ok": False,
            "error_code": "MINT_ERROR",
            "message": str(exc),
        }


async def _connect_goofish_ws(headers: Dict[str, str]):
    if websockets is None:  # pragma: no cover
        raise RuntimeError("未安装 websockets 库")
    params = inspect.signature(websockets.connect).parameters
    kw: Dict[str, Any] = {"ping_interval": None, "max_size": 8 * 1024 * 1024}
    if "additional_headers" in params:
        kw["additional_headers"] = headers
    else:
        kw["extra_headers"] = headers
    return await websockets.connect(GOOFISH_WS_URL, **kw)


@dataclass
class _AccountRuntime:
    account_key: str
    profile_dir: str
    owner: str
    channel: str
    on_conversations: Callable[[str, List[Dict[str, Any]]], None]
    on_state_change: Callable[[str, Dict[str, Any]], None]
    on_maintenance_tick: Optional[Callable[[str], None]] = None

    state: str = "stopped"  # stopped | recovering | online | attention | paused_risk | offline
    message: str = "尚未启动"
    error_code: str = ""
    user_id: str = ""
    nickname: str = ""
    last_sync_at: Optional[datetime] = None

    credentials: Optional[Dict[str, Any]] = None
    token_minted_mono: float = 0.0
    sid: str = ""
    ws: Any = None
    task: Optional[asyncio.Task] = None
    stop_requested: bool = False
    send_lock: Optional[asyncio.Lock] = None
    mint_lock: Optional[asyncio.Lock] = None
    pending_rpcs: Dict[str, asyncio.Future] = field(default_factory=dict)
    conv_fingerprints: Dict[str, str] = field(default_factory=dict)
    send_timestamps: List[float] = field(default_factory=list)
    last_send_mono: float = 0.0


class XianyuIMHub:
    """多账号共享单线程轻量级 LWP WebSocket 守护中枢（可独立脱机单测）。"""

    def __init__(
        self,
        *,
        mint_fn: Callable[[str], Dict[str, Any]] = mint_im_credentials,
        ws_connect_fn: Callable[[Dict[str, str]], Any] = _connect_goofish_ws,
        upload_image_fn: Callable[..., Dict[str, Any]] = upload_im_image,
        headinfo_fn: Callable[..., Dict[str, Any]] = fetch_im_trade_headinfo,
        consign_render_fn: Callable[..., Dict[str, Any]] = fetch_consign_render,
        guess_mailno_fn: Callable[..., Dict[str, Any]] = guess_mailno_company,
        consign_offline_fn: Callable[..., Dict[str, Any]] = submit_offline_consign,
        heartbeat_interval_sec: float = 20.0,
        heartbeat_timeout_sec: float = 10.0,
        delta_sync_interval_sec: float = 120.0,
        token_refresh_interval_sec: float = 14 * 3600.0,
        max_recovering_sec: float = 180.0,
        slow_recover_interval_sec: float = 180.0,
        send_delay_range: Tuple[float, float] = (0.0, 0.0),
        min_send_interval_sec: float = 0.0,
        max_sends_per_minute: int = 15,
    ) -> None:
        self._mint_fn = mint_fn
        self._ws_connect_fn = ws_connect_fn
        self._upload_image_fn = upload_image_fn
        self._headinfo_fn = headinfo_fn
        self._consign_render_fn = consign_render_fn
        self._guess_mailno_fn = guess_mailno_fn
        self._consign_offline_fn = consign_offline_fn
        self._heartbeat_interval_sec = max(1.0, float(heartbeat_interval_sec))
        self._heartbeat_timeout_sec = max(1.0, float(heartbeat_timeout_sec))
        self._delta_sync_interval_sec = max(5.0, float(delta_sync_interval_sec))
        self._token_refresh_interval_sec = max(60.0, float(token_refresh_interval_sec))
        self._max_recovering_sec = max(1.0, float(max_recovering_sec))
        self._slow_recover_interval_sec = max(0.0, float(slow_recover_interval_sec))
        lo, hi = send_delay_range
        self._send_delay_range = (max(0.0, float(lo)), max(0.0, float(hi)))
        self._min_send_interval_sec = max(0.0, float(min_send_interval_sec))
        self._max_sends_per_minute = max(1, int(max_sends_per_minute))
        self._ship_verify_retry_delay_sec: float = 1.0

        self._guard = threading.Lock()
        self._accounts: Dict[str, _AccountRuntime] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ready_ev = threading.Event()
        self._shutting_down = False

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._guard:
            if self._shutting_down:
                raise RuntimeError("IM 服务正在关闭")
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            self._ready_ev.clear()

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                self._ready_ev.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for t in pending:
                        t.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()

            t = threading.Thread(target=_runner, name="xy-im-ws-hub", daemon=True)
            self._thread = t
            t.start()
        self._ready_ev.wait(timeout=5.0)
        assert self._loop is not None
        return self._loop

    def ensure_started(
        self,
        account_key: str,
        *,
        profile_dir: str,
        owner: str,
        channel: str,
        on_conversations: Callable[[str, List[Dict[str, Any]]], None],
        on_state_change: Callable[[str, Dict[str, Any]], None],
        on_maintenance_tick: Optional[Callable[[str], None]] = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(
            self._async_ensure_started(
                account_key=account_key,
                profile_dir=profile_dir,
                owner=owner,
                channel=channel,
                on_conversations=on_conversations,
                on_state_change=on_state_change,
                on_maintenance_tick=on_maintenance_tick,
                force_refresh=force_refresh,
            ),
            loop,
        )
        return fut.result(timeout=5.0)

    def stop_account(self, account_key: str, *, timeout_sec: float = 5.0) -> None:
        with self._guard:
            loop = self._loop
            rt = self._accounts.get(account_key)
        if loop is None or rt is None or loop.is_closed():
            return
        fut = asyncio.run_coroutine_threadsafe(self._async_stop_account(rt), loop)
        try:
            fut.result(timeout=timeout_sec)
        except Exception:
            pass

    def sync_now(self, account_key: str, *, timeout_sec: float = 12.0) -> Dict[str, Any]:
        with self._guard:
            loop = self._loop
            rt = self._accounts.get(account_key)
        if loop is None or rt is None or loop.is_closed():
            return {"ok": False, "message": "消息监控尚未启动"}
        fut = asyncio.run_coroutine_threadsafe(self._async_sync_conversations(rt), loop)
        return fut.result(timeout=timeout_sec)

    def send_message(
        self,
        account_key: str,
        *,
        cid: str,
        peer_user_id: str,
        text: str,
        delay_range: Optional[Tuple[float, float]] = None,
        timeout_sec: float = 25.0,
    ) -> Dict[str, Any]:
        ok_txt, clean_or_err = validate_reply_text(text)
        if not ok_txt:
            return {
                "ok": False,
                "delivery_status": "failed",
                "error_code": "INVALID_REPLY_CONTENT",
                "message": clean_or_err,
            }
        with self._guard:
            loop = self._loop
            rt = self._accounts.get(account_key)
        if loop is None or rt is None or loop.is_closed():
            return {
                "ok": False,
                "delivery_status": "failed",
                "error_code": "IM_NOT_RUNNING",
                "message": "该账号实时消息监控未运行，请先检测在线或重连",
            }
        fut = asyncio.run_coroutine_threadsafe(
            self._async_send_message(
                rt,
                cid=cid,
                peer_user_id=peer_user_id,
                text=clean_or_err,
                delay_range=delay_range,
            ),
            loop,
        )
        return fut.result(timeout=timeout_sec)

    def send_image_message(
        self,
        account_key: str,
        *,
        cid: str,
        peer_user_id: str,
        image_bytes: bytes,
        filename: str = "chat.jpg",
        mime_type: str = "image/jpeg",
        delay_range: Optional[Tuple[float, float]] = None,
        timeout_sec: float = 35.0,
    ) -> Dict[str, Any]:
        if not image_bytes:
            return {
                "ok": False,
                "delivery_status": "failed",
                "error_code": "EMPTY_IMAGE",
                "message": "图片内容不能为空",
            }
        with self._guard:
            loop = self._loop
            rt = self._accounts.get(account_key)
        if loop is None or rt is None or loop.is_closed():
            return {
                "ok": False,
                "delivery_status": "failed",
                "error_code": "IM_NOT_RUNNING",
                "message": "该账号实时消息监控未运行，请先检测在线或重连",
            }
        fut = asyncio.run_coroutine_threadsafe(
            self._async_send_image_message(
                rt,
                cid=cid,
                peer_user_id=peer_user_id,
                image_bytes=image_bytes,
                filename=filename,
                mime_type=mime_type,
                delay_range=delay_range,
            ),
            loop,
        )
        return fut.result(timeout=timeout_sec)

    def query_trade_headinfo(
        self,
        account_key: str,
        *,
        item_id: str,
        cid: str,
        timeout_sec: float = 15.0,
    ) -> Dict[str, Any]:
        with self._guard:
            loop = self._loop
            rt = self._accounts.get(account_key)
        if loop is None or rt is None or loop.is_closed():
            return {"ok": False, "error_code": "IM_NOT_RUNNING", "message": "消息监控尚未启动"}
        fut = asyncio.run_coroutine_threadsafe(
            self._async_query_trade_headinfo(rt, item_id=item_id, cid=cid),
            loop,
        )
        return fut.result(timeout=timeout_sec)

    async def _async_call_mtop_with_refresh(
        self,
        rt: _AccountRuntime,
        fn: Callable[..., Dict[str, Any]],
        *args: Any,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        if rt.state in ("offline", "paused_risk"):
            return {"ok": False, "error_code": rt.error_code or "IM_NOT_ONLINE", "message": rt.message or "账号未在线"}
        creds = rt.credentials or {}
        if not creds:
            ensured = await self._ensure_credentials(rt, force=False)
            if not ensured.get("ok"):
                return {
                    "ok": False,
                    "error_code": str(ensured.get("error_code") or "CREDS_MISSING"),
                    "message": str(ensured.get("message") or "凭证未就绪"),
                }
            creds = rt.credentials or {}
        cookies = dict(creds.get("cookies") or {})
        desktop_ua = str(creds.get("desktop_ua") or "")
        res = await asyncio.to_thread(fn, *args, cookies=cookies, desktop_ua=desktop_ua, **kwargs)
        if not res.get("ok") and res.get("auth_expired"):
            refreshed = await self._ensure_credentials(rt, force=True)
            if refreshed.get("ok"):
                res = await asyncio.to_thread(
                    fn,
                    *args,
                    cookies=dict(refreshed.get("cookies") or {}),
                    desktop_ua=str(refreshed.get("desktop_ua") or ""),
                    **kwargs,
                )
        if res.get("ok") and isinstance(res.get("updated_cookies"), dict) and isinstance(rt.credentials, dict):
            rt.credentials["cookies"] = dict(res["updated_cookies"])
        return res

    async def _async_query_trade_headinfo(
        self,
        rt: _AccountRuntime,
        *,
        item_id: str,
        cid: str,
    ) -> Dict[str, Any]:
        return await self._async_call_mtop_with_refresh(rt, self._headinfo_fn, item_id, cid)

    def consign_offline_order(
        self,
        account_key: str,
        *,
        item_id: str,
        cid: str,
        order_id: str,
        mail_no: str,
        expected_courier_name: str = "",
        timeout_sec: float = 30.0,
    ) -> Dict[str, Any]:
        """自动完成闲鱼线下快递发货：实时复核待发态 -> 读寄件地址 -> 识快递编码 -> 提交 -> 回查确认。"""
        with self._guard:
            loop = self._loop
            rt = self._accounts.get(account_key)
        if loop is None or rt is None or loop.is_closed():
            return {"ok": False, "error_code": "IM_NOT_RUNNING", "message": "闲鱼实时消息监控未启动，无法自动发货"}
        fut = asyncio.run_coroutine_threadsafe(
            self._async_consign_offline_order(
                rt,
                item_id=item_id,
                cid=cid,
                order_id=order_id,
                mail_no=mail_no,
                expected_courier_name=expected_courier_name,
            ),
            loop,
        )
        return fut.result(timeout=timeout_sec)

    async def _async_consign_offline_order(
        self,
        rt: _AccountRuntime,
        *,
        item_id: str,
        cid: str,
        order_id: str,
        mail_no: str,
        expected_courier_name: str = "",
    ) -> Dict[str, Any]:
        clean_oid = str(order_id or "").strip()
        clean_no = str(mail_no or "").strip()
        if not clean_oid or not clean_no:
            return {"ok": False, "error_code": "INVALID_CONSIGN_PARAMS", "message": "缺少闲鱼订单号或运单号"}

        head = await self._async_query_trade_headinfo(rt, item_id=item_id, cid=cid)
        if not head.get("ok"):
            return head
        ti = head.get("trade_info") if isinstance(head.get("trade_info"), dict) else {}
        if not ti.get("verified") or not ti.get("has_order"):
            return {"ok": False, "error_code": "ORDER_NOT_FOUND", "message": "未查到有效的闲鱼交易订单"}
        if str(ti.get("order_id") or "") != clean_oid:
            return {
                "ok": False,
                "error_code": "ORDER_ID_MISMATCH",
                "message": f"闲鱼订单号已变化（当前 {ti.get('order_id') or '-'}），已熔断自动发货",
                "trade_info": ti,
            }
        if ti.get("is_refunding"):
            return {"ok": False, "error_code": "XIANYU_REFUNDING", "message": "买家已申请退款/售后，已熔断自动发货", "trade_info": ti}
        if ti.get("is_closed"):
            return {"ok": False, "error_code": "XIANYU_CLOSED", "message": "闲鱼订单已关闭，已中止自动发货", "trade_info": ti}
        if ti.get("is_shipped"):
            return {"ok": False, "error_code": "XIANYU_ALREADY_SHIPPED", "message": "闲鱼订单此前已发货（可能已手工操作），跳过重复提交", "trade_info": ti}
        if not ti.get("is_paid"):
            return {"ok": False, "error_code": "XIANYU_UNPAID", "message": "闲鱼订单尚未付款，已中止自动发货", "trade_info": ti}

        render_res = await self._async_call_mtop_with_refresh(rt, self._consign_render_fn, clean_oid)
        if not render_res.get("ok"):
            return render_res
        address_id = str(render_res.get("address_id") or "").strip()

        guess_res = await self._async_call_mtop_with_refresh(rt, self._guess_mailno_fn, clean_no)
        if not guess_res.get("ok"):
            return guess_res
        cp_code = str(guess_res.get("cp_code") or "").strip()
        brand_code = str(guess_res.get("brand_code") or cp_code).strip()
        cp_name = str(guess_res.get("cp_name") or "").strip()
        if expected_courier_name and not match_courier_names(expected_courier_name, cp_name):
            return {
                "ok": False,
                "error_code": "COURIER_MISMATCH",
                "message": f"拼多多快递（{expected_courier_name}）与运单号识别结果（{cp_name}）不一致，已暂停待人工确认",
            }

        ship_res = await self._async_call_mtop_with_refresh(
            rt,
            self._consign_offline_fn,
            clean_oid,
            mail_no=clean_no,
            cp_code=cp_code,
            brand_code=brand_code,
            address_id=address_id,
        )
        if not ship_res.get("ok"):
            return ship_res

        post_ti: Optional[Dict[str, Any]] = None
        verified_shipped = False
        for attempt in range(2):
            if attempt > 0 and self._ship_verify_retry_delay_sec > 0:
                await asyncio.sleep(self._ship_verify_retry_delay_sec)
            try:
                verify_head = await self._async_query_trade_headinfo(rt, item_id=item_id, cid=cid)
                if verify_head.get("ok") and isinstance(verify_head.get("trade_info"), dict):
                    post_ti = verify_head["trade_info"]
                    if post_ti.get("verified") and post_ti.get("is_shipped"):
                        verified_shipped = True
                        break
            except Exception:
                pass

        if not verified_shipped:
            status_hint = str((post_ti or {}).get("status_name") or "").strip()
            hint_suffix = f"（当前仍显示：{status_hint}）" if status_hint else "（未能拉取到已发货回执）"
            return {
                "ok": False,
                "submitted": True,
                "verified_shipped": False,
                "error_code": "SHIP_UNCONFIRMED",
                "order_id": clean_oid,
                "mail_no": clean_no,
                "cp_code": cp_code,
                "brand_code": brand_code,
                "cp_name": cp_name,
                "address_id": address_id,
                "trade_info": post_ti,
                "message": f"物流单号已提交给闲鱼，但闲鱼尚未反馈为已发货{hint_suffix}，请点击「刷新状态」或前往闲鱼核实！",
            }

        return {
            "ok": True,
            "submitted": True,
            "verified_shipped": True,
            "order_id": clean_oid,
            "mail_no": clean_no,
            "cp_code": cp_code,
            "brand_code": brand_code,
            "cp_name": cp_name,
            "address_id": address_id,
            "trade_info": post_ti,
            "message": f"闲鱼已确认发货（{cp_name or cp_code} {clean_no}）",
        }

    def get_status(self, account_key: str) -> Dict[str, Any]:
        with self._guard:
            rt = self._accounts.get(account_key)
            if rt is None:
                return {
                    "im_state": "stopped",
                    "im_message": "尚未启动实时监控",
                    "im_error_code": "",
                    "im_last_sync_at": "",
                    "user_id": "",
                    "nickname": "",
                }
            return {
                "im_state": rt.state,
                "im_message": rt.message,
                "im_error_code": rt.error_code,
                "im_last_sync_at": rt.last_sync_at.isoformat().replace("+00:00", "Z") if rt.last_sync_at else "",
                "user_id": rt.user_id,
                "nickname": rt.nickname,
            }

    def shutdown(self, timeout_sec: float = 5.0) -> None:
        with self._guard:
            self._shutting_down = True
            loop = self._loop
            thread = self._thread
            rts = list(self._accounts.values())
        if loop is not None and not loop.is_closed():
            async def _stop_all() -> None:
                for rt in rts:
                    await self._async_stop_account(rt)

            try:
                fut = asyncio.run_coroutine_threadsafe(_stop_all(), loop)
                fut.result(timeout=max(1.0, float(timeout_sec)))
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(1.0, float(timeout_sec)))
        with self._guard:
            self._loop = None
            self._thread = None
            self._shutting_down = False

    def _emit_state(
        self,
        rt: _AccountRuntime,
        state: str,
        message: str,
        *,
        error_code: str = "",
    ) -> None:
        rt.state = state
        rt.message = message
        rt.error_code = error_code
        try:
            rt.on_state_change(
                rt.account_key,
                {
                    "im_state": state,
                    "im_message": message,
                    "im_error_code": error_code,
                    "im_last_sync_at": rt.last_sync_at,
                    "user_id": rt.user_id,
                    "nickname": rt.nickname,
                },
            )
        except Exception as exc:
            logger.debug("[IM状态回调异常] key=%s: %s", rt.account_key, exc)

    async def _async_ensure_started(
        self,
        *,
        account_key: str,
        profile_dir: str,
        owner: str,
        channel: str,
        on_conversations: Callable[[str, List[Dict[str, Any]]], None],
        on_state_change: Callable[[str, Dict[str, Any]], None],
        on_maintenance_tick: Optional[Callable[[str], None]] = None,
        force_refresh: bool,
    ) -> Dict[str, Any]:
        rt = self._accounts.get(account_key)
        if rt is None:
            rt = _AccountRuntime(
                account_key=account_key,
                profile_dir=profile_dir,
                owner=owner,
                channel=channel,
                on_conversations=on_conversations,
                on_state_change=on_state_change,
                on_maintenance_tick=on_maintenance_tick,
                send_lock=asyncio.Lock(),
                mint_lock=asyncio.Lock(),
            )
            self._accounts[account_key] = rt
        else:
            rt.profile_dir = profile_dir
            rt.on_conversations = on_conversations
            rt.on_state_change = on_state_change
            rt.on_maintenance_tick = on_maintenance_tick

        if force_refresh:
            await self._async_stop_account(rt)
            rt.credentials = None

        if rt.task is None or rt.task.done():
            rt.stop_requested = False
            self._emit_state(rt, "recovering", "正在连接闲鱼实时消息通道...")
            rt.task = asyncio.create_task(self._account_supervisor_loop(rt))

        return {
            "im_state": rt.state,
            "im_message": rt.message,
            "im_error_code": rt.error_code,
        }

    async def _async_stop_account(self, rt: _AccountRuntime) -> None:
        rt.stop_requested = True
        self._fail_pending_rpcs(rt, "连接已停止")
        ws = rt.ws
        rt.ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        task = rt.task
        rt.task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if rt.state not in ("paused_risk", "offline"):
            rt.state = "stopped"
            rt.message = "实时监控已暂停"

    @staticmethod
    def _fail_pending_rpcs(rt: _AccountRuntime, reason: str) -> None:
        for mid, fut in list(rt.pending_rpcs.items()):
            if not fut.done():
                fut.set_exception(ConnectionError(reason))
            rt.pending_rpcs.pop(mid, None)

    async def _ensure_credentials(self, rt: _AccountRuntime, *, force: bool = False) -> Dict[str, Any]:
        assert rt.mint_lock is not None
        async with rt.mint_lock:
            age = time.monotonic() - rt.token_minted_mono
            if not force and rt.credentials and age < self._token_refresh_interval_sec:
                return {"ok": True, **rt.credentials}
            res = await asyncio.to_thread(self._mint_fn, rt.profile_dir)
            if not res.get("ok"):
                return res
            rt.credentials = {
                "user_id": str(res.get("user_id") or "").strip(),
                "nickname": str(res.get("nickname") or "").strip(),
                "access_token": str(res.get("access_token") or "").strip(),
                "device_id": str(res.get("device_id") or "").strip(),
                "app_key": str(res.get("app_key") or DEFAULT_IM_APP_KEY).strip(),
                "desktop_ua": str(res.get("desktop_ua") or _resolve_desktop_user_agent()),
                "ding_ua": str(res.get("ding_ua") or _build_ding_ua(_resolve_desktop_user_agent())),
                "cookies": dict(res.get("cookies") or {}),
            }
            rt.user_id = rt.credentials["user_id"] or rt.user_id
            rt.nickname = rt.credentials["nickname"] or rt.nickname
            rt.token_minted_mono = time.monotonic()
            return {"ok": True, **rt.credentials}

    async def _send_rpc(self, rt: _AccountRuntime, packet: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
        ws = rt.ws
        if ws is None:
            raise ConnectionError("长连接未就绪")
        headers = packet.setdefault("headers", {})
        mid = str(headers.get("mid") or _next_mid())
        headers["mid"] = mid
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        rt.pending_rpcs[mid] = fut
        try:
            await ws.send(json.dumps(packet, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            rt.pending_rpcs.pop(mid, None)

    async def _run_session_once(self, rt: _AccountRuntime) -> str:
        """建立并维持一轮 WS 会话。返回 'refresh' / 'reconnect' / 'fatal_offline' / 'fatal_risk'。"""
        creds = await self._ensure_credentials(rt, force=(rt.credentials is None))
        if not creds.get("ok"):
            err_code = str(creds.get("error_code") or "MINT_FAILED")
            msg = str(creds.get("message") or "获取消息通行证失败")
            if err_code == "RISK_CONTROL_BLOCKED":
                self._emit_state(rt, "paused_risk", msg, error_code=err_code)
                return "fatal_risk"
            if err_code == "ACCOUNT_OFFLINE":
                self._emit_state(rt, "offline", msg, error_code=err_code)
                return "fatal_offline"
            rt.credentials = None
            return "reconnect"

        headers = {"Origin": "https://www.goofish.com", "User-Agent": creds["desktop_ua"]}
        ws = await self._ws_connect_fn(headers)
        rt.ws = ws
        try:
            reg_mid = _next_mid()
            await ws.send(json.dumps({
                "lwp": "/reg",
                "headers": {
                    "cache-header": "app-key token ua wv",
                    "app-key": creds["app_key"],
                    "token": creds["access_token"],
                    "ua": creds["ding_ua"],
                    "dt": "j",
                    "wv": "im:3,au:3,sy:6",
                    "sync": "0,0;0;0;",
                    "did": creds["device_id"],
                    "mid": reg_mid,
                },
            }))

            reg_resp: Optional[Dict[str, Any]] = None
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(0.5, deadline - time.monotonic()))
                pkt = json.loads(raw)
                if (pkt.get("headers") or {}).get("mid") == reg_mid:
                    reg_resp = pkt
                    break
            if not reg_resp or int(reg_resp.get("code") or 0) != 200:
                code = (reg_resp or {}).get("code")
                rt.credentials = None
                return "reconnect" if code != 401 else "refresh"

            rt.sid = str((reg_resp.get("headers") or {}).get("sid") or "").strip()
            rt.last_sync_at = _now_utc()
            self._emit_state(rt, "online", "实时消息监控中", error_code="")

            reader_task = asyncio.create_task(self._ws_reader_loop(rt, ws, creds))
            sync_pending_task = asyncio.create_task(self._initial_sync(rt))
            hb_task = asyncio.create_task(self._heartbeat_and_maintenance_loop(rt, creds))
            active_tasks = [reader_task, sync_pending_task, hb_task]
            try:
                done, pending = await asyncio.wait(
                    active_tasks,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # initial_sync 结束后继续等 reader 或 hb 结束
                if sync_pending_task in done and reader_task in pending and hb_task in pending:
                    if not sync_pending_task.cancelled():
                        _ = sync_pending_task.exception()
                    done2, pending = await asyncio.wait(
                        [reader_task, hb_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    done = done2
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

                for d in done:
                    if d.cancelled():
                        continue
                    exc = d.exception()
                    if isinstance(exc, RuntimeError) and str(exc) == "NEED_TOKEN_REFRESH":
                        rt.credentials = None
                        return "refresh"
                return "reconnect"
            finally:
                for t in active_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*active_tasks, return_exceptions=True)
        finally:
            self._fail_pending_rpcs(rt, "长连接已断开")
            rt.ws = None
            try:
                await ws.close()
            except Exception:
                pass

    async def _initial_sync(self, rt: _AccountRuntime) -> None:
        try:
            state_resp = await self._send_rpc(
                rt,
                {"lwp": "/r/SyncStatus/getState", "body": [{"topic": "sync"}]},
                timeout=8.0,
            )
            if int(state_resp.get("code") or 0) == 200 and isinstance(state_resp.get("body"), dict):
                await self._send_rpc(
                    rt,
                    {"lwp": "/r/SyncStatus/ackDiff", "body": [state_resp["body"]]},
                    timeout=8.0,
                )
        except Exception:
            pass
        await self._async_sync_conversations(rt, force_all=True)

    async def _ws_reader_loop(self, rt: _AccountRuntime, ws: Any, creds: Dict[str, Any]) -> None:
        sync_trigger_pending = False
        bg_tasks: set[asyncio.Task] = set()

        async def _persist_then_ack(mid: str, has_data: bool, max_pts: Any) -> None:
            nonlocal sync_trigger_pending
            try:
                if has_data and not sync_trigger_pending:
                    sync_trigger_pending = True
                    try:
                        sync_res = await self._async_sync_conversations(rt)
                        if not sync_res.get("ok"):
                            return
                    finally:
                        sync_trigger_pending = False

                # Persist-Before-Ack：仅在本地落盘同步完成后再向服务端回包确认
                await ws.send(json.dumps({
                    "code": 200,
                    "headers": {
                        "app-key": creds["app_key"],
                        "mid": mid,
                        "ua": creds["ding_ua"],
                        "sid": rt.sid,
                    },
                }))
                if has_data and max_pts:
                    await ws.send(json.dumps({
                        "lwp": "/r/SyncStatus/ackDiff",
                        "headers": {"mid": _next_mid()},
                        "body": [{"topic": "sync", "pts": max_pts, "timestamp": int(time.time() * 1000)}],
                    }))
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        try:
            while not rt.stop_requested:
                try:
                    raw = await ws.recv()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if rt.stop_requested:
                        break
                    raise
                pkt = json.loads(raw)
                headers = pkt.get("headers") if isinstance(pkt.get("headers"), dict) else {}
                mid = str(headers.get("mid") or "")
                lwp = str(pkt.get("lwp") or "")

                if "code" in pkt and mid in rt.pending_rpcs:
                    fut = rt.pending_rpcs.pop(mid)
                    if not fut.done():
                        fut.set_result(pkt)
                    continue

                if lwp in ("/s/sync", "/s/vulcan"):
                    body = pkt.get("body") if isinstance(pkt.get("body"), dict) else {}
                    pkg = body.get("syncPushPackage") if isinstance(body.get("syncPushPackage"), dict) else {}
                    data_list = pkg.get("data") or []
                    max_pts = pkg.get("maxPts") or pkg.get("maxHighPts")
                    t = asyncio.create_task(_persist_then_ack(mid, bool(data_list), max_pts))
                    bg_tasks.add(t)
                    t.add_done_callback(bg_tasks.discard)
        finally:
            for t in list(bg_tasks):
                t.cancel()
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

    async def _heartbeat_and_maintenance_loop(self, rt: _AccountRuntime, _creds: Dict[str, Any]) -> None:
        missed = 0
        last_delta = time.monotonic()
        while not rt.stop_requested:
            await asyncio.sleep(self._heartbeat_interval_sec)
            if rt.stop_requested:
                return
            if time.monotonic() - rt.token_minted_mono >= self._token_refresh_interval_sec:
                raise RuntimeError("NEED_TOKEN_REFRESH")
            try:
                hb = await self._send_rpc(rt, {"lwp": "/!"}, timeout=self._heartbeat_timeout_sec)
                if int(hb.get("code") or 0) == 200:
                    missed = 0
                else:
                    missed += 1
            except Exception:
                missed += 1
            if missed >= 2:
                raise ConnectionError("心跳连续超时")

            if time.monotonic() - last_delta >= self._delta_sync_interval_sec:
                last_delta = time.monotonic()
                await self._async_sync_conversations(rt)
                if callable(rt.on_maintenance_tick):
                    try:
                        await asyncio.to_thread(rt.on_maintenance_tick, rt.account_key)
                    except Exception:
                        pass

    async def _async_sync_conversations(self, rt: _AccountRuntime, *, force_all: bool = False) -> Dict[str, Any]:
        if rt.ws is None:
            return {"ok": False, "message": "长连接未就绪"}
        try:
            resp = await self._send_rpc(
                rt,
                {"lwp": "/r/Conversation/listNewestPagination", "body": [DEFAULT_MAX_UINT64_CURSOR, 50]},
                timeout=10.0,
            )
            if int(resp.get("code") or 0) != 200:
                return {"ok": False, "message": f"会话拉取返回 {resp.get('code')}"}
            convs = parse_conversations_payload(resp.get("body"), rt.user_id)
            enriched: List[Dict[str, Any]] = []
            for conv in convs:
                fp = f"{conv['modify_time_ms']}:{conv['last_message_id']}:{conv['unread_count']}"
                if not force_all and rt.conv_fingerprints.get(conv["cid"]) == fp:
                    continue
                msg_resp = await self._send_rpc(
                    rt,
                    {
                        "lwp": "/r/MessageManager/listUserMessages",
                        "body": [conv["cid"], False, DEFAULT_MAX_UINT64_CURSOR, 30, False],
                    },
                    timeout=10.0,
                )
                if int(msg_resp.get("code") or 0) != 200:
                    conv["has_gap"] = True
                    conv["messages"] = [conv["last_message"]] if conv.get("last_message") else []
                    self._emit_state(rt, "attention", f"会话 {conv['cid']} 历史消息存在补齐缺口", error_code="MSG_GAP")
                else:
                    msgs, extracted_nick = parse_messages_payload(msg_resp.get("body"), rt.user_id)
                    if extracted_nick:
                        conv["peer_nick"] = extracted_nick
                    conv["has_gap"] = False
                    conv["messages"] = msgs
                    rt.conv_fingerprints[conv["cid"]] = fp
                enriched.append(conv)

            if enriched:
                await asyncio.to_thread(rt.on_conversations, rt.account_key, enriched)
            rt.last_sync_at = _now_utc()
            if rt.state == "attention" and all(not c.get("has_gap") for c in enriched):
                self._emit_state(rt, "online", "实时消息监控中", error_code="")
            return {"ok": True, "updated": len(enriched)}
        except Exception as exc:
            logger.debug("[IM增量对账失败] key=%s: %s", rt.account_key, exc)
            return {"ok": False, "message": str(exc)}

    async def _async_send_message(
        self,
        rt: _AccountRuntime,
        *,
        cid: str,
        peer_user_id: str,
        text: str,
        delay_range: Optional[Tuple[float, float]] = None,
    ) -> Dict[str, Any]:
        return await self._async_send_lwp_payload(
            rt,
            cid=cid,
            payload_builder=lambda: build_text_send_payload(
                cid=cid,
                peer_user_id=peer_user_id,
                my_user_id=rt.user_id,
                text=text,
            ),
            verify_text=text,
            delay_range=delay_range,
        )

    async def _async_send_image_message(
        self,
        rt: _AccountRuntime,
        *,
        cid: str,
        peer_user_id: str,
        image_bytes: bytes,
        filename: str,
        mime_type: str,
        delay_range: Optional[Tuple[float, float]] = None,
    ) -> Dict[str, Any]:
        if rt.ws is None or rt.state in ("offline", "paused_risk"):
            return {
                "ok": False,
                "delivery_status": "failed",
                "error_code": rt.error_code or "IM_NOT_ONLINE",
                "message": rt.message or "实时消息通道未在线",
            }
        creds = rt.credentials or {}
        cookies = dict(creds.get("cookies") or {})
        desktop_ua = str(creds.get("desktop_ua") or "")

        up_res = await asyncio.to_thread(
            self._upload_image_fn,
            image_bytes,
            filename=filename,
            mime_type=mime_type,
            cookies=cookies,
            desktop_ua=desktop_ua,
        )
        if not up_res.get("ok") and up_res.get("auth_expired"):
            refreshed = await self._ensure_credentials(rt, force=True)
            if refreshed.get("ok"):
                up_res = await asyncio.to_thread(
                    self._upload_image_fn,
                    image_bytes,
                    filename=filename,
                    mime_type=mime_type,
                    cookies=dict(refreshed.get("cookies") or {}),
                    desktop_ua=str(refreshed.get("desktop_ua") or ""),
                )
        if not up_res.get("ok"):
            return {
                "ok": False,
                "delivery_status": "failed",
                "error_code": str(up_res.get("error_code") or "UPLOAD_FAILED"),
                "message": str(up_res.get("message") or "聊天图片上传失败"),
            }

        img_url = str(up_res.get("url") or "").strip()
        w = int(up_res.get("width") or 0)
        h = int(up_res.get("height") or 0)
        res = await self._async_send_lwp_payload(
            rt,
            cid=cid,
            payload_builder=lambda: build_image_send_payload(
                cid=cid,
                peer_user_id=peer_user_id,
                my_user_id=rt.user_id,
                image_url=img_url,
                width=w,
                height=h,
            ),
            verify_image_url=img_url,
            delay_range=delay_range,
        )
        res["image_url"] = img_url
        return res

    async def _async_send_lwp_payload(
        self,
        rt: _AccountRuntime,
        *,
        cid: str,
        payload_builder: Callable[[], Tuple[str, Dict[str, Any], Dict[str, Any]]],
        verify_text: str = "",
        verify_image_url: str = "",
        delay_range: Optional[Tuple[float, float]] = None,
    ) -> Dict[str, Any]:
        assert rt.send_lock is not None
        async with rt.send_lock:
            now_mono = time.monotonic()
            rt.send_timestamps = [t for t in rt.send_timestamps if now_mono - t < 60.0]
            if len(rt.send_timestamps) >= self._max_sends_per_minute:
                return {
                    "ok": False,
                    "delivery_status": "failed",
                    "error_code": "RATE_LIMITED",
                    "message": "该账号发送消息过频（触发本地防风控限流），请几秒后再试",
                }
            if rt.ws is None or rt.state in ("offline", "paused_risk"):
                return {
                    "ok": False,
                    "delivery_status": "failed",
                    "error_code": rt.error_code or "IM_NOT_ONLINE",
                    "message": rt.message or "实时消息通道未在线",
                }

            lo, hi = self._send_delay_range if delay_range is None else delay_range
            if hi > 0:
                await asyncio.sleep(random.uniform(max(0.0, lo), max(lo, hi)))
            elif rt.last_send_mono > 0 and self._min_send_interval_sec > 0:
                elapsed = time.monotonic() - rt.last_send_mono
                if elapsed < self._min_send_interval_sec:
                    await asyncio.sleep(self._min_send_interval_sec - elapsed)

            if rt.ws is None:
                return {
                    "ok": False,
                    "delivery_status": "failed",
                    "error_code": "IM_DISCONNECTED",
                    "message": "等待发送期间长连接已断开",
                }

            client_uuid, msg_obj, scope_obj = payload_builder()
            sent_mono = time.monotonic()
            rt.send_timestamps.append(sent_mono)
            rt.last_send_mono = sent_mono
            try:
                ack = await self._send_rpc(
                    rt,
                    {
                        "lwp": "/r/MessageSend/sendByReceiverScope",
                        "body": [msg_obj, scope_obj],
                    },
                    timeout=10.0,
                )
            except Exception:
                # 严禁盲猜：回执超时先查线上最近历史消息确认是否已发上
                confirmed = await self._verify_sent_on_server(
                    rt,
                    cid=cid,
                    client_uuid=client_uuid,
                    text=verify_text,
                    image_url=verify_image_url,
                )
                if confirmed:
                    return confirmed
                return {
                    "ok": False,
                    "delivery_status": "uncertain",
                    "client_uuid": client_uuid,
                    "error_code": "SEND_ACK_TIMEOUT",
                    "message": "发送回执超时且未在会话中查到确认，请勿盲目重发，先刷新核对",
                }

            code = int(ack.get("code") or 0)
            body = ack.get("body") if isinstance(ack.get("body"), dict) else {}
            if code == 200 and body.get("messageId"):
                created_ms = int(body.get("createAt") or int(time.time() * 1000))
                return {
                    "ok": True,
                    "delivery_status": "sent",
                    "client_uuid": str(body.get("uuid") or client_uuid),
                    "message_id": str(body["messageId"]),
                    "created_at_ms": created_ms,
                    "created_at": datetime.fromtimestamp(created_ms / 1000.0, tz=timezone.utc),
                }
            return {
                "ok": False,
                "delivery_status": "failed",
                "client_uuid": client_uuid,
                "error_code": f"WS_SEND_{code}",
                "message": f"发送被闲鱼拒绝（状态码 {code}）",
            }

    async def _verify_sent_on_server(
        self,
        rt: _AccountRuntime,
        *,
        cid: str,
        client_uuid: str,
        text: str = "",
        image_url: str = "",
    ) -> Optional[Dict[str, Any]]:
        if rt.ws is None:
            return None
        try:
            resp = await self._send_rpc(
                rt,
                {
                    "lwp": "/r/MessageManager/listUserMessages",
                    "body": [cid, False, DEFAULT_MAX_UINT64_CURSOR, 10, False],
                },
                timeout=6.0,
            )
            if int(resp.get("code") or 0) != 200:
                return None
            msgs, _ = parse_messages_payload(resp.get("body"), rt.user_id)
            now_ms = int(time.time() * 1000)
            for m in reversed(msgs):
                if m.get("sender") != "me":
                    continue
                recent = abs(now_ms - int(m.get("created_at_ms") or 0)) <= 45000
                if (
                    m.get("client_uuid") == client_uuid
                    or (text and m.get("text") == text and recent)
                    or (image_url and m.get("image_url") == image_url and recent)
                ):
                    return {
                        "ok": True,
                        "delivery_status": "sent",
                        "client_uuid": client_uuid,
                        "message_id": str(m.get("message_id") or ""),
                        "created_at_ms": int(m.get("created_at_ms") or now_ms),
                        "created_at": m.get("created_at") or _now_utc(),
                    }
        except Exception:
            return None
        return None

    async def _account_supervisor_loop(self, rt: _AccountRuntime) -> None:
        backoffs = [3.0, 8.0, 20.0, 45.0]
        attempt = 0
        mint_fail_streak = 0
        recovering_since = time.monotonic()

        while not rt.stop_requested:
            try:
                outcome = await self._run_session_once(rt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[IM长连接异常断开] key=%s: %s: %s", rt.account_key, type(exc).__name__, exc)
                outcome = "reconnect"

            if rt.stop_requested:
                return
            if outcome in ("fatal_risk", "fatal_offline"):
                return
            if outcome == "refresh":
                attempt = 0
                recovering_since = time.monotonic()
                continue

            if rt.state == "online":
                attempt = 0
                mint_fail_streak = 0
                recovering_since = time.monotonic()
            else:
                mint_fail_streak += 1 if rt.credentials is None else 0

            elapsed = time.monotonic() - recovering_since
            if elapsed >= self._max_recovering_sec or mint_fail_streak >= 3:
                if self._slow_recover_interval_sec <= 0:
                    self._emit_state(
                        rt,
                        "offline",
                        "实时消息重连或换证连续失败，已自动暂停监控（请检查网络或重新扫码）",
                        error_code="IM_RECONNECT_EXHAUSTED",
                    )
                    return
                wait_slow = self._slow_recover_interval_sec * random.uniform(0.9, 1.1)
                self._emit_state(
                    rt,
                    "recovering",
                    f"网络/消息专线暂未恢复，后台每 {max(1, int(round(self._slow_recover_interval_sec)))} 秒自动重试重连...",
                    error_code="IM_SLOW_RECOVERING",
                )
                await asyncio.sleep(wait_slow)
                if rt.stop_requested:
                    return
                attempt = 0
                mint_fail_streak = 0
                recovering_since = time.monotonic()
                continue

            base_delay = backoffs[min(attempt, len(backoffs) - 1)]
            wait_sec = base_delay * random.uniform(0.8, 1.2)
            attempt += 1
            self._emit_state(
                rt,
                "recovering",
                f"消息专线断开，{wait_sec:.0f}秒后自动重连（第{attempt}次）...",
                error_code="IM_RECONNECTING",
            )
            await asyncio.sleep(wait_sec)
