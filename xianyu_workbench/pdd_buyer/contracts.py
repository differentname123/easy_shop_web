# -*- coding: utf-8 -*-
"""拼多多买家网页版模块上下游唯一数据契约与异常边界（SSOT）。"""
from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from typing import Any, Dict, Protocol, Tuple

PDD_LOGIN_URL = "https://mobile.yangkeduo.com/login.html"
PDD_ORDERS_URL = "https://mobile.yangkeduo.com/orders.html"
DEFAULT_VIEWPORT_WIDTH = 430
DEFAULT_VIEWPORT_HEIGHT = 844


class PddOfflineError(RuntimeError):
    """拼多多买家账号未登录、会话失效或触发安全校验（Fail-Closed）。"""

    def __init__(self, user_data_dir: str, reason: str, error_code: str = "ACCOUNT_OFFLINE") -> None:
        self.user_data_dir = str(user_data_dir or "")
        self.reason = str(reason or "").strip()
        self.error_code = str(error_code or "ACCOUNT_OFFLINE").strip()
        super().__init__(f"拼多多账号未就绪({self.error_code}): {self.reason}")


@dataclass(frozen=True)
class PddAccountStatus:
    """拼多多网页版买家账号对外统一状态契约。"""

    bound: bool
    online: bool
    account_id: str = ""
    nickname: str = ""
    auth_method: str = ""
    error_code: str = ""
    message: str = ""
    checked_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PddInteractiveLoginSnapshot:
    """交互式截图登录会话实时快照。"""

    session_id: str
    state: str  # starting | active | verifying | success | expired | error | cancelled
    message: str = ""
    page_url: str = ""
    viewport_width: int = DEFAULT_VIEWPORT_WIDTH
    viewport_height: int = DEFAULT_VIEWPORT_HEIGHT
    has_screenshot: bool = False
    screenshot_seq: int = 0
    has_login_cookie: bool = False
    account_id: str = ""
    nickname: str = ""
    error_code: str = ""
    expires_in_sec: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class PddSessionProvider(Protocol):
    """供未来下游模块（查单/物流同步等）对接的唯一最小协议接口。"""

    def get_status(self, owner: str) -> PddAccountStatus:
        ...

    def open_authenticated_session(
        self, owner: str
    ) -> AbstractContextManager[Tuple[Any, Any, str]]:
        """打开已校验在线的 `(context, page, account_id)`，未登录或风控必抛 PddOfflineError。"""
        ...
