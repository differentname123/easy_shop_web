# -*- coding: utf-8 -*-
"""独立可复用浏览器会话层：直接接收用户自定义目录路径、跨进程文件锁、持久化与无痕上下文。"""

from .session import (
    BrowserLockTimeoutError,
    acquire_profile_lock,
    human_pause,
    human_type,
    normalize_user_data_dir,
    open_ephemeral_page,
    open_persistent_page,
    resolve_desktop_user_agent,
)

__all__ = [
    "BrowserLockTimeoutError",
    "acquire_profile_lock",
    "human_pause",
    "human_type",
    "normalize_user_data_dir",
    "open_ephemeral_page",
    "open_persistent_page",
    "resolve_desktop_user_agent",
]
