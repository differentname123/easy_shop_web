# -*- coding: utf-8 -*-
"""佩奇拼团 HTTP 发布插件 (`scripts.group_help_peiqi_publisher`) 离线单元测试。"""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Tuple

from PIL import Image
import pytest
import requests

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "group_help_peiqi_publisher.py"
_SPEC = importlib.util.spec_from_file_location("group_help_peiqi_publisher", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["group_help_peiqi_publisher"] = mod
_SPEC.loader.exec_module(mod)


def _make_poster_png(path: Path) -> Path:
    img = Image.new("RGB", (1400, 2000), color=(240, 80, 70))
    img.save(path, format="PNG")
    return path


class _Resp:
    def __init__(self, code: int, payload: Dict[str, Any]) -> None:
        self.status_code = code
        self.ok = 200 <= code < 300
        self._payload = payload

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> Dict[str, Any]:
        return self._payload


def test_validate_pdd_link_and_image_compression(tmp_path: Path) -> None:
    import io

    assert mod.validate_pdd_link("https://file-link.pinduoduo.com/eBOhXsQPVn") is True
    assert mod.validate_pdd_link("https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3524290109593540042") is True
    assert mod.validate_pdd_link("#小程序://拼多多/abc") is True
    assert mod.validate_pdd_link("https://evil.example.com/phish") is False
    assert mod.extract_group_order_id("https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3524290109593540042") == "3524290109593540042"

    png = _make_poster_png(tmp_path / "big.png")
    data_url = mod.compress_image_to_data_url(png)
    assert data_url.startswith("data:image/jpeg;base64,")
    assert len(data_url) < 600_000

    # 支持直接传内存图片字节流
    buf = io.BytesIO()
    Image.new("RGB", (800, 800), color=(30, 140, 220)).save(buf, format="PNG")
    bytes_url = mod.compress_image_to_data_url(buf.getvalue())
    assert bytes_url.startswith("data:image/jpeg;base64,")
    with pytest.raises(ValueError):
        mod.compress_image_to_data_url(b"")

    assert mod._infer_category("维达抽纸20包") == "paper"
    assert mod._infer_category("蒙牛纯牛奶250ml*24盒") == "milk"
    assert mod._infer_category("正宗贝贝南瓜5斤") == "fresh"
    assert mod._infer_category("满小饱肥汁米线5袋") == "snack"
    assert mod._infer_category("") == ""


def test_publish_to_peiqi_success_with_ocr_autofill_and_session_reuse(tmp_path: Path) -> None:
    poster = _make_poster_png(tmp_path / "poster.png")
    sess_file = tmp_path / "session.json"
    calls: List[Tuple[str, Dict[str, Any], Dict[str, str]]] = []

    class _FakeSess:
        def post(self, url: str, *, json: Dict[str, Any], headers: Dict[str, str], timeout: int) -> _Resp:
            calls.append((url, dict(json), dict(headers)))
            if url.endswith("/api/web/session"):
                return _Resp(200, {"success": True, "data": {"token": "tok_abc123", "userNo": "W999TEST01"}})
            if url.endswith("/api/mobile/upload"):
                return _Resp(200, {"success": True, "data": {"url": "/api/uploads/pt-1.jpg", "key": "k1"}})
            if url.endswith("/api/group-buy/ocr"):
                return _Resp(200, {"success": True, "data": {"fields": {"productName": "维达抽纸20包", "price": "14.2", "groupSize": 3, "memberCount": 2, "category": "纸品洗护"}}})
            if url.endswith("/api/mobile/teams/create"):
                return _Resp(200, {"success": True, "data": {"team": {"id": "pt-1796800000-aa11"}}})
            raise AssertionError(url)

    link = "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3524290109593540042"
    res = mod.publish_to_peiqi(poster, link, session_file=sess_file, session=_FakeSess())  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["status"] == "published"
    assert res["team_id"] == "pt-1796800000-aa11"
    assert res["user_no"] == "W999TEST01"
    assert sess_file.is_file()
    assert json.loads(sess_file.read_text(encoding="utf-8"))["token"] == "tok_abc123"

    create_call = [c for c in calls if c[0].endswith("/api/mobile/teams/create")][0]
    assert create_call[2]["x-web-token"] == "tok_abc123"
    assert create_call[1]["productName"] == "维达抽纸20包"
    assert create_call[1]["price"] == 14.2
    assert create_call[1]["category"] == "paper"
    assert create_call[1]["groupOrderId"] == "3524290109593540042"

    # 第二次调用传字节流并带全字段：复用缓存 token 且跳过多余 OCR 请求
    calls.clear()
    res2 = mod.publish_to_peiqi(
        poster.read_bytes(),
        link,
        product_name="已有商品名",
        price=9.9,
        group_size=3,
        category="milk",
        session_file=sess_file,
        session=_FakeSess(),  # type: ignore[arg-type]
    )
    assert res2["ok"] is True
    assert calls[0][1]["token"] == "tok_abc123"
    assert not any(c[0].endswith("/api/group-buy/ocr") for c in calls)


def test_publish_to_peiqi_classifies_duplicate_limit_banned_invalid_and_network_errors(tmp_path: Path) -> None:
    poster = _make_poster_png(tmp_path / "p.png")
    link = "https://file-link.pinduoduo.com/eBOhXsQPVn"

    def _run_case(create_resp: _Resp, upload_resp: _Resp | None = None) -> Dict[str, Any]:
        class _ErrSess:
            def post(self, url: str, **_kw: Any) -> _Resp:
                if url.endswith("/api/web/session"):
                    return _Resp(200, {"success": True, "data": {"token": "t1", "userNo": "W1"}})
                if url.endswith("/api/mobile/upload"):
                    return upload_resp or _Resp(200, {"success": True, "data": {"url": "/api/uploads/u.jpg", "key": "k"}})
                if url.endswith("/api/group-buy/ocr"):
                    return _Resp(200, {"success": True, "data": {"fields": {}}})
                return create_resp

        return mod.publish_to_peiqi(poster, link, product_name="测试品", price=9.9, group_size=3, category="milk", session_file=None, session=_ErrSess())  # type: ignore[arg-type]

    assert _run_case(_Resp(400, {"success": False, "duplicate": True, "code": "DUPLICATE", "message": "请勿重复发布拼团"}))["status"] == "duplicate"
    assert _run_case(_Resp(429, {"success": False, "message": "今日发布已达上限（每日最多5条）"}))["status"] == "limit_reached"
    assert _run_case(_Resp(403, {"success": False, "message": "账号已被举报封禁，暂时无法发布"}))["status"] == "banned_or_restricted"
    assert _run_case(_Resp(400, {"success": False, "message": "商品不对，请重新发布"}))["status"] == "invalid_link"
    assert _run_case(_Resp(200, {}), upload_resp=_Resp(500, {"success": False, "message": "server busy"}))["status"] == "upload_failed"

    class _ConnErrSess:
        def post(self, *_a: Any, **_kw: Any) -> _Resp:
            raise requests.ConnectionError("dns failed")

    assert mod.publish_to_peiqi(poster, link, session_file=None, session=_ConnErrSess())["status"] == "network_error"  # type: ignore[arg-type]


def test_run_batch_publish_filters_publishes_dedups_and_handles_limits(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    pdd_dir = tmp_path / "pdd"
    rt_dir = tmp_path / "peiqi_rt"
    (pdd_dir / "records").mkdir(parents=True)

    # 1. 有官方主图 hd_thumb_url + 直跳链接（本地 record 里带短链）-> 应发布
    (pdd_dir / "records" / "tok_OK1.json").write_text(json.dumps({
        "ok": True,
        "status": "active",
        "pdd_group_order_id": "3525000000000000001",
        "hd_thumb_url": "https://img.pddpic.com/goods/ok1.jpg",
        "share_text": "1:/⇥OK1⇤\nhttps://file-link.pinduoduo.com/shortOK1",
        "goods_name": "贝贝南瓜5斤",
        "group_price": 4.72,
        "total_people": 3,
        "remain_people": 2,
    }), encoding="utf-8")

    # 2. 无本地主图，但云端自带用户上传原版海报 + 数字团号 -> 回退云端 poster_url 发布
    # 3. 既无主图也无云端海报 -> 跳过等待
    (pdd_dir / "records" / "tok_NOIMG.json").write_text(json.dumps({
        "ok": True, "status": "active", "pdd_group_order_id": "3525000000000000003",
    }), encoding="utf-8")

    # 4. 已在 state.json 标记发过 -> 跳过
    rt_dir.mkdir(parents=True)
    (rt_dir / "state.json").write_text(json.dumps({
        "updated_at": int(now_ts),
        "items": {"tok_DONE": {"status": "published", "at": int(now_ts)}},
    }), encoding="utf-8")

    cloud_items = [
        {"group_order_id": "tok_OK1", "is_local_user": True, "group_status": "active", "remain_people": 2, "remaining_seconds": 3600},
        {"group_order_id": "3525000000000000002", "is_local_user": True, "has_poster": True, "poster_url": "/api/group_help/poster/3525000000000000002", "group_status": "active", "goods_name": "云南蓝莓", "group_price": 19.9, "total_people": 4, "remain_people": 1, "remaining_seconds": 3600},
        {"group_order_id": "tok_NOIMG", "is_local_user": True, "group_status": "active", "remain_people": 1, "remaining_seconds": 3600},
        {"group_order_id": "tok_DONE", "is_local_user": True, "has_poster": True, "group_status": "active", "remain_people": 1, "remaining_seconds": 3600},
        {"group_order_id": "tok_EXT", "is_local_user": False, "source": "acdog", "group_status": "active", "remain_people": 1, "remaining_seconds": 3600},
    ]

    class _ListSess:
        def get(self, *_a: Any, **_kw: Any) -> _Resp:
            return _Resp(200, {"status": "success", "data": {"items": cloud_items, "total": len(cloud_items)}})

    pub_calls: List[Tuple[bytes, str, str]] = []
    fetched_urls: List[str] = []

    def _fake_fetch(url: str) -> bytes:
        fetched_urls.append(url)
        return b"\x89PNG\r\n\x1a\n" + b"0" * 120

    def _fake_pub(image_bytes: bytes, join_url: str, **kw: Any) -> Dict[str, Any]:
        pub_calls.append((image_bytes, join_url, str(kw.get("category") or "")))
        if "shortOK1" in join_url:
            return {"ok": True, "status": "published", "team_id": "pt-ok-1"}
        return {"ok": False, "status": "limit_reached", "message": "今日已达上限"}

    # dry-run: 识别出 2 条可发但 0 次实发且不下载图片
    dry = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        dry_run=True,
        session=_ListSess(),  # type: ignore[arg-type]
        publish_fn=_fake_pub,
        image_fetcher=_fake_fetch,
        now_ts=now_ts,
    )
    assert dry["online_local"] == 4
    assert dry["skipped_done"] == 1
    assert dry["skipped_unready"] == 1
    assert dry["actionable"] == 2
    assert dry["items"][0]["image_url"] == "https://img.pddpic.com/goods/ok1.jpg"
    assert dry["items"][1]["image_url"] == "https://www.shop.easyeverything.cn/api/group_help/poster/3525000000000000002"
    assert fetched_urls == []
    assert pub_calls == []

    # 正式批量：第 1 条成功入 state.json，第 2 条遇限频干净中止并返回软跳过退出码 3
    res = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        dry_run=False,
        session=_ListSess(),  # type: ignore[arg-type]
        publish_fn=_fake_pub,
        image_fetcher=_fake_fetch,
        now_ts=now_ts,
    )
    assert res["published"] == 1
    assert res["exit_code"] == 3
    assert fetched_urls == [
        "https://img.pddpic.com/goods/ok1.jpg",
        "https://www.shop.easyeverything.cn/api/group_help/poster/3525000000000000002",
    ]
    assert pub_calls[0][1] == "https://file-link.pinduoduo.com/shortOK1"
    assert pub_calls[0][2] == "fresh"
    saved_state = json.loads((rt_dir / "state.json").read_text(encoding="utf-8"))["items"]
    assert saved_state["tok_OK1"]["status"] == "published"
    assert "3525000000000000002" not in saved_state

    # 主图瞬时下载失败 -> failed 计数但不写死终态，下一轮可继续重试
    fail_res = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        dry_run=False,
        session=_ListSess(),  # type: ignore[arg-type]
        publish_fn=_fake_pub,
        image_fetcher=lambda _u: b"",
        now_ts=now_ts,
    )
    assert fail_res["failed"] == 1
    assert fail_res["items"][0]["status"] == "image_download_failed"
    saved_after_fail = json.loads((rt_dir / "state.json").read_text(encoding="utf-8"))["items"]
    assert "3525000000000000002" not in saved_after_fail


