# -*- coding: utf-8 -*-
"""
小红书全链路推广 + 观测者早停系统（改顶部配置直接运行）。
====================================================================
用法：直接修改下面「配置区」里的参数，在 IDE 点击运行或执行：
    python promotion_workbench/run_xhs.py
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

# 确保直接运行本文件时能正确导入 promotion_workbench
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from promotion_workbench.catalog.mobile_web import MobileWebCatalogProvider
from promotion_workbench.pipeline import PromotionPipeline
from promotion_workbench.platforms.xhs import XhsActions

# ==============================================================================
# 配置区（按需直接改这里的值，不用敲命令行）
# ==============================================================================

# 1. 浏览器登录态保存目录（可以随便改成你本机任意路径与名字）
_DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data"
READER_DIR = str(_DEFAULT_DATA_DIR / "xhs_pull")  # 专门用于拉取（搜帖、拉详情/评论、独立验存）
POSTER_DIR = str(_DEFAULT_DATA_DIR / "xhs_post")  # 专门用于发评论（建议用独立发评小号）

# 2. 本次要执行的动作：
#    --- 全链路流水线与观测者动作 ---
#    "sync_catalog"  -> 从 mobile_web MongoDB 同步高可靠好价标的到本地队列
#    "scout"         -> 用 READER_DIR 搜最新帖并拉完整评论区（自动抽取提问楼层机会）
#    "analyze"       -> 离线两步漏斗 + AI 客观算价生成 + 硬规则安全门禁
#    "review_drafts" -> 查看当前待审批草稿（含 draft_id、目标楼层、AI 生成正文）
#    "approve_drafts"-> 将 APPROVE_DRAFT_IDS 里的草稿标为批准（approved）
#    "dispatch"      -> 观测者检查 + 安全门禁后执行发评（默认 DRY_RUN=True，安全预检不真发）
#    "observe"       -> 独立视角回查已发评论公开可见性（连续2次暗吞自动硬熔断收手）
#    "health"        -> 查看观测者健康报告（账号风险分/近24h存活率/剩余额度/买家追问/告警）
#    "reset_circuit" -> 人工排查确认无误后，重置 RESET_DIR 对应账号的熔断/冷却状态
#    --- 单点原子调试动作 ---
#    "login" / "status" / "search" / "detail" / "comment" / "verify"
ACTION = "health"

# 3. 通用开关
HEADLESS = True
DRY_RUN = True          # 安全锁：True=只预检不真实发送评论；确认要真发时再改为 False
AUTO_APPROVE = False    # 冷启动建议 False（人工 review_drafts 看过再放行）；跑顺后可改 True

# --- sync_catalog 配置 ---
SYNC_PLATFORM = "all"   # "all" | "tb" | "jd" | "pdd"
SYNC_FILTER_KEYWORD = ""
SYNC_LIMIT = 30

# --- scout / search 配置 ---
SCOUT_KEYWORDS = []     # 留空则自动从已同步好价标的里取核心搜索词；也可填如 ["湿厕纸", "洗脸巾"]
MAX_KEYWORDS = 3
NOTES_PER_KEYWORD = 5
MAX_COMMENTS_PER_NOTE = 20
SEARCH_SORT = "latest"  # "general" | "latest" | "hot"
SEARCH_TYPE = "image"   # "all" | "image" | "video"

# --- analyze / review / approve 配置 ---
ANALYZE_LIMIT = 10
MIN_MATCH_SCORE = 75
REVIEW_STATUS = "pending_review"
APPROVE_DRAFT_IDS = []  # 把 review_drafts 里看中的 draft_id 填进来批准

# --- dispatch / observe / reset_circuit 配置 ---
MAX_POSTS_PER_RUN = 1   # 每次最多发 1 条（配合发 1 验 1 最安全）
VERIFY_MIN_AGE_SEC = 180
VERIFY_MAX_CHECKS = 5
VERIFY_VIEWER_DIR = READER_DIR  # 用拉取号做独立验存（绝不能与 POSTER_DIR 相同）
RESET_DIR = POSTER_DIR
RESET_NOTE = "人工已确认账号正常，恢复运行"

# --- 单点原子调试配置（仅 ACTION 为 login/status/search/detail/comment/verify 时生效） ---
LOGIN_DIR = READER_DIR
LOGIN_TIMEOUT_SEC = 180.0
KEYWORD = "湿厕纸 划算"
SEARCH_LIMIT = 10
NOTE_URL = ""
FETCH_COMMENTS = True
MAX_COMMENTS = 20
COMMENT_TEXT = ""
REPLY_TO_COMMENT_ID = ""
COMMENT_IMAGES = []
VERIFY_COMMENT_ID = ""
VERIFY_TEXT = ""


def _ensure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass


def run_configured_action() -> dict:
    """按顶部配置执行对应动作并返回字典结果。"""
    action = str(ACTION or "").strip().lower()
    pipeline = PromotionPipeline()
    actions = pipeline.actions if isinstance(pipeline.actions, XhsActions) else XhsActions()

    # 全链路流水线与观测者动作
    if action == "sync_catalog":
        provider = MobileWebCatalogProvider(platform=SYNC_PLATFORM, keyword=SYNC_FILTER_KEYWORD)
        return pipeline.sync_catalog(provider, limit=SYNC_LIMIT)
    if action == "scout":
        return pipeline.scout_xhs(
            reader_dir=READER_DIR,
            keywords=SCOUT_KEYWORDS or None,
            max_keywords=MAX_KEYWORDS,
            notes_per_keyword=NOTES_PER_KEYWORD,
            max_comments_per_note=MAX_COMMENTS_PER_NOTE,
            sort=SEARCH_SORT,
            note_type=SEARCH_TYPE,
            headless=HEADLESS,
        )
    if action == "analyze":
        return pipeline.analyze_pending(
            limit=ANALYZE_LIMIT,
            auto_approve=AUTO_APPROVE,
            min_match_score=MIN_MATCH_SCORE,
        )
    if action == "review_drafts":
        drafts = pipeline.list_drafts(status=REVIEW_STATUS, limit=30)
        return {"ok": True, "status": REVIEW_STATUS, "count": len(drafts), "drafts": drafts}
    if action == "approve_drafts":
        cnt = pipeline.approve_drafts(APPROVE_DRAFT_IDS)
        return {"ok": True, "approved_count": cnt, "draft_ids": list(APPROVE_DRAFT_IDS)}
    if action == "dispatch":
        return pipeline.dispatch_approved(
            poster_dir=POSTER_DIR,
            dry_run=DRY_RUN,
            max_posts=MAX_POSTS_PER_RUN,
            headless=HEADLESS,
        )
    if action == "observe":
        return pipeline.observe_and_verify(
            viewer_dir=VERIFY_VIEWER_DIR,
            poster_dir=POSTER_DIR,
            min_age_sec=VERIFY_MIN_AGE_SEC,
            max_checks=VERIFY_MAX_CHECKS,
            max_comments=MAX_COMMENTS,
            headless=HEADLESS,
        )
    if action == "health":
        return {"ok": True, **pipeline.health_report(platform="xhs")}
    if action == "reset_circuit":
        return {"ok": True, "account": pipeline.reset_account_circuit(RESET_DIR, note=RESET_NOTE)}

    # 单点原子调试动作
    if action == "login":
        res = actions.open_for_login(user_data_dir=LOGIN_DIR, timeout_sec=LOGIN_TIMEOUT_SEC)
    elif action == "status":
        res = actions.check_account_status(user_data_dir=READER_DIR, headless=HEADLESS)
    elif action == "search":
        res = actions.search_notes(
            keyword=KEYWORD,
            user_data_dir=READER_DIR,
            limit=SEARCH_LIMIT,
            sort=SEARCH_SORT,
            note_type=SEARCH_TYPE,
            headless=HEADLESS,
        )
    elif action == "detail":
        res = actions.get_note_detail(
            note_url=NOTE_URL,
            user_data_dir=READER_DIR,
            fetch_comments=FETCH_COMMENTS,
            max_comments=MAX_COMMENTS,
            headless=HEADLESS,
        )
    elif action == "comment":
        res = actions.post_comment(
            note_url=NOTE_URL,
            content=COMMENT_TEXT,
            user_data_dir=POSTER_DIR,
            reply_to_comment_id=REPLY_TO_COMMENT_ID,
            image_paths=COMMENT_IMAGES or None,
            dry_run=DRY_RUN,
            headless=HEADLESS,
        )
    elif action == "verify":
        res = actions.verify_comment_visible(
            note_url=NOTE_URL,
            comment_id=VERIFY_COMMENT_ID,
            expected_text=VERIFY_TEXT,
            viewer_user_data_dir=VERIFY_VIEWER_DIR,
            max_comments=MAX_COMMENTS,
            headless=HEADLESS,
        )
    else:
        raise ValueError(f"未知的 ACTION={ACTION!r}")

    return res.to_dict()


def main() -> int:
    _ensure_utf8_stdout()
    result = run_configured_action()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if "ok" in result:
        return 0 if result["ok"] else 1
    return 0 if result.get("online") else 1


if __name__ == "__main__":
    raise SystemExit(main())
