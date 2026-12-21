# -*- coding: utf-8 -*-
"""拼多多多人团云端口令巡检与信息/截图采集单脚本 (`scripts.group_help_pdd_inspector`) 离线单元测试。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
from pathlib import Path
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence
import urllib.parse

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "group_help_pdd_inspector.py"
_SPEC = importlib.util.spec_from_file_location("group_help_pdd_inspector", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["group_help_pdd_inspector"] = mod
_SPEC.loader.exec_module(mod)


@pytest.fixture(autouse=True)
def _close_inspector_logger_handlers():
    yield
    log = logging.getLogger("group_help_pdd_inspector")
    for h in list(log.handlers):
        log.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass


class _FakeResp:
    def __init__(self, url: str, body: str, content_type: str = "text/html; charset=utf-8") -> None:
        self.url = url
        self._body = body
        self.headers = {"content-type": content_type}

    def text(self) -> str:
        return self._body


class _FakePage:
    def __init__(
        self,
        initial_url: str = "",
        route_handler: Optional[Callable[[str, "_FakePage", List[Callable[..., None]]], None]] = None,
        html_content: str = "",
    ) -> None:
        self.url = initial_url
        self._route_handler = route_handler
        self._html_content = html_content
        self._listeners: Dict[str, List[Callable[..., None]]] = {}
        self.goto_calls: List[str] = []
        self.screenshots: List[str] = []

    def content(self) -> str:
        return self._html_content

    def bring_to_front(self) -> None:
        pass

    def on(self, event: str, cb: Callable[..., None]) -> None:
        self._listeners.setdefault(event, []).append(cb)

    def remove_listener(self, event: str, cb: Callable[..., None]) -> None:
        items = self._listeners.get(event) or []
        if cb in items:
            items.remove(cb)

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 25000) -> None:
        self.goto_calls.append(url)
        self.url = url
        if callable(self._route_handler):
            self._route_handler(url, self, list(self._listeners.get("response", [])))

    def wait_for_timeout(self, _ms: int) -> None:
        pass

    def screenshot(self, path: str) -> None:
        self.screenshots.append(path)
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake-png")


class _FakeContext:
    def __init__(
        self,
        *,
        initial_cookies: Optional[List[Dict[str, str]]] = None,
        page: Optional[_FakePage] = None,
        on_poll: Optional[Callable[[int, "_FakeContext", _FakePage], str]] = None,
    ) -> None:
        self._cookies: List[Dict[str, str]] = list(initial_cookies or [])
        self._page = page or _FakePage()
        self.pages: List[_FakePage] = [self._page]
        self._on_poll = on_poll
        self._poll_count = 0
        self._listeners: Dict[str, List[Callable[..., None]]] = {}
        self.closed = False
        self.close_calls = 0

    def set_default_timeout(self, _ms: int) -> None:
        pass

    def set_default_navigation_timeout(self, _ms: int) -> None:
        pass

    def on(self, event: str, cb: Callable[..., None]) -> None:
        self._listeners.setdefault(event, []).append(cb)

    def new_page(self) -> _FakePage:
        p = _FakePage()
        self.pages.append(p)
        return p

    def cookies(self) -> List[Dict[str, str]]:
        if self.closed:
            raise RuntimeError("Target page, context or browser has been closed")
        return list(self._cookies)

    def wait_for_event(self, event: str, timeout: int = 600) -> None:
        if event != "close":
            raise TimeoutError("timeout")
        self._poll_count += 1
        if callable(self._on_poll):
            action = self._on_poll(self._poll_count, self, self._page)
            if action == "close":
                self.closed = True
                for cb in self._listeners.get("close", []):
                    cb()
                return
            if action == "interrupt":
                raise KeyboardInterrupt()
        raise TimeoutError("wait_for_event timeout")

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True


class _FakePlaywrightCM:
    def __init__(self, ctx: _FakeContext) -> None:
        self._ctx = ctx
        self.launch_calls: List[Dict[str, Any]] = []

        class _Chromium:
            def __init__(self, outer: "_FakePlaywrightCM") -> None:
                self._outer = outer

            def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
                self._outer.launch_calls.append(kwargs)
                return self._outer._ctx

        self.chromium = _Chromium(self)

    def __enter__(self) -> "_FakePlaywrightCM":
        return self

    def __exit__(self, _et: Any, _ev: Any, _tb: Any) -> None:
        pass


def test_resolve_profile_dir_and_cache_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit_dir = tmp_path / "explicit_profile"
    env_dir = tmp_path / "env_profile"
    cfg_dir = tmp_path / "cfg_profile"

    monkeypatch.setenv(mod.ENV_PROFILE_DIR, str(env_dir))
    monkeypatch.setitem(mod.INSPECTOR_CONFIG, "profile_dir", str(cfg_dir))

    assert mod.resolve_profile_dir(explicit_dir) == explicit_dir.resolve()
    assert mod.resolve_profile_dir("") == env_dir.resolve()

    monkeypatch.delenv(mod.ENV_PROFILE_DIR, raising=False)
    assert mod.resolve_profile_dir(None) == cfg_dir.resolve()

    monkeypatch.setitem(mod.INSPECTOR_CONFIG, "profile_dir", "")
    assert mod.resolve_profile_dir(None) == mod.DEFAULT_PROFILE_DIR.resolve()

    prof = tmp_path / "cache_prof"
    (prof / "Cache").mkdir(parents=True)
    (prof / "Cache" / "c0").write_bytes(b"1")
    (prof / "Default" / "Code Cache").mkdir(parents=True)
    (prof / "Default" / "Code Cache" / "w0").write_bytes(b"2")
    cookies_file = prof / "Default" / "Network" / "Cookies"
    cookies_file.parent.mkdir(parents=True)
    cookies_file.write_bytes(b"sqlite-cookies")
    ls_file = prof / "Default" / "Local Storage" / "leveldb" / "0001.log"
    ls_file.parent.mkdir(parents=True)
    ls_file.write_bytes(b"local-storage")

    assert mod.clean_browser_cache(prof) == 2
    assert not (prof / "Cache").exists()
    assert not (prof / "Default" / "Code Cache").exists()
    assert cookies_file.read_bytes() == b"sqlite-cookies"
    assert ls_file.read_bytes() == b"local-storage"


def test_login_state_and_check_status_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. 空/不存在目录必须直接拦截且不创建目录
    missing = tmp_path / "missing_prof"
    res_missing = mod.check_pdd_login_status(missing)
    assert res_missing["online"] is False
    assert res_missing["error_code"] == "PROFILE_EMPTY"
    assert not missing.exists()

    # 2. 在线校验
    prof = tmp_path / "pdd_prof"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    ctx_ok = _FakeContext(
        initial_cookies=[
            {"name": "PDDAccessToken", "value": "tok_ok", "domain": ".yangkeduo.com"},
            {"name": "pdd_user_id", "value": "4365968471", "domain": ".yangkeduo.com"},
        ],
        page=_FakePage(mod.PDD_ORDERS_URL),
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx_ok))
    res_ok = mod.check_pdd_login_status(prof)
    assert res_ok["online"] is True
    assert res_ok["user_id"] == "4365968471"
    assert ctx_ok.close_calls == 1

    # 3. 跳回登录页必须判离线
    def _to_login(_u: str, pg: _FakePage, _ls: List[Callable[..., None]]) -> None:
        pg.url = "https://mobile.yangkeduo.com/login.html?from=orders"

    ctx_off = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "stale", "domain": ".yangkeduo.com"}],
        page=_FakePage(route_handler=_to_login),
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx_off))
    res_off = mod.check_pdd_login_status(prof)
    assert res_off["online"] is False
    assert res_off["error_code"] == "ACCOUNT_OFFLINE"

    # 4. 交互式登录流（--login）
    def _on_poll(step: int, ctx: _FakeContext, pg: _FakePage) -> str:
        if step == 2:
            ctx._cookies.extend([
                {"name": "PDDAccessToken", "value": "fresh_tok", "domain": ".yangkeduo.com"},
                {"name": "pdd_user_id", "value": "889900", "domain": ".yangkeduo.com"},
            ])
            pg.url = mod.PDD_ORDERS_URL
            return "continue"
        return "close" if step >= 3 else "continue"

    ctx_login = _FakeContext(on_poll=_on_poll)
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx_login))
    res_login = mod.open_pdd_login_browser(tmp_path / "fresh_login", poll_interval_ms=20)
    assert res_login["logged_in"] is True
    assert res_login["user_id"] == "889900"
    assert ctx_login.close_calls == 1


def test_acquire_profile_lock_exclusion(tmp_path: Path) -> None:
    prof_a = tmp_path / "prof_a"
    prof_b = tmp_path / "prof_b"
    entered = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        with mod.acquire_profile_lock(prof_a, timeout_sec=2.0):
            entered.set()
            release.wait(timeout=3.0)

    t = threading.Thread(target=_holder, daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)

    try:
        with mod.acquire_profile_lock(prof_b, timeout_sec=0.5):
            pass
        with pytest.raises(mod.ProfileLockTimeoutError):
            with mod.acquire_profile_lock(prof_a, timeout_sec=0.25):
                pass
    finally:
        release.set()
        t.join(timeout=2.0)


def test_extract_raw_data_and_parse_payload() -> None:
    html = (
        "<html><script>"
        "window.rawData = {\"store\": {\"goodsInfo\": {\"goodsName\": \"测试; {花括号} </script>苹果\", "
        "\"goodsId\": 825159, \"activityPrice\": \"6.33\", \"originPrice\": null, \"priceReduce\": 2857}, "
        "\"groupInfo\": {\"groupOrderId\": \"3523566126253924009\", \"customerNum\": 4, "
        "\"memberNumWithoutPromote\": 3, \"groupRemainCount\": 1, \"groupStatus\": 0, \"expireTime\": 2000000000}}};"
        "window._after = 1;</script></html>"
    )
    raw = mod.extract_raw_data_from_html(html)
    assert isinstance(raw, dict)
    final_url = "https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id=3523566126253924009"
    parsed = mod.parse_pdd_group_payload(raw, final_url=final_url, now_ts=1796650000)
    assert parsed["pdd_group_order_id"] == "3523566126253924009"
    assert parsed["status"] == "active"
    assert parsed["remain_people"] == 1
    assert parsed["group_price"] == 6.33
    assert parsed["origin_price"] is None
    assert parsed["price_reduce"] == 28.57

    # 少拉1人卡：memberNumWithoutPromote=2 < customerNum=3，但 groupStatus=1 -> full 且 remain_people=0
    full_raw = {
        "store": {
            "goodsInfo": {"goodsId": 9825, "goodsName": "满小饱米线", "activityPrice": "30.9", "originPrice": "49.9"},
            "groupInfo": {"groupOrderId": "3523132728821663904", "customerNum": 3, "memberNumWithoutPromote": 2, "groupStatus": 1, "expireTime": 2000000000},
        }
    }
    p_full = mod.parse_pdd_group_payload(full_raw, final_url=final_url, now_ts=1796650000)
    assert p_full["status"] == "full"
    assert p_full["remain_people"] == 0

    # 过期时间已过 -> expired
    exp_raw = {
        "store": {
            "goodsInfo": {"goodsId": 1, "goodsName": "过期团"},
            "groupInfo": {"customerNum": 3, "memberNumWithoutPromote": 1, "groupStatus": 0, "expireTime": 1796600000},
        }
    }
    p_exp = mod.parse_pdd_group_payload(exp_raw, final_url=final_url, now_ts=1796650000)
    assert p_exp["status"] == "expired"
    assert p_exp["remain_people"] == 0


def test_fetch_cloud_active_tokens_filters_takedown_and_paginates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_sessions: List[Any] = []
    page1_items = [
        {"group_order_id": f"ext_{i}", "entry_type": "token", "is_local_user": False, "source": "acdog", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "share_text": f"1:/⇥EXT{i:06d}⇤"}
        for i in range(47)
    ] + [
        {"group_order_id": "tok_TAKEDOWN1", "entry_type": "token", "is_local_user": True, "source": "user_text", "group_status": "active", "user_takedown": True, "remaining_seconds": 3600, "share_text": "1:/⇥TAKEDOWN1⇤"},
        {"group_order_id": "tok_EXPIRED1", "entry_type": "token", "is_local_user": True, "source": "user_text", "group_status": "active", "user_takedown": False, "remaining_seconds": 0, "share_text": "1:/⇥EXPIRED1⇤"},
        {"group_order_id": "tok_REAL0001", "entry_type": "token", "is_local_user": True, "source": "user_text", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "share_text": "7:/⇥REAL0001⇤ 苹果", "share_code": "REAL0001", "goods_name": "苹果"},
    ]
    page2_items = [
        {"group_order_id": "3523000000000000001", "entry_type": "link", "is_local_user": True, "source": "user_text", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "share_text": "https://file-link.pinduoduo.com/abc"},
        {"group_order_id": "3523000000000000002", "entry_type": "poster", "is_local_user": True, "source": "user_upload", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "share_text": ""},
        {"group_order_id": "tok_LEGACY00", "entry_type": "token", "is_local_user": True, "source": "", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "share_text": "3:/⇥LEGACY00⇤ 老记录"},
        {"group_order_id": "bad_non_numeric_empty", "entry_type": "poster", "is_local_user": True, "source": "user_upload", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "share_text": ""},
        {"group_order_id": "tok_REAL0002", "entry_type": "token", "is_local_user": True, "source": "user_upload", "group_status": "active", "user_takedown": False, "remaining_seconds": 7200, "share_text": "2:/⇥REAL0002⇤ 橙汁", "share_code": "REAL0002", "goods_name": "橙汁"},
    ]

    class _HttpResp:
        status_code = 200

        def __init__(self, payload: Dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            pass

        def json(self) -> Dict[str, Any]:
            return self._payload

    class _FakeSession:
        def __init__(self) -> None:
            self.trust_env = True
            self.offsets: List[int] = []
            created_sessions.append(self)

        def get(self, _url: str, params: Dict[str, Any], headers: Dict[str, str], timeout: int) -> _HttpResp:
            off = int(params["offset"])
            self.offsets.append(off)
            return _HttpResp({"status": "success", "data": {"items": page1_items if off == 0 else page2_items}})

        def close(self) -> None:
            pass

    monkeypatch.setattr(mod.requests, "Session", _FakeSession)

    tasks, stats = mod.fetch_cloud_active_tokens(source="local", limit=0)
    assert created_sessions[-1].trust_env is False
    assert created_sessions[-1].offsets == [0, 50]
    assert [t["group_order_id"] for t in tasks] == [
        "tok_REAL0001",
        "3523000000000000001",
        "3523000000000000002",
        "tok_LEGACY00",
        "tok_REAL0002",
    ]
    assert [t["inspect_mode"] for t in tasks] == ["token", "direct_gid", "direct_gid", "token", "token"]
    assert stats["scanned"] == 55
    assert stats["matched"] == 5
    assert stats["matched_token"] == 3
    assert stats["matched_direct"] == 2
    assert stats["skipped_takedown_or_inactive"] == 2
    assert stats["skipped_unsupported"] == 1

    tasks_all, _ = mod.fetch_cloud_active_tokens(source="all", limit=3)
    assert len(tasks_all) == 3

    # 第 1 页末尾已进入外部采集团时，source="local" 仅发 1 次请求即停止翻页
    p1_stop = [
        {"group_order_id": "tok_REAL0001", "entry_type": "token", "is_local_user": True, "source": "user_text", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "share_text": "7:/⇥REAL0001⇤ 苹果", "share_code": "REAL0001", "goods_name": "苹果"},
    ] + [
        {"group_order_id": f"ext_{i}", "entry_type": "link", "is_local_user": False, "source": "peiqi", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600}
        for i in range(49)
    ]
    created_sessions.clear()
    page1_items[:] = p1_stop
    tasks_early, stats_early = mod.fetch_cloud_active_tokens(source="local", limit=0)
    assert created_sessions[-1].offsets == [0]
    assert stats_early["pages"] == 1
    assert [t["group_order_id"] for t in tasks_early] == ["tok_REAL0001"]


def test_run_inspection_saves_by_db_group_order_id_and_handles_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prof = tmp_path / "prof_ok"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "group_help_pdd"

    good_html = (
        "<html><script>window.rawData = "
        + json.dumps({
            "store": {
                "goodsInfo": {
                    "goodsId": 825159,
                    "goodsName": "红富士冰糖心苹果",
                    "activityPrice": "6.33",
                    "originPrice": "34.9",
                },
                "groupInfo": {
                    "groupOrderId": "3523566126253924009",
                    "customerNum": 4,
                    "memberNumWithoutPromote": 3,
                    "groupRemainCount": 1,
                    "groupStatus": 0,
                    "expireTime": 2000000000,
                },
            }
        }, ensure_ascii=False)
        + ";</script></html>"
    )

    def _route(url: str, page: _FakePage, listeners: List[Callable[..., None]]) -> None:
        if "GOOD111" in url:
            dest = "https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id=3523566126253924009"
            page.url = dest
            for cb in listeners:
                cb(_FakeResp(dest, good_html))
        else:
            page.url = url

    fake_page = _FakePage(route_handler=_route)
    fake_ctx = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "tok_ok", "domain": ".yangkeduo.com"}],
        page=fake_page,
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(fake_ctx))

    summary = mod.run_inspection(
        [
            {
                "group_order_id": "tok_GOOD111",
                "share_code": "GOOD111",
                "share_text": "7:/⇥GOOD111⇤ 苹果",
                "cloud_meta": {"group_order_id": "tok_GOOD111", "source": "user_text"},
            },
            {
                "group_order_id": "tok_BAD222",
                "share_code": "BAD222",
                "share_text": "1:/⇥BAD222⇤ 无效",
                "cloud_meta": {"group_order_id": "tok_BAD222", "source": "user_text"},
            },
        ],
        profile_dir=prof,
        data_dir=data_dir,
        interval_sec=0.0,
    )

    assert summary["ok"] is True
    assert summary["resolved"] == 1
    assert summary["active"] == 1
    assert summary["unresolved"] == 1
    assert fake_ctx.close_calls == 1
    assert fake_page._listeners.get("response") == []

    # 校验以原数据库主键 group_order_id 命名的截图与完整 JSON
    shot_path = data_dir / "screenshots" / "tok_GOOD111.png"
    rec_good_path = data_dir / "records" / "tok_GOOD111.json"
    rec_bad_path = data_dir / "records" / "tok_BAD222.json"
    summary_path = data_dir / "latest_summary.json"

    assert shot_path.is_file()
    assert rec_good_path.is_file()
    assert rec_bad_path.is_file()
    assert summary_path.is_file()

    rec_good = json.loads(rec_good_path.read_text(encoding="utf-8"))
    assert rec_good["group_order_id"] == "tok_GOOD111"
    assert rec_good["pdd_group_order_id"] == "3523566126253924009"
    assert rec_good["cloud_meta"]["source"] == "user_text"
    assert rec_good["pdd_raw"]["goodsInfo"]["goodsId"] == 825159
    assert rec_good["screenshot_file"] == str(shot_path)

    rec_bad = json.loads(rec_bad_path.read_text(encoding="utf-8"))
    assert rec_bad["ok"] is False
    assert rec_bad["error_code"] == "NOT_JUMPED_TO_GROUP"

    disk_summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert disk_summary["summary_file"] == str(summary_path)


def test_run_inspection_aborts_on_offline_and_empty_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res_empty = mod.run_inspection(
        [{"group_order_id": "tok_A", "share_text": "1:/⇥AAA⇤"}],
        profile_dir=tmp_path / "missing",
        data_dir=tmp_path / "out_empty",
    )
    assert res_empty["ok"] is False
    assert res_empty["error_code"] == "PROFILE_EMPTY"

    prof = tmp_path / "prof"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")

    # 无登录 Cookie 直接拦截
    ctx_no_ck = _FakeContext(initial_cookies=[], page=_FakePage())
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx_no_ck))
    res_no_ck = mod.run_inspection(
        [{"group_order_id": "tok_A", "share_text": "1:/⇥AAA⇤"}],
        profile_dir=prof,
        data_dir=tmp_path / "out_nock",
    )
    assert res_no_ck["error_code"] == "ACCOUNT_OFFLINE"
    assert ctx_no_ck.close_calls == 1

    # 巡检中途跳回登录页立即中止第 2 条
    def _redirect_login(_u: str, pg: _FakePage, _ls: List[Callable[..., None]]) -> None:
        pg.url = "https://mobile.yangkeduo.com/login.html"

    page_mid = _FakePage(route_handler=_redirect_login)
    ctx_mid = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "stale", "domain": ".yangkeduo.com"}],
        page=page_mid,
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx_mid))
    res_mid = mod.run_inspection(
        [
            {"group_order_id": "tok_1", "share_text": "1:/⇥AAA111⇤"},
            {"group_order_id": "tok_2", "share_text": "2:/⇥BBB222⇤"},
        ],
        profile_dir=prof,
        data_dir=tmp_path / "out_mid",
        interval_sec=0.0,
    )
    assert res_mid["ok"] is False
    assert res_mid["offline"] is True
    assert res_mid["error_code"] == "ACCOUNT_OFFLINE"
    assert len(page_mid.goto_calls) == 1


def test_cli_main_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prof = tmp_path / "cli_prof"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "cli_data"

    # 1. --check --json
    ctx_chk = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "ok_tok", "domain": ".yangkeduo.com"}],
        page=_FakePage(mod.PDD_ORDERS_URL),
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx_chk))
    rc_chk = mod.main(["--dir", str(prof), "--data-dir", str(data_dir), "--check", "--json"])
    assert rc_chk == 0
    assert json.loads(capsys.readouterr().out)["online"] is True

    # 2. 默认云端巡检入口（无手工口令参数时自动拉云端）
    monkeypatch.setattr(
        mod,
        "fetch_cloud_active_tokens",
        lambda **_kw: (
            [{
                "group_order_id": "tok_CLOUD99",
                "share_code": "CLOUD99",
                "share_text": "7:/⇥CLOUD99⇤ 测试商品",
                "cloud_meta": {"group_order_id": "tok_CLOUD99", "source": "user_text"},
            }],
            {"scanned": 10, "pages": 1, "matched": 1},
        ),
    )

    def _route(_u: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        dest = "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3523186908735172460"
        pg.url = dest
        html = '<html><script>window.rawData={"store":{"goodsInfo":{"goodsId":77,"goodsName":"云端测试商品","activityPrice":"12.5"},"groupInfo":{"groupOrderId":"3523186908735172460","customerNum":3,"memberNumWithoutPromote":2,"groupRemainCount":1,"groupStatus":0,"expireTime":2000000000}}};</script></html>'
        for cb in ls:
            cb(_FakeResp(dest, html))

    ctx_run = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "ok_tok", "domain": ".yangkeduo.com"}],
        page=_FakePage(route_handler=_route),
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx_run))

    monkeypatch.delenv("WEB_LOG_DIR", raising=False)
    before_root_handlers = list(logging.getLogger().handlers)
    rc_run = mod.main([
        "--dir", str(prof),
        "--data-dir", str(data_dir),
        "--once",
        "--no-takedown",
        "--interval", "0",
        "--json",
    ])
    assert rc_run == 0
    out = json.loads(capsys.readouterr().out)
    assert out["resolved"] == 1
    assert out["items"][0]["group_order_id"] == "tok_CLOUD99"
    assert (data_dir / "inspector.log").is_file()
    assert logging.getLogger().handlers == before_root_handlers
    assert logging.getLogger("group_help_pdd_inspector").propagate is False


class _FakeUpdateRes:
    def __init__(self, matched_count: int, modified_count: int) -> None:
        self.matched_count = matched_count
        self.modified_count = modified_count


class _FakeMongoCol:
    def __init__(self, initial_docs: Dict[str, Dict[str, Any]]) -> None:
        self.docs = {k: dict(v) for k, v in initial_docs.items()}
        self.update_calls: List[Dict[str, Any]] = []

    def find_one(self, flt: Dict[str, Any], _proj: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        doc = self.docs.get(str(flt.get("group_order_id") or ""))
        return dict(doc) if doc is not None else None

    def update_one(self, flt: Dict[str, Any], upd: Dict[str, Any]) -> _FakeUpdateRes:
        self.update_calls.append({"filter": dict(flt), "update": dict(upd)})
        gid = str(flt.get("group_order_id") or "")
        doc = self.docs.get(gid)
        if doc is None:
            return _FakeUpdateRes(0, 0)
        if "group_status" in flt and doc.get("group_status") != flt["group_status"]:
            return _FakeUpdateRes(0, 0)
        if "remain_people" in flt:
            cond = flt["remain_people"]
            if isinstance(cond, dict) and "$ne" in cond:
                if doc.get("remain_people") == cond["$ne"]:
                    return _FakeUpdateRes(0, 0)
            elif doc.get("remain_people") != cond:
                return _FakeUpdateRes(0, 0)
        doc.update(upd.get("$set") or {})
        return _FakeUpdateRes(1, 1)


class _FakeMongoClient:
    def __init__(self, col: _FakeMongoCol, db_name: str = "crawler_data") -> None:
        self._col = col
        self._db_name = db_name
        self.close_calls = 0

    def __getitem__(self, name: str) -> Dict[str, _FakeMongoCol]:
        assert name == self._db_name
        return {mod.CLOUD_GROUP_COLLECTION: self._col}

    def close(self) -> None:
        self.close_calls += 1


def _make_pdd_raw(
    *,
    goods_name: str = "测试商品",
    pdd_gid: str = "3523566126253924009",
    group_status: int = 1,
) -> Dict[str, Any]:
    return {
        "goodsInfo": {"goodsId": 1001, "goodsName": goods_name},
        "groupInfo": {"groupOrderId": pdd_gid, "customerNum": 3, "groupStatus": group_status},
    }


def test_is_verified_takedown_candidate_fail_closed() -> None:
    assert mod.is_verified_takedown_candidate({
        "ok": True,
        "group_order_id": "tok_1",
        "pdd_group_order_id": "3523566126253924009",
        "status": "full",
        "raw_group_status": 1,
        "pdd_raw": _make_pdd_raw(group_status=1),
    }) == (True, "full", "pdd_verified_full")

    assert mod.is_verified_takedown_candidate({
        "ok": True,
        "group_order_id": "tok_2",
        "pdd_group_order_id": "3523566126253924009",
        "status": "expired",
        "raw_group_status": 2,
        "pdd_raw": _make_pdd_raw(group_status=2),
    }) == (True, "expired", "pdd_verified_expired")

    assert mod.is_verified_takedown_candidate({
        "ok": True,
        "group_order_id": "tok_3",
        "pdd_group_order_id": "3523566126253924009",
        "status": "expired",
        "raw_group_status": 0,
        "expire_time": 1796600000,
        "pdd_raw": _make_pdd_raw(group_status=0),
    }, now_ts=1796650000) == (True, "expired", "pdd_verified_expired")

    for bad in (
        {"ok": True, "group_order_id": "tok_a", "pdd_group_order_id": "3523566126253924009", "status": "active", "raw_group_status": 0, "pdd_raw": _make_pdd_raw(group_status=0)},
        {"ok": False, "group_order_id": "tok_b", "pdd_group_order_id": "3523566126253924009", "status": "full", "raw_group_status": 1, "pdd_raw": _make_pdd_raw(group_status=1)},
        {"ok": True, "group_order_id": "tok_c", "pdd_group_order_id": "", "status": "full", "raw_group_status": 1, "pdd_raw": _make_pdd_raw(group_status=1)},
        {"ok": True, "group_order_id": "tok_d", "pdd_group_order_id": "3523566126253924009", "status": "unknown", "raw_group_status": None, "pdd_raw": _make_pdd_raw(group_status=1)},
    ):
        assert mod.is_verified_takedown_candidate(bad) == (False, "", "")


def test_resolve_cloud_mongo_config_and_mask_uri(tmp_path: Path) -> None:
    assert mod.mask_mongo_uri("mongodb://admin:SecretPass@10.0.0.1:27017/crawler_data") == "mongodb://admin:***@10.0.0.1:27017/crawler_data"

    cfg1 = tmp_path / "c1.json"
    cfg1.write_text(json.dumps({
        "cloud_mongo_uri": "mongodb://u1:p1@127.0.0.1:27017/crawler_data?authSource=admin",
        "cloud_mongo_db_name": "crawler_data",
    }), encoding="utf-8")
    uri1, db1 = mod.resolve_cloud_mongo_config(config_file=cfg1)
    assert uri1.startswith("mongodb://u1:p1@127.0.0.1:27017/")
    assert db1 == "crawler_data"

    cfg2 = tmp_path / "c2.json"
    cfg2.write_text(json.dumps({
        "remote_mongo_host": "10.0.0.2",
        "cloud_mongo_port": 27018,
        "cloud_mongo_user": "syncer",
        "cloud_mongo_password": "p@ss",
        "cloud_mongo_db_name": "my_db",
    }), encoding="utf-8")
    uri2, db2 = mod.resolve_cloud_mongo_config(config_file=cfg2)
    assert "p%40ss@10.0.0.2:27018/my_db" in uri2
    assert db2 == "my_db"


def test_sync_cloud_takedowns_dry_run_and_apply(tmp_path: Path) -> None:
    rec_full_path = tmp_path / "tok_FULL1.json"
    records = [
        {
            "ok": True,
            "group_order_id": "tok_FULL1",
            "pdd_group_order_id": "3523566126253924001",
            "status": "full",
            "raw_group_status": 1,
            "pdd_raw": _make_pdd_raw(pdd_gid="3523566126253924001", group_status=1),
            "record_file": str(rec_full_path),
        },
        {
            "ok": True,
            "group_order_id": "tok_OLD2",
            "pdd_group_order_id": "3523566126253924002",
            "status": "full",
            "raw_group_status": 1,
            "pdd_raw": _make_pdd_raw(pdd_gid="3523566126253924002", group_status=1),
        },
        {
            "ok": True,
            "group_order_id": "tok_MISS3",
            "pdd_group_order_id": "3523566126253924003",
            "status": "expired",
            "raw_group_status": 2,
            "pdd_raw": _make_pdd_raw(pdd_gid="3523566126253924003", group_status=2),
        },
        {
            "ok": True,
            "group_order_id": "tok_ACTIVE4",
            "pdd_group_order_id": "3523566126253924004",
            "status": "active",
            "raw_group_status": 0,
            "pdd_raw": _make_pdd_raw(pdd_gid="3523566126253924004", group_status=0),
        },
    ]
    mod.atomic_write_json(rec_full_path, records[0])

    # 1. dry-run 不写入数据库
    col_dry = _FakeMongoCol({
        "tok_FULL1": {"group_order_id": "tok_FULL1", "group_status": "active", "remain_people": 1},
        "tok_OLD2": {"group_order_id": "tok_OLD2", "group_status": "full", "remain_people": 0},
    })
    cli_dry = _FakeMongoClient(col_dry)
    rep_dry = mod.sync_cloud_takedowns(
        records,
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=True,
        client_factory=lambda _u: cli_dry,
    )
    assert rep_dry["candidates"] == 3
    assert rep_dry["would_update"] == 1
    assert rep_dry["already_offline"] == 1
    assert rep_dry["not_found"] == 1
    assert rep_dry["updated"] == 0
    assert col_dry.update_calls == []
    assert cli_dry.close_calls == 1

    # 2. 实际写入：仅将 active 状态的 tok_FULL1 置为 full，不触碰 user_takedown
    col_real = _FakeMongoCol({
        "tok_FULL1": {"group_order_id": "tok_FULL1", "group_status": "active", "remain_people": 1, "user_takedown": False},
        "tok_OLD2": {"group_order_id": "tok_OLD2", "group_status": "full", "remain_people": 0},
    })
    cli_real = _FakeMongoClient(col_real)
    rep_real = mod.sync_cloud_takedowns(
        records,
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=False,
        client_factory=lambda _u: cli_real,
    )
    assert rep_real["updated"] == 1
    assert rep_real["already_offline"] == 1
    assert rep_real["not_found"] == 1
    assert col_real.docs["tok_FULL1"]["group_status"] == "full"
    assert col_real.docs["tok_FULL1"]["remain_people"] == 0
    assert col_real.docs["tok_FULL1"]["offline_reason"] == "pdd_verified_full"
    assert col_real.docs["tok_FULL1"]["user_takedown"] is False
    assert all("user_takedown" not in c["update"]["$set"] for c in col_real.update_calls)
    assert cli_real.close_calls == 1

    saved_rec = json.loads(rec_full_path.read_text(encoding="utf-8"))
    assert saved_rec["cloud_takedown"]["action"] == "updated"


def test_run_inspection_with_sync_takedown_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prof = tmp_path / "prof_td"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "data_td"

    def _route(url: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        if "FULL1" in url:
            dest = "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3523566126253924001"
            pg.url = dest
            html = '<html><script>window.rawData={"store":{"goodsInfo":{"goodsId":1,"goodsName":"已满商品","activityPrice":"6.33"},"groupInfo":{"groupOrderId":"3523566126253924001","customerNum":3,"memberNumWithoutPromote":3,"groupStatus":1,"expireTime":2000000000}}};</script></html>'
            for cb in ls:
                cb(_FakeResp(dest, html))
        elif "ACT2" in url:
            dest = "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3523566126253924002"
            pg.url = dest
            html = '<html><script>window.rawData={"store":{"goodsInfo":{"goodsId":2,"goodsName":"仍可拼商品","activityPrice":"9.9"},"groupInfo":{"groupOrderId":"3523566126253924002","customerNum":3,"memberNumWithoutPromote":2,"groupRemainCount":1,"groupStatus":0,"expireTime":2000000000}}};</script></html>'
            for cb in ls:
                cb(_FakeResp(dest, html))
        else:
            pg.url = url

    ctx = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}],
        page=_FakePage(route_handler=_route),
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx))

    col = _FakeMongoCol({
        "tok_FULL1": {"group_order_id": "tok_FULL1", "group_status": "active", "remain_people": 1},
        "tok_ACT2": {"group_order_id": "tok_ACT2", "group_status": "active", "remain_people": 1},
        "tok_BAD3": {"group_order_id": "tok_BAD3", "group_status": "active", "remain_people": 1},
    })
    cli = _FakeMongoClient(col)

    summary = mod.run_inspection(
        [
            {"group_order_id": "tok_FULL1", "share_code": "FULL1", "share_text": "1:/⇥FULL1⇤ 已满"},
            {"group_order_id": "tok_ACT2", "share_code": "ACT2", "share_text": "2:/⇥ACT2⇤ 活跃"},
            {"group_order_id": "tok_BAD3", "share_code": "BAD3", "share_text": "3:/⇥BAD3⇤ 无效"},
        ],
        profile_dir=prof,
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        sync_takedown=True,
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        mongo_client_factory=lambda _u: cli,
    )
    assert summary["cloud_takedown"]["updated"] == 1
    assert col.docs["tok_FULL1"]["group_status"] == "full"
    assert col.docs["tok_ACT2"]["group_status"] == "active"
    assert col.docs["tok_BAD3"]["group_status"] == "active"
    assert summary["items"][0]["cloud_takedown_action"] == "updated"
    assert summary["items"][1]["cloud_takedown_action"] == ""
    assert cli.close_calls == 1


def test_is_verified_takedown_candidate_strict_proof() -> None:
    base = {
        "ok": True,
        "group_order_id": "tok_ABC123456",
        "share_code": "ABC123456",
        "url_pcode": "ABC123456",
        "pdd_group_order_id": "3523566126253924009",
        "url_group_order_id": "3523566126253924009",
        "status": "full",
        "raw_group_status": 1,
        "pdd_raw": _make_pdd_raw(goods_name="维达抽纸", pdd_gid="3523566126253924009", group_status=1),
    }
    assert mod.is_verified_takedown_candidate(base)[0] is True

    # 1. 缺少 pdd_raw 或缺少 goodsName 必须拒绝下架
    no_raw = dict(base)
    no_raw.pop("pdd_raw")
    assert mod.is_verified_takedown_candidate(no_raw) == (False, "", "")

    empty_name = dict(base, pdd_raw=_make_pdd_raw(goods_name="   "))
    assert mod.is_verified_takedown_candidate(empty_name) == (False, "", "")

    # 2. URL _ex_pcode 与口令码不一致（怀疑串页）必须拒绝
    pcode_mismatch = dict(base, url_pcode="OTHER9999")
    assert mod.is_verified_takedown_candidate(pcode_mismatch) == (False, "", "")

    # 3. groupInfo.groupOrderId 与 URL group_order_id 不一致必须拒绝
    gid_mismatch = dict(base, url_group_order_id="3523999999999999999")
    assert mod.is_verified_takedown_candidate(gid_mismatch) == (False, "", "")

    # 4. 过期时间边界留 60s 时钟漂移余量：差 10s 不下架，超过 120s 才下架
    exp_border = dict(
        base,
        status="expired",
        raw_group_status=0,
        expire_time=1796650000 - 10,
        pdd_raw=_make_pdd_raw(goods_name="过期边", group_status=0),
    )
    assert mod.is_verified_takedown_candidate(exp_border, now_ts=1796650000) == (False, "", "")
    exp_ok = dict(exp_border, expire_time=1796650000 - 120)
    assert mod.is_verified_takedown_candidate(exp_ok, now_ts=1796650000) == (True, "expired", "pdd_verified_expired")


def test_risk_blocked_url_detection_and_immediate_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert mod.is_risk_or_block_url("https://mobile.yangkeduo.com/verify.html?from=search") is True
    assert mod.is_risk_or_block_url("https://mobile.yangkeduo.com/security_verify/captcha") is True
    assert mod.is_risk_or_block_url("https://mobile.yangkeduo.com/pincard_ask.html?refer=verify_flag&group_order_id=123") is False
    assert mod.is_risk_or_block_url("https://mobile.yangkeduo.com/search_result.html?search_key=captcha") is False

    prof = tmp_path / "prof_risk"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "data_risk"

    def _to_risk(_u: str, pg: _FakePage, _ls: List[Callable[..., None]]) -> None:
        pg.url = "https://mobile.yangkeduo.com/verify.html?scene=antispam"

    page = _FakePage(route_handler=_to_risk)
    ctx = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}],
        page=page,
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx))

    takedown_called = False

    def _never_called(*_a: Any, **_kw: Any) -> Dict[str, Any]:
        nonlocal takedown_called
        takedown_called = True
        return {}

    monkeypatch.setattr(mod, "sync_cloud_takedowns", _never_called)

    summary = mod.run_inspection(
        [
            {"group_order_id": "tok_1", "share_code": "TOK1", "share_text": "1:/⇥TOK1⇤"},
            {"group_order_id": "tok_2", "share_code": "TOK2", "share_text": "2:/⇥TOK2⇤"},
        ],
        profile_dir=prof,
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        sync_takedown=True,
    )
    assert summary["ok"] is False
    assert summary["risk_blocked"] is True
    assert summary["error_code"] == "RISK_BLOCKED"
    assert len(page.goto_calls) == 1
    assert takedown_called is False


def test_run_daemon_loop_normal_offline_risk_and_error_stops(tmp_path: Path) -> None:
    # 1. 正常跑完 2 轮退出 0
    evt_ok = threading.Event()
    calls_ok: List[int] = []
    rc_ok = mod.run_daemon_loop(
        run_once_fn=lambda c: calls_ok.append(c) or {"ok": True, "error_code": ""},
        cycle_seconds=1,
        max_cycles=2,
        stop_event=evt_ok,
        data_dir=tmp_path / "d_ok",
        retention_days=0,
    )
    assert rc_ok == 0
    assert calls_ok == [1, 2]

    # 2. 掉线立即停机退出 2，并写 daemon_stopped_reason
    d_off = tmp_path / "d_off"
    calls_off: List[int] = []
    rc_off = mod.run_daemon_loop(
        run_once_fn=lambda c: calls_off.append(c) or {"ok": False, "error_code": "ACCOUNT_OFFLINE", "message": "已掉线"},
        cycle_seconds=600,
        max_cycles=5,
        data_dir=d_off,
    )
    assert rc_off == 2
    assert calls_off == [1]
    assert "ACCOUNT_OFFLINE" in json.loads((d_off / "latest_summary.json").read_text(encoding="utf-8"))["daemon_stopped_reason"]

    # 3. 风控立即停机退出 3
    d_risk = tmp_path / "d_risk"
    rc_risk = mod.run_daemon_loop(
        run_once_fn=lambda _c: {"ok": False, "error_code": "RISK_BLOCKED", "message": "触发验证"},
        cycle_seconds=600,
        max_cycles=5,
        data_dir=d_risk,
    )
    assert rc_risk == 3
    assert "RISK_BLOCKED" in json.loads((d_risk / "latest_summary.json").read_text(encoding="utf-8"))["daemon_stopped_reason"]

    # 4. 单轮偶发异常第 2 轮自动恢复；连续 3 轮异常退出 1
    attempts = {"n": 0}

    def _flaky(_c: int) -> Dict[str, Any]:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("transient glitch")
        return {"ok": True, "error_code": ""}

    assert mod.run_daemon_loop(run_once_fn=_flaky, cycle_seconds=1, max_cycles=2, max_consecutive_errors=3) == 0
    assert attempts["n"] == 2

    always_bad_calls: List[int] = []

    def _always_bad(c: int) -> Dict[str, Any]:
        always_bad_calls.append(c)
        raise RuntimeError("boom")

    assert mod.run_daemon_loop(run_once_fn=_always_bad, cycle_seconds=1, max_cycles=10, max_consecutive_errors=3) == 1
    assert always_bad_calls == [1, 2, 3]


def test_prune_old_artifacts(tmp_path: Path) -> None:
    import os

    rec_dir = tmp_path / "records"
    shot_dir = tmp_path / "screenshots"
    rec_dir.mkdir()
    shot_dir.mkdir()

    old_rec = rec_dir / "old.json"
    new_rec = rec_dir / "new.json"
    old_shot = shot_dir / "old.png"
    new_shot = shot_dir / "new.png"
    for f in (old_rec, new_rec, old_shot, new_shot):
        f.write_text("x", encoding="utf-8")

    now_ts = 1_800_000_000.0
    old_ts = now_ts - 9 * 86400
    new_ts = now_ts - 2 * 86400
    os.utime(old_rec, (old_ts, old_ts))
    os.utime(old_shot, (old_ts, old_ts))
    os.utime(new_rec, (new_ts, new_ts))
    os.utime(new_shot, (new_ts, new_ts))

    removed = mod.prune_old_artifacts(tmp_path, retention_days=7, now_ts=now_ts)
    assert removed == 2
    assert not old_rec.exists()
    assert not old_shot.exists()
    assert new_rec.exists()
    assert new_shot.exists()


def test_cli_main_daemon_and_once_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prof = tmp_path / "cli_prof2"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "cli_data2"

    captured_calls: List[Dict[str, Any]] = []

    monkeypatch.setattr(
        mod,
        "fetch_cloud_active_tokens",
        lambda **_kw: (
            [{"group_order_id": "tok_X1", "share_code": "X1", "share_text": "7:/⇥X1⇤"}],
            {"scanned": 1, "pages": 1, "matched": 1},
        ),
    )

    def _fake_run_inspection(tasks: Sequence[Dict[str, Any]], **kwargs: Any) -> Dict[str, Any]:
        captured_calls.append({"tasks": list(tasks), **kwargs})
        return {"ok": True, "error_code": "", "resolved": len(tasks), "items": []}

    monkeypatch.setattr(mod, "run_inspection", _fake_run_inspection)

    # 1. --once --dry-run -> 启用 sync_takedown + dry_run_takedown=True
    rc1 = mod.main(["--dir", str(prof), "--data-dir", str(data_dir), "--once", "--dry-run", "--json"])
    assert rc1 == 0
    capsys.readouterr()
    assert captured_calls[-1]["sync_takedown"] is True
    assert captured_calls[-1]["dry_run_takedown"] is True

    # 2. 定时守护入口（--every 10 --max-cycles 1 --no-takedown）
    rc2 = mod.main(["--dir", str(prof), "--data-dir", str(data_dir), "--every", "10", "--max-cycles", "1", "--no-takedown"])
    assert rc2 == 0
    assert captured_calls[-1]["sync_takedown"] is False

    # 3. 手工传口令默认单次只读（sync_takedown=False）
    rc3 = mod.main(["--dir", str(prof), "--data-dir", str(data_dir), "7:/⇥MANUAL1⇤"])
    assert rc3 == 0
    assert captured_calls[-1]["sync_takedown"] is False

    # 4. 手工传数字团单号与拼团 URL
    rc4 = mod.main([
        "--dir", str(prof),
        "--data-dir", str(data_dir),
        "3523444480950352077",
        "https://mobile.yangkeduo.com/group7.html?group_order_id=3523282958303310618",
    ])
    assert rc4 == 0
    manual_tasks = captured_calls[-1]["tasks"]
    assert [t["group_order_id"] for t in manual_tasks] == ["3523444480950352077", "3523282958303310618"]
    assert all(t["inspect_mode"] == "direct_gid" for t in manual_tasks)


def test_run_inspection_direct_numeric_gid_and_page_content_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prof = tmp_path / "prof_direct"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "data_direct"

    gid_link = "3523444480950352077"
    gid_poster = "3523282958303310618"

    def _html_for(gid: str, name: str, group_status: int) -> str:
        return (
            "<html><script>window.rawData = "
            + json.dumps({
                "store": {
                    "goodsInfo": {"goodsId": 1001, "goodsName": name, "activityPrice": "33.29"},
                    "groupInfo": {
                        "groupOrderId": gid,
                        "customerNum": 3,
                        "memberNumWithoutPromote": 3 if group_status == 1 else 2,
                        "groupRemainCount": 0 if group_status == 1 else 1,
                        "groupStatus": group_status,
                        "expireTime": 2000000000,
                    },
                }
            }, ensure_ascii=False)
            + ";</script></html>"
        )

    def _route(url: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        pg.url = url
        if gid_link in url:
            pg._html_content = _html_for(gid_link, "babycare护理垫", 1)
            for cb in ls:
                cb(_FakeResp(url, pg._html_content))
        elif gid_poster in url:
            # 模拟响应事件未捕获，验证 page.content() 兜底提取
            pg._html_content = _html_for(gid_poster, "东方甄选纯牛奶", 0)

    page = _FakePage(route_handler=_route)
    ctx = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "tok_ok", "domain": ".yangkeduo.com"}],
        page=page,
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx))

    summary = mod.run_inspection(
        [
            {"group_order_id": gid_link, "entry_type": "link", "share_text": "https://file-link.pinduoduo.com/abc"},
            {"group_order_id": gid_poster, "entry_type": "poster", "share_text": ""},
        ],
        profile_dir=prof,
        data_dir=data_dir,
        interval_sec=0.0,
    )
    assert summary["ok"] is True
    assert summary["resolved"] == 2
    assert summary["full"] == 1
    assert summary["active"] == 1
    assert page.goto_calls == [
        f"https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id={gid_link}",
        f"https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id={gid_poster}",
    ]
    assert (data_dir / "screenshots" / f"{gid_link}.png").is_file()
    assert (data_dir / "screenshots" / f"{gid_poster}.png").is_file()
    rec_poster = json.loads((data_dir / "records" / f"{gid_poster}.json").read_text(encoding="utf-8"))
    assert rec_poster["entry_type"] == "poster"
    assert rec_poster["inspect_mode"] == "direct_gid"
    assert rec_poster["goods_name"] == "东方甄选纯牛奶"


def test_numeric_gid_mismatch_fail_closed_and_remain_sync(tmp_path: Path) -> None:
    # 1. 数字主键与页面/URL 团单号不一致必须 Fail-Closed 拒绝下架和更新人数
    mismatch = {
        "ok": True,
        "group_order_id": "3523444480950352077",
        "pdd_group_order_id": "3523999999999999999",
        "url_group_order_id": "3523999999999999999",
        "status": "full",
        "raw_group_status": 1,
        "pdd_raw": _make_pdd_raw(goods_name="串单商品", pdd_gid="3523999999999999999", group_status=1),
    }
    assert mod.is_verified_takedown_candidate(mismatch) == (False, "", "")
    assert mod.is_verified_remain_update_candidate(mismatch) == (False, 0)

    # 2. 仍在拼且 groupRemainCount 与云端不一致 -> 同步 remain_people；一致或缺失则跳过
    rec_changed_path = tmp_path / "tok_REM1.json"
    rec_changed = {
        "ok": True,
        "group_order_id": "tok_REM1",
        "pdd_group_order_id": "3523499269039061034",
        "status": "active",
        "raw_group_status": 0,
        "remain_people": 1,
        "expire_time": 2000000000,
        "cloud_meta": {"group_order_id": "tok_REM1", "remain_people": 2},
        "pdd_raw": {
            "goodsInfo": {"goodsId": 5608, "goodsName": "达意卫生纸"},
            "groupInfo": {
                "groupOrderId": "3523499269039061034",
                "customerNum": 3,
                "groupRemainCount": 1,
                "groupStatus": 0,
                "expireTime": 2000000000,
            },
        },
        "record_file": str(rec_changed_path),
    }
    mod.atomic_write_json(rec_changed_path, rec_changed)

    rec_same = {
        "ok": True,
        "group_order_id": "tok_SAME",
        "pdd_group_order_id": "3523499269039061035",
        "status": "active",
        "raw_group_status": 0,
        "remain_people": 2,
        "expire_time": 2000000000,
        "cloud_meta": {"group_order_id": "tok_SAME", "remain_people": 2},
        "pdd_raw": {
            "goodsInfo": {"goodsId": 5609, "goodsName": "相同人数"},
            "groupInfo": {
                "groupOrderId": "3523499269039061035",
                "customerNum": 3,
                "groupRemainCount": 2,
                "groupStatus": 0,
                "expireTime": 2000000000,
            },
        },
    }
    rec_no_count = {
        "ok": True,
        "group_order_id": "tok_NOREQ",
        "pdd_group_order_id": "3523499269039061036",
        "status": "active",
        "raw_group_status": 0,
        "remain_people": 1,
        "expire_time": 2000000000,
        "cloud_meta": {"group_order_id": "tok_NOREQ", "remain_people": 2},
        "pdd_raw": {
            "goodsInfo": {"goodsId": 5610, "goodsName": "缺groupRemainCount"},
            "groupInfo": {"groupOrderId": "3523499269039061036", "customerNum": 3, "groupStatus": 0, "expireTime": 2000000000},
        },
    }

    assert mod.is_verified_remain_update_candidate(rec_changed, now_ts=1796650000) == (True, 1)
    assert mod.is_verified_remain_update_candidate(rec_same, now_ts=1796650000) == (False, 0)
    assert mod.is_verified_remain_update_candidate(rec_no_count, now_ts=1796650000) == (False, 0)

    col_dry = _FakeMongoCol({"tok_REM1": {"group_order_id": "tok_REM1", "group_status": "active", "remain_people": 2}})
    rep_dry = mod.sync_cloud_takedowns(
        [rec_changed, rec_same, rec_no_count],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=True,
        client_factory=lambda _u: _FakeMongoClient(col_dry),
    )
    assert rep_dry["remain_candidates"] == 1
    assert rep_dry["remain_would_update"] == 1
    assert rep_dry["remain_updated"] == 0
    assert col_dry.docs["tok_REM1"]["remain_people"] == 2

    col_real = _FakeMongoCol({"tok_REM1": {"group_order_id": "tok_REM1", "group_status": "active", "remain_people": 2}})
    rep_real = mod.sync_cloud_takedowns(
        [rec_changed, rec_same, rec_no_count],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=False,
        client_factory=lambda _u: _FakeMongoClient(col_real),
    )
    assert rep_real["remain_updated"] == 1
    assert col_real.docs["tok_REM1"]["group_status"] == "active"
    assert col_real.docs["tok_REM1"]["remain_people"] == 1
    assert json.loads(rec_changed_path.read_text(encoding="utf-8"))["cloud_takedown"]["action"] == "remain_updated"


def test_subject_multi_goods_group_parse_and_fail_closed_takedown() -> None:
    subject_raw = {
        "store": {
            "goodsInfo": {},
            "groupInfo": {
                "groupOrderId": "3524276069153012359",
                "groupOrderType": 1,
                "customerNum": 4,
                "memberNumWithoutPromote": 4,
                "groupStatus": 1,
                "expireTime": 2000000000,
                "groupUserList": [
                    {
                        "nickName": "兔子橙女士",
                        "isOwner": True,
                        "thumbUrl": "https://img.pddpic.com/owner_meatball.jpeg",
                    }
                ],
                "subjectGroupGoodsList": [
                    {
                        "goodsId": 111111,
                        "goodsName": "其他可选商品A",
                        "hdThumbUrl": "https://img.pddpic.com/other_a.jpeg",
                        "activityPrice": 1850,
                        "originPrice": 6900,
                        "groupOrderPriceReduce": 5050,
                    },
                    {
                        "goodsId": 973286630707,
                        "goodsName": "汕和臻丸 2斤潮汕牛肉丸",
                        "brandName": "汕和臻丸",
                        "hdThumbUrl": "https://img.pddpic.com/owner_meatball.jpeg",
                        "activityPrice": 1410,
                        "originPrice": 5960,
                        "groupOrderPriceReduce": 4550,
                        "salesTip": "已拼2万+包",
                    },
                ],
            },
        }
    }
    final_url = (
        "https://mobile.yangkeduo.com/pincard_ask.html"
        "?group_order_id=3524276069153012359&_ex_pcode=oGayN7329euXu"
    )
    parsed = mod.parse_pdd_group_payload(subject_raw, final_url=final_url, now_ts=1796650000)
    assert parsed["goods_id"] == "973286630707"
    assert parsed["goods_name"] == "汕和臻丸 2斤潮汕牛肉丸"
    assert parsed["brand_name"] == "汕和臻丸"
    assert parsed["group_price"] == 14.1
    assert parsed["origin_price"] == 59.6
    assert parsed["price_reduce"] == 45.5
    assert parsed["status"] == "full"
    assert parsed["remain_people"] == 0

    record = {
        "ok": True,
        "group_order_id": "tok_oGayN7329euXu",
        "share_code": "oGayN7329euXu",
        "url_pcode": "oGayN7329euXu",
        "url_group_order_id": "3524276069153012359",
        **parsed,
        "pdd_raw": mod.extract_compact_pdd_raw(subject_raw),
    }
    assert mod.is_verified_takedown_candidate(record) == (True, "full", "pdd_verified_full")

    # Fail-Closed: 主题团缺 groupUserList / subjectGroupGoodsList / groupOrderId 必须拒绝下架
    no_users = json.loads(json.dumps(record))
    no_users["pdd_raw"]["groupInfo"]["groupUserList"] = []
    assert mod.is_verified_takedown_candidate(no_users) == (False, "", "")

    no_goods_list = json.loads(json.dumps(record))
    no_goods_list["pdd_raw"]["groupInfo"]["subjectGroupGoodsList"] = []
    assert mod.is_verified_takedown_candidate(no_goods_list) == (False, "", "")

    no_raw_gid = json.loads(json.dumps(record))
    no_raw_gid["pdd_raw"]["groupInfo"]["groupOrderId"] = ""
    assert mod.is_verified_takedown_candidate(no_raw_gid) == (False, "", "")


def test_fetch_cloud_active_tokens_prioritizes_pending_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [
        {"group_order_id": "tok_IDLE0001", "entry_type": "token", "is_local_user": True, "source": "user_text", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "pending_claim_count": 0, "share_text": "1:/⇥IDLE0001⇤"},
        {"group_order_id": "tok_IDLE0002", "entry_type": "token", "is_local_user": True, "source": "user_text", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "pending_claim_count": 0, "share_text": "1:/⇥IDLE0002⇤"},
        {"group_order_id": "tok_PEND0001", "entry_type": "token", "is_local_user": True, "source": "user_text", "group_status": "active", "user_takedown": False, "remaining_seconds": 3600, "pending_claim_count": 2, "share_text": "1:/⇥PEND0001⇤"},
    ]

    class _HttpResp:
        status_code = 200
        def raise_for_status(self) -> None: pass
        def json(self) -> Dict[str, Any]:
            return {"status": "success", "data": {"items": items}}

    class _FakeSession:
        def __init__(self) -> None: self.trust_env = True
        def get(self, _u: str, params: Dict[str, Any], headers: Dict[str, str], timeout: int) -> _HttpResp:
            return _HttpResp() if int(params["offset"]) == 0 else type("Empty", (), {"status_code": 200, "raise_for_status": lambda s: None, "json": lambda s: {"status": "success", "data": {"items": []}}})()
        def close(self) -> None: pass

    monkeypatch.setattr(mod.requests, "Session", _FakeSession)
    tasks, stats = mod.fetch_cloud_active_tokens(source="local", limit=2)
    assert [t["group_order_id"] for t in tasks] == ["tok_PEND0001", "tok_IDLE0001"]
    assert stats["matched"] == 2


def test_sync_cloud_takedowns_parallel_auto_verify_and_fault_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    mw_dir = str(mod.MOBILE_WEB_DIR)
    if mw_dir not in sys.path:
        sys.path.insert(0, mw_dir)
    from tests.test_group_help import _MemoryCollection

    groups_col = _MemoryCollection()
    groups_col.insert_one({
        "group_order_id": "tok_AV_FULL",
        "group_status": "active",
        "remain_people": 1,
        "owner_uid": "u_av_owner",
        "escrow_cards": 3,
        "reward_per_helper": 1,
        "created_at": 1796600000.0,
        "confirmed_helpers": [],
    })
    claims_col = _MemoryCollection()
    claims_col.insert_one({"claim_id": "cl_match", "group_order_id": "tok_AV_FULL", "owner_uid": "u_av_owner", "helper_uid": "u_av_h1", "helper_pdd_nick": "实名帮拼人", "reward_cards": 1, "status": "pending", "created_at": 1796600100.0})
    claims_col.insert_one({"claim_id": "cl_wait", "group_order_id": "tok_AV_FULL", "owner_uid": "u_av_owner", "helper_uid": "u_av_h2", "helper_pdd_nick": "未知马甲", "reward_cards": 1, "status": "pending", "created_at": 1796600200.0})
    users_col = _MemoryCollection()
    users_col.insert_one({"uid": "u_av_owner", "help_card_balance": 1, "help_card_frozen": 3})
    users_col.insert_one({"uid": "u_av_h1", "help_card_balance": 4, "help_card_frozen": 0})

    class _AuxClient:
        def __init__(self) -> None:
            self._db = {
                mod.CLOUD_GROUP_COLLECTION: groups_col,
                mod.CLOUD_CLAIMS_COLLECTION: claims_col,
                mod.CLOUD_USERS_COLLECTION: users_col,
            }
        def __getitem__(self, _name: str) -> Dict[str, Any]:
            return self._db
        def close(self) -> None:
            pass

    rec_path = tmp_path / "tok_AV_FULL.json"
    record = {
        "ok": True,
        "group_order_id": "tok_AV_FULL",
        "pdd_group_order_id": "3524276069153099001",
        "status": "full",
        "raw_group_status": 1,
        "record_file": str(rec_path),
        "pdd_raw": {
            "goodsInfo": {"goodsId": 1001, "goodsName": "并行审卡商品"},
            "groupInfo": {
                "groupOrderId": "3524276069153099001",
                "customerNum": 3,
                "groupStatus": 1,
                "groupUserList": [
                    {"nickName": "团长", "isOwner": True, "payTime": 1796600010},
                    {"nickName": "实名帮拼人", "isOwner": False, "payTime": 1796600120},
                ],
            },
        },
    }

    # 1. auto_verify_claims=False 跳过并行审卡
    rep_disabled = mod.sync_cloud_takedowns(
        [dict(record)],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=True,
        auto_verify_claims=False,
        client_factory=lambda _u: _AuxClient(),
    )
    assert rep_disabled["auto_verify_candidates"] == 0
    assert rep_disabled["auto_verify_would_verify"] == 0

    # 2. dry_run=True 预览即将通过 1 笔，不写库
    rep_dry = mod.sync_cloud_takedowns(
        [dict(record)],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=True,
        auto_verify_claims=True,
        client_factory=lambda _u: _AuxClient(),
    )
    assert rep_dry["auto_verify_would_verify"] == 1
    assert claims_col.find_one({"claim_id": "cl_match"})["status"] == "pending"

    # 3. dry_run=False：先审过 cl_match 并给 h1 发 1 卡、立即驳回名单中未查到的 cl_wait，再下架满员团并退回全部无人占用的 2 张托管卡给团长
    rep_apply = mod.sync_cloud_takedowns(
        [dict(record)],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=False,
        auto_verify_claims=True,
        client_factory=lambda _u: _AuxClient(),
    )
    assert rep_apply["auto_verify_verified"] == 1
    assert rep_apply["auto_verify_rejected"] == 1
    assert rep_apply["updated"] == 1
    assert claims_col.find_one({"claim_id": "cl_match"})["status"] == "confirmed"
    assert claims_col.find_one({"claim_id": "cl_match"})["resolve_source"] == "pdd_auto_verify"
    assert claims_col.find_one({"claim_id": "cl_wait"})["status"] == "rejected"
    assert claims_col.find_one({"claim_id": "cl_wait"})["resolve_source"] == "pdd_auto_reject"
    assert users_col.find_one({"uid": "u_av_h1"})["help_card_balance"] == 5
    from repositories.group_help_ledger import calc_owner_escrowed_cards, refund_unreserved_escrow

    # 原托管 3 张 -> 发给 h1 用掉 1 张 -> cl_wait 未查到直接驳回 -> 剩余 2 张先保留 30 分钟补领宽限期
    assert users_col.find_one({"uid": "u_av_owner"})["help_card_balance"] == 1
    assert calc_owner_escrowed_cards(groups_col, "u_av_owner") == 2
    g_after = groups_col.find_one({"group_order_id": "tok_AV_FULL"})
    assert g_after["group_status"] == "full"
    assert float(g_after["closed_at"]) > 0
    assert g_after["pre_takedown_remain"] == 1
    assert g_after["escrow_cards"] == 2
    assert g_after["reward_per_helper"] == 1

    # 推进超过 30 分钟宽限期后，剩余 2 张无人占用的托管卡自动退回团长可用余额 (1+2=3)
    refunded_after_grace = refund_unreserved_escrow(
        groups_col,
        claims_col,
        users_col,
        group_order_id="tok_AV_FULL",
        now_ts=float(g_after["closed_at"]) + 1805.0,
    )
    assert refunded_after_grace == 2
    assert users_col.find_one({"uid": "u_av_owner"})["help_card_balance"] == 3
    assert calc_owner_escrowed_cards(groups_col, "u_av_owner") == 0
    assert groups_col.find_one({"group_order_id": "tok_AV_FULL"})["escrow_cards"] == 0

    # 4. 故障隔离：即使自动审核内部抛异常，主链路下架与 CLI --no-auto-verify 依然照常完成
    groups_col.update_one({"group_order_id": "tok_AV_FULL"}, {"$set": {"group_status": "active", "remain_people": 1}})
    monkeypatch.setattr(mod, "_load_auto_verify_helpers", lambda: (_ for _ in ()).throw(RuntimeError("mock auto fail")))
    rep_isolated = mod.sync_cloud_takedowns(
        [dict(record)],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=False,
        auto_verify_claims=True,
        client_factory=lambda _u: _AuxClient(),
    )
    assert rep_isolated["updated"] == 1
    assert groups_col.find_one({"group_order_id": "tok_AV_FULL"})["group_status"] == "full"

    # 验证 CLI --no-auto-verify 透传 auto_verify_claims=False
    captured_args: Dict[str, Any] = {}
    monkeypatch.setattr(mod, "fetch_cloud_active_tokens", lambda **_kw: ([{"token": "tok_X", "group_order_id": "tok_X"}], {"scanned": 1, "matched": 1}))
    def _fake_run(_tasks: Any, **kw: Any) -> Dict[str, Any]:
        captured_args.update(kw)
        return {"total": 1, "ok": 1, "resolved": 1, "failed": 0, "aborted_reason": "", "status_counts": {"active": 1}, "items": [], "takedown_report": {"updated": 0}}
    monkeypatch.setattr(mod, "run_inspection", _fake_run)
    rc = mod.main(["--dir", str(tmp_path / "cli_prof"), "--data-dir", str(tmp_path / "cli_data"), "--once", "--no-takedown", "--no-auto-verify", "--no-screenshot", "--json"])
    assert rc == 0
    assert captured_args["auto_verify_claims"] is False


def test_fast_claim_auto_verifier_triggers_backoff_resubmit_budget_and_full_group(
    tmp_path: Path,
) -> None:
    import sys
    mw_dir = str(mod.MOBILE_WEB_DIR)
    if mw_dir not in sys.path:
        sys.path.insert(0, mw_dir)
    from tests.test_group_help import _MemoryCollection

    groups_col = _MemoryCollection()
    claims_col = _MemoryCollection()
    users_col = _MemoryCollection()

    class _FastClient:
        def __init__(self) -> None:
            self._db = {
                mod.CLOUD_GROUP_COLLECTION: groups_col,
                mod.CLOUD_CLAIMS_COLLECTION: claims_col,
                mod.CLOUD_USERS_COLLECTION: users_col,
            }
        def __getitem__(self, _name: str) -> Dict[str, Any]:
            return self._db
        def close(self) -> None:
            pass

    now_box = [1796700000.0]
    inspected_batches: List[List[str]] = []

    verifier = mod.FastClaimAutoVerifier(
        run_inspect_fn=lambda tasks: inspected_batches.append([t["group_order_id"] for t in tasks]) or {"ok": True, "resolved": len(tasks)},
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        max_per_hour=4,
        retry_delays=(45, 180),
        max_batch=5,
        client_factory=lambda _u: _FastClient(),
        now_fn=lambda: now_box[0],
    )

    # 1. 无待审申请时绝不触发浏览器
    assert verifier.poll_once() is None
    assert inspected_batches == []

    # 2. 同时存在 active 团和刚已满但仍有托管卡的 full 团 -> 立即一起拉取核对
    groups_col.insert_one({"group_order_id": "tok_F_ACT", "group_status": "active", "parse_status": "parsed", "escrow_cards": 2, "share_code": "FACT11", "share_text": "1:/⇥FACT11⇤ 商品A"})
    groups_col.insert_one({"group_order_id": "tok_F_FULL", "group_status": "full", "parse_status": "parsed", "escrow_cards": 1, "share_code": "FFULL22", "share_text": "1:/⇥FFULL22⇤ 商品B"})
    claims_col.insert_one({"claim_id": "cf_1", "group_order_id": "tok_F_ACT", "status": "pending", "resubmit_count": 0, "created_at": 1796699900.0})
    claims_col.insert_one({"claim_id": "cf_2", "group_order_id": "tok_F_FULL", "status": "pending", "resubmit_count": 0, "created_at": 1796699910.0})

    res1 = verifier.poll_once()
    assert res1 is not None
    assert inspected_batches[-1] == ["tok_F_ACT", "tok_F_FULL"]

    # 3. 10秒后无变动 -> 受 45s 退避保护，不重复打拼多多
    now_box[0] += 10
    assert verifier.poll_once() is None

    # 4. 46秒后进入第 2 次快查重试
    now_box[0] += 36
    assert verifier.poll_once() is not None
    assert len(inspected_batches) == 2

    # 5. 帮拼人立刻改昵称重交 (resubmit_count 0->1) 打破 180s 退避冷却，立即触发（但此时已用掉 2+2=4 次小时预算，先 verify 仅拿前几个不超预算）
    now_box[0] += 5
    claims_col.update_one({"claim_id": "cf_1"}, {"$set": {"resubmit_count": 1}})
    claims_col.update_one({"claim_id": "cf_2"}, {"$set": {"status": "confirmed"}})
    # 过去 1 小时已消耗 4 次达到 max_per_hour=4 上限 -> 自动限流缓行
    assert verifier.poll_once() is None

    # 推进 1 小时后释放预算，新签名立即可检
    now_box[0] += 3605
    assert verifier.poll_once() is not None
    assert inspected_batches[-1] == ["tok_F_ACT"]

    # 6. 验证 sync_cloud_takedowns 在已满(full)团单通过快车道自动核对后，顺手退回剩余多余托管卡
    groups_col.insert_one({
        "group_order_id": "tok_F_REF",
        "group_status": "full",
        "remain_people": 0,
        "owner_uid": "u_f_own",
        "escrow_cards": 3,
        "reward_per_helper": 1,
        "created_at": 1796600000.0,
        "confirmed_helpers": [],
    })
    claims_col.insert_one({"claim_id": "cf_ref_1", "group_order_id": "tok_F_REF", "owner_uid": "u_f_own", "helper_uid": "u_f_h1", "helper_pdd_nick": "快车道拼友", "reward_cards": 1, "status": "pending", "created_at": 1796600100.0})
    users_col.insert_one({"uid": "u_f_own", "help_card_balance": 1, "help_card_frozen": 3})
    users_col.insert_one({"uid": "u_f_h1", "help_card_balance": 4, "help_card_frozen": 0})
    full_rec = {
        "ok": True,
        "group_order_id": "tok_F_REF",
        "pdd_group_order_id": "3524276069153077777",
        "status": "full",
        "raw_group_status": 1,
        "pdd_raw": {
            "goodsInfo": {"goodsId": 1009, "goodsName": "已满团快查商品"},
            "groupInfo": {
                "groupOrderId": "3524276069153077777",
                "customerNum": 3,
                "groupStatus": 1,
                "groupUserList": [
                    {"nickName": "团长", "isOwner": True, "payTime": 1796600010},
                    {"nickName": "快车道拼友", "isOwner": False, "payTime": 1796600150},
                ],
            },
        },
    }
    rep_ref = mod.sync_cloud_takedowns(
        [full_rec],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=False,
        auto_verify_claims=True,
        client_factory=lambda _u: _FastClient(),
    )
    assert rep_ref["auto_verify_verified"] == 1
    assert users_col.find_one({"uid": "u_f_h1"})["help_card_balance"] == 5
    from repositories.group_help_ledger import calc_owner_escrowed_cards

    # 该团原本已是 full 状态，核过 1 张后剩余 2 张无人占用的托管卡应立刻退回给团长 (1+2=3)
    assert users_col.find_one({"uid": "u_f_own"})["help_card_balance"] == 3
    assert calc_owner_escrowed_cards(groups_col, "u_f_own") == 0
    assert groups_col.find_one({"group_order_id": "tok_F_REF"})["escrow_cards"] == 0

    # 7. 新人首单待审申请(is_starter_bonus=True)即使团单 escrow_cards=0 也要进入快车道；普通 0 卡申请继续跳过
    groups_col.insert_one({"group_order_id": "tok_F_ST0", "group_status": "active", "parse_status": "parsed", "escrow_cards": 0, "share_code": "FST001", "share_text": "1:/⇥FST001⇤ 新人首单团"})
    groups_col.insert_one({"group_order_id": "tok_F_NO0", "group_status": "active", "parse_status": "parsed", "escrow_cards": 0, "share_code": "FNO001", "share_text": "1:/⇥FNO001⇤ 普通无卡团"})
    claims_col.insert_one({"claim_id": "cf_st0", "group_order_id": "tok_F_ST0", "status": "pending", "resubmit_count": 0, "is_starter_bonus": True, "created_at": 1796699950.0})
    claims_col.insert_one({"claim_id": "cf_no0", "group_order_id": "tok_F_NO0", "status": "pending", "resubmit_count": 0, "is_starter_bonus": False, "created_at": 1796699955.0})
    now_box[0] += 3605
    res_st = verifier.poll_once()
    assert res_st is not None
    assert "tok_F_ST0" in inspected_batches[-1]
    assert "tok_F_NO0" not in inspected_batches[-1]

    # 8. sync_cloud_takedowns 并行审卡：无论 0 托管新手单还是有卡团长单，有效名单未查到一律立即驳回（无 45s 延迟、无冗余 hint）
    import time as _time
    fresh_claim_ts = _time.time() - 5.0
    claims_col.update_one(
        {"claim_id": "cf_st0"},
        {"$set": {"helper_pdd_nick": "虚假卡漏洞号", "created_at": fresh_claim_ts, "updated_at": fresh_claim_ts}},
    )
    groups_col.insert_one({
        "group_order_id": "tok_F_OWN_KEEP",
        "group_status": "active",
        "parse_status": "parsed",
        "owner_uid": "u_f_own",
        "escrow_cards": 1,
        "reward_per_helper": 1,
        "created_at": fresh_claim_ts - 10,
        "confirmed_helpers": [],
    })
    claims_col.insert_one({
        "claim_id": "cf_own_keep",
        "group_order_id": "tok_F_OWN_KEEP",
        "owner_uid": "u_f_own",
        "helper_uid": "u_f_h2",
        "helper_pdd_nick": "未匹配但有托管卡号",
        "reward_cards": 1,
        "is_starter_bonus": False,
        "status": "pending",
        "created_at": fresh_claim_ts,
    })
    rej_rec_st = {
        "ok": True,
        "group_order_id": "tok_F_ST0",
        "pdd_group_order_id": "3524276069153088801",
        "status": "active",
        "raw_group_status": 0,
        "pdd_raw": {
            "goodsInfo": {"goodsId": 1010, "goodsName": "新手防薅测试团"},
            "groupInfo": {
                "groupOrderId": "3524276069153088801",
                "customerNum": 2,
                "groupStatus": 0,
                "groupUserList": [{"nickName": "普通团长", "isOwner": True, "payTime": int(fresh_claim_ts - 5)}],
            },
        },
    }
    rej_rec_own = {
        "ok": True,
        "group_order_id": "tok_F_OWN_KEEP",
        "pdd_group_order_id": "3524276069153088802",
        "status": "full",
        "raw_group_status": 1,
        "pdd_raw": {
            "goodsInfo": {"goodsId": 1011, "goodsName": "团长有卡保底团"},
            "groupInfo": {
                "groupOrderId": "3524276069153088802",
                "customerNum": 2,
                "groupStatus": 1,
                "groupUserList": [{"nickName": "放卡团长", "isOwner": True, "payTime": int(fresh_claim_ts - 5)}],
            },
        },
    }
    rep_rej = mod.sync_cloud_takedowns(
        [rej_rec_st, rej_rec_own],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=False,
        auto_verify_claims=True,
        client_factory=lambda _u: _FastClient(),
    )
    assert rep_rej["auto_verify_rejected"] == 2
    assert rep_rej["auto_verify_verified"] == 0
    assert claims_col.find_one({"claim_id": "cf_st0"})["status"] == "rejected"
    assert claims_col.find_one({"claim_id": "cf_st0"})["resolve_source"] == "pdd_auto_reject"
    assert claims_col.find_one({"claim_id": "cf_own_keep"})["status"] == "rejected"
    assert claims_col.find_one({"claim_id": "cf_own_keep"})["resolve_source"] == "pdd_auto_reject"
    # 刚刚满员（30 分钟补领期内）保留 1 张托管卡不提前清零，避免刚付款的拼友领不到卡
    assert groups_col.find_one({"group_order_id": "tok_F_OWN_KEEP"})["escrow_cards"] == 1


def test_run_daemon_loop_dual_cadence_fast_poll_and_risk_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. 双轨模式：常规巡检等待期间触发多次快车道轻轮询，且快车道偶发异常不拖垮主循环
    fast_hits: List[int] = []
    def _fast_flaky() -> Optional[Dict[str, Any]]:
        fast_hits.append(len(fast_hits) + 1)
        if len(fast_hits) == 1:
            raise RuntimeError("transient fast poll err")
        return None

    rc_dual = mod.run_daemon_loop(
        run_once_fn=lambda _c: {"ok": True, "error_code": ""},
        cycle_seconds=3,
        max_cycles=2,
        fast_poll_fn=_fast_flaky,
        fast_poll_seconds=1,
        data_dir=tmp_path / "d_dual",
    )
    assert rc_dual == 0
    assert len(fast_hits) >= 2

    # 2. 快车道中触发风控拦截 RISK_BLOCKED 必须立刻熔断退出码 3
    d_risk = tmp_path / "d_fast_risk"
    rc_fast_risk = mod.run_daemon_loop(
        run_once_fn=lambda _c: {"ok": True, "error_code": ""},
        cycle_seconds=10,
        max_cycles=3,
        fast_poll_fn=lambda: {"ok": False, "error_code": "RISK_BLOCKED", "message": "快车道触发验证"},
        fast_poll_seconds=1,
        fast_only=True,
        data_dir=d_risk,
    )
    assert rc_fast_risk == 3
    assert json.loads((d_risk / "latest_summary.json").read_text(encoding="utf-8"))["daemon_stopped_reason"].startswith("RISK_BLOCKED")

    # 3. 快车道中账号掉线 ACCOUNT_OFFLINE 必须立刻停机退出码 2
    rc_fast_off = mod.run_daemon_loop(
        run_once_fn=lambda _c: {"ok": True, "error_code": ""},
        fast_poll_fn=lambda: {"ok": False, "error_code": "ACCOUNT_OFFLINE", "message": "账号掉线"},
        fast_poll_seconds=1,
        fast_only=True,
        data_dir=tmp_path / "d_fast_off",
    )
    assert rc_fast_off == 2

    # 4. CLI --fast-only --once 单轮透传验证
    seen_fast_tasks: List[List[Dict[str, Any]]] = []
    class _FakeFastVerifier:
        def __init__(self, **kw: Any) -> None:
            self._fn = kw["run_inspect_fn"]
        def poll_once(self) -> Dict[str, Any]:
            return self._fn([{"group_order_id": "tok_CLI_FAST", "inspect_mode": "token", "share_text": "1:/⇥CLIFAST⇤"}])
    cli_kw: Dict[str, Any] = {}
    def _fake_inspect(tasks: List[Dict[str, Any]], **kw: Any) -> Dict[str, Any]:
        seen_fast_tasks.append(tasks)
        cli_kw.update(kw)
        return {"ok": True, "total": len(tasks), "resolved": len(tasks), "items": []}

    monkeypatch.setattr(mod, "FastClaimAutoVerifier", _FakeFastVerifier)
    monkeypatch.setattr(mod, "run_inspection", _fake_inspect)
    rc_cli = mod.main([
        "--dir", str(tmp_path / "cli_fp"),
        "--data-dir", str(tmp_path / "cli_fd"),
        "--fast-only",
        "--once",
        "--json",
    ])
    assert rc_cli == 0
    assert seen_fast_tasks[0][0]["group_order_id"] == "tok_CLI_FAST"
    assert cli_kw["auto_verify_claims"] is True
    assert cli_kw["save_screenshot"] is False
    assert cli_kw["write_summary"] is False


def test_fast_claim_auto_verifier_persists_state_across_processes(tmp_path: Path) -> None:
    """验证调度器每 8 秒拉起独立 `--fast-only --once` 短进程时，冷却退避、重交破冰与小时限额可通过 state_file 跨进程持久化。"""
    import sys
    mw_dir = str(mod.MOBILE_WEB_DIR)
    if mw_dir not in sys.path:
        sys.path.insert(0, mw_dir)
    from tests.test_group_help import _MemoryCollection

    groups_col = _MemoryCollection()
    claims_col = _MemoryCollection()
    groups_col.insert_one({"group_order_id": "tok_PERSIST1", "group_status": "active", "parse_status": "parsed", "escrow_cards": 2, "share_code": "PERS11", "share_text": "1:/⇥PERS11⇤ 持久化商品"})
    claims_col.insert_one({"claim_id": "cl_p1", "group_order_id": "tok_PERSIST1", "status": "pending", "resubmit_count": 0, "created_at": 1796800000.0})

    class _FastClient:
        def __init__(self) -> None:
            self._db = {mod.CLOUD_GROUP_COLLECTION: groups_col, mod.CLOUD_CLAIMS_COLLECTION: claims_col}
        def __getitem__(self, _n: str) -> Dict[str, Any]:
            return self._db
        def close(self) -> None:
            pass

    state_file = tmp_path / "fast_verify_state.json"
    now_box = [1796800100.0]
    runs: List[List[str]] = []

    def _make_verifier(*, dry_run: bool = False) -> mod.FastClaimAutoVerifier:
        return mod.FastClaimAutoVerifier(
            run_inspect_fn=lambda tasks: runs.append([t["group_order_id"] for t in tasks]) or {"ok": True, "resolved": len(tasks)},
            cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
            max_per_hour=2,
            retry_delays=(45, 180),
            state_file=state_file,
            dry_run=dry_run,
            client_factory=lambda _u: _FastClient(),
            now_fn=lambda: now_box[0],
        )

    # 1. dry_run=True 不落盘污染正式状态
    assert _make_verifier(dry_run=True).poll_once() is not None
    assert not state_file.exists()

    # 2. 进程 A 首次命中即检并落盘 state_file
    assert _make_verifier().poll_once() is not None
    assert len(runs) == 2
    assert state_file.is_file()

    # 3. 8 秒后进程 B（全新实例）读取 state_file，命中 45s 退避冷却，跳过不拉浏览器
    now_box[0] += 8
    assert _make_verifier().poll_once() is None
    assert len(runs) == 2

    # 4. 改昵称重交 (resubmit_count 0->1) -> 进程 C 立刻打破退避冷却触发第 2 次真实核对
    now_box[0] += 5
    claims_col.update_one({"claim_id": "cl_p1"}, {"$set": {"resubmit_count": 1}})
    assert _make_verifier().poll_once() is not None
    assert len(runs) == 3

    # 5. 已用完 max_per_hour=2 次预算 -> 再新增第 2 笔也被全新实例跨进程限流拦截
    now_box[0] += 5
    claims_col.insert_one({"claim_id": "cl_p2", "group_order_id": "tok_PERSIST1", "status": "pending", "resubmit_count": 0, "created_at": 1796800115.0})
    assert _make_verifier().poll_once() is None


def test_inspect_single_token_waits_for_group_info_and_fast_verifier_retries_unknown(
    tmp_path: Path,
) -> None:
    # 1. URL 跳到 pincard_ask.html 时，前两次仅含 search 页 rawData，第三次响应才带上 groupInfo -> 必须等到真实 groupInfo 且免除无截图多余静置
    wait_calls: List[int] = []
    listeners: Dict[str, List[Any]] = {}

    class _FakeResp:
        def __init__(self, url: str, html: str) -> None:
            self.url = url
            self.headers = {"content-type": "text/html; charset=utf-8"}
            self._html = html

        def text(self) -> str:
            return self._html

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id=123"
            self._dom_html = '<script>window.rawData = {"store": {"search": true}};</script>'

        def on(self, event: str, fn: Any) -> None:
            listeners.setdefault(event, []).append(fn)

        def remove_listener(self, event: str, fn: Any) -> None:
            arr = listeners.get(event) or []
            if fn in arr:
                arr.remove(fn)

        def goto(self, _url: str, **_kwargs: Any) -> None:
            return None

        def content(self) -> str:
            return self._dom_html

        def wait_for_timeout(self, ms: int) -> None:
            wait_calls.append(int(ms))
            if len(wait_calls) == 3:
                resp = _FakeResp(
                    self.url,
                    '<script>window.rawData = {"store": {"goodsInfo": {"goodsId": 88, "goodsName": "等数据面粉"}, "groupInfo": {"groupOrderId": "123", "groupStatus": 0, "customerNum": 2, "groupUserList": [{"nickName": "团长", "isOwner": true}]}}};</script>',
                )
                for fn in list(listeners.get("response") or []):
                    fn(resp)

    res = mod.inspect_single_token_on_page(
        _FakePage(),
        {"group_order_id": "tok_RACE1", "share_code": "RACE1", "share_text": "1:/⇥RACE1⇤ 测试"},
        screenshots_dir=None,
        render_settle_ms=1200,
        raw_wait_ms=4000,
    )
    assert res["ok"] is True
    assert res["status"] == "active"
    assert res["pdd_raw"]["groupInfo"]["groupOrderId"] == "123"
    assert len(res["pdd_raw"]["groupInfo"]["groupUserList"]) == 1
    assert wait_calls == [200, 200, 200]

    # 2. FastClaimAutoVerifier 对偶发 unknown/unresolved 给予最多 2 次 +12s 短补偿重查，达到上限后恢复 45s 正常退避保护限流
    import sys as _sys
    mw_dir = str(mod.MOBILE_WEB_DIR)
    if mw_dir not in _sys.path:
        _sys.path.insert(0, mw_dir)
    from tests.test_group_help import _MemoryCollection

    groups_col = _MemoryCollection()
    claims_col = _MemoryCollection()
    groups_col.insert_one({
        "group_order_id": "tok_F_UNK",
        "group_status": "active",
        "parse_status": "parsed",
        "escrow_cards": 1,
        "share_code": "FUNK11",
        "share_text": "1:/⇥FUNK11⇤ 瞬态空页团",
    })
    claims_col.insert_one({
        "claim_id": "cl_unk1",
        "group_order_id": "tok_F_UNK",
        "status": "pending",
        "resubmit_count": 0,
        "created_at": 1796900000.0,
    })

    class _FastClient:
        def __init__(self) -> None:
            self._db = {mod.CLOUD_GROUP_COLLECTION: groups_col, mod.CLOUD_CLAIMS_COLLECTION: claims_col}

        def __getitem__(self, _n: str) -> Dict[str, Any]:
            return self._db

        def close(self) -> None:
            pass

    now_box = [1796900010.0]
    unk_runs: List[float] = []
    state_file = tmp_path / "unk_state.json"

    def _make_unk_verifier() -> mod.FastClaimAutoVerifier:
        return mod.FastClaimAutoVerifier(
            run_inspect_fn=lambda tasks: unk_runs.append(now_box[0])
            or {"ok": True, "items": [{"group_order_id": t["group_order_id"], "status": "unknown"} for t in tasks]},
            cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
            max_per_hour=10,
            retry_delays=(45, 180),
            state_file=state_file,
            client_factory=lambda _u: _FastClient(),
            now_fn=lambda: now_box[0],
        )

    assert _make_unk_verifier().poll_once() is not None
    assert len(unk_runs) == 1
    now_box[0] += 8.0
    assert _make_unk_verifier().poll_once() is None  # < 12s
    now_box[0] += 4.0  # +12s 第 1 次短补偿重查
    assert _make_unk_verifier().poll_once() is not None
    assert len(unk_runs) == 2
    now_box[0] += 12.0  # +12s 第 2 次短补偿重查，耗尽 transient_retries=2 上限并落入正常 45s 退避
    assert _make_unk_verifier().poll_once() is not None
    assert len(unk_runs) == 3
    now_box[0] += 20.0  # 受 45s 正常退避约束，不能无休止刷拼多多
    assert _make_unk_verifier().poll_once() is None
    assert len(unk_runs) == 3

    # 3. 待审期间帮拼人自助改名（nick_edit_count 0 -> 1）应立即打破退避冷却重抓一次
    claims_col.update_one(
        {"claim_id": "cl_unk1"},
        {"$set": {"nick_edit_count": 1, "helper_pdd_nick": "修正后的真实名字"}},
    )
    assert _make_unk_verifier().poll_once() is not None
    assert len(unk_runs) == 4


def test_psnl_verification_detected_as_risk_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert mod.is_risk_or_block_url("https://mobile.yangkeduo.com/psnl_verification.html?VerifyAuthToken=abc") is True
    assert mod.is_risk_or_block_url("https://mobile.yangkeduo.com/search_result.html?search_key=verification") is False

    prof = tmp_path / "prof_psnl"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")

    def _to_psnl(_u: str, pg: _FakePage, _ls: List[Callable[..., None]]) -> None:
        pg.url = "https://mobile.yangkeduo.com/psnl_verification.html?VerifyAuthToken=xyz123"

    page = _FakePage(route_handler=_to_psnl)
    ctx = _FakeContext(
        initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}],
        page=page,
    )
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx))

    summary = mod.run_inspection(
        [
            {"group_order_id": "tok_PSNL1", "share_code": "PSNL1", "share_text": "1:/⇥PSNL1⇤"},
            {"group_order_id": "tok_PSNL2", "share_code": "PSNL2", "share_text": "2:/⇥PSNL2⇤"},
        ],
        profile_dir=prof,
        data_dir=tmp_path / "data_psnl",
        save_screenshot=False,
        interval_sec=0.0,
    )
    assert summary["ok"] is False
    assert summary["risk_blocked"] is True
    assert summary["error_code"] == "RISK_BLOCKED"
    assert len(page.goto_calls) == 1


def test_pure_token_reuses_cached_pdd_gid_as_direct_gid_and_survives_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prof = tmp_path / "prof_cache"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "data_cache"
    pdd_gid = "3524204472391644011"
    state_box = {"mode": "active"}

    def _route(url: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        if state_box["mode"] == "unresolved":
            pg.url = "https://mobile.yangkeduo.com/index.html"
            return
        dest = f"https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id={pdd_gid}"
        pg.url = dest
        g_status = 1 if state_box["mode"] == "full" else 0
        rem_cnt = 0 if state_box["mode"] == "full" else 1
        html = (
            "<html><script>window.rawData="
            + json.dumps({
                "store": {
                    "goodsInfo": {"goodsId": 666, "goodsName": "缓存直连测试商品", "activityPrice": "15.8"},
                    "groupInfo": {
                        "groupOrderId": pdd_gid,
                        "customerNum": 3,
                        "memberNumWithoutPromote": 3 if g_status == 1 else 2,
                        "groupRemainCount": rem_cnt,
                        "groupStatus": g_status,
                        "expireTime": 2000000000,
                    },
                }
            }, ensure_ascii=False)
            + ";</script></html>"
        )
        for cb in ls:
            cb(_FakeResp(dest, html))

    task = {
        "group_order_id": "tok_CACHE1",
        "entry_type": "token",
        "share_code": "CACHE1",
        "share_text": "7:/⇥CACHE1⇤ 缓存测试",
    }

    # 1. 首次巡检走 search_result.html 解出 19 位 pdd_group_order_id 并缓存
    page1 = _FakePage(route_handler=_route)
    ctx1 = _FakeContext(initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}], page=page1)
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx1))
    s1 = mod.run_inspection([task], profile_dir=prof, data_dir=data_dir, save_screenshot=False, interval_sec=0.0)
    assert s1["ok"] is True
    assert s1["resolved"] == 1
    assert "search_result.html" in page1.goto_calls[0]
    rec1 = json.loads((data_dir / "records" / "tok_CACHE1.json").read_text(encoding="utf-8"))
    assert rec1["cached_pdd_group_order_id"] == pdd_gid

    # 2. 第二次巡检自动升级为 direct_gid 直连 pincard_ask.html（0 次 search_result.html）且保持主键与可下架证据
    state_box["mode"] = "full"
    page2 = _FakePage(route_handler=_route)
    ctx2 = _FakeContext(initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}], page=page2)
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx2))
    s2 = mod.run_inspection([task], profile_dir=prof, data_dir=data_dir, save_screenshot=False, interval_sec=0.0)
    assert s2["ok"] is True
    assert s2["full"] == 1
    assert page2.goto_calls == [
        f"https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id={pdd_gid}"
    ]
    rec2 = json.loads((data_dir / "records" / "tok_CACHE1.json").read_text(encoding="utf-8"))
    assert rec2["group_order_id"] == "tok_CACHE1"
    assert rec2["entry_type"] == "token"
    assert rec2["inspect_mode"] == "direct_gid"
    assert rec2["cached_pdd_group_order_id"] == pdd_gid
    assert mod._has_verified_pdd_proof(rec2) is True
    assert mod.is_verified_takedown_candidate(rec2) == (True, "full", "pdd_verified_full")

    # 3. 即使第 3 次遭遇瞬态失败（NOT_JUMPED_TO_GROUP），也不得抹除 cached_pdd_group_order_id，第 4 次仍直连
    state_box["mode"] = "unresolved"
    page3 = _FakePage(route_handler=_route)
    ctx3 = _FakeContext(initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}], page=page3)
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx3))
    s3 = mod.run_inspection([task], profile_dir=prof, data_dir=data_dir, save_screenshot=False, interval_sec=0.0)
    assert s3["unresolved"] == 1
    rec3 = json.loads((data_dir / "records" / "tok_CACHE1.json").read_text(encoding="utf-8"))
    assert rec3["ok"] is False
    assert rec3["cached_pdd_group_order_id"] == pdd_gid

    state_box["mode"] = "active"
    page4 = _FakePage(route_handler=_route)
    ctx4 = _FakeContext(initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}], page=page4)
    monkeypatch.setattr(mod, "sync_playwright", lambda: _FakePlaywrightCM(ctx4))
    s4 = mod.run_inspection([task], profile_dir=prof, data_dir=data_dir, save_screenshot=False, interval_sec=0.0)
    assert s4["active"] == 1
    assert "pincard_ask.html" in page4.goto_calls[0]
    assert "search_result.html" not in page4.goto_calls[0]

    # 4. Fail-Closed：缓存单号与真实页面团单号不一致必须拒认；不同口令码不得复用缓存单号
    mismatch_rec = dict(rec2, pdd_group_order_id="3524999999999999999")
    assert mod._has_verified_pdd_proof(mismatch_rec) is False
    assert mod._extract_cached_pdd_group_id(rec2, share_code="OTHER999") == ""


def test_filter_due_cloud_tasks_event_driven_quiet_hours_and_zero_chrome_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import datetime

    data_dir = tmp_path / "throttle_data"
    records_dir = data_dir / "records"
    records_dir.mkdir(parents=True)

    day_now = datetime(2026, 12, 8, 14, 0, 0, tzinfo=mod._BEIJING_TZ).timestamp()
    quiet_now = datetime(2026, 12, 9, 3, 0, 0, tzinfo=mod._BEIJING_TZ).timestamp()

    def _write_rec(gid: str, *, checked_ts: float, clicks: Optional[int] = 0, feedback: Optional[int] = 0, pending: Optional[int] = 0, expire_time: Optional[int] = None, error_code: str = "", ok: bool = True) -> None:
        meta: Dict[str, Any] = {"group_order_id": gid}
        if clicks is not None:
            meta["click_count"] = clicks
        if feedback is not None:
            meta["feedback_count"] = feedback
        if pending is not None:
            meta["pending_claim_count"] = pending
        iso_checked = datetime.fromtimestamp(checked_ts, tz=mod.timezone.utc).isoformat().replace("+00:00", "Z")
        rec: Dict[str, Any] = {
            "ok": ok,
            "error_code": error_code,
            "group_order_id": gid,
            "checked_at": iso_checked,
            "cloud_meta": meta,
        }
        if expire_time is not None:
            rec["expire_time"] = expire_time
        mod.atomic_write_json(records_dir / f"{gid}.json", rec)

    def _task(gid: str, *, clicks: int = 0, feedback: int = 0, pending: int = 0) -> Dict[str, Any]:
        return {
            "group_order_id": gid,
            "entry_type": "link",
            "inspect_mode": "direct_gid",
            "cloud_meta": {
                "group_order_id": gid,
                "click_count": clicks,
                "feedback_count": feedback,
                "pending_claim_count": pending,
            },
        }

    # 1. 新团即使凌晨 3 点也立即查
    assert mod.evaluate_cloud_task_due(_task("3524000000000000001"), records_dir=records_dir, now_ts=quiet_now) == (True, "new_group")

    # 2. 闲置团 20 分钟内跳过，超过 3 小时(10800s)白天兜底放行，凌晨 3 点静默跳过
    _write_rec("3524000000000000002", checked_ts=day_now - 1200)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000002"), records_dir=records_dir, now_ts=day_now) == (False, "idle_cooldown")
    _write_rec("3524000000000000003", checked_ts=day_now - 10801)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000003"), records_dir=records_dir, now_ts=day_now) == (True, "idle_recheck")
    _write_rec("3524000000000000004", checked_ts=quiet_now - 5 * 3600)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000004"), records_dir=records_dir, now_ts=quiet_now) == (False, "quiet_hours")

    # 3. 点击/反馈变动：30s 防抖跳过，60s 后即使凌晨也立即触发 user_activity
    _write_rec("3524000000000000005", checked_ts=quiet_now - 30, clicks=1, feedback=0)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000005", clicks=2), records_dir=records_dir, now_ts=quiet_now) == (False, "cooldown_debounce")
    _write_rec("3524000000000000006", checked_ts=quiet_now - 90, clicks=1, feedback=0)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000006", clicks=2), records_dir=records_dir, now_ts=quiet_now) == (True, "user_activity")
    assert mod.evaluate_cloud_task_due(_task("3524000000000000006", clicks=1, feedback=1), records_dir=records_dir, now_ts=quiet_now) == (True, "user_activity")

    # 4. 待审申请变动立即触发 new_claim；无变动 10 分钟跳过，31 分钟白天兜底放行，凌晨静默
    _write_rec("3524000000000000007", checked_ts=quiet_now - 120, pending=0)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000007", pending=1), records_dir=records_dir, now_ts=quiet_now) == (True, "new_claim")
    _write_rec("3524000000000000008", checked_ts=day_now - 600, pending=1)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000008", pending=1), records_dir=records_dir, now_ts=day_now) == (False, "pending_cooldown")
    _write_rec("3524000000000000009", checked_ts=day_now - 1860, pending=1)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000009", pending=1), records_dir=records_dir, now_ts=day_now) == (True, "pending_claim_recheck")
    _write_rec("3524000000000000010", checked_ts=quiet_now - 1860, pending=1)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000010", pending=1), records_dir=records_dir, now_ts=quiet_now) == (False, "quiet_hours")

    # 5. 跨过真实过期时间(expire_time + 60)仅触发一次 expiry_crossed，过后不再重复触发
    _write_rec("3524000000000000011", checked_ts=quiet_now - 900, expire_time=int(quiet_now - 100))
    assert mod.evaluate_cloud_task_due(_task("3524000000000000011"), records_dir=records_dir, now_ts=quiet_now) == (True, "expiry_crossed")
    _write_rec("3524000000000000012", checked_ts=quiet_now - 300, expire_time=int(quiet_now - 500))
    assert mod.evaluate_cloud_task_due(_task("3524000000000000012"), records_dir=records_dir, now_ts=quiet_now) == (False, "quiet_hours")

    # 6. 老版本无统计键记录不得误触发变动；掉线/风控恢复后立刻重查；force=True 全部放行
    _write_rec("3524000000000000013", checked_ts=day_now - 600, clicks=None, feedback=None, pending=None)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000013", clicks=5, feedback=1, pending=1), records_dir=records_dir, now_ts=day_now) == (False, "pending_cooldown")
    _write_rec("3524000000000000014", checked_ts=day_now - 10, error_code="ACCOUNT_OFFLINE", ok=False)
    assert mod.evaluate_cloud_task_due(_task("3524000000000000014"), records_dir=records_dir, now_ts=day_now) == (True, "retry_after_abort")

    due_forced, skipped_forced = mod.filter_due_cloud_tasks([_task("3524000000000000002")], data_dir=data_dir, force=True, now_ts=day_now)
    assert len(due_forced) == 1 and skipped_forced == []

    # 7. CLI --once 集成验证：全部被保号冷却跳过时，0 次调用 sync_playwright，exit=0；加 --force 则放行
    prof = tmp_path / "cli_prof_throttle"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    gid_cool = "3524000000000000099"
    _write_rec(gid_cool, checked_ts=mod.time.time() - 600)

    monkeypatch.setattr(
        mod,
        "fetch_cloud_active_tokens",
        lambda **_kw: ([_task(gid_cool)], {"scanned": 1, "pages": 1, "matched": 1}),
    )
    pw_calls = {"n": 0}

    def _count_pw() -> _FakePlaywrightCM:
        pw_calls["n"] += 1
        dest = f"https://mobile.yangkeduo.com/pincard_ask.html?group_order_id={gid_cool}"
        html = f'<html><script>window.rawData={{"store":{{"goodsInfo":{{"goodsId":9,"goodsName":"强制巡检商品"}},"groupInfo":{{"groupOrderId":"{gid_cool}","customerNum":2,"groupRemainCount":1,"groupStatus":0,"expireTime":2000000000}}}}}};</script></html>'
        return _FakePlaywrightCM(
            _FakeContext(
                initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}],
                page=_FakePage(route_handler=lambda _u, pg, ls: (setattr(pg, "url", dest), [cb(_FakeResp(dest, html)) for cb in ls])),
            )
        )

    monkeypatch.setattr(mod, "sync_playwright", _count_pw)
    rc_skip = mod.main(["--dir", str(prof), "--data-dir", str(data_dir), "--once", "--no-takedown", "--json"])
    assert rc_skip == 0
    out_skip = json.loads(capsys.readouterr().out)
    assert out_skip["total"] == 0
    assert out_skip["skipped_idle"] == 1
    assert pw_calls["n"] == 0

    rc_force = mod.main(["--dir", str(prof), "--data-dir", str(data_dir), "--once", "--no-takedown", "--force", "--no-screenshot", "--interval", "0", "--json"])
    assert rc_force == 0
    out_force = json.loads(capsys.readouterr().out)
    assert out_force["resolved"] == 1
    assert pw_calls["n"] == 1


def test_phase4_fast_lane_full_grace_screenshot_preserve_and_cloud_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys as _sys
    mw_dir = str(mod.MOBILE_WEB_DIR)
    if mw_dir not in _sys.path:
        _sys.path.insert(0, mw_dir)
    from tests.test_group_help import _MemoryCollection

    # 1. 快车道放行「刚满员 30 分钟宽限期内仍持有真实 escrow_cards」的补交申请，严格从真实托管池扣卡；无托管非新手团绝不凭空印卡
    groups_col = _MemoryCollection()
    claims_col = _MemoryCollection()
    users_col = _MemoryCollection()
    import time as _time
    live_now = _time.time()
    groups_col.insert_one({
        "group_order_id": "tok_GRACE_FULL",
        "group_status": "full",
        "parse_status": "parsed",
        "owner_uid": "u_g_own",
        "escrow_cards": 2,
        "reward_per_helper": 1,
        "reward_budget_cards": 2,
        "share_code": "GRACE1",
        "share_text": "1:/⇥GRACE1⇤ 满员宽限商品",
        "created_at": live_now - 300.0,
        "closed_at": live_now - 60.0,
        "confirmed_helpers": [],
    })
    groups_col.insert_one({
        "group_order_id": "tok_GRACE_ZERO",
        "group_status": "full",
        "parse_status": "parsed",
        "owner_uid": "u_g_own",
        "escrow_cards": 0,
        "reward_per_helper": 1,
        "reward_budget_cards": 2,
        "share_code": "GRACE0",
        "share_text": "1:/⇥GRACE0⇤ 已退卡零托管商品",
        "created_at": live_now - 300.0,
        "closed_at": live_now - 60.0,
        "confirmed_helpers": [],
    })
    claims_col.insert_one({
        "claim_id": "cl_grace_1",
        "group_order_id": "tok_GRACE_FULL",
        "owner_uid": "u_g_own",
        "helper_uid": "u_g_h1",
        "helper_pdd_nick": "宽限期真拼友",
        "reward_cards": 1,
        "is_starter_bonus": False,
        "status": "pending",
        "created_at": live_now - 30.0,
    })
    claims_col.insert_one({
        "claim_id": "cl_grace_zero",
        "group_order_id": "tok_GRACE_ZERO",
        "owner_uid": "u_g_own",
        "helper_uid": "u_g_h1",
        "helper_pdd_nick": "零托管测试号",
        "reward_cards": 1,
        "is_starter_bonus": False,
        "status": "pending",
        "created_at": live_now - 20.0,
    })
    users_col.insert_one({"uid": "u_g_own", "help_card_balance": 0})
    users_col.insert_one({"uid": "u_g_h1", "help_card_balance": 0})

    class _Client:
        def __init__(self) -> None:
            self._db = {
                mod.CLOUD_GROUP_COLLECTION: groups_col,
                mod.CLOUD_CLAIMS_COLLECTION: claims_col,
                mod.CLOUD_USERS_COLLECTION: users_col,
            }
        def __getitem__(self, _n: str) -> Dict[str, Any]:
            return self._db
        def close(self) -> None:
            pass

    picked: List[List[str]] = []
    verifier = mod.FastClaimAutoVerifier(
        run_inspect_fn=lambda tasks: picked.append([t["group_order_id"] for t in tasks]) or {"ok": True},
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        client_factory=lambda _u: _Client(),
        now_fn=lambda: 1796600200.0,
    )
    assert verifier.poll_once() is not None
    # 仅挑有真实 escrow_cards 的 tok_GRACE_FULL，自动跳过 escrow_cards==0 的 tok_GRACE_ZERO
    assert picked == [["tok_GRACE_FULL"]]

    rec = {
        "ok": True,
        "group_order_id": "tok_GRACE_FULL",
        "pdd_group_order_id": "3524999888777666555",
        "hd_thumb_url": "https://img.pddpic.com/goods/grace.jpg",
        "h5_join_url": "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3524999888777666555",
        "status": "full",
        "raw_group_status": 1,
        "pdd_raw": {
            "goodsInfo": {"goodsId": 2001, "goodsName": "满员宽限商品"},
            "groupInfo": {
                "groupOrderId": "3524999888777666555",
                "customerNum": 3,
                "groupStatus": 1,
                "groupUserList": [
                    {"nickName": "团长", "isOwner": True, "payTime": int(live_now - 200)},
                    {"nickName": "宽限期真拼友", "isOwner": False, "payTime": int(live_now - 100)},
                ],
            },
        },
    }
    rep = mod.sync_cloud_takedowns(
        [rec],
        cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
        dry_run=False,
        auto_verify_claims=True,
        client_factory=lambda _u: _Client(),
    )
    assert rep["auto_verify_verified"] == 1
    assert rep["metadata_updated"] == 1
    assert users_col.find_one({"uid": "u_g_h1"})["help_card_balance"] == 1
    assert users_col.find_one({"uid": "u_g_own"})["help_card_balance"] == 0
    g_doc = groups_col.find_one({"group_order_id": "tok_GRACE_FULL"})
    assert g_doc["escrow_cards"] == 1
    assert g_doc["pdd_group_order_id"] == "3524999888777666555"
    assert g_doc["hd_thumb_url"] == "https://img.pddpic.com/goods/grace.jpg"
    assert g_doc["h5_join_url"].endswith("group_order_id=3524999888777666555")

    # 2. 无截图快车道巡检保留已有截图路径，且 write_summary=False 绝不覆盖常规 latest_summary.json
    prof = tmp_path / "prof_p4"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "data_p4"
    existing_summary = {"sentinel": "keep_regular_summary", "total": 99}
    mod.atomic_write_json(data_dir / "latest_summary.json", existing_summary)

    gid = "3524999888777666555"
    def _route(url: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        pg.url = url
        html = (
            "<html><script>window.rawData="
            + json.dumps({
                "store": {
                    "goodsInfo": {"goodsId": 2001, "goodsName": "保截图商品", "hdThumbUrl": "https://img.pddpic.com/keep.jpg"},
                    "groupInfo": {"groupOrderId": gid, "customerNum": 3, "groupRemainCount": 1, "groupStatus": 0, "expireTime": 2000000000},
                }
            }, ensure_ascii=False)
            + ";</script></html>"
        )
        for cb in ls:
            cb(_FakeResp(url, html))

    monkeypatch.setattr(
        mod,
        "sync_playwright",
        lambda: _FakePlaywrightCM(
            _FakeContext(
                initial_cookies=[{"name": "PDDAccessToken", "value": "ok", "domain": ".yangkeduo.com"}],
                page=_FakePage(route_handler=_route),
            )
        ),
    )
    # 先跑常规带截图巡检生成截图与记录
    mod.run_inspection(
        [{"group_order_id": gid, "entry_type": "link"}],
        profile_dir=prof,
        data_dir=data_dir,
        save_screenshot=True,
        write_summary=False,
        interval_sec=0.0,
    )
    shot_file = data_dir / "screenshots" / f"{gid}.png"
    assert shot_file.is_file()

    # 再跑快车道 save_screenshot=False, write_summary=False -> 必须保留原 screenshot_file 且不覆盖 latest_summary.json
    fast_sum = mod.run_inspection(
        [{"group_order_id": gid, "entry_type": "link"}],
        profile_dir=prof,
        data_dir=data_dir,
        save_screenshot=False,
        write_summary=False,
        interval_sec=0.0,
    )
    assert fast_sum["summary_file"] == ""
    rec_after = json.loads((data_dir / "records" / f"{gid}.json").read_text(encoding="utf-8"))
    assert rec_after["screenshot_file"] == str(shot_file)
    assert json.loads((data_dir / "latest_summary.json").read_text(encoding="utf-8")) == existing_summary


def test_fast_claim_auto_verifier_rolls_back_attempts_on_offline_risk_and_lock_error(
    tmp_path: Path,
) -> None:
    """验证快车道在账号掉线、风控中止或抢锁异常时自动回滚 attempts 与小时计数，恢复后立即可查绝不永久漏审。"""
    import sys as _sys
    mw_dir = str(mod.MOBILE_WEB_DIR)
    if mw_dir not in _sys.path:
        _sys.path.insert(0, mw_dir)
    from tests.test_group_help import _MemoryCollection

    groups_col = _MemoryCollection()
    claims_col = _MemoryCollection()
    groups_col.insert_one({
        "group_order_id": "tok_ROLLBACK1",
        "group_status": "active",
        "parse_status": "parsed",
        "escrow_cards": 1,
        "share_code": "ROLL01",
        "share_text": "1:/⇥ROLL01⇤ 回滚测试商品",
    })
    claims_col.insert_one({
        "claim_id": "cl_rb1",
        "group_order_id": "tok_ROLLBACK1",
        "status": "pending",
        "resubmit_count": 0,
        "nick_edit_count": 0,
        "created_at": 1797400000.0,
    })

    class _Client:
        def __init__(self) -> None:
            self._db = {mod.CLOUD_GROUP_COLLECTION: groups_col, mod.CLOUD_CLAIMS_COLLECTION: claims_col}
        def __getitem__(self, _n: str) -> Dict[str, Any]:
            return self._db
        def close(self) -> None:
            pass

    state_file = tmp_path / "rb_state.json"
    now_box = [1797400100.0]

    def _make(run_fn: Callable[[List[Dict[str, Any]]], Dict[str, Any]]) -> mod.FastClaimAutoVerifier:
        return mod.FastClaimAutoVerifier(
            run_inspect_fn=run_fn,
            cloud_mongo_uri="mongodb://127.0.0.1:27017/crawler_data",
            max_per_hour=3,
            retry_delays=(45, 180),
            state_file=state_file,
            client_factory=lambda _u: _Client(),
            now_fn=lambda: now_box[0],
        )

    # 1. 连续 3 次掉线、风控、抢锁异常，都不应消耗 attempts 或小时预算
    res_off = _make(lambda _t: {"ok": False, "offline": True, "error_code": "ACCOUNT_OFFLINE"}).poll_once()
    assert res_off and res_off["offline"] is True
    res_risk = _make(lambda _t: {"ok": False, "risk_blocked": True, "error_code": "RISK_BLOCKED"}).poll_once()
    assert res_risk and res_risk["risk_blocked"] is True
    with pytest.raises(RuntimeError, match="lock timeout"):
        _make(lambda _t: (_ for _ in ()).throw(RuntimeError("lock timeout"))).poll_once()

    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["group_state"] == {}
    assert saved["recent_checks"] == []

    # 2. 恢复正常后，同一签名立刻放行执行（未被误跳过），且此时才真正计入 1 次 attempts
    ran: List[List[str]] = []
    res_ok = _make(lambda tasks: ran.append([t["group_order_id"] for t in tasks]) or {"ok": True, "items": []}).poll_once()
    assert res_ok and res_ok["ok"] is True
    assert ran == [["tok_ROLLBACK1"]]
    saved_ok = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved_ok["group_state"]["tok_ROLLBACK1"]["attempts"] == 1
    assert len(saved_ok["recent_checks"]) == 1


def test_resolve_profile_dirs_and_account_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p1 = tmp_path / "acc_1"
    p2 = tmp_path / "acc_2"
    p3 = tmp_path / "acc_3"

    monkeypatch.delenv(mod.ENV_PROFILE_DIR, raising=False)
    monkeypatch.delenv(mod.ENV_PROFILE_DIRS, raising=False)
    monkeypatch.setitem(mod.INSPECTOR_CONFIG, "profile_dir", str(mod.DEFAULT_PROFILE_DIR))
    monkeypatch.setitem(mod.INSPECTOR_CONFIG, "profile_dirs", [str(p1), str(p2), str(p1)])

    dirs = mod.resolve_profile_dirs()
    assert dirs == [p1.resolve(), p2.resolve()]
    assert mod.select_profile_by_account(dirs, None) == (1, p1.resolve())
    assert mod.select_profile_by_account(dirs, 2) == (2, p2.resolve())
    with pytest.raises(ValueError, match="超出范围"):
        mod.select_profile_by_account(dirs, 3)

    # 环境变量 PDD_BROWSER_PROFILE_DIRS 优先于 INSPECTOR_CONFIG
    monkeypatch.setenv(mod.ENV_PROFILE_DIRS, f"{p2};{p3}")
    assert mod.resolve_profile_dirs() == [p2.resolve(), p3.resolve()]

    # 显式单目录参数只使用该目录
    assert mod.resolve_profile_dirs(explicit_dir=p3) == [p3.resolve()]
    # 显式多目录参数最高优先
    assert mod.resolve_profile_dirs(explicit_dir=p3, explicit_dirs=[p1, p3]) == [p1.resolve(), p3.resolve()]


def test_run_inspection_multi_account_failover_cooldown_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证多账号池：账号#1中途掉线自动切账号#2无缝接力、下轮直连账号#2免重试冷却号、全失效严格 Fail-Closed。"""
    p1 = tmp_path / "prof_1"
    p2 = tmp_path / "prof_2"
    for p in (p1, p2):
        p.mkdir()
        (p / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "pool_data"

    launched_dirs: List[Path] = []
    p1_calls = {"n": 0}

    def _html(gid_num: str, title: str) -> str:
        return (
            '<html><script>window.rawData={"store":{"goodsInfo":{"goodsId":99,'
            f'"goodsName":"{title}","activityPrice":"9.9","hdThumbUrl":"https://img.pddpic.com/g.jpg"}},'
            f'"groupInfo":{{"groupOrderId":"{gid_num}","customerNum":3,"memberNumWithoutPromote":2,'
            '"groupRemainCount":1,"groupStatus":0,"expireTime":2000000000}}};</script></html>'
        )

    def _route_p1(url: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        p1_calls["n"] += 1
        if p1_calls["n"] == 1:
            dest = "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3523186908735170001"
            pg.url = dest
            for cb in ls:
                cb(_FakeResp(dest, _html("3523186908735170001", "商品一")))
        else:
            pg.url = "https://mobile.yangkeduo.com/login.html"

    def _route_p2(url: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        gid_num = "3523186908735170002" if "TOK2" in url else "3523186908735170003"
        title = "商品二" if "TOK2" in url else "商品三"
        dest = f"https://mobile.yangkeduo.com/pincard_ask.html?group_order_id={gid_num}"
        pg.url = dest
        for cb in ls:
            cb(_FakeResp(dest, _html(gid_num, title)))

    def _fake_launch(_p: Any, prof: Path | str, **_kw: Any) -> _FakeContext:
        rp = Path(prof).resolve()
        launched_dirs.append(rp)
        if rp == p1.resolve():
            return _FakeContext(
                initial_cookies=[
                    {"name": "PDDAccessToken", "value": "tok1", "domain": ".yangkeduo.com"},
                    {"name": "pdd_user_id", "value": "111111", "domain": ".yangkeduo.com"},
                ],
                page=_FakePage(route_handler=_route_p1),
            )
        return _FakeContext(
            initial_cookies=[
                {"name": "PDDAccessToken", "value": "tok2", "domain": ".yangkeduo.com"},
                {"name": "pdd_user_id", "value": "222222", "domain": ".yangkeduo.com"},
            ],
            page=_FakePage(route_handler=_route_p2),
        )

    class _DummyPW:
        def __enter__(self) -> Any:
            return object()
        def __exit__(self, *_a: Any) -> bool:
            return False

    monkeypatch.setattr(mod, "sync_playwright", lambda: _DummyPW())
    monkeypatch.setattr(mod, "launch_pdd_context", _fake_launch)

    synced_batches: List[List[str]] = []
    monkeypatch.setattr(
        mod,
        "sync_cloud_takedowns",
        lambda recs, **_kw: synced_batches.append([r["group_order_id"] for r in recs]) or {"updated": 0},
    )

    tasks = [
        {"group_order_id": "tok_1", "share_code": "TOK1", "share_text": "1:/⇥TOK1⇤"},
        {"group_order_id": "tok_2", "share_code": "TOK2", "share_text": "2:/⇥TOK2⇤"},
        {"group_order_id": "tok_3", "share_code": "TOK3", "share_text": "3:/⇥TOK3⇤"},
    ]

    # 1. 第 1 轮：账号#1 完成第 1 条后在第 2 条掉线，自动无缝切账号#2 接力完成第 2、3 条
    s1 = mod.run_inspection(
        tasks,
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        sync_takedown=True,
    )
    assert s1["ok"] is True
    assert s1["resolved"] == 3
    assert s1["profile_dir"] == str(p2.resolve())
    assert s1["user_id"] == "222222"
    assert [it["group_order_id"] for it in s1["items"]] == ["tok_1", "tok_2", "tok_3"]
    assert synced_batches == [["tok_1", "tok_2", "tok_3"]]
    assert launched_dirs == [p1.resolve(), p2.resolve()]
    assert len(s1["tried_accounts"]) == 2
    assert s1["tried_accounts"][0]["status"] == "offline"
    assert s1["tried_accounts"][1]["status"] == "ok"

    # 2. 第 2 轮：账号#1 处于冷却中，应直接拉起账号#2，绝不再无效探测账号#1
    launched_dirs.clear()
    s2 = mod.run_inspection(
        [{"group_order_id": "tok_2", "share_code": "TOK2", "share_text": "2:/⇥TOK2⇤"}],
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
    )
    assert s2["ok"] is True
    assert launched_dirs == [p2.resolve()]

    # 3. 当账号#2 也触发风控拦截时，因账号#1 仍在冷却且未重新登录，必须严格 Fail-Closed 返回 RISK_BLOCKED 且不写云端
    launched_dirs.clear()
    synced_batches.clear()

    def _risk_launch(_p: Any, prof: Path | str, **_kw: Any) -> _FakeContext:
        launched_dirs.append(Path(prof).resolve())
        return _FakeContext(
            initial_cookies=[{"name": "PDDAccessToken", "value": "tok2", "domain": ".yangkeduo.com"}],
            page=_FakePage(route_handler=lambda _u, pg, _ls: setattr(pg, "url", "https://mobile.yangkeduo.com/verify.html")),
        )

    monkeypatch.setattr(mod, "launch_pdd_context", _risk_launch)
    s3 = mod.run_inspection(
        [{"group_order_id": "tok_2", "share_code": "TOK2", "share_text": "2:/⇥TOK2⇤"}],
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        sync_takedown=True,
    )
    assert s3["ok"] is False
    assert s3["risk_blocked"] is True
    assert s3["error_code"] == "RISK_BLOCKED"
    assert synced_batches == []
    assert launched_dirs == [p2.resolve()]


def test_cli_multi_account_check_and_login_clears_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证 CLI：--check 无 --dir 时检查整个账号列表；--login --account 2 登录指定槽位并清除冷却。"""
    p1 = tmp_path / "slot1"
    p2 = tmp_path / "slot2"
    p1.mkdir()
    (p1 / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "cli_pool"

    # 预设账号#2 曾处于掉线冷却中
    mod.update_account_pool_state(data_dir, p2, status="offline", cooldown_sec=3600)

    monkeypatch.setattr(
        mod,
        "check_pdd_login_status",
        lambda prof, **_kw: (
            {"ok": True, "online": True, "profile_dir": str(Path(prof).resolve()), "user_id": "1001", "error_code": "", "message": "在线"}
            if Path(prof).resolve() == p1.resolve()
            else {"ok": False, "online": False, "profile_dir": str(Path(prof).resolve()), "user_id": "", "error_code": "PROFILE_EMPTY", "message": "为空"}
        ),
    )
    rc_chk = mod.main([
        "--profile-dirs", f"{p1};{p2}",
        "--data-dir", str(data_dir),
        "--check", "--json",
    ])
    assert rc_chk == 0
    chk_out = json.loads(capsys.readouterr().out)
    assert chk_out["online"] is True
    assert chk_out["online_count"] == 1
    assert chk_out["total"] == 2
    assert len(chk_out["accounts"]) == 2

    # --login --account 2 精准定位第 2 个目录，登录成功后清除冷却
    seen_login: List[Path] = []
    monkeypatch.setattr(
        mod,
        "open_pdd_login_browser",
        lambda prof, **_kw: seen_login.append(Path(prof).resolve()) or {
            "ok": True, "profile_dir": str(Path(prof).resolve()), "logged_in": True, "user_id": "2002",
        },
    )
    rc_login = mod.main([
        "--profile-dirs", f"{p1};{p2}",
        "--data-dir", str(data_dir),
        "--login", "--account", "2", "--json",
    ])
    assert rc_login == 0
    assert seen_login == [p2.resolve()]
    st = mod.load_account_pool_state(data_dir)
    p2_entry = st["profiles"][mod._norm_profile_key(p2)]
    assert p2_entry["status"] == "ok"
    assert p2_entry["cooldown_until"] == 0
    assert p2_entry["user_id"] == "2002"
    assert p2_entry["last_alert_at"] == 0


def test_desktop_alert_on_failover_dedup_all_failed_and_recovery_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证账号掉线/风控时桌面弹窗：切换成功弹普通提醒、全部失效弹紧急提醒、冷却期不刷屏、重登后重置可再次提醒。"""
    p1 = tmp_path / "al_p1"
    p2 = tmp_path / "al_p2"
    for p in (p1, p2):
        p.mkdir()
        (p / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "al_data"

    # 预先记住账号#1 的拼多多 ID，验证掉线后即使 Cookie 已清空仍能准确展示账号 ID
    mod.update_account_pool_state(data_dir, p1, status="ok", user_id="4365968471")
    mod.update_account_pool_state(data_dir, p2, status="ok", user_id="4268018737684")

    html_ok = (
        '<html><script>window.rawData={"store":{"goodsInfo":{"goodsId":99,'
        '"goodsName":"测试商品","activityPrice":"9.9","hdThumbUrl":"https://img.pddpic.com/g.jpg"}},'
        '"groupInfo":{"groupOrderId":"3523186908735179999","customerNum":3,"memberNumWithoutPromote":2,'
        '"groupRemainCount":1,"groupStatus":0,"expireTime":2000000000}}};</script></html>'
    )

    def _ok_route(_u: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        dest = "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3523186908735179999"
        pg.url = dest
        for cb in ls:
            cb(_FakeResp(dest, html_ok))

    class _DummyPW:
        def __enter__(self) -> Any:
            return object()
        def __exit__(self, *_a: Any) -> bool:
            return False

    monkeypatch.setattr(mod, "sync_playwright", lambda: _DummyPW())

    # 1. 账号#1 掉线（无 Cookie），账号#2 接力成功 -> 弹 1 次非紧急提醒，包含账号#1 ID 与备用账号#2 ID
    def _launch_p1_off(_p: Any, prof: Path | str, **_kw: Any) -> _FakeContext:
        if Path(prof).resolve() == p1.resolve():
            return _FakeContext(initial_cookies=[], page=_FakePage())
        return _FakeContext(
            initial_cookies=[
                {"name": "PDDAccessToken", "value": "tok2", "domain": ".yangkeduo.com"},
                {"name": "pdd_user_id", "value": "4268018737684", "domain": ".yangkeduo.com"},
            ],
            page=_FakePage(route_handler=_ok_route),
        )

    monkeypatch.setattr(mod, "launch_pdd_context", _launch_p1_off)
    alerts: List[Dict[str, Any]] = []

    def _capture_alert(title: str, message: str, *, urgent: bool = False) -> bool:
        alerts.append({"title": title, "message": message, "urgent": urgent})
        return True

    task = [{"group_order_id": "tok_AL1", "share_code": "AL1", "share_text": "1:/⇥AL1⇤"}]
    s1 = mod.run_inspection(
        task,
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        notify_on_account_issue=True,
        alert_fn=_capture_alert,
    )
    assert s1["ok"] is True
    assert s1.get("desktop_alert_sent") is True
    assert len(alerts) == 1
    assert alerts[0]["urgent"] is False
    assert "4365968471" in alerts[0]["message"]
    assert "4268018737684" in alerts[0]["message"]
    assert "--login --account 1" in alerts[0]["message"]

    # 2. 冷却期内即便单独强制跑账号#1 也不得重复弹窗刷屏
    s1_dup = mod.run_inspection(
        task,
        profile_dir=p1,
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        notify_on_account_issue=True,
        alert_fn=_capture_alert,
    )
    assert s1_dup["ok"] is False
    assert s1_dup.get("desktop_alert_sent") is None
    assert len(alerts) == 1

    # 3. 随后账号#2 也触发风控拦截 -> 全部不可用，弹 1 次紧急提醒（urgent=True）
    def _launch_p2_risk(_p: Any, prof: Path | str, **_kw: Any) -> _FakeContext:
        return _FakeContext(
            initial_cookies=[
                {"name": "PDDAccessToken", "value": "tok2", "domain": ".yangkeduo.com"},
                {"name": "pdd_user_id", "value": "4268018737684", "domain": ".yangkeduo.com"},
            ],
            page=_FakePage(route_handler=lambda _u, pg, _ls: setattr(pg, "url", "https://mobile.yangkeduo.com/verify.html")),
        )

    monkeypatch.setattr(mod, "launch_pdd_context", _launch_p2_risk)
    s2 = mod.run_inspection(
        task,
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        notify_on_account_issue=True,
        alert_fn=_capture_alert,
    )
    assert s2["ok"] is False
    assert s2["error_code"] == "RISK_BLOCKED"
    assert s2.get("desktop_alert_sent") is True
    assert len(alerts) == 2
    assert alerts[1]["urgent"] is True
    assert "紧急" in alerts[1]["title"]
    assert "触发风控安全验证" in alerts[1]["message"]
    assert "4268018737684" in alerts[1]["message"]

    # 4. 账号#1 重新登录恢复后，last_alert_at 自动清零；将来再次掉线可立即重新弹窗提醒
    mod.update_account_pool_state(data_dir, p1, status="ok", user_id="4365968471", cooldown_sec=0.0)
    st_after = mod.load_account_pool_state(data_dir)
    assert st_after["profiles"][mod._norm_profile_key(p1)]["last_alert_at"] == 0


def test_launch_desktop_alert_detached_nonblocking_and_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证原生桌面弹窗：测试环境默认拦截、Windows 下独立进程防句柄继承、不加 MB_TOPMOST、支持 --no-alert。"""
    # 在 pytest 环境下默认不弹真窗
    assert mod.launch_desktop_alert("标题", "内容") is False

    # 模拟真实 Windows 运行态（移除 PYTEST_CURRENT_TEST）
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(mod.os, "name", "nt", raising=False)
    popen_calls: List[Dict[str, Any]] = []

    def _fake_popen(cmd: List[str], **kw: Any) -> object:
        popen_calls.append({"cmd": list(cmd), **kw})
        return object()

    monkeypatch.setattr(mod.subprocess, "Popen", _fake_popen)
    assert mod.launch_desktop_alert("账号提醒", "账号#1已掉线", urgent=False) is True
    assert mod.launch_desktop_alert("紧急提醒", "全部掉线", urgent=True) is True
    assert len(popen_calls) == 2

    c_warn = popen_calls[0]
    assert c_warn["stdin"] == mod.subprocess.DEVNULL
    assert c_warn["stdout"] == mod.subprocess.DEVNULL
    assert c_warn["stderr"] == mod.subprocess.DEVNULL
    assert c_warn["close_fds"] is True
    warn_flags = int(c_warn["cmd"][-1])
    assert warn_flags == (0x00000030 | 0x00010000)
    assert (warn_flags & 0x00040000) == 0  # 绝不加 MB_TOPMOST

    urg_flags = int(popen_calls[1]["cmd"][-1])
    assert urg_flags == (0x00000010 | 0x00010000)
    assert (urg_flags & 0x00040000) == 0

    # CLI 默认开启桌面提醒，传 --no-alert 时透传 False
    captured_kw: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        mod,
        "fetch_cloud_active_tokens",
        lambda **_kw: ([{"group_order_id": "tok_A", "share_code": "A", "share_text": "1:/⇥A⇤"}], {"scanned": 1, "matched": 1}),
    )
    monkeypatch.setattr(
        mod,
        "run_inspection",
        lambda _tasks, **kw: captured_kw.append(kw) or {"ok": True, "error_code": "", "resolved": 1, "items": []},
    )
    prof = tmp_path / "p_cli"
    prof.mkdir()
    (prof / "Local State").write_text("{}", encoding="utf-8")
    assert mod.main(["--dir", str(prof), "--data-dir", str(tmp_path / "d1"), "--once", "--no-takedown", "--json"]) == 0
    assert captured_kw[-1]["notify_on_account_issue"] is True
    assert mod.main(["--dir", str(prof), "--data-dir", str(tmp_path / "d2"), "--once", "--no-takedown", "--no-alert", "--json"]) == 0
    assert captured_kw[-1]["notify_on_account_issue"] is False


def test_account_profile_nickname_extraction_display_and_alert_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证从 personal.html 自动解析拼多多昵称、切换账号不沿用旧昵称、仅缺昵称时补采以及弹窗可读展示。"""
    # 1. 解析真实 SSR personal.html 结构、DOM 兜底与未登录拦截
    ssr_html = (
        '<html><script>window.rawData={"stores":{"store":{"userInfo":'
        '{"uid":"4268018737684","nickname":"好价商品","has_app":true}}}};</script></html>'
    )
    assert mod.extract_pdd_account_profile_from_html(ssr_html) == {
        "nickname": "好价商品",
        "user_id": "4268018737684",
    }
    dom_html = '<html><body><p class="nickname">张小花 &amp; 买菜</p></body></html>'
    assert mod.extract_pdd_account_profile_from_html(dom_html) == {
        "nickname": "张小花 & 买菜",
        "user_id": "",
    }
    offline_html = '<html><body><p class="nickname">点击登录</p></body></html>'
    assert mod.extract_pdd_account_profile_from_html(offline_html) == {
        "nickname": "",
        "user_id": "",
    }

    # 1b. 同源页面优先走真 Chrome in-page fetch，避免独立 APIRequestContext 被风控挂起
    class _EvalPage:
        url = "https://mobile.yangkeduo.com/orders.html"
        def __init__(self) -> None:
            self.eval_calls = 0
        def evaluate(self, _script: str, _timeout: int = 8000) -> Dict[str, Any]:
            self.eval_calls += 1
            return {"status": 200, "url": mod.PDD_PERSONAL_URL, "text": ssr_html}

    class _NeverCalledReq:
        def get(self, *_a: Any, **_kw: Any) -> Any:
            raise AssertionError("in-page fetch 已成功，不应再走 context.request.get")

    eval_pg = _EvalPage()
    fake_ctx = _FakeContext()
    fake_ctx.request = _NeverCalledReq()  # type: ignore[attr-defined]
    assert mod.fetch_pdd_account_profile(fake_ctx, eval_pg) == {
        "nickname": "好价商品",
        "user_id": "4268018737684",
    }
    assert eval_pg.eval_calls == 1

    # 2. 展示标签格式校验
    assert (
        mod.format_account_display_tag(nickname="好价商品", user_id="4268018737684")
        == "好价商品 | ID:4268018737684"
    )
    assert mod.format_account_display_tag(user_id="4365968471") == "ID:4365968471"

    # 3. 账号池状态：掉线保留旧昵称；同槽位换不同 user_id 绝不沿用旧昵称
    data_dir = tmp_path / "nick_pool"
    p1 = tmp_path / "p1"
    p2 = tmp_path / "p2"
    for p in (p1, p2):
        p.mkdir()
        (p / "Local State").write_text("{}", encoding="utf-8")

    mod.update_account_pool_state(data_dir, p1, status="ok", user_id="4365968471", nickname="主力小明")
    mod.update_account_pool_state(data_dir, p1, status="offline", error="ACCOUNT_OFFLINE", cooldown_sec=3600)
    st1 = mod.load_account_pool_state(data_dir)["profiles"][mod._norm_profile_key(p1)]
    assert st1["user_id"] == "4365968471"
    assert st1["nickname"] == "主力小明"

    mod.update_account_pool_state(data_dir, p1, status="ok", user_id="999999999", nickname="", cooldown_sec=0.0)
    st1_switched = mod.load_account_pool_state(data_dir)["profiles"][mod._norm_profile_key(p1)]
    assert st1_switched["user_id"] == "999999999"
    assert st1_switched["nickname"] == ""

    # 4. 巡检自动补采昵称（仅首次缺昵称时请求 1 次 personal.html，后续轮次 0 请求）+ 掉线弹窗带昵称
    mod.update_account_pool_state(data_dir, p1, status="ok", user_id="4365968471", nickname="主力小明", cooldown_sec=0.0)
    mod.update_account_pool_state(data_dir, p2, status="ok", user_id="4268018737684", nickname="", cooldown_sec=0.0)

    personal_req_count = {"n": 0}

    class _FakeReq:
        def get(self, url: str, timeout: int = 8000) -> Any:
            personal_req_count["n"] += 1

            class _R:
                status = 200
                def __init__(self, u: str, body: str) -> None:
                    self.url = u
                    self._b = body
                def text(self) -> str:
                    return self._b

            return _R(url, ssr_html)

    html_ok = (
        '<html><script>window.rawData={"store":{"goodsInfo":{"goodsId":99,'
        '"goodsName":"测试商品","activityPrice":"9.9","hdThumbUrl":"https://img.pddpic.com/g.jpg"}},'
        '"groupInfo":{"groupOrderId":"3523186908735178888","customerNum":3,"memberNumWithoutPromote":2,'
        '"groupRemainCount":1,"groupStatus":0,"expireTime":2000000000}}};</script></html>'
    )

    def _ok_route(_u: str, pg: _FakePage, ls: List[Callable[..., None]]) -> None:
        dest = "https://mobile.yangkeduo.com/pincard_ask.html?group_order_id=3523186908735178888"
        pg.url = dest
        for cb in ls:
            cb(_FakeResp(dest, html_ok))

    class _DummyPW:
        def __enter__(self) -> Any:
            return object()
        def __exit__(self, *_a: Any) -> bool:
            return False

    def _launch_for_nick(_p: Any, prof: Path | str, **_kw: Any) -> _FakeContext:
        if Path(prof).resolve() == p1.resolve():
            return _FakeContext(initial_cookies=[], page=_FakePage())
        ctx = _FakeContext(
            initial_cookies=[
                {"name": "PDDAccessToken", "value": "tok2", "domain": ".yangkeduo.com"},
                {"name": "pdd_user_id", "value": "4268018737684", "domain": ".yangkeduo.com"},
            ],
            page=_FakePage(route_handler=_ok_route),
        )
        ctx.request = _FakeReq()  # type: ignore[attr-defined]
        return ctx

    monkeypatch.setattr(mod, "sync_playwright", lambda: _DummyPW())
    monkeypatch.setattr(mod, "launch_pdd_context", _launch_for_nick)

    alerts: List[Dict[str, Any]] = []
    task = [{"group_order_id": "tok_NK1", "share_code": "NK1", "share_text": "1:/⇥NK1⇤"}]
    s1 = mod.run_inspection(
        task,
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        notify_on_account_issue=True,
        alert_fn=lambda t, m, urgent=False: alerts.append({"title": t, "message": m, "urgent": urgent}) or True,
    )
    assert s1["ok"] is True
    assert s1["nickname"] == "好价商品"
    assert personal_req_count["n"] == 1
    assert len(alerts) == 1
    assert "主力小明 | ID:4365968471" in alerts[0]["message"]
    assert "好价商品 | ID:4268018737684" in alerts[0]["message"]

    # 下一轮账号#2 已缓存昵称 -> 不再重复打 personal.html
    s2 = mod.run_inspection(
        task,
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
    )
    assert s2["ok"] is True
    assert s2["nickname"] == "好价商品"
    assert personal_req_count["n"] == 1

    # 5. CLI --login --account 1 持久化昵称并恢复在线状态
    monkeypatch.setattr(
        mod,
        "open_pdd_login_browser",
        lambda prof, **_kw: {
            "ok": True,
            "profile_dir": str(Path(prof).resolve()),
            "logged_in": True,
            "user_id": "4365968471",
            "nickname": "主力小明",
        },
    )
    assert mod.main([
        "--profile-dirs", f"{p1};{p2}",
        "--data-dir", str(data_dir),
        "--login", "--account", "1", "--json",
    ]) == 0
    st_final = mod.load_account_pool_state(data_dir)["profiles"][mod._norm_profile_key(p1)]
    assert st_final["status"] == "ok"
    assert st_final["nickname"] == "主力小明"
    assert st_final["cooldown_until"] == 0
    _ = capsys.readouterr()


def test_unreadable_group_page_failover_alert_and_check_cooldown_preserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """第一性原理验证：落到多人团页却拿不到有效团信息 -> 一律判账号无效、自动切号并弹窗提醒，且不误杀遇假团单的健康号。"""
    # 1. is_unreadable_group_page 单一判定真值表
    restricted_normal = {
        "store": {
            "goodsInfo": {"goodsId": 1032239873120, "goodsName": None, "activityPrice": None, "isPriceHidden": True},
            "groupInfo": {"groupOrderId": "3537027787325862652", "groupOrderType": 0},
            "extraInfo": {"activityStatus": -8, "groupList": [], "btnText": "", "total": 0},
        }
    }
    restricted_subject = {
        "store": {
            "goodsInfo": {"goodsId": 973286630707, "goodsName": None, "isPriceHidden": True},
            "groupInfo": {"groupOrderId": "3524276069153012359", "groupOrderType": 1},
            "extraInfo": {"activityStatus": -5, "groupList": [], "btnText": "", "total": 0},
        }
    }
    future_unknown_blank = {
        "store": {"goodsInfo": {}, "groupInfo": {"groupOrderId": "3537027787325862652"}}
    }
    healthy_nonexistent = {
        "store": {
            "goodsInfo": {"goodsId": None, "goodsName": None, "isPriceHidden": None},
            "groupInfo": {"groupOrderId": "3537027787325862699", "groupOrderType": 1},
            "extraInfo": {"activityStatus": -8, "groupList": [], "btnText": "", "total": 0},
        }
    }
    healthy_active = {
        "store": {
            "goodsInfo": {"goodsId": 1032239873120, "goodsName": "赣南脐橙", "activityPrice": "8.5", "isPriceHidden": False},
            "groupInfo": {
                "groupOrderId": "3537027787325862652",
                "groupStatus": 0,
                "customerNum": 4,
                "memberNumWithoutPromote": 2,
                "groupRemainCount": 2,
                "groupUserList": [{"nickName": "7", "isOwner": True}, {"nickName": "好价商品", "isOwner": False}],
            },
            "extraInfo": {"activityStatus": 0, "total": 4},
        }
    }
    gid = "3537027787325862652"
    dest_url = f"https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id={gid}"

    assert mod.is_unreadable_group_page(restricted_normal, mod.parse_pdd_group_payload(restricted_normal, final_url=dest_url)) is True
    assert mod.is_unreadable_group_page(restricted_subject, mod.parse_pdd_group_payload(restricted_subject, final_url=dest_url)) is True
    assert mod.is_unreadable_group_page(future_unknown_blank, mod.parse_pdd_group_payload(future_unknown_blank, final_url=dest_url)) is True
    assert mod.is_unreadable_group_page(None, mod.parse_pdd_group_payload(None, final_url=dest_url)) is True
    assert mod.is_unreadable_group_page(healthy_nonexistent, mod.parse_pdd_group_payload(healthy_nonexistent, final_url=dest_url)) is False
    assert mod.is_unreadable_group_page(healthy_active, mod.parse_pdd_group_payload(healthy_active, final_url=dest_url)) is False

    # 2. 多账号自动切号与弹窗：账号#2 读不到多人团信息（含新型未知空页）-> 立刻切账号#1 并弹窗提醒
    p1 = tmp_path / "unr_p1"
    p2 = tmp_path / "unr_p2"
    for p in (p1, p2):
        p.mkdir()
        (p / "Local State").write_text("{}", encoding="utf-8")
    data_dir = tmp_path / "unr_data"
    mod.update_account_pool_state(data_dir, p1, status="ok", user_id="4365968471", nickname="拼多多用户")
    mod.update_account_pool_state(data_dir, p2, status="ok", user_id="4268018737684", nickname="好价商品", set_active=True)

    html_blank = f"<html><script>window.rawData={json.dumps(future_unknown_blank, ensure_ascii=False)};</script></html>"
    html_ok = f"<html><script>window.rawData={json.dumps(healthy_active, ensure_ascii=False)};</script></html>"
    html_missing = f"<html><script>window.rawData={json.dumps(healthy_nonexistent, ensure_ascii=False)};</script></html>"

    launched: List[Path] = []

    class _DummyPW:
        def __enter__(self) -> Any:
            return object()

        def __exit__(self, *_a: Any) -> bool:
            return False

    def _launch(_p: Any, prof: Path | str, **_kw: Any) -> _FakeContext:
        rp = Path(prof).resolve()
        launched.append(rp)
        if rp == p2.resolve():
            return _FakeContext(
                initial_cookies=[
                    {"name": "PDDAccessToken", "value": "tok2", "domain": ".yangkeduo.com"},
                    {"name": "pdd_user_id", "value": "4268018737684", "domain": ".yangkeduo.com"},
                ],
                page=_FakePage(
                    route_handler=lambda _u, pg, ls: (
                        setattr(pg, "url", dest_url),
                        [cb(_FakeResp(dest_url, html_blank)) for cb in ls],
                    )
                ),
            )
        return _FakeContext(
            initial_cookies=[
                {"name": "PDDAccessToken", "value": "tok1", "domain": ".yangkeduo.com"},
                {"name": "pdd_user_id", "value": "4365968471", "domain": ".yangkeduo.com"},
            ],
            page=_FakePage(
                route_handler=lambda _u, pg, ls: (
                    setattr(pg, "url", dest_url),
                    [cb(_FakeResp(dest_url, html_ok)) for cb in ls],
                )
            ),
        )

    monkeypatch.setattr(mod, "sync_playwright", lambda: _DummyPW())
    monkeypatch.setattr(mod, "launch_pdd_context", _launch)

    alerts: List[Dict[str, Any]] = []
    summary = mod.run_inspection(
        [{"group_order_id": gid, "entry_type": "link", "inspect_mode": "direct_gid"}],
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
        notify_on_account_issue=True,
        alert_fn=lambda t, m, urgent=False: alerts.append({"title": t, "message": m, "urgent": urgent}) or True,
    )
    assert summary["ok"] is True
    assert summary["active"] == 1
    assert summary["profile_dir"] == str(p1.resolve())
    assert launched == [p2.resolve(), p1.resolve()]
    assert len(alerts) == 1
    assert alerts[0]["urgent"] is False
    assert "无法获取多人团信息" in alerts[0]["message"]
    assert "好价商品 | ID:4268018737684" in alerts[0]["message"]
    assert "拼多多用户 | ID:4365968471" in alerts[0]["message"]

    pool_after = mod.load_account_pool_state(data_dir)
    assert Path(pool_after["active_profile"]).resolve() == p1.resolve()
    assert pool_after["profiles"][mod._norm_profile_key(p2)]["status"] == "risk_blocked"
    assert pool_after["profiles"][mod._norm_profile_key(p2)]["cooldown_until"] > mod.time.time()

    # 3. --check 仅查登录态，不洗白处于 risk_blocked 冷却期的账号
    monkeypatch.setattr(
        mod,
        "check_pdd_login_status",
        lambda prof, **_kw: {
            "ok": True,
            "online": True,
            "profile_dir": str(Path(prof).resolve()),
            "user_id": "4268018737684" if Path(prof).resolve() == p2.resolve() else "4365968471",
            "nickname": "好价商品" if Path(prof).resolve() == p2.resolve() else "拼多多用户",
            "error_code": "",
            "message": "在线",
        },
    )
    assert mod.main(["--profile-dirs", f"{p1};{p2}", "--data-dir", str(data_dir), "--check", "--json"]) == 0
    _ = capsys.readouterr()
    assert mod.load_account_pool_state(data_dir)["profiles"][mod._norm_profile_key(p2)]["status"] == "risk_blocked"

    # 4. 单号（或全部号）都读不到多人团信息 -> 触发紧急弹窗并 Fail-Closed 返回 RISK_BLOCKED
    data_single = tmp_path / "unr_single"
    mod.update_account_pool_state(data_single, p2, status="ok", user_id="4268018737684", nickname="独苗受限号")
    alerts_single: List[Dict[str, Any]] = []
    s_single = mod.run_inspection(
        [{"group_order_id": gid, "entry_type": "link", "inspect_mode": "direct_gid"}],
        profile_dir=p2,
        data_dir=data_single,
        save_screenshot=False,
        interval_sec=0.0,
        notify_on_account_issue=True,
        alert_fn=lambda t, m, urgent=False: alerts_single.append({"title": t, "message": m, "urgent": urgent}) or True,
    )
    assert s_single["ok"] is False
    assert s_single["risk_blocked"] is True
    assert s_single["error_code"] == "RISK_BLOCKED"
    assert len(alerts_single) == 1
    assert alerts_single[0]["urgent"] is True
    assert "无法获取多人团信息" in alerts_single[0]["message"]

    # 5. 健康号遇明确不存在的假团单（goodsId=None, isPriceHidden=None）-> 保持 status=unknown，绝不误杀健康号
    fake_gid = "3537027787325862699"
    fake_dest = f"https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id={fake_gid}"
    monkeypatch.setattr(
        mod,
        "launch_pdd_context",
        lambda _p, _prof, **_kw: _FakeContext(
            initial_cookies=[
                {"name": "PDDAccessToken", "value": "tok1", "domain": ".yangkeduo.com"},
                {"name": "pdd_user_id", "value": "4365968471", "domain": ".yangkeduo.com"},
            ],
            page=_FakePage(
                route_handler=lambda _u, pg, ls: (
                    setattr(pg, "url", fake_dest),
                    [cb(_FakeResp(fake_dest, html_missing)) for cb in ls],
                )
            ),
        ),
    )
    s_fake = mod.run_inspection(
        [{"group_order_id": fake_gid, "entry_type": "link", "inspect_mode": "direct_gid"}],
        profile_dirs=[p1, p2],
        data_dir=data_dir,
        save_screenshot=False,
        interval_sec=0.0,
    )
    assert s_fake["ok"] is True
    assert s_fake["risk_blocked"] is False
    assert s_fake["items"][0]["status"] == "unknown"
    assert mod.load_account_pool_state(data_dir)["profiles"][mod._norm_profile_key(p1)]["status"] == "ok"


def test_launch_pdd_context_bypasses_system_proxy_by_default(tmp_path: Path) -> None:
    """验证浏览器默认附加 --no-proxy-server 跳过 Windows HTTP/PAC 系统代理，支持显式关闭。"""
    captured: List[Dict[str, Any]] = []

    class _DummyChromium:
        def launch_persistent_context(self, **kwargs: Any) -> str:
            captured.append(kwargs)
            return "ctx"

    class _DummyPW:
        chromium = _DummyChromium()

    mod.launch_pdd_context(_DummyPW(), tmp_path / "p_default", headless=True)
    assert "--no-proxy-server" in captured[-1]["args"]

    mod.launch_pdd_context(_DummyPW(), tmp_path / "p_proxy", headless=False, bypass_system_proxy=False)
    assert "--no-proxy-server" not in captured[-1]["args"]












