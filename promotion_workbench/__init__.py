# -*- coding: utf-8 -*-
"""独立可复用模块：真人节奏自动化引流与推广工作台（模块定性与架构总纲见 README.md）。"""

from .platforms.base import (
    AccountStatus,
    CommentItem,
    DetailResult,
    NoteDetail,
    NoteSummary,
    PostCommentResult,
    PublicPlatformActions,
    SearchResult,
    VerifyCommentResult,
)
from .platforms.xhs import XhsActions

__all__ = [
    "AccountStatus",
    "CommentItem",
    "DetailResult",
    "NoteDetail",
    "NoteSummary",
    "PostCommentResult",
    "PublicPlatformActions",
    "SearchResult",
    "VerifyCommentResult",
    "XhsActions",
]
