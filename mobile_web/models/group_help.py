# -*- coding: utf-8 -*-
"""拼多多多人团互助：独立数据模型、链接解析规则与序列化工具。"""
from datetime import datetime, timedelta, timezone
import ipaddress
import math
import re
import time
import unicodedata
import urllib.parse
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

PARSE_STATUS_PENDING = "pending"
PARSE_STATUS_PARSED = "parsed"
PARSE_STATUS_FAILED = "failed"

GROUP_STATUS_ACTIVE = "active"
GROUP_STATUS_PENDING_CONFIRM = "pending_confirm"
GROUP_STATUS_FULL = "full"
GROUP_STATUS_EXPIRED = "expired"

ENTRY_TYPE_POSTER = "poster"
ENTRY_TYPE_LINK = "link"
ENTRY_TYPE_TOKEN = "token"

SOURCE_USER_UPLOAD = "user_upload"
SOURCE_USER_TEXT = "user_text"
LOCAL_GROUP_SOURCES = (SOURCE_USER_UPLOAD, SOURCE_USER_TEXT)
LOCAL_GROUP_QUERY_SOURCES = (SOURCE_USER_UPLOAD, SOURCE_USER_TEXT, None, "")
EXTERNAL_GROUP_SOURCES = ("acdog", "miaozhuli", "peiqi")


def is_local_group_source(source: Any) -> bool:
    """判断拼团记录是否来自本平台用户自主发布（缺省历史记录亦视为本平台用户团）。"""
    if source is None:
        return True
    clean = str(source).strip()
    return clean == "" or clean in LOCAL_GROUP_SOURCES

EXPORT_STATUS_SUCCESS = "success"
EXPORT_STATUS_FAILED = "failed"
EXPORT_TARGET_MIAOZHULI = "miaozhuli"

DEFAULT_GROUP_TTL_SECONDS = 86400  # 默认 24 小时后自动下线
DEFAULT_SYNC_INTERVAL_SECONDS = 600  # 外部多人团定时同步默认间隔：10 分钟
OFFLINE_REASON_UPSTREAM_MISSING = "upstream_missing"  # 两站外部源均已无此团导致自动下架
MAX_PARSE_ATTEMPTS = 3

# 防恶意下架与防恶意刷团/刷申请极简阈值（只按账号与公网 IP 控频追责）
TAKEDOWN_RATE_WINDOW_SECONDS = 600
MAX_TAKEDOWNS_PER_WINDOW = 3
PERMANENT_BAN_STRIKES = 2
IP_TAKEDOWN_BAN_SECONDS = 24 * 3600
MAX_ACTIVE_GROUPS_PER_IP = 5
MAX_PENDING_CLAIMS_PER_IP = 3
MAX_CLAIMS_PER_IP_PER_HOUR = 6


def is_public_client_ip(ip: Any) -> bool:
    """判断是否为真实公网客户端 IP（自动跳过空值、回环、私网、链路本地与保留地址，避免本地调试或代理误配造成群体误杀）。"""
    raw = str(ip or "").strip()
    if not raw:
        return False
    if raw.startswith("[") and "]" in raw:
        raw = raw[1 : raw.index("]")]
    elif raw.count(":") == 1 and "." in raw:
        raw = raw.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_global)

# 必成卡互助闭环常量
HELP_CARD_REWARD_TIERS = (1, 2, 3)
INITIAL_HELP_CARD_BALANCE = 0
STARTER_HELP_CARD_BONUS = 1
FIRST_CARD_MAX_BONUS_CARDS = 4
MAX_HELP_CARD_BALANCE = 50
WEEKLY_PDD_NICK_CLAIM_LIMIT = 4
WEEKLY_HELPER_ACCOUNT_CLAIM_LIMIT = 12
WEEKLY_HELPER_REJECT_LIMIT = 3
MAX_CLAIM_RESUBMIT_COUNT = 1
MAX_PENDING_NICK_EDITS = 2
FULL_CLAIM_GRACE_SECONDS = 30 * 60
OWNER_AUTO_SETTLE_GRACE_SECONDS = 24 * 3600
OFFICIAL_SUPPORT_WECHAT = "easyeverything98"

CLAIM_STATUS_PENDING = "pending"
CLAIM_STATUS_CONFIRMED = "confirmed"
CLAIM_STATUS_REJECTED = "rejected"
CLAIM_STATUS_CLOSED = "closed"

HELPER_SOURCE_OWNER_CONFIRM = "owner_confirm"
HELPER_SOURCE_SCRIPT_SYNC = "pdd_sync"
HELPER_SOURCE_AUTO_SETTLE = "auto_settle"
HELPER_SOURCE_PDD_AUTO_VERIFY = "pdd_auto_verify"
HELPER_SOURCE_PDD_AUTO_REJECT = "pdd_auto_reject"

_BEIJING_TZ = timezone(timedelta(hours=8))


