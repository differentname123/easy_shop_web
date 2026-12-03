# -*- coding: utf-8 -*-
"""全链路编排（PromotionPipeline + BrainMatcher + SQLite Repo）单元测试。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from promotion_workbench.brain.matcher import extract_opportunities_from_detail, prefilter_and_rank_targets
from promotion_workbench.catalog.base import CatalogTarget
from promotion_workbench.observer.monitor import HealthObserver, ObserverPolicy
from promotion_workbench.pipeline import PromotionPipeline
from promotion_workbench.platforms.base import (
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
from promotion_workbench.storage.repo import WorkbenchRepo


class _FakeActions(PublicPlatformActions):
    platform_code = "xhs"

    def __init__(self, *, verify_verdicts: List[str] | None = None) -> None:
        self.verify_verdicts = list(verify_verdicts or ["visible"])
        self.post_calls = 0

    def open_for_login(self, user_data_dir, timeout_sec=180.0):
        return AccountStatus(platform="xhs", user_data_dir=str(user_data_dir), online=True)

    def check_account_status(self, user_data_dir, headless=True):
        return AccountStatus(platform="xhs", user_data_dir=str(user_data_dir), online=True)

    def search_notes(self, keyword, user_data_dir, limit=10, sort="general", note_type="all", headless=True):
        return SearchResult(
            ok=True,
            platform="xhs",
            keyword=keyword,
            items=[
                NoteSummary(
                    platform="xhs",
                    note_id="6adb03a0000000002c03a2e7",
                    title="德佑湿厕纸 118 18包 是低价嘛",
                    note_url="https://www.xiaohongshu.com/explore/6adb03a0000000002c03a2e7?xsec_token=T1",
                    xsec_token="T1",
                    note_type="image",
                )
            ],
        )

    def get_note_detail(self, note_url, user_data_dir, fetch_comments=True, max_comments=20, headless=True):
        return DetailResult(
            ok=True,
            platform="xhs",
            note_url=note_url,
            detail=NoteDetail(
                platform="xhs",
                note_id="6adb03a0000000002c03a2e7",
                note_url=note_url,
                xsec_token="T1",
                title="德佑湿厕纸 118 18包 是低价嘛",
                desc="求助",
                note_type="image",
                author_name="猕猴桃",
                comments=[
                    CommentItem(
                        comment_id="c_root_1",
                        note_id="6adb03a0000000002c03a2e7",
                        content="贵 5块左右是好价",
                        like_count=1,
                        sub_comments=[
                            CommentItem(
                                comment_id="c_sub_Ask",
                                note_id="6adb03a0000000002c03a2e7",
                                content="呜呜呜 怎么能买到5元呢 我刷到6.5",
                                parent_comment_id="c_root_1",
                                like_count=0,
                            )
                        ],
                    )
                ],
            ),
        )

    def post_comment(self, note_url, content, user_data_dir, reply_to_comment_id="", image_paths=None, dry_run=False, headless=False):
        self.post_calls += 1
        return PostCommentResult(
            ok=True,
            platform="xhs",
            note_url=note_url,
            note_id="6adb03a0000000002c03a2e7",
            comment_id=f"c_posted_{self.post_calls}",
            content=content,
            reply_to_comment_id=reply_to_comment_id,
            dry_run=dry_run,
        )

    def verify_comment_visible(self, note_url, comment_id="", expected_text="", viewer_user_data_dir="", max_comments=30, headless=True):
        verdict = self.verify_verdicts.pop(0) if self.verify_verdicts else "visible"
        return VerifyCommentResult(
            ok=True,
            platform="xhs",
            note_url=note_url,
            verdict=verdict,  # type: ignore[arg-type]
            like_count=3 if verdict == "visible" else 0,
            replies=[CommentItem(comment_id="c_buyer_follow", note_id="6adb03a0000000002c03a2e7", content="谢谢，按这个凑到了")] if verdict == "visible" else [],
            scanned_comments=10,
        )


def test_extract_prioritizes_comment_question_and_commercial_filter():
    detail = NoteDetail(
        platform="xhs",
        note_id="n1",
        note_url="https://www.xiaohongshu.com/explore/n1",
        title="某博主推广开箱",
        desc="真的超好用",
        has_commercial_hint=True,
        comments=[
            CommentItem(comment_id="c1", note_id="n1", content="请问湿厕纸哪里买划算？", like_count=5),
            CommentItem(comment_id="c2", note_id="n1", content="哈哈哈哈", like_count=10),
        ],
    )
    opps = extract_opportunities_from_detail(detail, matched_keyword="湿厕纸")
    # c2 无购买意图应被忽略；c1 和主帖都会抽出，且 c1 优先级更高
    assert len(opps) == 2
    assert opps[0]["opp_type"] == "comment"
    assert opps[0]["target_comment_id"] == "c1"
    assert opps[0]["priority_score"] > opps[1]["priority_score"]

    target = CatalogTarget(
        target_id="jd:1",
        source="mobile_web",
        platform="jd",
        title="德佑湿厕纸80抽*5包",
        clean_title="德佑湿厕纸80抽5包",
        price=24.9,
        search_keywords=["德佑湿厕纸", "湿厕纸"],
    )
    # 商业带货主帖被跳过，但楼层问价允许回复
    ok_note, _, _ = prefilter_and_rank_targets(opps[1], [target])
    ok_comment, _, ranked = prefilter_and_rank_targets(opps[0], [target])
    assert ok_note is False
    assert ok_comment is True
    assert ranked[0].target_id == "jd:1"


def test_end_to_end_pipeline_with_observer_circuit_breaker(tmp_path: Path):
    repo = WorkbenchRepo(tmp_path / "pipe.db")
    obs = HealthObserver(
        repo,
        ObserverPolicy(
            respect_quiet_hours=False,
            min_post_interval_sec=0,
            max_unverified_backlog=1,
            shadowban_trip_threshold=2,
            alert_log_path=tmp_path / "alerts.log",
        ),
    )
    fake_actions = _FakeActions(verify_verdicts=["not_visible", "not_visible"])
    pipe = PromotionPipeline(repo=repo, observer=obs, actions=fake_actions)

    # 1. 写入测试标的
    repo.upsert_catalog_targets(
        [
            {
                "target_id": "jd:wet_1",
                "source": "test",
                "platform": "jd",
                "title": "德佑湿厕纸80抽10包",
                "clean_title": "德佑湿厕纸80抽10包",
                "price": 49.0,
                "price_logic": "领店铺满减券后实付49元10包，折合4.9元一包",
                "search_keywords": ["德佑湿厕纸", "湿厕纸"],
                "reliability_score": 80,
            }
        ]
    )

    # 2. 拉取搜帖与评论区（应抽到评论区提问楼层 c_sub_Ask 等机会）
    scout_res = pipe.scout_xhs(tmp_path / "reader", keywords=["湿厕纸 划算"])
    assert scout_res["ok"] is True
    assert scout_res["new_opportunities"] >= 2
    assert scout_res["comment_opportunities_seen"] >= 1

    # 3. 两步漏斗分析（模拟 AI 生成合法与不合法两版，先验证合法版本）
    def _fake_llm(prompt: str) -> Dict[str, Any]:
        return {
            "content": json.dumps(
                {
                    "should_reply": True,
                    "target_id": "jd:wet_1",
                    "match_score": 92,
                    "content": "我前两天刚凑单买过这款，领店铺满减券后实付差不多49块10包，折下来4块9一包确实算低价了。",
                    "reason": "精准匹配德佑湿厕纸问价楼层",
                },
                ensure_ascii=False,
            )
        }

    an_res = pipe.analyze_pending(limit=10, auto_approve=True, llm_fn=_fake_llm)
    assert an_res["drafted_approved"] >= 2
    drafts = pipe.list_drafts(status="approved", limit=10)
    assert any(d["reply_to_comment_id"] == "c_sub_Ask" for d in drafts)

    # 4. 禁止自检：viewer 与 poster 同目录必须直接 Fail-Closed 拒绝
    same_check = pipe.observe_and_verify(viewer_dir=tmp_path / "poster", poster_dir=tmp_path / "poster")
    assert same_check["ok"] is False
    assert same_check["error_code"] == "SAME_ACCOUNT_VERIFY_FORBIDDEN"

    # 5. 发第 1 条 -> 触发“未验存积压上限=1”保护拦截第 2 条 -> 验存暗吞第 1 次(caution)
    d1 = pipe.dispatch_approved(tmp_path / "poster", dry_run=False, max_posts=2)
    assert d1["sent_ok"] == 1
    assert d1["early_stopped"] is True
    assert "尚未完成公开可见性验存" in d1["stop_reason"]

    v1 = pipe.observe_and_verify(viewer_dir=tmp_path / "reader", poster_dir=tmp_path / "poster", min_age_sec=0)
    assert v1["not_visible"] == 1
    assert v1["circuit_tripped"] is False

    # 6. 发第 2 条 -> 验存第 2 次暗吞 -> 触发观测者硬熔断收手！
    d2 = pipe.dispatch_approved(tmp_path / "poster", dry_run=False, max_posts=1)
    assert d2["sent_ok"] == 1
    v2 = pipe.observe_and_verify(viewer_dir=tmp_path / "reader", poster_dir=tmp_path / "poster", min_age_sec=0)
    assert v2["not_visible"] == 1
    assert v2["circuit_tripped"] is True

    # 熔断后再次尝试发评（即使新加草稿）也必须被观测者直接拦停
    d3 = pipe.dispatch_approved(tmp_path / "poster", dry_run=False, max_posts=1)
    assert d3["queued_approved"] == 0
    rep = pipe.health_report(platform="xhs")
    assert any(a["health_state"] == "tripped" for a in rep["accounts"])