def test_fetch_online_local_groups_uses_active_filter_and_stops_at_external_prefix(tmp_path: Path) -> None:
    calls: List[Dict[str, Any]] = []
    page1 = [
        {"group_order_id": "3525000000000000001", "is_local_user": True, "source": "user_text", "group_status": "active", "remain_people": 1, "remaining_seconds": 3600}
    ] + [
        {"group_order_id": f"ext_{i}", "is_local_user": False, "source": "peiqi", "group_status": "active", "remain_people": 1, "remaining_seconds": 3600}
        for i in range(49)
    ]

    class _PagedSess:
        def get(self, _url: str, *, params: Dict[str, Any], **_kw: Any) -> _Resp:
            calls.append(dict(params))
            assert params["filter_mode"] == "active"
            return _Resp(200, {"status": "success", "data": {"items": page1, "total": 500}})

    items = mod.fetch_online_local_groups("https://www.shop.easyeverything.cn", _PagedSess())  # type: ignore[arg-type]
    assert len(items) == 1
    assert len(calls) == 1  # 第 1 页末尾已进外部团区，绝不再拉第 2~10 页


def test_ensure_session_pool_migrates_legacy_and_deduplicates(tmp_path: Path) -> None:
    rt_dir = tmp_path / "peiqi_rt"
    rt_dir.mkdir(parents=True)
    legacy_file = rt_dir / "session.json"
    sessions_file = rt_dir / "sessions.json"
    legacy_file.write_text(json.dumps({"token": "tok_0", "userNo": "WEB000"}), encoding="utf-8")

    issued = iter([
        {"token": "tok_1", "userNo": "WEB001"},
        {"token": "tok_2", "userNo": "WEB002"},
        {"token": "tok_3", "userNo": "WEB003"},
        {"token": "tok_4", "userNo": "WEB004"},
    ])
    clear_calls = {"n": 0}

    class _Cookies:
        def clear(self) -> None:
            clear_calls["n"] += 1

    class _PoolSess:
        def __init__(self) -> None:
            self.cookies = _Cookies()

        def post(self, url: str, *, json: Dict[str, Any], **_kw: Any) -> _Resp:
            assert url.endswith("/api/web/session")
            assert json["token"] == ""
            return _Resp(200, {"success": True, "data": next(issued)})

    accounts, next_idx = mod.ensure_session_pool(
        _PoolSess(),  # type: ignore[arg-type]
        "https://zz.peiqixianbao.cn",
        sessions_file,
        pool_size=5,
        legacy_session_file=legacy_file,
    )
    assert next_idx == 0
    assert clear_calls["n"] == 4
    assert [a["userNo"] for a in accounts] == ["WEB000", "WEB001", "WEB002", "WEB003", "WEB004"]
    persisted = json.loads(sessions_file.read_text(encoding="utf-8"))
    assert len(persisted["accounts"]) == 5

    # 服务端返回重复 token 时立即中止补齐，绝不死循环
    rt_dup = tmp_path / "peiqi_dup"
    rt_dup.mkdir(parents=True)
    dup_sessions = rt_dup / "sessions.json"

    class _DupSess:
        def __init__(self) -> None:
            self.cookies = _Cookies()

        def post(self, *_a: Any, **_kw: Any) -> _Resp:
            return _Resp(200, {"success": True, "data": {"token": "tok_same", "userNo": "WEBSAME"}})

    dup_accs, _ = mod.ensure_session_pool(_DupSess(), "https://zz.peiqixianbao.cn", dup_sessions, pool_size=5)  # type: ignore[arg-type]
    assert len(dup_accs) == 1
    assert dup_accs[0]["userNo"] == "WEBSAME"


