# -*- coding: utf-8 -*-
"""独立可复用模块：真人节奏自动化引流、观测者早停与推广工作台（见 README.md）。"""

from .observer.monitor import GateDecision, HealthObserver, ObserverPolicy
from .pipeline import PromotionPipeline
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
from .safety_gate import SafetyCheckResult, check_comment_safety
from .storage.repo import WorkbenchRepo, account_key_for_dir

__all__ = [
    "AccountStatus",
    "CommentItem",
    "DetailResult",
    "GateDecision",
    "HealthObserver",
    "NoteDetail",
    "NoteSummary",
    "ObserverPolicy",
    "PostCommentResult",
    "PromotionPipeline",
    "PublicPlatformActions",
    "SafetyCheckResult",
    "SearchResult",
    "VerifyCommentResult",
    "WorkbenchRepo",
    "XhsActions",
    "account_key_for_dir",
    "check_comment_safety",
]
