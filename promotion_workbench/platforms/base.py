# -*- coding: utf-8 -*-
"""
公域内容平台通用数据契约与 6 大核心原子动作接口定义。
==========================================================
无论后续上层采用哪种调度框架、AI 模型或业务规则，所有公域平台适配器均须实现同一套原子契约：
1. open_for_login        : 人工扫码登录持久化（支持读/写号隔离）
2. check_account_status  : 账号在线与风控巡检
3. search_notes          : 关键词搜索并完整保留跳转凭证（如 xsec_token）
4. get_note_detail       : 拉取完整图文/视频正文、图片、商业提示与现有评论区
5. post_comment          : 发送主评论或楼中楼回复（默认支持 dry_run，图评不支持时 Fail-Closed）
6. verify_comment_visible: 匿名/独立号回查评论公开可见性及后续点赞/追问信号
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional

_BJ_TZ = timezone(timedelta(hours=8))

VerifyVerdict = Literal["visible", "not_visible", "inconclusive"]


def now_bj_iso() -> str:
    """返回北京时间 ISO8601 时间戳字符串。"""
    return datetime.now(_BJ_TZ).isoformat(timespec="seconds")


@dataclass
class AccountStatus:
    platform: str
    account_role: str
    profile_dir: str
    online: bool
    user_id: str = ""
    nickname: str = ""
    error_code: str = ""
    message: str = ""
    is_risk_blocked: bool = False
    checked_at: str = field(default_factory=now_bj_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class NoteSummary:
    platform: str
    note_id: str
    title: str
    note_url: str
    xsec_token: str = ""
    xsec_source: str = ""
    note_type: Literal["image", "video", "unknown"] = "unknown"
    author_id: str = ""
    author_name: str = ""
    cover_url: str = ""
    liked_count: int = 0
    collected_count: int = 0
    comment_count: int = 0
    publish_time_text: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CommentItem:
    comment_id: str
    note_id: str
    content: str
    author_id: str = ""
    author_name: str = ""
    like_count: int = 0
    create_time_ms: int = 0
    ip_location: str = ""
    parent_comment_id: str = ""
    sub_comment_count: int = 0
    sub_comments: List["CommentItem"] = field(default_factory=list)
    status: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class NoteDetail:
    platform: str
    note_id: str
    note_url: str
    xsec_token: str = ""
    title: str = ""
    desc: str = ""
    note_type: Literal["image", "video", "unknown"] = "unknown"
    author_id: str = ""
    author_name: str = ""
    images: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    liked_count: int = 0
    collected_count: int = 0
    comment_count: int = 0
    share_count: int = 0
    publish_time_ms: int = 0
    ip_location: str = ""
    has_commercial_hint: bool = False
    comments: List[CommentItem] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SearchResult:
    ok: bool
    platform: str
    keyword: str
    items: List[NoteSummary] = field(default_factory=list)
    error_code: str = ""
    message: str = ""
    is_offline: bool = False
    is_risk_blocked: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DetailResult:
    ok: bool
    platform: str
    note_url: str
    detail: Optional[NoteDetail] = None
    error_code: str = ""
    message: str = ""
    is_offline: bool = False
    is_risk_blocked: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PostCommentResult:
    ok: bool
    platform: str
    note_url: str
    note_id: str = ""
    comment_id: str = ""
    content: str = ""
    reply_to_comment_id: str = ""
    dry_run: bool = False
    error_code: str = ""
    message: str = ""
    is_offline: bool = False
    is_risk_blocked: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class VerifyCommentResult:
    ok: bool
    platform: str
    note_url: str
    verdict: VerifyVerdict = "inconclusive"
    matched_comment: Optional[CommentItem] = None
    like_count: int = 0
    replies: List[CommentItem] = field(default_factory=list)
    scanned_comments: int = 0
    error_code: str = ""
    message: str = ""
    is_offline: bool = False
    is_risk_blocked: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class PublicPlatformActions(ABC):
    """公域内容平台 6 大基础动作抽象基类。"""

    platform_code: str = ""

    @abstractmethod
    def open_for_login(
        self,
        account_role: str = "reader",
        timeout_sec: float = 180.0,
    ) -> AccountStatus:
        """打开有头浏览器等待人工扫码/登录并持久化凭证。"""

    @abstractmethod
    def check_account_status(
        self,
        account_role: str = "reader",
        headless: bool = True,
    ) -> AccountStatus:
        """静默检测指定账号目录当前在线状态与风控状态。"""

    @abstractmethod
    def search_notes(
        self,
        keyword: str,
        limit: int = 10,
        sort: str = "general",
        note_type: str = "all",
        account_role: str = "reader",
        headless: bool = True,
    ) -> SearchResult:
        """按关键字、排序与内容类型搜索公域帖子列表。"""

    @abstractmethod
    def get_note_detail(
        self,
        note_url: str,
        fetch_comments: bool = True,
        max_comments: int = 20,
        account_role: str = "reader",
        headless: bool = True,
    ) -> DetailResult:
        """读取指定帖子的完整图文正文、商业带货提示与评论区。"""

    @abstractmethod
    def post_comment(
        self,
        note_url: str,
        content: str,
        reply_to_comment_id: str = "",
        image_paths: Optional[List[str]] = None,
        dry_run: bool = False,
        account_role: str = "poster",
        headless: bool = False,
    ) -> PostCommentResult:
        """向指定帖子发送主评论或楼中楼回复（支持 dry_run；图评不支持时必须 Fail-Closed 报错）。"""

    @abstractmethod
    def verify_comment_visible(
        self,
        note_url: str,
        comment_id: str = "",
        expected_text: str = "",
        viewer_account_role: str = "",
        max_comments: int = 30,
        headless: bool = True,
    ) -> VerifyCommentResult:
        """用无痕会话或独立探针号回查评论公开可见性及当前点赞与追问回复。"""
