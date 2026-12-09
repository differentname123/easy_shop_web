# -*- coding: utf-8 -*-
"""佩奇拼团 HTTP 发布插件 (`scripts.group_help_peiqi_publisher`) 离线单元测试。"""
from __future__ import annotations

import importlib.util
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
