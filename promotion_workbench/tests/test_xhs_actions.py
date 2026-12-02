# -*- coding: utf-8 -*-
"""`promotion_workbench` 浏览器会话锁、小红书解析与 Fail-Closed 动作门禁单元测试。"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from typing import Any, Dict

import pytest

from promotion_workbench.browser.session import (
    BrowserLockTimeoutError,
    acquire_profile_lock,
    resolve_profile_dir,
)
from promotion_workbench.cli import build_parser, run_cli
from promotion_workbench.platforms.xhs import (
    XhsActions,
    build_xhs_note_url,
    detect_xhs_risk_or_offline,
    match_verified_comment,
    parse_xhs_comments,
    parse_xhs_count,
    parse_xhs_note_detail,
    parse_xhs_note_url,
    parse_xhs_search_items,
)


def test_url_and_token_roundtrip():
    nid = "65a1b2c3d4e5f60718293a4b"
    token = "AB12cd+ef/gh=="
    built = build_xhs_note_url(nid, xsec_token=token, xsec_source="pc_search")
    parsed_id, parsed_token, parsed_src = parse_xhs_note_url(built)
    assert parsed_id == nid
    assert parsed_token == token
    assert parsed_src == "pc_search"

    # 兼容 discovery/item 路径与纯 ID
    disc_url = f"https://www.xiaohongshu.com/discovery/item/{nid}?xsec_token=XYZ123"
    assert parse_xhs_note_url(disc_url) == (nid, "XYZ123", "")
    assert parse_xhs_note_url(nid) == (nid, "", "")


def test_parse_xhs_count():
    assert parse_xhs_count(120) == 120
    assert parse_xhs_count("532") == 532
    assert parse_xhs_count("1.2万") == 12000
    assert parse_xhs_count("2.5k") == 2500
    assert parse_xhs_count("") == 0
    assert parse_xhs_count(None) == 0


def test_parse_xhs_search_items_filters_non_notes_and_keeps_xsec_token():
    payload: Dict[str, Any] = {
        "code": 0,
        "success": True,
        "data": {
            "has_more": True,
            "items": [
                {"id": "hot_query_1", "model_type": "hot_query"},
                {
                    "id": "65a1b2c3d4e5f60718293a4b",
                    "model_type": "note",
                    "xsec_token": "TOK_ABC_123",
                    "note_card": {
                        "display_title": "维达湿厕纸怎么买划算",
                        "type": "normal",
                        "user": {"user_id": "u1", "nickname": "省钱小王"},
                        "interact_info": {
                            "liked_count": "1.5万",
                            "collected_count": "320",
                            "comment_count": "45",
                        },
                        "cover": {"url_default": "https://img.example.com/1.jpg"},
                        "corner_tag_info": [{"type": "publish_time", "text": "2天前"}],
                    },
                },
                {
                    "id": "65a1b2c3d4e5f60718293a4c",
                    "model_type": "note",
                    "xsec_token": "TOK_VID_999",
                    "note_card": {
                        "display_title": "开箱测评",
                        "type": "video",
                        "user": {"user_id": "u2", "nickname": "阿花"},
                        "interact_info": {"liked_count": "88"},
                        "cover": {"info_list": [{"url": "https://img.example.com/2.jpg"}]},
                    },
                },
            ],
        },
    }
    items = parse_xhs_search_items(payload)
    assert len(items) == 2
    assert items[0].note_type == "image"
    assert items[0].xsec_token == "TOK_ABC_123"
    assert "xsec_token=TOK_ABC_123" in items[0].note_url
    assert items[0].liked_count == 15000
    assert items[0].collected_count == 320
    assert items[0].comment_count == 45
    assert items[0].publish_time_text == "2天前"
    assert items[1].note_type == "video"
    assert items[1].cover_url == "https://img.example.com/2.jpg"


def test_parse_xhs_note_detail_supports_feed_and_initial_state():
    nid = "65a1b2c3d4e5f60718293a4b"
    feed_payload = {
        "data": {
            "items": [
                {
                    "id": nid,
                    "xsec_token": "FEED_TOK",
                    "note_card": {
                        "title": "实测对比",
                        "desc": "算下来每包不到3块 #好物分享",
                        "type": "normal",
                        "user": {"user_id": "u10", "nickname": "实测君"},
                        "image_list": [
                            {"url_default": "https://img.example.com/a.jpg"},
                            {"info_list": [{"image_scene": "WB_DFT", "url": "https://img.example.com/b.jpg"}]},
                        ],
                        "tag_list": [{"name": "好物分享"}, {"name": "湿厕纸"}],
                        "interact_info": {
                            "liked_count": "210",
                            "collected_count": "55",
                            "comment_count": "12",
                            "share_count": "3",
                        },
                        "time": 1733000000000,
                        "ip_location": "四川",
                        "goods_info": {"goods_id": "g1"},
                    },
                }
            ]
        }
    }
    d1 = parse_xhs_note_detail(feed_payload, note_url=build_xhs_note_url(nid, "FEED_TOK"))
    assert d1 is not None
    assert d1.title == "实测对比"
    assert d1.images == ["https://img.example.com/a.jpg", "https://img.example.com/b.jpg"]
    assert d1.tags == ["好物分享", "湿厕纸"]
    assert d1.has_commercial_hint is True
    assert d1.ip_location == "四川"

    state_payload = {
        "note": {
            "noteDetailMap": {
                nid: {
                    "note": {
                        "noteId": nid,
                        "xsecToken": "STATE_TOK",
                        "title": "SSR标题",
                        "desc": "普通买家纯分享",
                        "type": "normal",
                        "user": {"userId": "u20", "nickName": "普通买家"},
                        "imageList": [{"urlDefault": "https://img.example.com/c.jpg"}],
                        "tagList": [{"name": "日常"}],
                        "interactInfo": {"likedCount": "15"},
                        "time": 1733000000001,
                        "ipLocation": "浙江",
                    }
                }
            }
        }
    }
    d2 = parse_xhs_note_detail(state_payload, note_url=build_xhs_note_url(nid, "STATE_TOK"))
    assert d2 is not None
    assert d2.title == "SSR标题"
    assert d2.author_id == "u20"
    assert d2.has_commercial_hint is False
    assert d2.liked_count == 15


def test_parse_xhs_comments_and_match_verified():
    nid = "65a1b2c3d4e5f60718293a4b"
    payload = {
        "data": {
            "has_more": False,
            "comments": [
                {
                    "id": "c_root_1",
                    "note_id": nid,
                    "content": "我也买过，80抽折合两块多一包",
                    "like_count": "9",
                    "create_time": 1733000010000,
                    "ip_location": "广东",
                    "user_info": {"user_id": "u1", "nickname": "路人甲"},
                    "sub_comment_count": 1,
                    "sub_comments": [
                        {
                            "id": "c_sub_1",
                            "note_id": nid,
                            "content": "请问哪家凑单买呀",
                            "like_count": "2",
                            "user_info": {"user_id": "u2", "nickname": "路人乙"},
                            "target_comment": {"id": "c_root_1"},
                        }
                    ],
                }
            ],
        }
    }
    comments = parse_xhs_comments(payload, note_id=nid)
    assert len(comments) == 1
    assert comments[0].like_count == 9
    assert len(comments[0].sub_comments) == 1
    assert comments[0].sub_comments[0].parent_comment_id == "c_root_1"

    assert match_verified_comment(comments, comment_id="c_root_1") is comments[0]
    assert match_verified_comment(comments, comment_id="c_sub_1") is comments[0].sub_comments[0]
    assert match_verified_comment(comments, expected_text="80抽 折合 两块多一包") is comments[0]
    assert match_verified_comment(comments, comment_id="non_existent", expected_text="不存在的话") is None


def test_detect_xhs_risk_or_offline():
    assert detect_xhs_risk_or_offline([], "https://www.xiaohongshu.com/website-login/captcha")[0] == "RISK_CONTROL_BLOCKED"
    assert detect_xhs_risk_or_offline([{"endpoint": "/api/sns/web/v1/feed", "status": 461}], "https://www.xiaohongshu.com/explore")[0] == "RISK_CONTROL_BLOCKED"
    assert detect_xhs_risk_or_offline([{"endpoint": "/api/sns/web/v1/search/notes", "status": 200, "code": 300012, "msg": "安全验证"}], "https://www.xiaohongshu.com/search_result")[0] == "RISK_CONTROL_BLOCKED"
    assert detect_xhs_risk_or_offline([{"endpoint": "/api/sns/web/v2/user/me", "status": 200, "code": 0, "body": {"data": {"guest": True}}}], "https://www.xiaohongshu.com/explore")[0] == "ACCOUNT_OFFLINE"
    assert detect_xhs_risk_or_offline([{"endpoint": "/api/sns/web/v1/feed", "status": 200, "code": -100}], "https://www.xiaohongshu.com/explore")[0] == "ACCOUNT_OFFLINE"
    assert detect_xhs_risk_or_offline([], "https://www.xiaohongshu.com/explore", has_login_modal=True)[0] == "ACCOUNT_OFFLINE"
    assert detect_xhs_risk_or_offline([{"endpoint": "/api/sns/web/v2/user/me", "status": 200, "code": 0, "body": {"data": {"guest": False, "user_id": "u1"}}}], "https://www.xiaohongshu.com/explore") == ("", "")


def test_profile_dir_security_and_locks(tmp_path: Path):
    with pytest.raises(ValueError):
        resolve_profile_dir("xhs", "../escape", profiles_root=tmp_path)
    with pytest.raises(ValueError):
        resolve_profile_dir("xhs/bad", "reader", profiles_root=tmp_path)

    p1 = resolve_profile_dir("xhs", "reader", profiles_root=tmp_path)
    p2 = resolve_profile_dir("xhs", "poster", profiles_root=tmp_path)
    assert p1 != p2
    assert p1.parent.parent == tmp_path.resolve()

    # 不同账号目录并行加锁不互阻
    with acquire_profile_lock(p1, timeout_sec=1.0):
        with acquire_profile_lock(p2, timeout_sec=1.0):
            pass

    # 同一账号目录跨线程串行互斥（持锁超时报错）
    entered = threading.Event()
    release = threading.Event()

    def _holder():
        with acquire_profile_lock(p1, timeout_sec=2.0):
            entered.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=_holder, daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)
    try:
        with pytest.raises(BrowserLockTimeoutError):
            with acquire_profile_lock(p1, timeout_sec=0.3):
                pass
    finally:
        release.set()
        t.join(timeout=2.0)


def test_post_comment_fail_closed_validation(tmp_path: Path):
    actions = XhsActions()
    valid_url = build_xhs_note_url("65a1b2c3d4e5f60718293a4b", "TOK1")

    res_empty = actions.post_comment(valid_url, "   ", dry_run=True)
    assert res_empty.ok is False
    assert res_empty.error_code == "EMPTY_CONTENT"

    res_bad_url = actions.post_comment("https://example.com/not_xhs", "测试", dry_run=True)
    assert res_bad_url.ok is False
    assert res_bad_url.error_code == "INVALID_URL"

    missing_img = str(tmp_path / "missing.png")
    res_img = actions.post_comment(valid_url, "测试", image_paths=[missing_img], dry_run=True)
    assert res_img.ok is False
    assert res_img.error_code == "IMAGE_FILE_NOT_FOUND"


def test_cli_comment_defaults_to_dry_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    parser = build_parser()
    ns = parser.parse_args([
        "comment",
        "--platform", "xhs",
        "--url", "https://www.xiaohongshu.com/explore/65a1b2c3d4e5f60718293a4b?xsec_token=T",
        "--text", "测试文案",
    ])
    assert ns.confirm_send is False

    called: Dict[str, Any] = {}

    def _fake_post_comment(self, **kwargs):
        called.update(kwargs)
        from promotion_workbench.platforms.base import PostCommentResult
        return PostCommentResult(
            ok=True,
            platform="xhs",
            note_url=kwargs["note_url"],
            note_id="65a1b2c3d4e5f60718293a4b",
            content=kwargs["content"],
            dry_run=kwargs["dry_run"],
            message="dry_run ok",
        )

    monkeypatch.setattr(XhsActions, "post_comment", _fake_post_comment)
    rc = run_cli([
        "comment",
        "--platform", "xhs",
        "--url", "https://www.xiaohongshu.com/explore/65a1b2c3d4e5f60718293a4b?xsec_token=T",
        "--text", "测试文案",
    ])
    assert rc == 0
    assert called["dry_run"] is True
    assert called["headless"] is False
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