def current_beijing_week_start_ts(now: Optional[float] = None) -> float:
    """返回当前北京时间自然周起点（周一 00:00:00 UTC+8）的 Unix 时间戳。"""
    current_ts = float(now if now is not None else time.time())
    dt = datetime.fromtimestamp(current_ts, tz=_BEIJING_TZ)
    monday = (dt - timedelta(days=dt.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return monday.timestamp()

GROUP_ID_PATH_PATTERN = r"^(?:\d{15,24}|tok_[A-Za-z0-9]{6,28})$"
_NUMERIC_GROUP_ORDER_ID_RE = re.compile(r"^\d{15,24}$")
_GROUP_ORDER_ID_RE = re.compile(GROUP_ID_PATH_PATTERN)
_PDD_TOKEN_CODE_RE = re.compile(r"⇥\s*([A-Za-z0-9]{6,28})\s*⇤")
_HTTP_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", flags=re.IGNORECASE)
_PDD_PRODUCT_PATH_RE = re.compile(r"/(?:goods\d*|item|duo_coupon_landing|mall_page)\.html$", flags=re.IGNORECASE)
_FORBIDDEN_SPAM_RE = re.compile(
    r"(?:加微信|微信号|微信联系|加\s*v\b|加\s*vx\b|\bvx\s*[:：]|wechat|qq群|加群|加\s*q\b|刷单|兼职|代拍|扫码领|t\.me/)",
    flags=re.IGNORECASE,
)
_ALLOWED_PDD_DOMAINS = (
    "pinduoduo.com",
    "yangkeduo.com",
)


class GroupHelpInputError(ValueError):
    """发团输入校验或链接解析失败（ValueError 子类，携带细分 error_code 供前端展示精准引导）。"""

    def __init__(self, message: str, error_code: str = "invalid_group_text"):
        super().__init__(message)
        self.error_code = error_code


class GroupHelpAuthRequiredError(Exception):
    """执行他人拼团下架类操作但未登录时抛出（映射 HTTP 401）。"""

    def __init__(self, message: str = "为防止恶意乱标下架，执行该操作请先登录账号"):
        super().__init__(message)
        self.error_code = "auth_required"


class GroupHelpPermissionError(Exception):
    """下架权限被停用、触发短时限频或非团长恢复他人拼团时抛出（映射 HTTP 403 / 429）。"""

    def __init__(self, message: str, error_code: str = "takedown_banned", status_code: int = 403):
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


def is_takedown_feedback(doc: Dict[str, Any], action: str, remain_people: Optional[int] = None) -> bool:
    """判断本次反馈操作是否属于会将拼团下架（置为已满或已失效）的动作。"""
    act = str(action or "").strip()
    if act in ("mark_full", "mark_expired"):
        return True
    if act == "set_remain" and remain_people is not None and not isinstance(remain_people, bool):
        return int(remain_people) <= 0
    if act == "joined_one":
        cur_rem = int(doc.get("remain_people") if doc.get("remain_people") is not None else 1)
        return cur_rem <= 1
    return False


def is_relist_feedback(doc: Dict[str, Any], action: str, remain_people: Optional[int] = None) -> bool:
    """判断本次反馈操作是否属于将已下架（已满/已失效）拼团重新恢复上架的动作。"""
    act = str(action or "").strip()
    if act != "set_remain" or remain_people is None or isinstance(remain_people, bool):
        return False
    if int(remain_people) < 1:
        return False
    cur_status = str(doc.get("group_status") or GROUP_STATUS_ACTIVE)
    cur_rem = int(doc.get("remain_people") if doc.get("remain_people") is not None else 1)
    return cur_status in (GROUP_STATUS_FULL, GROUP_STATUS_EXPIRED) or cur_rem <= 0


class GroupFeedbackRequest(BaseModel):
    """用户共创维护拼团状态的请求载荷。"""
    action: str = Field(..., description="动作类型: joined_one | mark_full | mark_expired | set_remain | confirm_publish | cancel_match")
    remain_people: Optional[int] = Field(default=None, description="当 action=set_remain 时指定的剩余差额人数")
    owner_token: Optional[str] = Field(default=None, max_length=64, description="发团团长管理口令（仅团长本人本地持有）")


class GroupTextSubmitRequest(BaseModel):
    """无海报图片时，用户直接提交拼多多口令或官方拼团链接的请求载荷。"""
    share_text: str = Field(..., min_length=6, max_length=500, description="拼多多 ⇥...⇤ 拼团口令或官方拼团链接")
    goods_name: Optional[str] = Field(default="", max_length=120, description="商品名称（留空时自动从口令文案提取）")
    group_price: Optional[float] = Field(default=None, gt=0, le=50000, description="拼团价格（留空时自动从口令文案提取）")
    original_price: Optional[float] = Field(default=None, description="单买原价（可选）")
    total_people: int = Field(default=0, ge=0, le=50, description="成团总人数（可选，0表示未知）")
    remain_people: Optional[int] = Field(default=None, ge=1, le=20, description="还差几人成团（留空时自动从口令文案提取，未识别则需用户手动填写）")
    publisher_nick: Optional[str] = Field(default="", max_length=40, description="发布者昵称（可选）")
    owner_token: Optional[str] = Field(default=None, max_length=64, description="前端生成的团长本地管理口令")


def validate_pdd_nick(raw: Any) -> str:
    """校验并清洗拼多多账号名称（仅保留防破坏底线：长度、防链接广告、防误贴拼团口令）。"""
    cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not cleaned or len(cleaned) > 32:
        raise GroupHelpInputError(
            "请填写 1~32 个字的拼多多账号名称，方便团长核对",
            error_code="invalid_pdd_nick",
        )
    if _HTTP_URL_RE.search(cleaned) or contains_forbidden_group_spam(cleaned):
        raise GroupHelpInputError(
            "拼多多账号名称不能包含链接或违规引流信息",
            error_code="invalid_pdd_nick",
        )
    if _PDD_TOKEN_CODE_RE.search(cleaned) or ("拼团购买" in cleaned and ("仅剩" in cleaned or "还差" in cleaned or "人团" in cleaned)):
        raise GroupHelpInputError(
            "你贴成了拼团口令！这里请填你自己的拼多多昵称（个人中心头像旁的名字）",
            error_code="pasted_token_as_nick",
        )
    return cleaned


class GroupRewardSetRequest(BaseModel):
    """团长为自己的拼团设置/追加帮拼卡档位请求（仅固定档位 1/2/3 张）。"""
    reward_per_helper: int = Field(..., ge=1, le=3, description="每人帮拼可得张数: 1 | 2 | 3")
    owner_token: Optional[str] = Field(default=None, max_length=64, description="发团团长管理口令")


class GroupHelpClaimSubmitRequest(BaseModel):
    """帮拼用户申请领取帮拼卡请求。"""
    pdd_nick: Optional[str] = Field(default="", max_length=32, description="拼多多账号名称")
    clicked_at: Optional[float] = Field(default=None, description="前端记录的点击去参团时间戳")


class GroupHelpClaimResolveRequest(BaseModel):
    """团长核对确认/驳回帮拼领卡申请请求。"""
    decision: str = Field(..., pattern="^(confirm|reject)$", description="核对结果: confirm | reject")
    owner_token: Optional[str] = Field(default=None, max_length=64, description="发团团长管理口令")


class GroupHelpClaimUpdateNickRequest(BaseModel):
    """帮拼用户待核对期间修改拼多多账号名称请求。"""
    pdd_nick: str = Field(..., min_length=1, max_length=32, description="修改后的拼多多账号名称")


class GroupHelpProfileUpdateRequest(BaseModel):
    """更新用户拼多多账号名称请求。"""
    pdd_nick: str = Field(..., min_length=1, max_length=32, description="拼多多账号名称")


class GroupHelpMyCenterRequest(BaseModel):
    """拉取【我的团】中心信息请求（附带本地持有的团长口令映射以同步待确认红点）。"""
    owner_tokens: Dict[str, str] = Field(default_factory=dict, description="本地团单号到 owner_token 的映射")


def is_valid_group_order_id(value: Any) -> bool:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return False
    text = str(value).strip()
    return bool(_GROUP_ORDER_ID_RE.match(text))


def is_numeric_group_order_id(value: Any) -> bool:
    """判断是否为拼多多官方数字 group_order_id（可构造 group7.html 跳转链接）。"""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return False
    return bool(_NUMERIC_GROUP_ORDER_ID_RE.match(str(value).strip()))


def contains_forbidden_group_spam(text: Any) -> bool:
    """检查文案中是否包含站外引流、私加联系方式或刷单兼职等违规内容。"""
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_FORBIDDEN_SPAM_RE.search(text))


def is_allowed_pdd_url(url: str) -> bool:
    """白名单校验：仅允许拼多多官方域名（pinduoduo.com / yangkeduo.com）。"""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return any(host == dom or host.endswith(f".{dom}") for dom in _ALLOWED_PDD_DOMAINS)


def extract_pdd_urls(text: str) -> List[str]:
    """提取文本中的拼多多官方链接；若发现任何非拼多多外站链接立即抛出 GroupHelpInputError。"""
    urls: List[str] = []
    seen = set()
    for match in _HTTP_URL_RE.findall(str(text or "")):
        cleaned = match.rstrip(".,;!?，。；！？)）】]\"'")
        if not cleaned:
            continue
        if not is_allowed_pdd_url(cleaned):
            raise GroupHelpInputError(
                "仅支持拼多多官方域名链接（pinduoduo.com / yangkeduo.com），已拦截站外链接",
                error_code="non_pdd_link",
            )
        if cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


def is_pdd_product_link_url(url: str) -> bool:
    """判断 URL 是否为拼多多普通商品/店铺链接（未开团且不含 group_order_id）。"""
    if not is_allowed_pdd_url(url):
        return False
    if _extract_numeric_group_id_query(url):
        return False
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        qs = urllib.parse.parse_qs(parsed.query)
    except ValueError:
        return False
    path_lower = (parsed.path or "").lower()
    if _PDD_PRODUCT_PATH_RE.search(path_lower) or ("/goods" in path_lower and ".html" in path_lower):
        return True
    return "goods_id" in qs and "group_order_id" not in qs


def extract_pdd_share_token(text: Any) -> str:
    """提取拼多多 ⇥code⇤ 分享口令核心码。"""
    if not isinstance(text, str):
        return ""
    matched = _PDD_TOKEN_CODE_RE.search(text)
    return matched.group(1) if matched else ""


def extract_keywords_from_title(goods_name: str, limit: int = 4) -> List[str]:
    """从商品标题中确定性提取用于匹配与搜索的关键词（不使用易变营销词规则）。"""
    raw = str(goods_name or "").strip()
    if not raw:
        return []
    tokens = re.split(r"[\s/|｜,，。!！?？【】\[\]()（）+＋]+", raw)
    keywords: List[str] = []
    seen = set()
    for token in tokens:
        cleaned = token.strip("-_:：·")
        if len(cleaned) < 2:
            continue
        lowered = cleaned.lower()
        if lowered not in seen:
            seen.add(lowered)
            keywords.append(cleaned[:24])
            if len(keywords) >= limit:
                break
    return keywords


def _extract_numeric_group_id_query(url: str) -> Dict[str, str]:
    """从拼多多跳转链接 query（含一层 URL 编码嵌套参数）中提取数字型 group_order_id 与分润参数。"""
    def _extract_from_split(parsed_url: urllib.parse.SplitResult) -> Dict[str, str]:
        qs = urllib.parse.parse_qs(parsed_url.query)
        gid = (qs.get("group_order_id") or [""])[0].strip()
        if not is_numeric_group_order_id(gid):
            return {}
        return {
            "group_order_id": gid,
            "refer_share_uin": (qs.get("refer_share_uin") or [""])[0].strip(),
            "refer_share_channel": (qs.get("refer_share_channel") or [""])[0].strip(),
            "refer_share_id": (qs.get("refer_share_id") or [""])[0].strip(),
        }

    raw_url = str(url or "").strip()
    if not is_allowed_pdd_url(raw_url):
        return {}
    try:
        parsed = urllib.parse.urlsplit(raw_url)
    except ValueError:
        return {}
    direct = _extract_from_split(parsed)
    if direct:
        return direct

    qs = urllib.parse.parse_qs(parsed.query)
    prioritized_keys = ("url", "redirect_url", "target_url", "refer_page_url")
    candidate_vals: List[str] = []
    for k in prioritized_keys:
        candidate_vals.extend(qs.get(k) or [])
    for k, vals in qs.items():
        if k not in prioritized_keys:
            candidate_vals.extend(vals or [])
    for raw_val in candidate_vals:
        unquoted = urllib.parse.unquote(str(raw_val or "")).strip()
        if "group_order_id=" not in unquoted:
            continue
        if unquoted.startswith(("http://", "https://")):
            if not is_allowed_pdd_url(unquoted):
                continue
            try:
                nested_parsed = urllib.parse.urlsplit(unquoted)
            except ValueError:
                continue
        else:
            query_part = unquoted.split("?", 1)[1] if "?" in unquoted else unquoted
            nested_parsed = urllib.parse.SplitResult("", "", "", query_part, "")
        nested_res = _extract_from_split(nested_parsed)
        if nested_res:
            return nested_res
    return {}


def summarize_group_share_for_log(raw_text: str) -> str:
    """脱敏摘要拼团输入特征（仅记录域名、路径与参数键名，绝不泄露真实短链后缀或完整口令）。"""
    text = str(raw_text or "").strip()
    has_tok = bool(extract_pdd_share_token(text))
    url_summaries: List[str] = []
    for match in _HTTP_URL_RE.findall(text)[:3]:
        cleaned = match.rstrip(".,;!?，。；！？)）】]\"'")
        try:
            sp = urllib.parse.urlsplit(cleaned)
            host = (sp.hostname or "").lower()
            path = sp.path or "/"
            if "file-link.pinduoduo.com" in host and len(path) > 1:
                path_summary = f"/<short:{len(path.lstrip('/'))}>"
            else:
                path_summary = path[:48]
            qkeys = list(dict.fromkeys(urllib.parse.parse_qs(sp.query).keys()))[:6]
            q_part = f"?keys={','.join(qkeys)}" if qkeys else ""
            url_summaries.append(f"{host}{path_summary}{q_part}")
        except ValueError:
            url_summaries.append("<invalid_url>")
    return f"urls={url_summaries} has_tok={has_tok} len={len(text)}"


def validate_optional_share_text(raw_text: Any) -> Dict[str, str]:
    """校验海报上传时附带的可选拼团口令/链接（防违规引流与外站链接）。"""
    text = str(raw_text or "").strip()
    if not text:
        return {"share_text": "", "share_code": ""}
    if len(text) > 500:
        raise ValueError("附带口令或文案长度不能超过 500 字符")
    if contains_forbidden_group_spam(text):
        raise ValueError("附带文案包含违规引流或非拼团内容，已拦截")
    extract_pdd_urls(text)
    return {
        "share_text": text,
        "share_code": extract_pdd_share_token(text),
    }


def extract_smart_fields_from_pdd_share_text(raw_text: str) -> Dict[str, Any]:
    """从拼多多分享口令原始文案中智能提取价格、差额人数、总人数与商品名称（SSOT 唯一真源）。"""
    text = str(raw_text or "").strip()
    res: Dict[str, Any] = {}
    if not text:
        return res

    price_m = re.search(
        r"(?:(?:¥|￥|拼团价|实付)\s*([0-9]+(?:\.[0-9]{1,2})?)|([0-9]+(?:\.[0-9]{1,2})?)\s*元)",
        text,
    )
    if price_m:
        try:
            val = float(price_m.group(1) or price_m.group(2))
            if 0 < val <= 50000:
                res["group_price"] = round(val, 2)
        except ValueError:
            pass

    rem_m = re.search(r"(?:仅剩|还差|差|剩)\s*([0-9]{1,2})\s*(?:个名额|人)", text)
    if rem_m:
        try:
            rval = int(rem_m.group(1))
            if 1 <= rval <= 20:
                res["remain_people"] = rval
        except ValueError:
            pass

    tot_m = re.search(r"([0-9]{1,2})\s*人团", text)
    if tot_m:
        try:
            tval = int(tot_m.group(1))
            if 2 <= tval <= 50:
                res["total_people"] = tval
        except ValueError:
            pass

    title_m = re.search(
        r"拼团购买\s*(.*?)(?:\.\.\.|…|[,，。\s]+(?:¥|￥|拼团价|实付|[0-9]+(?:\.[0-9]{1,2})?\s*元|[0-9]{1,2}\s*人团|仅剩|还差|剩)|$)",
        text,
    )
    if title_m and len(title_m.group(1).strip()) >= 2:
        t = title_m.group(1).strip().rstrip("，,。.")
        suffix_m = re.search(r"仅剩\s*[0-9]+\s*个名额[。，、\s]+(.+?)$", text)
        if suffix_m:
            s = _PDD_TOKEN_CODE_RE.sub(" ", suffix_m.group(1))
            s = _HTTP_URL_RE.sub(" ", s)
            s = re.sub(r"[0-9]{1,2}\s*人团", " ", s)
            s = re.sub(r"\s+", " ", s).strip("。，、.,!?！？ ")
            if len(s) >= 2 and s not in t and not re.search(r"(?:点击|复制|打开|微信|qq|私信)", s, re.I):
                t = f"{t}（{s[:24]}）"
        res["goods_name"] = t
    return res


def parse_pdd_group_share_fields(
    *,
    share_text: str,
    goods_name: str = "",
    group_price: Any = None,
    original_price: Any = None,
    total_people: Any = 0,
    remain_people: Any = None,
    publisher_nick: str = "",
    allow_default_remain: bool = False,
) -> Dict[str, Any]:
    """无图拼团口令/链接唯一校验与结构化解析真源（供 C 端提交与外部导入脚本共用）。"""
    raw_share = str(share_text or "").strip()
    if not raw_share:
        raise GroupHelpInputError(
            "请填写拼多多 ⇥...⇤ 口令或官方拼团链接",
            error_code="missing_token_or_link",
        )
    if len(raw_share) > 500:
        raise ValueError("口令或链接内容过长（最多 500 字符）")

    # 智能补全缺省字段（仅在调用方未显式提供时才从口令文案自动补全，绝不覆盖用户手动修改的值）
    auto_fields = extract_smart_fields_from_pdd_share_text(raw_share)
    if not str(goods_name or "").strip() and auto_fields.get("goods_name"):
        goods_name = auto_fields["goods_name"]
    if (group_price is None or group_price == "" or str(group_price).strip() == "") and auto_fields.get("group_price"):
        group_price = auto_fields["group_price"]
    if (remain_people is None or str(remain_people).strip() == "") and auto_fields.get("remain_people"):
        remain_people = auto_fields["remain_people"]
    if (not total_people or total_people == 0 or total_people == "") and auto_fields.get("total_people"):
        total_people = auto_fields["total_people"]

    cleaned_name = re.sub(r"\s+", " ", str(goods_name or "")).strip()
    cleaned_nick = re.sub(r"\s+", " ", str(publisher_nick or "")).strip()[:40]

    for field_val in (raw_share, cleaned_name, cleaned_nick):
        if contains_forbidden_group_spam(field_val):
            raise ValueError("内容包含违规引流或非拼团广告信息，已拦截")

    if _HTTP_URL_RE.search(cleaned_name) or _HTTP_URL_RE.search(cleaned_nick):
        raise ValueError("商品名称或昵称中不能包含网页链接")

    pdd_urls = extract_pdd_urls(raw_share)
    share_code = extract_pdd_share_token(raw_share)
    if not share_code and not pdd_urls:
        raise GroupHelpInputError(
            "请粘贴从拼多多「邀请好友」复制的拼团口令（带 ⇥...⇤）或邀请链接",
            error_code="missing_token_or_link",
        )
    if pdd_urls and not share_code and all(is_pdd_product_link_url(u) for u in pdd_urls):
        raise GroupHelpInputError(
            "您粘贴的是拼多多普通商品链接（还没开团，别人点了拼不了）。请先在拼多多付款开团，再点「邀请好友」复制口令或链接",
            error_code="product_link_not_group",
        )

    meaningful_chars = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", cleaned_name)
    if len(meaningful_chars) < 3 or len(cleaned_name) > 120:
        raise ValueError("商品名称至少需包含 3 个有效汉字/字母/数字，且不超过 120 字")

    try:
        price_val = float(group_price)
    except (TypeError, ValueError):
        raise ValueError("请填写大于 0 的拼团价（最低 0.01 元，最高 50000 元）")
    if isinstance(group_price, bool) or not math.isfinite(price_val):
        raise ValueError("请填写大于 0 的拼团价（最低 0.01 元，最高 50000 元）")
    price_val = round(price_val, 2)
    if price_val < 0.01 or price_val > 50000:
        raise ValueError("请填写大于 0 的拼团价（最低 0.01 元，最高 50000 元）")

    orig_val: Optional[float] = None
    if original_price is not None and not isinstance(original_price, bool) and str(original_price).strip() != "":
        try:
            cand_orig = float(original_price)
            if math.isfinite(cand_orig) and price_val < cand_orig <= 100000:
                orig_val = round(cand_orig, 2)
        except (TypeError, ValueError):
            orig_val = None

    if remain_people is None or str(remain_people).strip() == "":
        if allow_default_remain:
            remain_people = 1
        else:
            raise GroupHelpInputError(
                "口令中未识别到还差几人，请手动填写还差人数",
                error_code="missing_remain_people",
            )

    if isinstance(remain_people, bool):
        raise ValueError("还差人数格式错误")
    try:
        rem_val = int(remain_people)
    except (TypeError, ValueError):
        raise ValueError("还差人数必须为整数")
    if rem_val < 1 or rem_val > 20:
        raise ValueError("还差人数必须在 1 ~ 20 人之间")

    if isinstance(total_people, bool):
        tot_val = 0
    else:
        try:
            tot_val = int(total_people or 0)
        except (TypeError, ValueError):
            raise ValueError("成团总人数必须为整数")
    if tot_val < 0 or tot_val > 50:
        raise ValueError("成团总人数必须在 0 ~ 50 人之间")
    if tot_val == 1:
        tot_val = 0
    if tot_val > 0 and rem_val > tot_val:
        rem_val = tot_val

    resolvable_urls = [u for u in pdd_urls if not u.endswith(":/")]
    gid = ""
    redirect_url = ""
    short_url = resolvable_urls[0] if resolvable_urls else (pdd_urls[0] if pdd_urls else "")
    refer_uin = ""
    refer_channel = ""
    refer_id = ""
    for candidate_url in pdd_urls:
        parsed_q = _extract_numeric_group_id_query(candidate_url)
        if parsed_q:
            gid = parsed_q["group_order_id"]
            redirect_url = candidate_url
            refer_uin = parsed_q["refer_share_uin"]
            refer_channel = parsed_q["refer_share_channel"]
            refer_id = parsed_q["refer_share_id"]
            break

    if gid:
        entry_type = ENTRY_TYPE_LINK
        needs_url_resolve = False
        jumps = build_group_jump_urls(
            gid,
            refer_share_channel=refer_channel,
            refer_share_uin=refer_uin,
            refer_share_id=refer_id,
        )
    elif pdd_urls and not share_code:
        if all(is_pdd_product_link_url(u) for u in pdd_urls):
            raise GroupHelpInputError(
                "您粘贴的是拼多多普通商品链接（还没开团，别人点了拼不了）。请先在拼多多付款开团，再点「邀请好友」复制口令或链接",
                error_code="product_link_not_group",
            )
        entry_type = ENTRY_TYPE_LINK
        needs_url_resolve = True
        jumps = {}
    else:
        gid = f"tok_{share_code}"
        entry_type = ENTRY_TYPE_TOKEN
        needs_url_resolve = bool(resolvable_urls)
        jumps = {}

    return {
        "group_order_id": gid,
        "entry_type": entry_type,
        "needs_url_resolve": needs_url_resolve,
        "short_url": short_url,
        "redirect_url": redirect_url,
        "refer_share_uin": refer_uin,
        "refer_share_channel": refer_channel,
        "refer_share_id": refer_id,
        "app_wake_url": jumps.get("app_wake_url", ""),
        "h5_join_url": jumps.get("h5_join_url", ""),
        "brand_card_url": jumps.get("brand_card_url", ""),
        "share_text": raw_share,
        "share_code": share_code,
        "goods_name": cleaned_name,
        "keywords": extract_keywords_from_title(cleaned_name),
        "group_price": price_val,
        "original_price": orig_val,
        "total_people": tot_val,
        "remain_people": rem_val,
        "publisher_nick": cleaned_nick,
    }


def build_group_jump_urls(
    group_order_id: str,
    refer_share_channel: str = "",
    refer_share_uin: str = "",
    refer_share_id: str = "",
) -> Dict[str, str]:
    """根据 19 位 group_order_id（及可选分享追踪参数）构造跨端参团链接。"""
    gid = str(group_order_id).strip()
    params = [("group_order_id", gid)]
    if refer_share_channel:
        params.append(("refer_share_channel", str(refer_share_channel).strip()))
    if refer_share_uin:
        params.append(("refer_share_uin", str(refer_share_uin).strip()))
    if refer_share_id:
        params.append(("refer_share_id", str(refer_share_id).strip()))
    query_str = urllib.parse.urlencode(params)
    return {
        "app_wake_url": f"pinduoduo://com.xunmeng.pinduoduo/group7.html?{query_str}",
        "h5_join_url": f"https://mobile.yangkeduo.com/group7.html?{query_str}",
        "brand_card_url": (
            "https://mobile.yangkeduo.com/pincard_ask.html"
            f"?__rp_name=brand_amazing_price_group&_pdd_tc=ffffff&_pdd_sbs=1&{query_str}"
        ),
    }


def parse_group_redirect_url(url: str) -> Dict[str, str]:
    """从 307 重定向地址或直接长链中提取 group_order_id 及分享元数据。"""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("重定向地址为空")
    raw_url = url.strip()
    if not is_allowed_pdd_url(raw_url):
        raise GroupHelpInputError("非拼多多官方域名链接", error_code="non_pdd_link")

    extracted = _extract_numeric_group_id_query(raw_url)
    group_order_id = extracted.get("group_order_id", "")
    if not is_valid_group_order_id(group_order_id):
        if is_pdd_product_link_url(raw_url):
            raise GroupHelpInputError(
                "您粘贴的是拼多多普通商品链接（还没开团，别人点了拼不了）。请先在拼多多付款开团，再点「邀请好友」复制口令或链接",
                error_code="product_link_not_group",
            )
        raise GroupHelpInputError(
            "未在链接中检测到有效的拼团单号(group_order_id)，请确认上传的是【拼团邀请二维码图片】而非普通商品图",
            error_code="unresolved_group_link",
        )

    refer_share_channel = extracted.get("refer_share_channel", "")
    refer_share_uin = extracted.get("refer_share_uin", "")
    refer_share_id = extracted.get("refer_share_id", "")

    jumps = build_group_jump_urls(
        group_order_id,
        refer_share_channel=refer_share_channel,
        refer_share_uin=refer_share_uin,
        refer_share_id=refer_share_id,
    )
    return {
        "group_order_id": group_order_id,
        "redirect_url": raw_url,
        "refer_share_channel": refer_share_channel,
        "refer_share_uin": refer_share_uin,
        "refer_share_id": refer_share_id,
        **jumps,
    }


def evaluate_group_reward_offer(
    doc: Dict[str, Any],
    *,
    effective_status: str,
    remain_people: int,
    remaining_seconds: int,
    is_owner: bool,
    viewer_starter_eligible: bool,
    current_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """单一真源：判定拼团当前是否提供必成卡激励、新人首单免费卡或满员 30 分钟宽限期补领档位。"""
    source = str(doc.get("source") or "").strip()
    is_local = is_local_group_source(source)
    configured_reward = max(
        0,
        int(doc.get("reward_per_helper") or 0),
        int(doc.get("last_reward_per_helper") or 0),
    )
    escrow_cards = max(0, int(doc.get("escrow_cards") or 0))
    has_custom_reward = bool(
        is_local
        and effective_status == GROUP_STATUS_ACTIVE
        and remain_people > 0
        and configured_reward > 0
        and escrow_cards >= configured_reward
    )
    active_reward_per_helper = configured_reward if has_custom_reward else 0
    is_starter_reward = bool(
        viewer_starter_eligible
        and is_local
        and not is_owner
        and not has_custom_reward
        and effective_status == GROUP_STATUS_ACTIVE
        and remain_people > 0
        and remaining_seconds > 0
    )
    help_reward_cards = (
        configured_reward
        if has_custom_reward
        else (STARTER_HELP_CARD_BONUS if is_starter_reward else 0)
    )
    ts_now = float(current_ts if current_ts is not None else time.time())
    closed_at = float(doc.get("closed_at") or 0)
    in_full_grace_window = bool(closed_at > 0 and (ts_now - closed_at) <= FULL_CLAIM_GRACE_SECONDS)
    is_full_grace = bool(
        is_local
        and effective_status == GROUP_STATUS_FULL
        and remaining_seconds > 0
        and in_full_grace_window
    )
    grace_reward_cards = (
        (
            configured_reward
            if (configured_reward > 0 and escrow_cards >= configured_reward)
            else (
                STARTER_HELP_CARD_BONUS
                if (configured_reward <= 0 and viewer_starter_eligible and not is_owner)
                else 0
            )
        )
        if is_full_grace
        else 0
    )
    return {
        "is_local": is_local,
        "configured_reward": configured_reward,
        "active_reward_per_helper": active_reward_per_helper,
        "escrow_cards": escrow_cards,
        "has_custom_reward": has_custom_reward,
        "is_starter_reward": is_starter_reward,
        "help_reward_cards": help_reward_cards,
        "is_full_grace": is_full_grace,
        "grace_reward_cards": grace_reward_cards,
    }


def format_viewer_guard(
    user: Optional[Dict[str, Any]],
    *,
    token_expired: bool = False,
    escrowed_cards: int = 0,
    first_card_boost_eligible: bool = True,
    pending_owner_claims_count: int = 0,
    masked_phone: str = "",
) -> Dict[str, Any]:
    """单一真源：构建多人团前端所需的用户权限与必成卡状态视图（不再散落于 user_repo 与 service）。"""
    if not isinstance(user, dict) or not str(user.get("uid") or "").strip():
        return {
            "logged_in": False,
            "token_expired": bool(token_expired),
            "uid": "",
            "phone": "",
            "can_takedown": False,
            "strikes": 0,
            "help_card_balance": 0,
            "help_card_frozen": 0,
            "has_used_help_card": False,
            "first_card_boost_eligible": True,
            "pdd_nick": "",
            "can_claim_help_card": False,
            "pending_owner_claims_count": 0,
            "reason": "",
        }
    strikes = max(0, int(user.get("gh_false_takedowns") or 0))
    banned = strikes >= PERMANENT_BAN_STRIKES
    raw_bal = user.get("help_card_balance")
    balance = INITIAL_HELP_CARD_BALANCE if raw_bal is None else max(0, int(raw_bal))
    frozen_view = max(0, int(escrowed_cards or 0))
    has_used_help_card = bool(user.get("has_used_help_card") or frozen_view > 0)
    return {
        "logged_in": True,
        "token_expired": False,
        "uid": str(user["uid"]),
        "phone": masked_phone,
        "can_takedown": not banned,
        "strikes": strikes,
        "help_card_balance": balance,
        "help_card_frozen": frozen_view,
        "has_used_help_card": has_used_help_card,
        "first_card_boost_eligible": bool(first_card_boost_eligible and not has_used_help_card),
        "pdd_nick": str(user.get("pdd_nick") or "").strip(),
        "can_claim_help_card": not bool(user.get("gh_help_card_banned")),
        "pending_owner_claims_count": max(0, int(pending_owner_claims_count or 0)),
        "reason": (
            "因多次误标他人拼团下架，暂不可再点「人已满 / 已失效」（浏览、参团、发团都照常使用）"
            if banned
            else ""
        ),
    }


def format_group_doc(
    doc: Dict[str, Any],
    now: Optional[float] = None,
    viewer_uid: str = "",
    viewer_starter_eligible: bool = False,
    pending_claim_count: Optional[int] = None,
    viewer_is_owner: bool = False,
    same_public_ip_creator: bool = False,
    ip_claim_block_reason: str = "",
) -> Dict[str, Any]:
    """将数据库文档清洗为前端可直接渲染的字典。"""
    current_ts = float(now if now is not None else time.time())
    gid = str(doc.get("group_order_id") or "")
    created_at = float(doc.get("created_at") or current_ts)
    raw_expires = float(doc.get("expires_at") or (created_at + DEFAULT_GROUP_TTL_SECONDS))
    expires_at = min(raw_expires, created_at + DEFAULT_GROUP_TTL_SECONDS)
    remaining_seconds = max(0, int(expires_at - current_ts))

    raw_status = str(doc.get("group_status") or GROUP_STATUS_ACTIVE)
    if raw_status == GROUP_STATUS_EXPIRED:
        effective_status = GROUP_STATUS_EXPIRED
    elif expires_at <= current_ts and raw_status in (GROUP_STATUS_ACTIVE, GROUP_STATUS_PENDING_CONFIRM):
        effective_status = GROUP_STATUS_EXPIRED
        remaining_seconds = 0
    elif remaining_seconds <= 0:
        effective_status = GROUP_STATUS_EXPIRED
    else:
        effective_status = raw_status

    has_numeric_gid = is_numeric_group_order_id(gid)
    jumps = (
        build_group_jump_urls(
            gid,
            refer_share_channel=str(doc.get("refer_share_channel") or ""),
            refer_share_uin=str(doc.get("refer_share_uin") or ""),
            refer_share_id=str(doc.get("refer_share_id") or ""),
        )
        if has_numeric_gid
        else {}
    )
    has_poster = bool(str(doc.get("poster_path") or "").strip())
    default_entry_type = ENTRY_TYPE_POSTER if has_poster else (ENTRY_TYPE_LINK if has_numeric_gid else ENTRY_TYPE_TOKEN)
    entry_type = str(doc.get("entry_type") or default_entry_type).strip() or default_entry_type
    source = str(doc.get("source") or (SOURCE_USER_UPLOAD if has_poster else SOURCE_USER_TEXT)).strip()

    keywords: List[str] = [
        str(k).strip() for k in (doc.get("keywords") or []) if isinstance(k, str) and str(k).strip()
    ]
    parse_status = str(doc.get("parse_status") or PARSE_STATUS_PENDING)
    fallback_name = "商品信息识别未成功" if parse_status == PARSE_STATUS_FAILED else "正在识别商品名称..."

    remain_people_val = int(doc.get("remain_people") if doc.get("remain_people") is not None else 1)
    is_owner = bool(viewer_is_owner) or bool(
        viewer_uid and str(doc.get("owner_uid") or "").strip() == str(viewer_uid).strip()
    )
    offer = evaluate_group_reward_offer(
        doc,
        effective_status=effective_status,
        remain_people=remain_people_val,
        remaining_seconds=remaining_seconds,
        is_owner=is_owner,
        viewer_starter_eligible=viewer_starter_eligible,
        current_ts=current_ts,
    )
    is_local = offer["is_local"]
    reward_per_helper = offer["active_reward_per_helper"]
    escrow_cards = offer["escrow_cards"]
    has_custom_reward = offer["has_custom_reward"]
    is_starter_reward = offer["is_starter_reward"]
    help_reward_cards = offer["help_reward_cards"]
    is_full_grace = offer["is_full_grace"]
    grace_reward_cards = offer["grace_reward_cards"]

    claim_block_reason = ""
    if not is_owner:
        clean_ip_block = str(ip_claim_block_reason or "").strip()
        if clean_ip_block and (help_reward_cards > 0 or grace_reward_cards > 0):
            claim_block_reason = clean_ip_block
            help_reward_cards = 0
            is_starter_reward = False
            grace_reward_cards = 0
        elif same_public_ip_creator:
            if is_starter_reward:
                claim_block_reason = "同一网络下普通团不发新人卡，可正常参团，领卡请选其他拼友的团"
                help_reward_cards = 0
                is_starter_reward = False
            if is_full_grace and offer["configured_reward"] <= 0 and grace_reward_cards > 0:
                claim_block_reason = "同一网络下普通团不发新人卡，可正常参团，领卡请选其他拼友的团"
                grace_reward_cards = 0

    raw_helpers = doc.get("confirmed_helpers") or []
    confirmed_helpers: List[Dict[str, Any]] = []
    if isinstance(raw_helpers, list):
        for item in raw_helpers:
            if isinstance(item, dict):
                nick = str(item.get("pdd_nick") or "").strip()
                if nick:
                    confirmed_helpers.append(
                        {
                            "pdd_nick": nick,
                            "source": str(item.get("source") or HELPER_SOURCE_OWNER_CONFIRM).strip(),
                            "confirmed_at": int(item.get("confirmed_at") or 0),
                        }
                    )
            elif isinstance(item, str) and item.strip():
                confirmed_helpers.append(
                    {
                        "pdd_nick": item.strip(),
                        "source": HELPER_SOURCE_SCRIPT_SYNC,
                        "confirmed_at": 0,
                    }
                )

    return {
        "group_order_id": gid,
        "entry_type": entry_type,
        "source": source,
        "is_local_user": is_local,
        "is_owner": is_owner,
        "has_poster": has_poster,
        "goods_name": str(doc.get("goods_name") or "").strip() or fallback_name,
        "keywords": keywords,
        "group_price": doc.get("group_price"),
        "original_price": doc.get("original_price"),
        "total_people": int(doc.get("total_people") or 0),
        "remain_people": remain_people_val,
        "pre_takedown_remain": max(1, int(doc.get("pre_takedown_remain") or 1)),
        "closed_at": int(doc.get("closed_at") or 0),
        "parse_status": parse_status,
        "parse_error": str(doc.get("parse_error") or ""),
        "group_status": effective_status,
        "user_takedown": bool(doc.get("user_takedown")),
        "offline_reason": str(doc.get("offline_reason") or ""),
        "matched_group_order_id": str(doc.get("matched_group_order_id") or ""),
        "matched_group": doc.get("matched_group"),
        "click_count": int(doc.get("click_count") or 0),
        "feedback_count": int(doc.get("feedback_count") or 0),
        "reward_per_helper": reward_per_helper,
        "escrow_cards": escrow_cards,
        "help_reward_cards": help_reward_cards,
        "grace_reward_cards": grace_reward_cards,
        "full_claim_grace_active": bool(is_full_grace and grace_reward_cards > 0),
        "has_custom_reward": has_custom_reward,
        "is_starter_reward": is_starter_reward,
        "claim_block_reason": claim_block_reason,
        "pending_claim_count": max(
            0,
            int(pending_claim_count if pending_claim_count is not None else (doc.get("pending_claim_count") or 0)),
        ),
        "pdd_group_order_id": str(doc.get("pdd_group_order_id") or "").strip(),
        "hd_thumb_url": str(doc.get("hd_thumb_url") or "").strip(),
        "confirmed_helpers": confirmed_helpers if is_owner else [],
        "confirmed_helper_count": len(confirmed_helpers),
        "created_at": int(created_at),
        "updated_at": int(doc.get("updated_at") or created_at),
        "expires_at": int(expires_at),
        "remaining_seconds": remaining_seconds,
        "exported_targets": doc.get("exported_targets") or {},
        "last_exported_at": doc.get("last_exported_at"),
        "poster_url": f"/api/group_help/poster/{gid}" if has_poster else "",
        "share_text": str(doc.get("share_text") or "").strip(),
        "share_code": str(doc.get("share_code") or "").strip(),
        "publisher_nick": str(doc.get("publisher_nick") or "").strip(),
        "app_wake_url": jumps.get("app_wake_url") or (doc.get("app_wake_url", "") if has_numeric_gid else ""),
        "h5_join_url": jumps.get("h5_join_url") or str(doc.get("h5_join_url") or "").strip(),
        "brand_card_url": jumps.get("brand_card_url") or (doc.get("brand_card_url", "") if has_numeric_gid else ""),
    }


_INVALID_GOODS_NAMES = {
    "商品完整名称",
    "拼多多百亿补贴多人团商品",
    "拼多多多人团商品",
    "未知商品",
    "未识别",
    "无",
    "null",
    "none",
    "商品名称",
}


def _parse_single_time_value(val: Any) -> Optional[int]:
    """将单个时间值（HH:MM:SS 字符串、中文时长字符串或秒数数值）解析为秒数。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        sec = int(round(float(val)))
        return sec if sec >= 0 else None
    if not isinstance(val, str):
        return None

    s = val.strip().replace("：", ":")
    if not s or s.lower() in ("null", "none", "n/a", "未知", "无"):
        return None

    # 1. 纯数字字符串（秒数）
    if re.match(r"^\d+(?:\.\d+)?$", s):
        return int(round(float(s)))

    # 2. 标准 HH:MM:SS 或 HH:MM 格式
    m_colon = re.search(r"(\d{1,3}):(\d{1,2})(?::(\d{1,2}))?", s)
    if m_colon:
        h = int(m_colon.group(1))
        m = int(m_colon.group(2))
        sec = int(m_colon.group(3)) if m_colon.group(3) is not None else 0
        return h * 3600 + m * 60 + sec

    # 3. 含中文或英文单位的时长字符串（如“剩余 23小时”、“5小时30分”、“45分钟”）
    total_sec = 0.0
    matched_unit = False
    for pat, mult in (
        (r"(\d+(?:\.\d+)?)\s*(?:天|日)", 86400.0),
        (r"(\d+(?:\.\d+)?)\s*(?:小时|时|hr|h)(?![a-zA-Z])", 3600.0),
        (r"(\d+(?:\.\d+)?)\s*(?:分钟|分|min|m)(?![a-zA-Z])", 60.0),
        (r"(\d+(?:\.\d+)?)\s*(?:秒钟|秒|sec|s)(?![a-zA-Z])", 1.0),
    ):
        m_u = re.search(pat, s, flags=re.IGNORECASE)
        if m_u:
            total_sec += float(m_u.group(1)) * mult
            matched_unit = True
    if matched_unit:
        return int(round(total_sec))

    return None


def parse_remaining_seconds(raw_time: Any = None, raw_seconds: Any = None) -> Optional[int]:
    """
    统一解析大模型返回的剩余时间（优先使用标准 HH:MM:SS / 时长文本，其次使用秒数）：
    - 若明确为 0 秒，返回 0（表示海报显示该团已结束）；
    - 若为有效正数，限制在 [60, DEFAULT_GROUP_TTL_SECONDS] 区间并返回整数秒；
    - 若未提供或无法解析，返回 None。
    """
    sec = _parse_single_time_value(raw_time)
    if sec is None:
        sec = _parse_single_time_value(raw_seconds)
    if sec is None:
        return None
    if sec <= 0:
        return 0
    return min(max(60, sec), DEFAULT_GROUP_TTL_SECONDS)


def _parse_positive_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = float(val)
    elif isinstance(val, str):
        m = re.search(r"\d+(?:\.\d+)?", val.replace(",", ""))
        if not m:
            return None
        num = float(m.group(0))
    else:
        return None
    if num <= 0 or num > 100000:
        return None
    return round(num, 2)


def _parse_int_field(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(round(float(val)))
    if isinstance(val, str):
        m = re.search(r"\d+", val)
        if m:
            return int(m.group(0))
    return None


def validate_and_normalize_parsed_poster(parsed_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    对大模型返回的海报解析结果执行严格的合规性、纯粹性与必填字段校验：
    1. 必须通过内容合规与官方原生纯粹性审核（is_compliant != False）；
    2. 必须是完整的拼多多多人团分享海报（is_group_poster != False）；
    3. 必须同时具备有效的商品名称、拼团价格、差额人数，且未过期。
    不满足任一条件均抛出可读 ValueError 拒绝上线。
    """
    if not isinstance(parsed_data, dict):
        raise ValueError("海报识别数据结构不合法")

    raw_reject = parsed_data.get("reject_reason")
    reject_reason = ""
    if isinstance(raw_reject, str) and raw_reject.strip().lower() not in ("", "null", "none", "无"):
        reject_reason = raw_reject.strip()[:120]

    if parsed_data.get("is_compliant") is False:
        raise ValueError(
            reject_reason
            or "图片包含明显违规或外部引流广告信息，不予上架（请上传正常的拼多多分享海报）"
        )

    if parsed_data.get("is_group_poster") is False:
        raise ValueError(
            reject_reason
            or "图片不是完整的拼多多多人团分享海报，请上传包含商品图、商品标题、拼团价及二维码的完整海报（勿仅截取局部二维码）"
        )

    goods_name = str(parsed_data.get("goods_name") or "").strip()
    if len(goods_name) < 3 or goods_name.lower() in _INVALID_GOODS_NAMES:
        raise ValueError(
            "图片中未识别到商品名称，请上传包含商品主图、标题、价格和二维码的完整拼团海报（勿仅截取局部二维码）"
        )

    group_price = _parse_positive_float(parsed_data.get("group_price"))
    if group_price is None:
        raise ValueError("图片中未识别到有效的拼团价格，请上传包含商品标题与拼团价的完整分享海报")

    remain_people = _parse_int_field(parsed_data.get("remain_people"))
    if remain_people is None or remain_people < 1 or remain_people > 20:
        raise ValueError("图片中未识别到有效的成团差额人数（如“还差X人”），请上传完整的拼团邀请海报")

    total_people = _parse_int_field(parsed_data.get("total_people")) or 0
    if total_people < 0 or total_people > 50:
        total_people = 0
    if total_people > 0 and remain_people >= total_people:
        remain_people = max(1, total_people - 1)

    rem_sec = parse_remaining_seconds(
        raw_time=parsed_data.get("remaining_time"),
        raw_seconds=parsed_data.get("remaining_seconds"),
    )
    if rem_sec == 0:
        raise ValueError("图片上显示的拼团剩余时间已结束，无法上架")

    original_price = _parse_positive_float(parsed_data.get("original_price"))

    raw_keywords = parsed_data.get("keywords") or []
    keywords: List[str] = []
    if isinstance(raw_keywords, list):
        for kw in raw_keywords:
            if isinstance(kw, str) and kw.strip() and kw.strip() not in keywords:
                keywords.append(kw.strip()[:32])

    return {
        "is_group_poster": True,
        "is_compliant": True,
        "goods_name": goods_name,
        "keywords": keywords,
        "group_price": group_price,
        "original_price": original_price,
        "total_people": total_people,
        "remain_people": remain_people,
        "remaining_seconds": rem_sec,
    }


def _normalize_goods_title(title: str) -> str:
    """去除商品名称中的标点符号与空白，保留中英文与数字供相似度比对。"""
    if not isinstance(title, str):
        return ""
    return re.sub(r"[\s\W_]+", "", title.lower(), flags=re.UNICODE)


def is_highly_similar_goods(name_a: str, name_b: str) -> bool:
    """
    判断两个商品名称是否高度相似（用于同价在拼商品匹配）：
    1. 若双方均含数字规格（如 3层130抽24包 vs 3层130抽18包）且不互为子集（存在冲突数字），判定为不同规格；
    2. 清洗标点后若一方完整包含另一方（短方长度>=6），或字符二元组 Dice 重合度 >= 0.75，则判定为同款商品。
    """
    norm_a = _normalize_goods_title(name_a)
    norm_b = _normalize_goods_title(name_b)
    if len(norm_a) < 3 or len(norm_b) < 3:
        return False
    if norm_a == norm_b:
        return True

    nums_a = set(re.findall(r"\d+(?:\.\d+)?", str(name_a).lower()))
    nums_b = set(re.findall(r"\d+(?:\.\d+)?", str(name_b).lower()))
    if nums_a and nums_b and not (nums_a <= nums_b or nums_b <= nums_a):
        return False

    if min(len(norm_a), len(norm_b)) >= 6 and (norm_a in norm_b or norm_b in norm_a):
        return True

    bg_a = {norm_a[i : i + 2] for i in range(len(norm_a) - 1)}
    bg_b = {norm_b[i : i + 2] for i in range(len(norm_b) - 1)}
    dice = (2.0 * len(bg_a & bg_b)) / (len(bg_a) + len(bg_b)) if (bg_a and bg_b) else 0.0
    return dice >= 0.75


def normalize_pdd_nick_for_match(nick: Any) -> str:
    """归一化拼多多昵称用于跨端/自动核对匹配（Unicode NFKC 统一全半角、合并空白、忽略大小写）。"""
    nfkc = unicodedata.normalize("NFKC", str(nick or ""))
    return re.sub(r"\s+", " ", nfkc).strip().casefold()


_MASKED_PHONE_NICK_RE = re.compile(r"^(\d{3})\*{3,5}(\d{4})$")
_NICK_CORE_STRIP_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")


def extract_nick_core_for_match(nick: Any) -> str:
    """提取拼多多昵称中的中英文与数字骨架（剥离表情符号、装饰符、标点与空格）。"""
    nfkc = unicodedata.normalize("NFKC", str(nick or "")).casefold()
    return _NICK_CORE_STRIP_RE.sub("", nfkc)


def _levenshtein_distance(a: str, b: str, max_dist: int = 2) -> int:
    """计算两个字符串的编辑距离，超过阈值 `max_dist` 时提前剪枝退出。"""
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    if a == b:
        return 0
    if la == 0:
        return lb
    if lb == 0:
        return la
    if la < lb:
        a, b = b, a
        la, lb = lb, la
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            curr.append(val)
            if val < row_min:
                row_min = val
        if row_min > max_dist:
            return max_dist + 1
        prev = curr
    return prev[-1]


def score_pdd_nick_match(claim_nick: Any, pdd_nick: Any) -> int:
    """
    人性化 4 级拼多多昵称匹配评分（返回 0 表示不匹配，分值越高越确定）：
    - 100: 精确归一化匹配（NFKC 全半角/大小写/多余空白，含纯符号/Emoji如💕、π）
    - 90:  核心骨架一致（自动容忍丢失 Emoji、前后标点装饰符如 `·`、`!`、空格差异，要求核心字符 >= 2）
    - 85:  脱敏手机号匹配（如 `187****4039` 匹配 11 位完整号 `18712344039`）
    - 70:  轻微打字笔误容错（核心长度 >= 3 时允许 1 字之差，如同音错别字/漏打1字）
    - 60:  长昵称笔误容错（核心长度 >= 6 时允许最多 2 字之差）
    """
    norm_claim = normalize_pdd_nick_for_match(claim_nick)
    norm_pdd = normalize_pdd_nick_for_match(pdd_nick)
    if not norm_claim or not norm_pdd:
        return 0

    if norm_claim == norm_pdd:
        return 100

    # 脱敏手机号专属分支：防止脱敏号 `187****4039` 剥离星号后误触编辑距离模糊匹配
    m_pdd = _MASKED_PHONE_NICK_RE.fullmatch(norm_pdd)
    m_claim = _MASKED_PHONE_NICK_RE.fullmatch(norm_claim)
    if m_pdd or m_claim:
        masked_m = m_pdd or m_claim
        other_norm = norm_claim if m_pdd else norm_pdd
        digits = re.sub(r"\D+", "", other_norm)
        if (
            len(digits) == 11
            and digits.startswith(masked_m.group(1))
            and digits.endswith(masked_m.group(2))
        ):
            return 85
        return 0

    core_claim = extract_nick_core_for_match(claim_nick)
    core_pdd = extract_nick_core_for_match(pdd_nick)
    if len(core_claim) >= 2 and core_claim == core_pdd:
        return 90

    min_len = min(len(core_claim), len(core_pdd))
    if min_len >= 3 and _levenshtein_distance(core_claim, core_pdd, max_dist=1) <= 1:
        return 70
    if min_len >= 6 and _levenshtein_distance(core_claim, core_pdd, max_dist=2) <= 2:
        return 60
    return 0


def extract_verified_pdd_helper_members(group_info: Any) -> List[Dict[str, Any]]:
    """
    从拼多多落地页 `groupInfo.groupUserList` 中严格提取真实参团帮拼成员：
    - 必须为真实成团成员：`isOwner` 不为 True，且 `promote` 不为 True（排除拼多多“少拉1人卡”促销占位）；
    - `nickName` 清洗空白后非空；
    - 返回 `[{"nick_name": ..., "norm_nick": ..., "pay_time": int}]`。
    """
    if not isinstance(group_info, dict):
        return []
    users = group_info.get("groupUserList")
    if not isinstance(users, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in users:
        if not isinstance(item, dict):
            continue
        if item.get("isOwner") is True or item.get("promote") is True:
            continue
        raw_nick = str(item.get("nickName") or "")
        clean_nick = re.sub(r"\s+", " ", raw_nick).strip()
        if not clean_nick:
            continue
        norm_nick = normalize_pdd_nick_for_match(clean_nick)
        if not norm_nick:
            continue
        try:
            pay_time = max(0, int(item.get("payTime") or 0))
        except (TypeError, ValueError):
            pay_time = 0
        out.append(
            {
                "nick_name": clean_nick,
                "norm_nick": norm_nick,
                "pay_time": pay_time,
            }
        )
    return out

