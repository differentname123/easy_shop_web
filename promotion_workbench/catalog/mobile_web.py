# -*- coding: utf-8 -*-
"""首个候选标的供给插件：只读接入 `mobile_web` 的 MongoDB 严选好价商品库。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ..bridge import build_site_detail_url, open_mobile_web_mongo
from .base import CatalogProvider, CatalogTarget

_BRACKET_RE = re.compile(r"【[^】]*】|\[[^\]]*\]|\([^)]*\)")


def _extract_keywords_from_doc(doc: Dict[str, Any], clean_title: str) -> tuple[List[str], List[str]]:
    deal_info = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
    fmt = deal_info.get("format_info") if isinstance(deal_info.get("format_info"), dict) else {}

    search_kws: List[str] = []
    for ent in fmt.get("core_entities") or []:
        if isinstance(ent, dict) and ent.get("name"):
            name = str(ent["name"]).strip()
            if name and len(name) >= 2 and name not in search_kws:
                search_kws.append(name)

    decision_kws: List[str] = []
    for dk in fmt.get("decision_keywords") or []:
        if isinstance(dk, dict) and dk.get("attribute_value"):
            val = str(dk["attribute_value"]).strip()
            if val and val not in decision_kws:
                decision_kws.append(val)

    brand = str(doc.get("brand") or "").strip()
    if brand and len(brand) >= 2 and brand not in decision_kws:
        decision_kws.insert(0, brand)

    if not search_kws and clean_title:
        stripped = _BRACKET_RE.sub(" ", clean_title).strip()
        parts = [p for p in re.split(r"[\s,/|]+", stripped) if len(p) >= 2]
        if parts:
            search_kws.append("".join(parts[:2])[:18])

    return search_kws[:5], decision_kws[:8]


class MobileWebCatalogProvider(CatalogProvider):
    """从 `mobile_web` MongoDB `products` 集合只读拉取高可靠好价标的。"""

    source_name = "mobile_web"

    def __init__(
        self,
        *,
        platform: str = "all",
        keyword: str = "",
        min_reliability_score: float = 10.0,
    ) -> None:
        self.platform = str(platform or "all").strip().lower()
        self.keyword = str(keyword or "").strip()
        self.min_reliability_score = float(min_reliability_score)

    def load_targets(self, limit: int = 30) -> List[CatalogTarget]:
        max_limit = max(1, min(200, int(limit or 30)))
        db, close_fn = open_mobile_web_mongo()
        try:
            query: Dict[str, Any] = {
                "is_off_promotion": {"$ne": True},
                "$nor": [{"user_stats.unbuyable": {"$gt": 0}}],
                "deal_info.is_deal_tip": True,
                "deal_info.format_status": "success",
                "$or": [
                    {"deal_info.price_is_reliable": True},
                    {"deal_info.reliability_score": {"$gte": max(20.0, self.min_reliability_score)}},
                ],
            }
            if self.platform != "all":
                query["platform"] = "taobao" if self.platform == "tb" else self.platform
            if self.keyword:
                rx = {"$regex": re.escape(self.keyword), "$options": "i"}
                query["$and"] = [
                    {"$or": [{"name": rx}, {"deal_info.clean_title": rx}, {"deal_info.raw_tip_title": rx}]}
                ]

            projection = {
                "_id": 0,
                "platform": 1,
                "product_id": 1,
                "goods_sign": 1,
                "name": 1,
                "brand": 1,
                "price": 1,
                "original_price": 1,
                "coupon_amount": 1,
                "deal_info": 1,
            }
            cursor = (
                db["products"]
                .find(query, projection)
                .sort([("deal_info.reliability_score", -1), ("updated_at", -1)])
                .limit(max_limit)
            )
            targets: List[CatalogTarget] = []
            for doc in cursor:
                plat = str(doc.get("platform") or "").strip()
                pid = str(doc.get("product_id") or "").strip()
                if not plat or not pid:
                    continue
                di = doc.get("deal_info") if isinstance(doc.get("deal_info"), dict) else {}
                raw_title = str(doc.get("name") or "").strip()
                clean_title = str(di.get("clean_title") or di.get("format_clean_title") or raw_title).strip()
                deal_price = float(di.get("deal_price") or doc.get("price") or 0.0)
                if deal_price <= 0:
                    continue
                search_kws, decision_kws = _extract_keywords_from_doc(doc, clean_title)
                if not search_kws:
                    continue

                targets.append(
                    CatalogTarget(
                        target_id=f"{plat}:{pid}",
                        source=self.source_name,
                        platform=plat,
                        title=raw_title or clean_title,
                        clean_title=clean_title,
                        price=round(deal_price, 2),
                        original_price=round(float(doc.get("original_price") or 0.0), 2),
                        coupon_amount=round(float(doc.get("coupon_amount") or 0.0), 2),
                        card_highlight=str(di.get("card_highlight") or f"到手{deal_price:g}元"),
                        price_logic=str(di.get("price_logic") or "").strip(),
                        tutorial_text=str(di.get("tutorial_text") or "").strip(),
                        search_keywords=search_kws,
                        decision_keywords=decision_kws,
                        reliability_score=float(di.get("reliability_score") or 0.0),
                        site_url=build_site_detail_url(plat, pid, str(doc.get("goods_sign") or "")),
                        active=True,
                    )
                )
            return targets
        finally:
            close_fn()
