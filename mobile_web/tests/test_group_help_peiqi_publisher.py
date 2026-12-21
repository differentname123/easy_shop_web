# -*- coding: utf-8 -*-
"""佩奇新大厅极简单向发布脚本 (`scripts.group_help_peiqi_publisher`) 单元测试（对照真实线上响应契约）。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Dict, List

import requests

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "group_help_peiqi_publisher.py"
_SPEC = importlib.util.spec_from_file_location("group_help_peiqi_publisher", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["group_help_peiqi_publisher"] = mod
_SPEC.loader.exec_module(mod)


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


def test_parse_peiqi_command_text_matches_live_pdd_share_texts() -> None:
    # 真实数据库口令（带换行短链）
    raw = (
        "3:/⇥E4itYxayOuDWT⇤ 复制并打开拼多多APP，8.5元拼团购买【赣南脐橙顺丰彩箱送货上门】"
        "正宗江西赣州...，仅剩3个名额\nhttps://file-link.pinduoduo.com/IswhDxYSmd"
    )
    parsed = mod.parse_peiqi_command_text(raw)
    assert parsed["complete"] is True
    assert parsed["command"] == "3:/⇥E4itYxayOuDWT⇤"
    assert parsed["price"] == 8.5
    assert parsed["remaining"] == 3
    assert "赣南脐橙" in parsed["title"]

    # 字母前缀口令（如 t:/⇥...⇤）
    alpha = "t:/⇥X6wyOvAIOYTIY⇤ 复制并打开拼多多APP，28.88元拼团购买【金龙鱼】乳玉皇妃稻香贡米5KG*1袋装...，仅剩2个名额"
    assert mod.parse_peiqi_command_text(alpha)["complete"] is True

    # 缺少口令（仅网址链接）-> 必须判不完整
    url_only = "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3537027787325862652"
    bad = mod.parse_peiqi_command_text(url_only)
    assert bad["complete"] is False
    assert "口令" in bad["error"]

    # extract_publishable_share_text 优先云端 share_text，缺省可回退本地 record
    assert mod.extract_publishable_share_text({"share_text": alpha}) == alpha
    assert mod.extract_publishable_share_text({"share_text": ""}, {"share_text": alpha}) == alpha
    assert mod.extract_publishable_share_text({"share_text": url_only}) == ""


def test_classify_publish_result_matches_real_peiqi_new_hall_responses() -> None:
    # 1. 真实成功响应（HTTP 200）
    ok_res = mod.classify_publish_result(
        200,
        {"success": True, "data": {"team": {"id": "pt-1797825299124-e3fdd3f4", "status": "open"}, "reviewing": False}},
    )
    assert ok_res["ok"] is True
    assert ok_res["status"] == "published"
    assert ok_res["team_id"] == "pt-1797825299124-e3fdd3f4"

    # 2. 真实 3 小时内重复拦截响应（HTTP 409）
    dup_res = mod.classify_publish_result(
        409,
        {"success": False, "message": "该拼团 3 小时内刚发布过，同一个拼团不能重复发布", "code": "DUPLICATE", "limit": 0},
    )
    assert dup_res["ok"] is False
    assert dup_res["status"] == "duplicate"

    # 3. 真实单账号 5 个同时在架上限响应（HTTP 409）
    lim_res = mod.classify_publish_result(
        409,
        {"success": False, "message": "单账号最多同时保留 5 个队伍，请先下架一个再发布", "code": "", "limit": 0},
    )
    assert lim_res["ok"] is False
    assert lim_res["status"] == "limit_reached"

    # 4. 需微信授权（HTTP 401）与账号受限（HTTP 403）
    assert mod.classify_publish_result(401, {"success": False, "message": "请先完成微信授权"})["status"] == "auth_required"
    assert mod.classify_publish_result(403, {"success": False, "message": "账号已被举报封禁"})["status"] == "restricted"

    # 5. 无效口令与未知失败
    assert mod.classify_publish_result(400, {"success": False, "message": "口令还不完整"})["status"] == "invalid_command"
    assert mod.classify_publish_result(500, {"success": False, "message": "内部繁忙"})["status"] == "failed"


def test_run_batch_publish_handles_success_duplicate_limit_and_dry_run(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    pdd_dir = tmp_path / "pdd"
    rt_dir = tmp_path / "peiqi_rt"
    (pdd_dir / "records").mkdir(parents=True)
    rt_dir.mkdir(parents=True)

    # 预置 1 条历史已发记录 -> 必须跳过
    (rt_dir / "state.json").write_text(
        json.dumps({"updated_at": int(now_ts), "items": {"gid_done": {"status": "published", "at": int(now_ts)}}}),
        encoding="utf-8",
    )

    cmd_ok = "3:/⇥AAA111BBB222⇤ 复制并打开拼多多APP，8.5元拼团购买【赣南脐橙】新鲜直发，仅剩1个名额"
    cmd_dup = "p:/⇥CCC333DDD444⇤ 复制并打开拼多多APP，19.99元拼团购买【三全汤圆】3袋装，仅剩2个名额"
    cmd_lim = "4:/⇥EEE555FFF666⇤ 复制并打开拼多多APP，24.7元拼团购买【澳宝沐浴露】4斤装，仅剩2个名额"

    cloud_items = [
        {"group_order_id": "gid_ok", "is_local_user": True, "group_status": "active", "remain_people": 1, "remaining_seconds": 3600, "goods_name": "赣南脐橙", "share_text": cmd_ok},
        {"group_order_id": "gid_dup", "is_local_user": True, "group_status": "active", "remain_people": 2, "remaining_seconds": 3600, "goods_name": "三全汤圆", "share_text": cmd_dup},
        {"group_order_id": "gid_lim", "is_local_user": True, "group_status": "active", "remain_people": 2, "remaining_seconds": 3600, "goods_name": "澳宝沐浴露", "share_text": cmd_lim},
        {"group_order_id": "gid_no_cmd", "is_local_user": True, "group_status": "active", "remain_people": 1, "remaining_seconds": 3600, "goods_name": "无口令旧团", "share_text": "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=123"},
        {"group_order_id": "gid_done", "is_local_user": True, "group_status": "active", "remain_people": 1, "remaining_seconds": 3600, "goods_name": "已发过的团", "share_text": cmd_ok},
        {"group_order_id": "tok_ext", "is_local_user": False, "source": "acdog", "group_status": "active", "remain_people": 1, "remaining_seconds": 3600, "goods_name": "外部团", "share_text": cmd_ok},
    ]

    class _ListSess:
        def get(self, *_a: Any, **_kw: Any) -> _Resp:
            return _Resp(200, {"status": "success", "data": {"items": cloud_items, "total": len(cloud_items)}})

    sent: List[str] = []

    def _fake_pub(share_text: str) -> Dict[str, Any]:
        sent.append(share_text)
        if "AAA111" in share_text:
            return {"ok": True, "status": "published", "team_id": "pt-new-1", "message": "发布成功"}
        if "CCC333" in share_text:
            return {"ok": False, "status": "duplicate", "team_id": "", "message": "该拼团 3 小时内刚发布过"}
        return {"ok": False, "status": "limit_reached", "team_id": "", "message": "单账号最多同时保留 5 个队伍，请先下架一个再发布"}

    # dry-run: 识别出 3 条可发，不触发任何实际发布
    dry = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        dry_run=True,
        session=_ListSess(),  # type: ignore[arg-type]
        publish_fn=_fake_pub,
        now_ts=now_ts,
    )
    assert dry["online_local"] == 5
    assert dry["skipped_done"] == 1
    assert dry["skipped_unready"] == 1
    assert dry["actionable"] == 3
    assert sent == []

    # 正式批量：第 1 条成功入终态，第 2 条重复入终态，第 3 条遇上限提前中止且不写终态（返回软跳过码 3）
    res = mod.run_batch_publish(
        pdd_data_dir=pdd_dir,
        runtime_dir=rt_dir,
        dry_run=False,
        session=_ListSess(),  # type: ignore[arg-type]
        publish_fn=_fake_pub,
        now_ts=now_ts,
    )
    assert res["published"] == 1
    assert res["duplicate"] == 1
    assert res["failed"] == 0
    assert res["exit_code"] == 3
    assert "5 个队伍" in res["stopped_reason"]
    assert len(sent) == 3

    saved = json.loads((rt_dir / "state.json").read_text(encoding="utf-8"))["items"]
    assert saved["gid_ok"]["status"] == "published"
    assert saved["gid_ok"]["team_id"] == "pt-new-1"
    assert saved["gid_dup"]["status"] == "duplicate"
    assert "gid_lim" not in saved


def test_run_batch_publish_stops_on_auth_required_and_returns_error_code(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    rt_dir = tmp_path / "peiqi_rt"
    cmd = "3:/⇥AUTH123456⇤ 复制并打开拼多多APP，9.9元拼团购买【测试牛奶】，仅剩1个名额"

    class _ListSess:
        def get(self, *_a: Any, **_kw: Any) -> _Resp:
            return _Resp(
                200,
                {
                    "status": "success",
                    "data": {
                        "items": [
                            {"group_order_id": "gid_a", "is_local_user": True, "group_status": "active", "remain_people": 1, "remaining_seconds": 3600, "goods_name": "测试牛奶", "share_text": cmd},
                        ],
                        "total": 1,
                    },
                },
            )

    res = mod.run_batch_publish(
        pdd_data_dir=tmp_path / "pdd",
        runtime_dir=rt_dir,
        session=_ListSess(),  # type: ignore[arg-type]
        publish_fn=lambda _t: {"ok": False, "status": "auth_required", "message": "需要微信授权"},
        now_ts=now_ts,
    )
    assert res["ok"] is False
    assert res["exit_code"] == 1
    assert "微信授权" in res["stopped_reason"]


def test_acquire_peiqi_lock_is_reentrant_safe_and_blocks_concurrent_holder(tmp_path: Path) -> None:
    with mod.acquire_peiqi_lock(tmp_path) as first:
        assert first is True
        with mod.acquire_peiqi_lock(tmp_path) as second:
            assert second is False
    with mod.acquire_peiqi_lock(tmp_path) as third:
        assert third is True


def test_browser_publisher_is_stateless_and_never_persists_account_files(tmp_path: Path, monkeypatch: Any) -> None:
    events: Dict[str, Any] = {"context_kwargs": None, "storage_state_called": False, "closed": []}

    class _FakeContext:
        def set_default_timeout(self, _ms: int) -> None:
            pass

        def new_page(self) -> object:
            return object()

        def storage_state(self) -> Dict[str, Any]:
            events["storage_state_called"] = True
            return {"cookies": [], "origins": []}

        def close(self) -> None:
            events["closed"].append("context")

    class _FakeBrowser:
        def new_context(self, **kwargs: Any) -> _FakeContext:
            events["context_kwargs"] = dict(kwargs)
            return _FakeContext()

        def close(self) -> None:
            events["closed"].append("browser")

    class _FakeChromium:
        def launch(self, **_kwargs: Any) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePlaywrightCM:
        def __enter__(self) -> Any:
            return type("_PW", (), {"chromium": _FakeChromium()})()

        def __exit__(self, *_exc: Any) -> None:
            events["closed"].append("pw")

    fake_sync_api = type("_FakeSyncAPI", (), {"sync_playwright": staticmethod(lambda: _FakePlaywrightCM())})()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)

    with mod.PeiqiBrowserPublisher(headless=True) as pub:
        pub._ready = True

    assert events["context_kwargs"] is not None
    assert "storage_state" not in events["context_kwargs"]
    assert events["storage_state_called"] is False
    assert events["closed"] == ["context", "browser", "pw"]
    assert list(tmp_path.iterdir()) == []