def test_run_batch_publish_round_robin_failover_and_all_saturated(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    pdd_dir = tmp_path / "pdd"
    rt_dir = tmp_path / "peiqi_rt"
    (pdd_dir / "records").mkdir(parents=True)
    rt_dir.mkdir(parents=True)

    for idx in (1, 2):
        (pdd_dir / "records" / f"tok_G{idx}.json").write_text(json.dumps({
            "ok": True,
            "status": "active",
            "pdd_group_order_id": f"352500000000000000{idx}",
            "hd_thumb_url": f"https://img.pddpic.com/goods/g{idx}.jpg",
            "share_text": f"1:/⇥G{idx}⇤\nhttps://file-link.pinduoduo.com/shortG{idx}",
            "goods_name": f"测试商品{idx}",
            "group_price": 9.9,
            "total_people": 3,
            "remain_people": 2,
        }), encoding="utf-8")

    (rt_dir / "sessions.json").write_text(json.dumps({
        "updated_at": int(now_ts),
        "next_index": 0,
        "accounts": [
            {"token": f"tok_{i}", "userNo": f"WEB00{i}"}
            for i in range(5)
        ],
    }), encoding="utf-8")

    cloud_items = [
        {"group_order_id": "tok_G1", "is_local_user": True, "group_status": "active", "remain_people": 2, "remaining_seconds": 3600},
        {"group_order_id": "tok_G2", "is_local_user": True, "group_status": "active", "remain_people": 2, "remaining_seconds": 3600},
    ]

    class _ListSess:
        def get(self, *_a: Any, **_kw: Any) -> _Resp:
            return _Resp(200, {"status": "success", "data": {"items": cloud_items, "total": 2}})

    attempts: List[Tuple[str, str]] = []

    def _fake_pub(_img: bytes, link: str, **kw: Any) -> Dict[str, Any]:
        uno = str(kw.get("user_no") or "")
        attempts.append((link, uno))
        # WEB000 已满额，自动故障转移到 WEB001；下一条轮询从 WEB002 开始
        if uno == "WEB000":
            return {"ok": False, "status": "limit_reached", "user_no": uno, "message": "单账号最多同时保留 5 个队伍"}
        return {"ok": True, "status": "published", "team_id": f"pt-{uno}", "user_no": uno}

    res = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        session=_ListSess(),  # type: ignore[arg-type]
        publish_fn=_fake_pub,
        image_fetcher=lambda _u: b"\x89PNG\r\n\x1a\n" + b"0" * 120,
        now_ts=now_ts,
    )
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert res["published"] == 2
    assert res["used_accounts"] == ["WEB001", "WEB002"]
    assert attempts == [
        ("https://file-link.pinduoduo.com/shortG1", "WEB000"),
        ("https://file-link.pinduoduo.com/shortG1", "WEB001"),
        ("https://file-link.pinduoduo.com/shortG2", "WEB002"),
    ]
    pool_after = json.loads((rt_dir / "sessions.json").read_text(encoding="utf-8"))
    assert pool_after["next_index"] == 3
    saved_state = json.loads((rt_dir / "state.json").read_text(encoding="utf-8"))["items"]
    assert saved_state["tok_G1"]["user_no"] == "WEB001"
    assert saved_state["tok_G2"]["user_no"] == "WEB002"

    # 当 5 个账号全部满额时返回 exit_code=3 及汇总原因
    (pdd_dir / "records" / "tok_G3.json").write_text(json.dumps({
        "ok": True, "status": "active", "pdd_group_order_id": "3525000000000000003",
        "hd_thumb_url": "https://img.pddpic.com/goods/g3.jpg",
        "share_text": "1:/⇥G3⇤\nhttps://file-link.pinduoduo.com/shortG3",
        "goods_name": "测试商品3", "group_price": 9.9, "total_people": 3, "remain_people": 2,
    }), encoding="utf-8")
    cloud_items.append({"group_order_id": "tok_G3", "is_local_user": True, "group_status": "active", "remain_people": 2, "remaining_seconds": 3600})

    res_full = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        session=_ListSess(),  # type: ignore[arg-type]
        publish_fn=lambda *_a, **_kw: {"ok": False, "status": "limit_reached", "message": "单账号最多同时保留 5 个队伍"},
        image_fetcher=lambda _u: b"\x89PNG\r\n\x1a\n" + b"0" * 120,
        now_ts=now_ts,
    )
    assert res_full["exit_code"] == 3
    assert "账号池(5个)均已满额" in res_full["stopped_reason"]


