# -*- coding: utf-8 -*-
"""独立可复用浏览器会话层：多账号目录隔离、跨进程文件锁、持久化与无痕上下文。"""

from .session import (
    BrowserLockTimeoutError,
    acquire_profile_lock,
    human_pause,
    human_type,
    open_ephemeral_page,
    open_persistent_page,
    resolve_desktop_user_agent,
    resolve_profile_dir,
    resolve_profiles_root,
)

__all__ = [
    "BrowserLockTimeoutError",
    "acquire_profile_lock",
    "human_pause",
    "human_type",
    "open_ephemeral_page",
    "open_persistent_page",
    "resolve_desktop_user_agent",
    "resolve_profile_dir",
    "resolve_profiles_root",
]
