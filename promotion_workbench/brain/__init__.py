# -*- coding: utf-8 -*-
"""两步漏斗需求匹配与 AI 客观安全文案生成模块。"""

from .matcher import (
    extract_opportunities_from_detail,
    generate_objective_draft,
    is_high_intent_comment,
    prefilter_and_rank_targets,
)

__all__ = [
    "extract_opportunities_from_detail",
    "generate_objective_draft",
    "is_high_intent_comment",
    "prefilter_and_rank_targets",
]