def test_run_batch_publish_reclaims_stale_teams_skips_saturated_upload_and_idle_zero_requests(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    pdd_dir = tmp_path / "pdd"
    rt_dir = tmp_path / "peiqi_rt"
    (pdd_dir / "records").mkdir(parents=True)
    rt_dir.mkdir(parents=True)

    # 1. 新待发商品
    (pdd_dir / "records" / "tok_NEW1.json").write_text(json.dumps({
        "ok": True, "status": "active", "pdd_group_order_id": "3525000000000000010",
        "hd_thumb_url": "https://img.pddpic.com/goods/new1.jpg",
        "share_text": "1:/⇥NEW1⇤\nhttps://file-link.pinduoduo.com/shortNEW1",
        "goods_name": "乐事薯片5袋", "group_price": 12.5, "total_people": 3, "remain_people": 2,
    }), encoding="utf-8")

    # 2. 历史状态：
    # - tok_FULL1: 我们发过但已不在云端活跃列表 -> 必须下架
    # - tok_ACT1: 我们发过且仍在云端活跃列表 -> 绝不能下架
    # - pt-unknown: 佩奇账号名下非我们 state.json 记录的团队 -> Fail-Closed 绝不能下架
    (rt_dir / "state.json").write_text(json.dumps({
        "updated_at": int(now_ts - 600),
        "items": {
            "tok_FULL1": {"status": "published", "team_id": "pt-full-1", "user_no": "WEB000", "at": int(now_ts - 600)},
            "tok_ACT1": {"status": "published", "team_id": "pt-act-1", "user_no": "WEB000", "at": int(now_ts - 600)},
        },
    }), encoding="utf-8")
    (rt_dir / "sessions.json").write_text(json.dumps({
        "updated_at": int(now_ts),
        "next_index": 0,
        "accounts": [
            {"token": "tok_0", "userNo": "WEB000"},
            {"token": "tok_1", "userNo": "WEB001"},
        ],
    }), encoding="utf-8")

    cloud_items = [
        {"group_order_id": "tok_ACT1", "is_local_user": True, "group_status": "active", "remain_people": 2, "remaining_seconds": 3600},
        {"group_order_id": "tok_NEW1", "is_local_user": True, "group_status": "active", "remain_people": 2, "remaining_seconds": 3600},
    ]

    takedowns: List[Tuple[str, str]] = []
    uploads: List[str] = []
    creates: List[str] = []
    peiqi_calls: List[str] = []

    class _FullHttpSess:
        def __init__(self) -> None:
            self.cookies: Dict[str, str] = {}

        def get(self, url: str, *, params: Dict[str, Any] | None = None, headers: Dict[str, str] | None = None, **_kw: Any) -> _Resp:
            if "/api/group_help/list" in url:
                return _Resp(200, {"status": "success", "data": {"items": cloud_items, "total": len(cloud_items)}})
            peiqi_calls.append(f"GET {url}")
            assert url.endswith("/api/mobile/mine")
            tok = (headers or {}).get("x-web-token")
            if tok == "tok_0":
                # WEB000 有 6 个 open 团：1 个已满(pt-full-1)，1 个活跃(pt-act-1)，4 个未知团 -> 下架 1 个后仍剩 5 个，应直接跳过上传！
                return _Resp(200, {"success": True, "data": {"published": [
                    {"id": "pt-full-1", "status": "open"},
                    {"id": "pt-act-1", "status": "open"},
                    {"id": "pt-unknown-1", "status": "open"},
                    {"id": "pt-unknown-2", "status": "open"},
                    {"id": "pt-unknown-3", "status": "open"},
                    {"id": "pt-unknown-4", "status": "open"},
                ]}})
            return _Resp(200, {"success": True, "data": {"published": []}})

        def post(self, url: str, *, json: Dict[str, Any] | None = None, headers: Dict[str, str] | None = None, **_kw: Any) -> _Resp:
            peiqi_calls.append(f"POST {url}")
            tok = (headers or {}).get("x-web-token", "")
            payload = json or {}
            if url.endswith("/api/mobile/teams/take-down"):
                takedowns.append((tok, str(payload.get("teamId") or "")))
                return _Resp(200, {"success": True, "data": {"message": "已下架"}})
            if url.endswith("/api/mobile/upload"):
                uploads.append(tok)
                return _Resp(200, {"success": True, "data": {"url": "/api/uploads/new1.jpg", "key": "k1"}})
            if url.endswith("/api/mobile/teams/create"):
                creates.append(tok)
                return _Resp(200, {"success": True, "data": {"team": {"id": "pt-new-1"}}})
            raise AssertionError(url)

    buf = io.BytesIO()
    Image.new("RGB", (200, 200), color=(240, 80, 70)).save(buf, format="PNG")
    real_png_bytes = buf.getvalue()

    sess = _FullHttpSess()
    res = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        account_pool_size=2,
        session=sess,  # type: ignore[arg-type]
        image_fetcher=lambda _u: real_png_bytes,
        now_ts=now_ts,
    )
    assert res["exit_code"] == 0
    assert res["taken_down"] == 1
    assert takedowns == [("tok_0", "pt-full-1")]  # 绝不误下架 pt-act-1 或 pt-unknown-*
    assert uploads == ["tok_1"]  # WEB000 前置短路，0 次无效传图！
    assert creates == ["tok_1"]
    assert res["published"] == 1
    saved = json.loads((rt_dir / "state.json").read_text(encoding="utf-8"))["items"]
    assert saved["tok_FULL1"]["taken_down"] is True
    assert saved["tok_NEW1"]["user_no"] == "WEB001"

    # 再次空转：无新团且所有过期旧团均已标记 taken_down -> 0 次请求佩奇
    peiqi_calls.clear()
    res_idle = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        account_pool_size=2,
        session=sess,  # type: ignore[arg-type]
        image_fetcher=lambda _u: real_png_bytes,
        now_ts=now_ts,
    )
    assert res_idle["exit_code"] == 0
    assert res_idle["actionable"] == 0
    assert peiqi_calls == []


