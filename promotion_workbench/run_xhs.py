# -*- coding: utf-8 -*-
"""
小红书基础动作直接运行脚本（无任何命令行参数，改顶部配置即可运行）。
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

from promotion_workbench.platforms.xhs import XhsActions

# ==============================================================================
# 配置区（按需直接改这里的值，不用敲命令行）
# ==============================================================================

# 1. 浏览器登录态保存目录（可以随便改成你本机任意路径与名字，例如 r"W:\temp\小红书读号"）
_DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data"
READER_DIR = str(_DEFAULT_DATA_DIR / "xhs_reader")  # 专门用于搜索、看帖、拉评论
POSTER_DIR = str(_DEFAULT_DATA_DIR / "xhs_poster")  # 专门用于发评论（可填同一个目录，建议读写分离）

# 2. 本次要执行的动作：
#    "login"   -> 弹出有头浏览器窗口扫码登录（保存到 LOGIN_DIR）
#    "status"  -> 检查 READER_DIR 当前是否在线、是否被风控
#    "search"  -> 用 KEYWORD 搜索帖子列表（返回含 xsec_token 的直达 URL）
#    "detail"  -> 读取 NOTE_URL 的完整正文 + 评论区（含楼中楼）
#    "comment" -> 向 NOTE_URL 发主评或楼中楼回复（受 DRY_RUN 保护）
#    "verify"  -> 回查评论在公开视角是否可见（防仅自己可见吞评）
ACTION = "status"

# 3. 通用浏览器开关（login 动作始终有头弹出窗口；其余动作可改 False 边看边跑）
HEADLESS = True

# --- login 配置 ---
LOGIN_DIR = READER_DIR  # 想给哪个账号目录扫码就改成谁（如 READER_DIR 或 POSTER_DIR）
LOGIN_TIMEOUT_SEC = 180.0

# --- search 配置 ---
KEYWORD = "湿厕纸 划算"
SEARCH_LIMIT = 10
SEARCH_SORT = "latest"   # "general"（综合） | "latest"（最新） | "hot"（最多点赞）
SEARCH_TYPE = "image"    # "all"（全部） | "image"（图文） | "video"（视频）

# --- detail 配置 ---
NOTE_URL = ""            # 填搜索结果里的完整 note_url（需保留 xsec_token）
FETCH_COMMENTS = True    # True=连评论区和楼中楼一起拉回来
MAX_COMMENTS = 20

# --- comment 配置 ---
COMMENT_TEXT = ""        # 要发送的评论正文
REPLY_TO_COMMENT_ID = "" # 填某条评论的 comment_id 则回复该楼层；留空则发主评论
COMMENT_IMAGES = []      # 暂留扩展；当前 Web 端不支持图评时会自动报错拦截
DRY_RUN = True           # 安全锁：True=只检查账号与输入框不真发；确认要真实发出时改为 False

# --- verify 配置 ---
VERIFY_COMMENT_ID = ""
VERIFY_TEXT = ""
VERIFY_VIEWER_DIR = ""   # 留空则用纯无痕访客会话验存；也可填另一个探针号目录


def _ensure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass


def run_configured_action() -> dict:
    """按顶部配置执行对应小红书动作并返回字典结果。"""
    actions = XhsActions()
    action = str(ACTION or "").strip().lower()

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
        raise ValueError(f"未知的 ACTION={ACTION!r}，可选值为: login / status / search / detail / comment / verify")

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
