# -*- coding: utf-8 -*-
"""
`promotion_workbench` 平台基础动作命令行实测入口。
==================================================
示例：
  python -m promotion_workbench.cli login --platform xhs --account reader
  python -m promotion_workbench.cli status --platform xhs --account reader
  python -m promotion_workbench.cli search --platform xhs --keyword "湿厕纸 划算" --limit 10
  python -m promotion_workbench.cli detail --platform xhs --url "<note_url>" --comments 20
  python -m promotion_workbench.cli comment --platform xhs --url "<note_url>" --text "实付算下来..."
  python -m promotion_workbench.cli verify --platform xhs --url "<note_url>" --comment-id "<cid>"
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Dict, List, Optional, Type

from .platforms.base import PublicPlatformActions
from .platforms.xhs import XhsActions

_PLATFORM_REGISTRY: Dict[str, Type[PublicPlatformActions]] = {
    "xhs": XhsActions,
}


def get_platform_actions(platform: str) -> PublicPlatformActions:
    """按平台代号获取对应动作适配器实例。"""
    key = str(platform or "").strip().lower()
    cls = _PLATFORM_REGISTRY.get(key)
    if cls is None:
        supported = ", ".join(sorted(_PLATFORM_REGISTRY.keys()))
        raise ValueError(f"暂不支持平台 {platform!r}（当前支持: {supported}）")
    return cls()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="promotion_workbench.cli",
        description="公域平台基础原子动作 CLI（登录、巡检、搜索、详情、发评、验存）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. login
    p_login = sub.add_parser("login", help="打开有头浏览器等待人工扫码登录并持久化")
    p_login.add_argument("--platform", default="xhs", choices=sorted(_PLATFORM_REGISTRY.keys()))
    p_login.add_argument("--account", default="reader", help="账号角色目录名，如 reader / poster")
    p_login.add_argument("--timeout", type=float, default=180.0, help="等待登录超时秒数")

    # 2. status
    p_status = sub.add_parser("status", help="检查账号在线与风控状态")
    p_status.add_argument("--platform", default="xhs", choices=sorted(_PLATFORM_REGISTRY.keys()))
    p_status.add_argument("--account", default="reader")
    p_status.add_argument("--headed", action="store_true", help="使用有头模式直观查看页面")

    # 3. search
    p_search = sub.add_parser("search", help="按关键字搜索公域图文/视频内容")
    p_search.add_argument("--platform", default="xhs", choices=sorted(_PLATFORM_REGISTRY.keys()))
    p_search.add_argument("--keyword", required=True, help="搜索关键字")
    p_search.add_argument("--sort", default="general", choices=("general", "latest", "hot"))
    p_search.add_argument("--type", dest="note_type", default="all", choices=("all", "image", "video"))
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--account", default="reader")
    p_search.add_argument("--headed", action="store_true")

    # 4. detail
    p_detail = sub.add_parser("detail", help="读取帖子完整图文详情与评论区")
    p_detail.add_argument("--platform", default="xhs", choices=sorted(_PLATFORM_REGISTRY.keys()))
    p_detail.add_argument("--url", required=True, help="帖子完整 URL（含 xsec_token）或 note_id")
    p_detail.add_argument("--comments", type=int, default=20, help="最大拉取评论条数")
    p_detail.add_argument("--no-comments", action="store_true", help="跳过评论区拉取")
    p_detail.add_argument("--account", default="reader")
    p_detail.add_argument("--headed", action="store_true")

    # 5. comment
    p_comment = sub.add_parser("comment", help="向指定帖子发评（默认 dry_run，传 --confirm-send 才真发）")
    p_comment.add_argument("--platform", default="xhs", choices=sorted(_PLATFORM_REGISTRY.keys()))
    p_comment.add_argument("--url", required=True, help="目标帖子完整 URL（含 xsec_token）")
    p_comment.add_argument("--text", required=True, help="评论正文")
    p_comment.add_argument("--reply-to", default="", help="回复指定父评论 ID（楼中楼）")
    p_comment.add_argument("--image", dest="images", action="append", default=[], help="附带图片路径（可重复）")
    p_comment.add_argument("--account", default="poster", help="发评专用账号角色目录名")
    p_comment.add_argument("--confirm-send", action="store_true", help="显式确认真实发送；不传则仅做 dry_run 预检")
    p_comment.add_argument("--headless", action="store_true", help="强制无头运行（默认有头观察）")

    # 6. verify
    p_verify = sub.add_parser("verify", help="无痕或独立探针号回查评论公开可见性及互动信号")
    p_verify.add_argument("--platform", default="xhs", choices=sorted(_PLATFORM_REGISTRY.keys()))
    p_verify.add_argument("--url", required=True, help="目标帖子完整 URL（含 xsec_token）")
    p_verify.add_argument("--comment-id", default="", help="目标评论 ID")
    p_verify.add_argument("--text", default="", help="预期评论文本片段")
    p_verify.add_argument("--viewer-account", default="", help="探针账号角色名；留空则使用纯无痕会话")
    p_verify.add_argument("--max-comments", type=int, default=30)
    p_verify.add_argument("--headed", action="store_true")

    return parser


def _ensure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass


def run_cli(argv: Optional[List[str]] = None) -> int:
    _ensure_utf8_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    actions = get_platform_actions(args.platform)

    if args.command == "login":
        res = actions.open_for_login(account_role=args.account, timeout_sec=args.timeout)
        ok = res.online
    elif args.command == "status":
        res = actions.check_account_status(account_role=args.account, headless=not args.headed)
        ok = res.online
    elif args.command == "search":
        res = actions.search_notes(
            keyword=args.keyword,
            limit=args.limit,
            sort=args.sort,
            note_type=args.note_type,
            account_role=args.account,
            headless=not args.headed,
        )
        ok = res.ok
    elif args.command == "detail":
        res = actions.get_note_detail(
            note_url=args.url,
            fetch_comments=not args.no_comments,
            max_comments=args.comments,
            account_role=args.account,
            headless=not args.headed,
        )
        ok = res.ok
    elif args.command == "comment":
        res = actions.post_comment(
            note_url=args.url,
            content=args.text,
            reply_to_comment_id=args.reply_to,
            image_paths=args.images or None,
            dry_run=not args.confirm_send,
            account_role=args.account,
            headless=bool(args.headless),
        )
        ok = res.ok
    elif args.command == "verify":
        res = actions.verify_comment_visible(
            note_url=args.url,
            comment_id=args.comment_id,
            expected_text=args.text,
            viewer_account_role=args.viewer_account,
            max_comments=args.max_comments,
            headless=not args.headed,
        )
        ok = res.ok
    else:
        parser.error(f"未知子命令: {args.command}")
        return 2

    print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(run_cli())