def test_acquire_peiqi_lock_is_mutually_exclusive(tmp_path: Path) -> None:
    rt_dir = tmp_path / "peiqi_lock"
    with mod.acquire_peiqi_lock(rt_dir) as locked1:
        assert locked1 is True
        with mod.acquire_peiqi_lock(rt_dir) as locked2:
            assert locked2 is False


def test_run_batch_publish_consumes_cloud_verified_metadata_without_local_records(tmp_path: Path) -> None:
    """验证云端 API 直接返回巡检回写的 pdd_group_order_id/hd_thumb_url/h5_join_url 时，无需读取本地 records/*.json 即可发布。"""
    now_ts = 1_800_000_000.0
    empty_pdd_dir = tmp_path / "no_local_pdd"
    rt_dir = tmp_path / "peiqi_rt_cloud_only"
    cloud_items = [
        {
            "group_order_id": "tok_CLOUDMETA1",
            "is_local_user": True,
            "source": "user_text",
            "group_status": "active",
            "goods_name": "维达抽纸24包",
            "group_price": 16.9,
            "total_people": 3,
            "remain_people": 1,
            "remaining_seconds": 3600,
            "pdd_group_order_id": "3525000000000000999",
            "hd_thumb_url": "https://img.pddpic.com/goods/cloud_only.jpg",
            "h5_join_url": "https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id=3525000000000000999",
        }
    ]

    class _ListSess:
        def get(self, *_a: Any, **_kw: Any) -> _Resp:
            return _Resp(200, {"status": "success", "data": {"items": cloud_items, "total": 1}})

    published: List[Tuple[str, str]] = []
    fetched: List[str] = []

    res = mod.run_batch_publish(
        pdd_data_dir=empty_pdd_dir,
        runtime_dir=rt_dir,
        dry_run=False,
        session=_ListSess(),  # type: ignore[arg-type]
        image_fetcher=lambda u: fetched.append(u) or (b"\x89PNG\r\n\x1a\n" + b"0" * 120),
        publish_fn=lambda _img, link, **kw: published.append((link, str(kw.get("category") or ""))) or {"ok": True, "status": "published", "team_id": "pt-cloud-1"},
        now_ts=now_ts,
    )
    assert res["published"] == 1
    assert fetched == ["https://img.pddpic.com/goods/cloud_only.jpg"]
    assert published == [
        ("https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id=3525000000000000999", "paper")
    ]
