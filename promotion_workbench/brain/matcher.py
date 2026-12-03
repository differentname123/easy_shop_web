# -*- coding: utf-8 -*-
"""
两步漏斗需求匹配与 AI 客观算价评论生成。
==========================================
1. 机会抽取 (`extract_opportunities_from_detail`):
   从帖子正文 + 评论区/楼中楼中提取机会，优先给评论区问价/求平替楼层高优先级。
2. 廉价初筛 (`prefilter_and_rank_targets`):
   过滤商业带货主帖与零相关帖子，只把真正沾边的 Top-K 标的送进大模型。
3. AI 精判精写 (`generate_objective_draft`):
   宁缺毋滥；生成大白话实付算价分享，并通过 `safety_gate.check_comment_safety` 硬门禁。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from ..bridge import call_llm, parse_llm_json_safe
from ..catalog.base import CatalogTarget
from ..platforms.base import CommentItem, NoteDetail
from ..safety_gate import check_comment_safety

_INTENT_KEYWORDS = (
    "?",
    "？",
    "怎么买",
    "怎么能买",
    "哪里买",
    "哪里能买",
    "在哪买",
    "哪买",
    "哪有卖",
    "怎么领",
    "如何买",
    "多少钱",
    "多少一",
    "好价",
    "划算",
    "便宜",
    "低价",
    "贵",
    "平替",
    "推荐",
    "凑单",
    "领券",
    "买不到",
    "蹲",
    "作业",
    "求",
    "值不值",
    "值得",
)

_TOKEN_SPLIT_RE = re.compile(r"[\s,，。！？、/\\|()（）【】\[\]:：;；\"'~～\-_+]+")


def is_high_intent_comment(content: str) -> bool:
    """判断一条评论是否表达了买前问价、求渠道、嫌贵或求平替的真实需求。"""
    text = str(content or "").strip()
    if len(text) < 3:
        return False
    return any(kw in text for kw in _INTENT_KEYWORDS)


def _summarize_comments(comments: Sequence[CommentItem], limit: int = 12) -> List[Dict[str, Any]]:
    summary: List[Dict[str, Any]] = []
    for c in comments[:limit]:
        summary.append(
            {
                "comment_id": c.comment_id,
                "author": c.author_name,
                "content": c.content[:140],
                "likes": c.like_count,
                "sub_comments": [
                    {
                        "comment_id": s.comment_id,
                        "author": s.author_name,
                        "content": s.content[:120],
                    }
                    for s in c.sub_comments[:3]
                ],
            }
        )
    return summary


def extract_opportunities_from_detail(
    detail: NoteDetail,
    matched_keyword: str = "",
) -> List[Dict[str, Any]]:
    """
    从完整笔记详情（含正文与评论区/楼中楼）中抽取待分析的公域机会列表。
    - 评论区问价/求平替楼层优先级显著高于泛讨论主帖。
    """
    snapshot = _summarize_comments(detail.comments, limit=15)
    opportunities: List[Dict[str, Any]] = []

    def _walk_comments() -> List[CommentItem]:
        flat: List[CommentItem] = []
        for c in detail.comments:
            flat.append(c)
            flat.extend(c.sub_comments)
        return flat

    # 1. 高意向评论楼层机会（主评论 + 楼中楼）
    for c in _walk_comments():
        if not is_high_intent_comment(c.content):
            continue
        prio = 90 + min(20, int(c.like_count or 0))
        if c.parent_comment_id:
            prio += 5  # 追问楼中楼往往购买意向更强
        opportunities.append(
            {
                "opp_id": f"{detail.platform}:comment:{detail.note_id}:{c.comment_id}",
                "platform": detail.platform,
                "opp_type": "comment",
                "note_id": detail.note_id,
                "note_url": detail.note_url,
                "xsec_token": detail.xsec_token,
                "target_comment_id": c.comment_id,
                "target_comment_text": c.content,
                "target_comment_author": c.author_name,
                "note_title": detail.title,
                "note_desc": detail.desc,
                "note_author": detail.author_name,
                "note_tags": list(detail.tags),
                "has_commercial_hint": bool(detail.has_commercial_hint),
                "matched_keyword": matched_keyword,
                "comments_snapshot": snapshot,
                "priority_score": prio,
            }
        )

    # 2. 主帖本身的机会（如贴主自己发帖问“这个价格算好价吗”）
    note_text = f"{detail.title} {detail.desc}".strip()
    if note_text:
        note_prio = 75 if is_high_intent_comment(note_text) else 45
        opportunities.append(
            {
                "opp_id": f"{detail.platform}:note:{detail.note_id}",
                "platform": detail.platform,
                "opp_type": "note",
                "note_id": detail.note_id,
                "note_url": detail.note_url,
                "xsec_token": detail.xsec_token,
                "target_comment_id": "",
                "target_comment_text": "",
                "target_comment_author": "",
                "note_title": detail.title,
                "note_desc": detail.desc,
                "note_author": detail.author_name,
                "note_tags": list(detail.tags),
                "has_commercial_hint": bool(detail.has_commercial_hint),
                "matched_keyword": matched_keyword,
                "comments_snapshot": snapshot,
                "priority_score": note_prio,
            }
        )

    return opportunities


def _coerce_target(item: Union[CatalogTarget, Dict[str, Any]]) -> CatalogTarget:
    if isinstance(item, CatalogTarget):
        return item
    return CatalogTarget(
        target_id=str(item.get("target_id") or ""),
        source=str(item.get("source") or ""),
        platform=str(item.get("platform") or ""),
        title=str(item.get("title") or ""),
        clean_title=str(item.get("clean_title") or item.get("title") or ""),
        price=float(item.get("price") or 0.0),
        original_price=float(item.get("original_price") or 0.0),
        coupon_amount=float(item.get("coupon_amount") or 0.0),
        card_highlight=str(item.get("card_highlight") or ""),
        price_logic=str(item.get("price_logic") or ""),
        tutorial_text=str(item.get("tutorial_text") or ""),
        search_keywords=list(item.get("search_keywords") or []),
        decision_keywords=list(item.get("decision_keywords") or []),
        reliability_score=float(item.get("reliability_score") or 0.0),
        site_url=str(item.get("site_url") or ""),
        active=bool(item.get("active", True)),
    )


def prefilter_and_rank_targets(
    opportunity: Dict[str, Any],
    targets: Sequence[Union[CatalogTarget, Dict[str, Any]]],
    top_k: int = 3,
) -> Tuple[bool, str, List[CatalogTarget]]:
    """
    第一步漏斗（无大模型费用）：过滤商业带货主帖并按词元相关度初筛候选标的。
    """
    opp_type = str(opportunity.get("opp_type") or "note")
    if opp_type == "note" and opportunity.get("has_commercial_hint"):
        return False, "商业/带货主帖跳过（避免与博主利益冲突被删评）", []

    haystack = " ".join(
        [
            str(opportunity.get("note_title") or ""),
            str(opportunity.get("note_desc") or ""),
            str(opportunity.get("target_comment_text") or ""),
            str(opportunity.get("matched_keyword") or ""),
            " ".join(str(t) for t in (opportunity.get("note_tags") or [])),
        ]
    ).lower()

    if not haystack.strip():
        return False, "机会文本为空", []

    scored: List[Tuple[float, CatalogTarget]] = []
    for raw in targets:
        t = _coerce_target(raw)
        if not t.active:
            continue
        score = 0.0
        for kw in t.search_keywords:
            k = str(kw or "").strip().lower()
            if len(k) >= 2 and k in haystack:
                score += 10.0
        for dk in t.decision_keywords:
            k = str(dk or "").strip().lower()
            if len(k) >= 2 and k in haystack:
                score += 4.0
        for tok in _TOKEN_SPLIT_RE.split(t.clean_title.lower()):
            if len(tok) >= 2 and tok in haystack:
                score += 1.5

        if score > 0:
            score += min(5.0, float(t.reliability_score or 0.0) * 0.05)
            scored.append((score, t))

    if not scored:
        return False, "初筛未命中任何相关候选商品（跳过以节省大模型调用）", []

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return True, "初筛命中候选商品", [t for _, t in scored[: max(1, int(top_k))]]


def _build_prompt(opportunity: Dict[str, Any], candidates: List[CatalogTarget]) -> str:
    opp_view = {
        "回复目标类型": "回复某条评论楼层" if opportunity.get("opp_type") == "comment" else "在帖子下发主评论",
        "帖子标题": opportunity.get("note_title") or "",
        "帖子正文": str(opportunity.get("note_desc") or "")[:400],
        "目标评论内容": opportunity.get("target_comment_text") or "",
        "目标评论作者": opportunity.get("target_comment_author") or "",
        "已有评论区参考": (opportunity.get("comments_snapshot") or [])[:6],
    }
    cand_view = [
        {
            "target_id": t.target_id,
            "名称": t.clean_title or t.title,
            "实付价_元": t.price,
            "优惠高亮": t.card_highlight,
            "算价与门槛逻辑": t.price_logic,
            "购买步骤参考": t.tutorial_text[:240],
        }
        for t in candidates
    ]

    return (
        "你是一个热心、务实的普通网购买家，正在小红书评论区回复网友关于价格和买法的讨论。\n"
        "请严格评估「公域帖子/评论需求」与「候选实惠商品清单」是否真正匹配：\n\n"
        "【严格铁律（违反任何一条必须拒绝生成）】\n"
        "1. 宁缺毋滥：如果候选商品和对方要买的东西品类、规格或核心诉求不匹配（或强行硬凑），必须设置 `should_reply: false`。\n"
        "2. 真人买家口吻：像自己刚买过/刚算过价一样客观分享，全年龄段大白话（20岁和50岁长辈都一眼看懂），字数控制在 25~110 字。\n"
        "3. 只讲真账与门槛：只引用下方候选商品里明确写出来的价格、折合单价、凑单或领券条件，绝不编造价格或虚高原价。\n"
        "4. 绝对零引流与零敏感词：严禁出现“私信、私我、主页、公众号、关注我、加群、vx、链接、返现、返利、提现、佣金、闭眼入、全网最低、神车、上车、亓”等任何导流词、合规红线词或营销废话。\n"
        "5. 只输出合法 JSON 对象，不要包含 markdown 代码块以外的多余废话：\n"
        '   {"should_reply": true/false, "target_id": "选中的target_id或空串", "match_score": 0到100整数, "content": "评论正文", "reason": "简短理由"}\n\n'
        f"【当前公域需求上下文】\n{json.dumps(opp_view, ensure_ascii=False, indent=2)}\n\n"
        f"【候选实惠商品清单】\n{json.dumps(cand_view, ensure_ascii=False, indent=2)}\n"
    )


def generate_objective_draft(
    opportunity: Dict[str, Any],
    candidate_targets: Sequence[Union[CatalogTarget, Dict[str, Any]]],
    llm_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    第二步漏斗：调用大模型判定是否值得回复并生成客观算价评论，最后必须通过 SafetyGate 硬门禁。
    """
    candidates = [_coerce_target(t) for t in candidate_targets]
    if not candidates:
        return {
            "should_reply": False,
            "target_id": "",
            "match_score": 0,
            "content": "",
            "reason": "无候选标的",
            "safety_passed": False,
            "safety_violations": ["无候选标的"],
        }

    prompt = _build_prompt(opportunity, candidates)
    invoker = llm_fn or (lambda p: call_llm(p, preset_model_group="medium", timeout=90.0))
    resp = invoker(prompt)
    raw_content = str((resp or {}).get("content") or "").strip()
    if not raw_content:
        err_hist = (resp or {}).get("error_history") or []
        return {
            "should_reply": False,
            "target_id": "",
            "match_score": 0,
            "content": "",
            "reason": f"AI 网关调用未返回内容: {resp.get('status', '')} {err_hist[:2]}",
            "safety_passed": False,
            "safety_violations": ["AI_EMPTY_RESPONSE"],
        }

    try:
        parsed = parse_llm_json_safe(raw_content)
    except Exception as exc:
        return {
            "should_reply": False,
            "target_id": "",
            "match_score": 0,
            "content": "",
            "reason": f"AI 输出 JSON 解析失败: {exc}",
            "safety_passed": False,
            "safety_violations": ["AI_INVALID_JSON"],
        }

    if not isinstance(parsed, dict):
        return {
            "should_reply": False,
            "target_id": "",
            "match_score": 0,
            "content": "",
            "reason": "AI 输出不是 JSON 对象",
            "safety_passed": False,
            "safety_violations": ["AI_NON_DICT_JSON"],
        }

    should_reply = bool(parsed.get("should_reply"))
    target_id = str(parsed.get("target_id") or "").strip()
    content = str(parsed.get("content") or "").strip()
    reason = str(parsed.get("reason") or "").strip()
    try:
        match_score = max(0, min(100, int(parsed.get("match_score") or 0)))
    except Exception:
        match_score = 0

    valid_ids = {t.target_id for t in candidates}
    if not should_reply or not content:
        return {
            "should_reply": False,
            "target_id": target_id if target_id in valid_ids else "",
            "match_score": match_score,
            "content": "",
            "reason": reason or "AI 判定不匹配，主动跳过",
            "safety_passed": False,
            "safety_violations": [],
        }

    if target_id not in valid_ids:
        target_id = candidates[0].target_id

    safety = check_comment_safety(content)
    return {
        "should_reply": bool(safety.passed),
        "target_id": target_id,
        "match_score": match_score,
        "content": content,
        "reason": reason,
        "safety_passed": safety.passed,
        "safety_violations": list(safety.violations),
    }
