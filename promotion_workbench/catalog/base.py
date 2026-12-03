# -*- coding: utf-8 -*-
"""候选推广标的统一数据契约与供给接口基类。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List


@dataclass
class CatalogTarget:
    target_id: str
    source: str
    platform: str
    title: str
    clean_title: str = ""
    price: float = 0.0
    original_price: float = 0.0
    coupon_amount: float = 0.0
    card_highlight: str = ""
    price_logic: str = ""
    tutorial_text: str = ""
    search_keywords: List[str] = field(default_factory=list)
    decision_keywords: List[str] = field(default_factory=list)
    reliability_score: float = 0.0
    site_url: str = ""
    active: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class CatalogProvider(ABC):
    """候选标的供给插件抽象基类。"""

    source_name: str = ""

    @abstractmethod
    def load_targets(self, limit: int = 30) -> List[CatalogTarget]:
        """加载当前适合拿去公域匹配需求的候选推广标的列表。"""
