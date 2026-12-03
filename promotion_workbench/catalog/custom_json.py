# -*- coding: utf-8 -*-
"""通用本地 JSON 标的供给插件：支持跨项目直接导入任意商品/服务清单。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Union

from .base import CatalogProvider, CatalogTarget


class JsonCatalogProvider(CatalogProvider):
    """从本地 JSON 文件加载任意候选推广标的列表。"""

    source_name = "custom_json"

    def __init__(self, json_path: Union[str, Path]) -> None:
        self.json_path = Path(json_path).expanduser().resolve()

    def load_targets(self, limit: int = 30) -> List[CatalogTarget]:
        raw = json.loads(self.json_path.read_text(encoding="utf-8"))
        rows: List[Dict[str, Any]] = raw if isinstance(raw, list) else raw.get("items", [])
        targets: List[CatalogTarget] = []
        for idx, item in enumerate(rows[: max(1, int(limit))]):
            if not isinstance(item, dict):
                continue
            tid = str(item.get("target_id") or f"custom:{idx + 1}").strip()
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            targets.append(
                CatalogTarget(
                    target_id=tid,
                    source=self.source_name,
                    platform=str(item.get("platform") or "custom"),
                    title=title,
                    clean_title=str(item.get("clean_title") or title),
                    price=float(item.get("price") or 0.0),
                    original_price=float(item.get("original_price") or 0.0),
                    coupon_amount=float(item.get("coupon_amount") or 0.0),
                    card_highlight=str(item.get("card_highlight") or ""),
                    price_logic=str(item.get("price_logic") or ""),
                    tutorial_text=str(item.get("tutorial_text") or ""),
                    search_keywords=[str(k).strip() for k in (item.get("search_keywords") or [title[:12]]) if str(k).strip()],
                    decision_keywords=[str(k).strip() for k in (item.get("decision_keywords") or []) if str(k).strip()],
                    reliability_score=float(item.get("reliability_score") or 50.0),
                    site_url=str(item.get("site_url") or ""),
                    active=bool(item.get("active", True)),
                )
            )
        return targets
