# -*- coding: utf-8 -*-
"""拼多多网页版买家账号模块单元测试：交互截图登录、点击转发、手动确认完成、状态核验与隔离。"""
from __future__ import annotations

import io
import os
from pathlib import Path
import sys
from typing import Any, Dict, Optional

from fastapi.testclient import TestClient
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from xianyu_workbench.api import create_app
from xianyu_workbench.auth import hash_password
from xianyu_workbench.client.im_ws import XianyuIMHub, _AccountRuntime, match_courier_names
from xianyu_workbench.config import WorkbenchConfig
from xianyu_workbench.pdd_buyer import (
    PddAccountStatus,
    PddBuyerClient,
    PddBuyerService,
    PddFulfillmentService,
    PddInteractiveLoginSnapshot,
    PddOfflineError,
    PddOrderLogistics,
)
from xianyu_workbench.pdd_buyer.client import extract_courier_name_from_text, parse_pdd_order_record
from xianyu_workbench.repo import WorkbenchRepository
from xianyu_workbench.tests.test_workbench import _FakeChannelAdapter, _MemoryDB


def _make_jpeg_bytes(color=(255, 87, 34)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (43, 84), color).save(buf, format="JPEG")
    return buf.getvalue()


class _FakePddClient:
    """可控内存拼多多登录客户端，验证交互截图、点击/输入转发、延迟完成与 Fail-Closed 校对。"""

    def __init__(self, profiles_root: Path) -> None:
        self.profiles_root = Path(profiles_root)
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.seq = 0
        self.status_probe_result = PddAccountStatus(
            bound=True,
            online=True,
            account_id="99887766",
            nickname="测试买家",
            auth_method="remote_interactive",
            message="拼多多网页版账号在线",
            checked_at="2026-11-29T08:00:00Z",
        )
        self.cleared_owners = []
        self.shutdown_called = False
        self._on_account_bound = None
        self.logistics_by_sn: Dict[str, PddOrderLogistics] = {}
        self.raise_offline_on_logistics = False
        self.logistics_queries = []

    def start_interactive_login(self, owner: str) -> PddInteractiveLoginSnapshot:
        sid = f"pdd_test_{owner}_{len(self.sessions) + 1}"
        self.seq += 1
        snap = PddInteractiveLoginSnapshot(
            session_id=sid,
            state="active",
            message="请在下方画面中操作登录",
            page_url="https://mobile.yangkeduo.com/login.html",
            has_screenshot=True,
            screenshot_seq=self.seq,
            has_login_cookie=False,
            expires_in_sec=295,
        )
        self.sessions[sid] = {
            "owner": owner,
            "snap": snap,
            "jpg": _make_jpeg_bytes((240, 240, 240)),
            "clicks": [],
            "inputs": [],
            "verified_ready": False,
        }
        return snap

    def _owned(self, owner: str, sid: str) -> Optional[Dict[str, Any]]:
        s = self.sessions.get(sid)
        if s is None or s["owner"] != owner:
            return None
        return s

    def get_login_status(self, owner: str, session_id: str) -> Optional[PddInteractiveLoginSnapshot]:
        s = self._owned(owner, session_id)
        return s["snap"] if s else None

    def get_login_screenshot(self, owner: str, session_id: str) -> Optional[bytes]:
        s = self._owned(owner, session_id)
        return s["jpg"] if s else None

    def click_login_page(self, owner: str, session_id: str, *, rx: float, ry: float) -> Optional[Dict[str, Any]]:
        s = self._owned(owner, session_id)
        if s is None:
            return None
        s["clicks"].append((round(rx, 4), round(ry, 4)))
        self.seq += 1
        # 模拟用户第二次点击（完成图片验证）后出现登录凭证，但仍等待用户自己点「确认完成登录」
        passed = len(s["clicks"]) >= 2
        s["verified_ready"] = passed
        s["jpg"] = _make_jpeg_bytes((40, 180, 90) if passed else (20, 100, 220))
        s["snap"] = PddInteractiveLoginSnapshot(
            session_id=session_id,
            state="active",
            message="已检测到登录凭证，请确认后点击「确认完成登录」" if passed else "请继续点击画面完成验证",
            page_url="https://mobile.yangkeduo.com/orders.html" if passed else "https://mobile.yangkeduo.com/login.html",
            has_screenshot=True,
            screenshot_seq=self.seq,
            has_login_cookie=passed,
            expires_in_sec=280,
        )
        return {"ok": True, "message": "已发送点击", "snapshot": s["snap"]}

    def input_login_text(
        self, owner: str, session_id: str, *, text: str, clear_first: bool = False
    ) -> Optional[Dict[str, Any]]:
        s = self._owned(owner, session_id)
        if s is None:
            return None
        s["inputs"].append((text, clear_first))
        self.seq += 1
        s["jpg"] = _make_jpeg_bytes((120, 120, 250))
        s["snap"] = PddInteractiveLoginSnapshot(
            session_id=session_id,
            state="active",
            message="已输入文本",
            page_url=s["snap"].page_url,
            has_screenshot=True,
            screenshot_seq=self.seq,
            has_login_cookie=s["verified_ready"],
            expires_in_sec=275,
        )
        return {"ok": True, "message": "已输入文本", "snapshot": s["snap"]}

    def refresh_login_screenshot(self, owner: str, session_id: str) -> Optional[Dict[str, Any]]:
        s = self._owned(owner, session_id)
        if s is None:
            return None
        self.seq += 1
        s["snap"] = PddInteractiveLoginSnapshot(
            session_id=session_id,
            state="active",
            message="画面已刷新",
            page_url=s["snap"].page_url,
            has_screenshot=True,
            screenshot_seq=self.seq,
            has_login_cookie=s["verified_ready"],
            expires_in_sec=270,
        )
        return {"ok": True, "message": "画面已刷新", "snapshot": s["snap"]}

    def finish_interactive_login(self, owner: str, session_id: str) -> Optional[Dict[str, Any]]:
        s = self._owned(owner, session_id)
        if s is None:
            return None
        if not s["verified_ready"]:
            self.seq += 1
            s["snap"] = PddInteractiveLoginSnapshot(
                session_id=session_id,
                state="active",
                message="尚未检测到有效登录凭证，请继续操作",
                page_url="https://mobile.yangkeduo.com/login.html",
                has_screenshot=True,
                screenshot_seq=self.seq,
                has_login_cookie=False,
                expires_in_sec=265,
            )
            return {"ok": False, "message": s["snap"].message, "snapshot": s["snap"]}

        s["snap"] = PddInteractiveLoginSnapshot(
            session_id=session_id,
            state="success",
            message="拼多多网页版已绑定成功（测试买家）",
            page_url="https://mobile.yangkeduo.com/orders.html",
            has_screenshot=True,
            screenshot_seq=self.seq,
            has_login_cookie=True,
            account_id="99887766",
            nickname="测试买家",
            expires_in_sec=0,
        )
        return {"ok": True, "message": s["snap"].message, "snapshot": s["snap"]}

    def cancel_login(self, owner: str, session_id: Optional[str] = None) -> bool:
        hit = False
        for sid, s in self.sessions.items():
            if s["owner"] == owner and (not session_id or sid == session_id):
                s["snap"] = PddInteractiveLoginSnapshot(
                    session_id=sid,
                    state="cancelled",
                    message="已取消本次拼多多登录",
                )
                hit = True
        return hit

    def check_status(self, owner: str) -> PddAccountStatus:
        return self.status_probe_result

    def clear_profile(self, owner: str) -> None:
        self.cleared_owners.append(owner)

    def query_orders_logistics(
        self,
        owner: str,
        order_sns,
        *,
        resolve_courier_names: bool = True,
    ) -> Dict[str, PddOrderLogistics]:
        self.logistics_queries.append((owner, list(order_sns)))
        if self.raise_offline_on_logistics:
            raise PddOfflineError("fake_profile", "拼多多登录态已过期", error_code="ACCOUNT_OFFLINE")
        return {
            sn: self.logistics_by_sn.get(sn, PddOrderLogistics(order_sn=sn, found=False))
            for sn in order_sns
        }

    def shutdown(self) -> None:
        self.shutdown_called = True


def _build_client(tmp_path: Path):
    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    repo.create_user("alice", hash_password("pass123"))
    repo.create_user("bob", hash_password("pass123"))

    cfg = WorkbenchConfig(
        auth_secret="test_secret_pdd_buyer",
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "uploads",
        publish_fail_dir=tmp_path / "pub_fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    from xianyu_workbench.channels import ChannelRegistry

    registry = ChannelRegistry()
    registry.register(_FakeChannelAdapter(cfg.channel_profiles_dir))
    fake_pdd = _FakePddClient(cfg.data_dir / "pdd_buyer_profiles")
    pdd_svc = PddBuyerService(db, cfg.data_dir / "pdd_buyer_profiles", client=fake_pdd)
    app = create_app(cfg, db=db, channel_registry=registry, pdd_buyer_service=pdd_svc)
    return app, db, fake_pdd, pdd_svc


def test_pdd_interactive_login_click_finish_and_isolation(tmp_path: Path):
    app, db, fake_pdd, _pdd_svc = _build_client(tmp_path)

    with TestClient(app) as client_a, TestClient(app) as client_b:
        # 1. 未登录工作台拒绝访问拼多多绑定接口
        assert client_a.get("/api/pdd-buyer/status").status_code == 401
        assert client_a.post("/api/pdd-buyer/login/start").status_code == 401

        assert client_a.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        assert client_b.post("/api/auth/login", json={"username": "bob", "password": "pass123"}).status_code == 200

        # 2. 初始状态未绑定
        st0 = client_a.get("/api/pdd-buyer/status").json()["data"]
        assert st0["bound"] is False and st0["online"] is False

        # 3. 发起交互式截图登录，拿到实时画面 JPEG
        start = client_a.post("/api/pdd-buyer/login/start").json()["data"]
        sid = start["session_id"]
        assert start["state"] == "active" and start["has_screenshot"] is True
        shot1 = client_a.get(f"/api/pdd-buyer/login/{sid}/screenshot")
        assert shot1.status_code == 200
        assert shot1.headers["content-type"].startswith("image/jpeg")
        assert "no-store" in shot1.headers.get("cache-control", "")

        # 4. 隔离性：bob 不能操作 alice 的登录会话
        assert client_b.get(f"/api/pdd-buyer/login/{sid}/status").status_code == 404
        assert client_b.get(f"/api/pdd-buyer/login/{sid}/screenshot").status_code == 404
        assert client_b.post(f"/api/pdd-buyer/login/{sid}/click", json={"rx": 0.5, "ry": 0.5}).status_code == 404
        assert client_b.post(f"/api/pdd-buyer/login/{sid}/finish").status_code == 404

        # 5. 非法坐标参数被拦截 (422)
        assert client_a.post(f"/api/pdd-buyer/login/{sid}/click", json={"rx": 1.5, "ry": 0.5}).status_code == 422

        # 6. 第一次点击（如点“扫码登录”）-> 画面序列号递增，且未完成前点 finish 会被 Fail-Closed 拒绝保留会话
        c1 = client_a.post(f"/api/pdd-buyer/login/{sid}/click", json={"rx": 0.5, "ry": 0.46}).json()["data"]
        assert c1["ok"] is True
        assert c1["snapshot"]["screenshot_seq"] > start["screenshot_seq"]
        assert c1["snapshot"]["has_login_cookie"] is False

        early_fin = client_a.post(f"/api/pdd-buyer/login/{sid}/finish").json()["data"]
        assert early_fin["ok"] is False
        assert early_fin["snapshot"]["state"] == "active"
        assert early_fin["account"]["bound"] is False

        # 7. 输入文字 + 刷新 + 第二次点击（模拟完成图片验证），仅更新 has_login_cookie，不替用户擅自结束
        inp = client_a.post(
            f"/api/pdd-buyer/login/{sid}/input",
            json={"text": "13800138000", "clear_first": True},
        ).json()["data"]
        assert inp["ok"] is True and fake_pdd.sessions[sid]["inputs"] == [("13800138000", True)]

        ref = client_a.post(f"/api/pdd-buyer/login/{sid}/refresh").json()["data"]
        assert ref["ok"] is True

        c2 = client_a.post(f"/api/pdd-buyer/login/{sid}/click", json={"rx": 0.32, "ry": 0.64}).json()["data"]
        assert c2["snapshot"]["state"] == "active"
        assert c2["snapshot"]["has_login_cookie"] is True
        assert client_a.get("/api/pdd-buyer/status").json()["data"]["bound"] is False

        # 8. 用户显式点击「确认完成登录」才正式核验落盘
        fin = client_a.post(f"/api/pdd-buyer/login/{sid}/finish").json()["data"]
        assert fin["ok"] is True
        assert fin["snapshot"]["state"] == "success"
        assert fin["account"]["bound"] is True and fin["account"]["online"] is True
        assert fin["account"]["account_id"] == "99887766"
        assert client_b.get("/api/pdd-buyer/status").json()["data"]["bound"] is False

        # 9. 检测在线 -> 若底层掉线，Fail-Closed 标为离线
        fake_pdd.status_probe_result = PddAccountStatus(
            bound=True,
            online=False,
            error_code="ACCOUNT_OFFLINE",
            message="拼多多登录态已失效",
            checked_at="2026-11-29T08:05:00Z",
        )
        chk = client_a.post("/api/pdd-buyer/status/check").json()["data"]
        assert chk["bound"] is True and chk["online"] is False
        assert chk["error_code"] == "ACCOUNT_OFFLINE"

        # 10. 解除绑定清理目录与数据库记录
        out = client_a.post("/api/pdd-buyer/logout").json()["data"]
        assert out["bound"] is False and out["online"] is False
        assert "alice" in fake_pdd.cleared_owners

    assert fake_pdd.shutdown_called is True


def test_pdd_buyer_client_profile_isolation_and_fail_closed(tmp_path: Path):
    client = PddBuyerClient(tmp_path / "profiles", headless=True)
    p_a = client.profile_dir_for("alice")
    assert p_a.parent == (tmp_path / "profiles").resolve()
    assert not p_a.exists()

    # 未创建与空目录未登录必 Fail-Closed
    for _ in range(2):
        st = client.check_status("alice")
        assert st.bound is False and st.online is False and st.error_code == "ACCOUNT_OFFLINE"

        try:
            with client.open_authenticated_session("alice"):
                raise AssertionError("未绑定目录不应进入已登录上下文")
        except PddOfflineError as exc:
            assert exc.error_code == "ACCOUNT_OFFLINE"
        p_a.mkdir(parents=True, exist_ok=True)

    # 防目录穿越
    try:
        client.profile_dir_for("../escape")
        raise AssertionError("非法用户名应被拦截")
    except ValueError:
        pass


def test_pdd_headless_default_and_logistics_parsers(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("XY_PDD_HEADLESS", raising=False)
    assert PddBuyerClient(tmp_path / "p1").headless is True
    monkeypatch.setenv("XY_PDD_HEADLESS", "0")
    assert PddBuyerClient(tmp_path / "p2").headless is False

    unship = parse_pdd_order_record(
        {
            "order_sn": "261129-060869906781111",
            "status": 2,
            "order_status": 1,
            "pay_status": 2,
            "shipping_status": 0,
            "tracking_number": "",
            "shipping_id": "0",
            "order_status_prompt": "拼单成功，待发货",
            "order_goods": [{"goods_name": "可口可乐18瓶", "spec": "18瓶"}],
        }
    )
    assert unship is not None
    assert unship.is_shipped is False and unship.is_refund_or_closed is False

    shipped = parse_pdd_order_record(
        {
            "order_sn": "261115-599806523741111",
            "status": 4,
            "order_status": 1,
            "pay_status": 2,
            "shipping_status": 2,
            "tracking_number": "79160090578824",
            "shipping_id": "115",
            "order_status_prompt": "待评价",
            "express_hint": {"rich_context": {"content": [{"text": {"content": "已签收 | 中通快递：已签收"}}]}},
        }
    )
    assert shipped is not None
    assert shipped.is_shipped is True
    assert shipped.tracking_number == "79160090578824"
    assert shipped.courier_name == "中通快递"

    refunded = parse_pdd_order_record(
        {
            "order_sn": "261113-662500852061111",
            "status": 6,
            "order_status": 1,
            "pay_status": 4,
            "shipping_status": 0,
            "tracking_number": "79160090578824",
            "after_sales": {"after_sales_id": "123"},
            "order_status_prompt": "退款成功",
        }
    )
    assert refunded is not None
    assert refunded.is_refund_or_closed is True and refunded.is_shipped is False

    assert extract_courier_name_from_text("菜鸟驿站\n中通快递\n:\n79160090578824\n复制", "79160090578824") == "中通快递"
    assert match_courier_names("邮政电商标快", "中国邮政") is True
    assert match_courier_names("中通快递", "韵达快递") is False


def test_pdd_fulfillment_bind_monitor_and_xianyu_auto_ship(tmp_path: Path):
    from xianyu_workbench.events import EventBus
    from xianyu_workbench.im_service import ChannelIMService
    from xianyu_workbench.order_service import OrderService

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    repo.create_user("alice", hash_password("pass123"))
    repo.create_user("bob", hash_password("pass123"))

    cfg = WorkbenchConfig(
        auth_secret="test_secret_fulfill",
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "uploads",
        publish_fail_dir=tmp_path / "pub_fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    from xianyu_workbench.channels import ChannelRegistry

    registry = ChannelRegistry()
    registry.register(_FakeChannelAdapter(cfg.channel_profiles_dir))

    # 构造带真实 MTOP 发货编排逻辑（纯内存 stub 外部 HTTP）的 XianyuIMHub
    head_state = {
        "order_1": {
            "commonData": {"orderId": "5127956677235113223", "utArgs": {"orderId": "5127956677235113223", "orderStatusName": "买家已付款"}},
            "middle": {"data": {"tips": "等待卖家发货"}},
            "right": {"data": {"btnList": [{"name": "去发货", "tradeAction": "LOGISTICS_SEND"}]}},
        },
        "order_refund": {
            "commonData": {"orderId": "5127956677235119999", "utArgs": {"orderId": "5127956677235119999", "orderStatusName": "退款中"}},
            "middle": {"data": {"tips": "买家申请退款"}},
            "right": {"data": {"btnList": []}},
        },
    }
    shipped_calls = []
    render_calls = []

    def fake_headinfo(item_id, cid, *, cookies=None, desktop_ua=""):
        from xianyu_workbench.client.im_ws import parse_trade_headinfo
        key = "order_refund" if "999" in str(cid) else "order_1"
        parsed = parse_trade_headinfo(head_state[key])
        parsed["checked_at"] = "2026-11-29T09:00:00Z"
        return {"ok": True, "trade_info": parsed, "updated_cookies": cookies or {}}

    def fake_render(order_id, *, cookies=None, desktop_ua=""):
        render_calls.append(order_id)
        return {"ok": True, "address_id": "24891041378", "idle_logistic_types": ["OFFLINE_CONSIGN"], "updated_cookies": cookies or {}}

    def fake_guess(mail_no, *, cookies=None, desktop_ua=""):
        return {"ok": True, "cp_code": "ZTO", "brand_code": "ZTO", "cp_name": "中通快递", "updated_cookies": cookies or {}}

    def fake_offline(order_id, *, mail_no, cp_code, brand_code, address_id, cookies=None, desktop_ua=""):
        shipped_calls.append((order_id, mail_no, cp_code, brand_code, address_id))
        head_state["order_1"] = {
            "commonData": {"orderId": order_id, "utArgs": {"orderId": order_id, "orderStatusName": "卖家已发货"}},
            "middle": {"data": {"tips": "等待买家确认收货"}},
            "right": {"data": {"btnList": []}},
        }
        return {"ok": True, "order_id": order_id, "updated_cookies": cookies or {}}

    hub = XianyuIMHub(
        headinfo_fn=fake_headinfo,
        consign_render_fn=fake_render,
        guess_mailno_fn=fake_guess,
        consign_offline_fn=fake_offline,
    )
    hub._ensure_loop()
    rt = _AccountRuntime(
        account_key="xianyu::alice",
        profile_dir=str(tmp_path / "profiles" / "xianyu" / "alice"),
        owner="alice",
        channel="xianyu",
        on_conversations=lambda *_: None,
        on_state_change=lambda *_: None,
        state="online",
        credentials={"cookies": {"_m_h5_tk": "tok_123"}, "desktop_ua": "UA"},
    )
    with hub._guard:
        hub._accounts["xianyu::alice"] = rt

    bus = EventBus()
    im_svc = ChannelIMService(repo, registry, bus, hub=hub, auto_start=False)
    order_svc = OrderService(repo, im_svc, bus)

    # 创建拼多多选品与店铺帖子，并写入 alice 的会话 + 订单真相
    lst1 = repo.upsert_listing(
        "alice",
        "pdd",
        "pdd_1",
        set_fields={
            "status": "ready",
            "title": "可口可乐18瓶",
            "description": "百亿补贴直发",
            "price": 29.9,
            "upstream_price": 25.0,
            "images": [],
            "auto_reply_enabled": True,
            "auto_republish_enabled": True,
        },
        set_on_insert={"listing_id": "xyl_pdd_1"},
    )
    repo.upsert_post("alice", "xianyu", "item_1", set_fields={"listing_id": lst1["listing_id"], "title": "可口可乐18瓶", "status": "online", "price": 29.9})
    for cid, uid, nick in [("1001@goofish", "1001", "买家A"), ("2002@goofish", "2002", "买家B"), ("9999@goofish", "9999", "退款买家")]:
        repo.upsert_conversation_messages("alice", "xianyu", external_item_id="item_1", cid=cid, peer_user_id=uid, peer_nick=nick, incoming_messages=[])
        ti = im_svc.hub._headinfo_fn("item_1", cid, cookies={"_m_h5_tk": "t"})["trade_info"]
        order_svc.record_verified_trade_info("alice", "xianyu", "item_1", cid, ti)

    # 统一全平台订单流程下不再区分 PDD 自动进 needs_pdd_order，统一维持 not_required
    assert order_svc.get_order("alice", "xianyu", "1001@goofish")["fulfillment_state"] == "not_required"
    assert order_svc.get_order("alice", "xianyu", "9999@goofish")["fulfillment_state"] == "not_required"

    fake_pdd = _FakePddClient(cfg.data_dir / "pdd_buyer_profiles")
    pdd_svc = PddBuyerService(db, cfg.data_dir / "pdd_buyer_profiles", client=fake_pdd)
    pdd_fulfill = PddFulfillmentService(db, pdd_svc, auto_start=False, poll_interval_sec=60.0)
    app = create_app(
        cfg,
        db=db,
        event_bus=bus,
        channel_registry=registry,
        im_service=im_svc,
        order_service=order_svc,
        pdd_buyer_service=pdd_svc,
        pdd_fulfillment_service=pdd_fulfill,
    )

    with TestClient(app) as client_a, TestClient(app) as client_b:
        assert client_a.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        assert client_b.post("/api/auth/login", json={"username": "bob", "password": "pass123"}).status_code == 200

        # 1. 未绑定拼多多账号前拦截绑定 (409)
        r_unpdd = client_a.post(
            "/api/pdd-buyer/fulfillments/bind",
            json={"external_item_id": "item_1", "cid": "1001@goofish", "pdd_order_sn": "261129-060869906781111"},
        )
        assert r_unpdd.status_code == 409

        # 绑定拼多多账号
        pdd_svc.save_status("alice", PddAccountStatus(bound=True, online=True, account_id="4365968471"))

        # 2. 格式错误的单号被拒绝 (400)
        assert client_a.post(
            "/api/pdd-buyer/fulfillments/bind",
            json={"external_item_id": "item_1", "cid": "1001@goofish", "pdd_order_sn": "bad_sn"},
        ).status_code == 400

        # 3. 退款中订单拒绝绑定 (409)
        assert client_a.post(
            "/api/pdd-buyer/fulfillments/bind",
            json={"external_item_id": "item_1", "cid": "9999@goofish", "pdd_order_sn": "261129-060869906781111"},
        ).status_code == 409

        # 4. 正常绑定待发货闲鱼订单 -> waiting_pdd_ship
        bind_res = client_a.post(
            "/api/pdd-buyer/fulfillments/bind",
            json={"external_item_id": "item_1", "cid": "1001@goofish", "pdd_order_sn": "261129-060869906781111"},
        )
        assert bind_res.status_code == 200
        f_data = bind_res.json()["data"]
        fid = f_data["fulfillment_id"]
        assert f_data["state"] == "waiting_pdd_ship"
        assert f_data["xianyu_order_id"] == "5127956677235113223"

        # 5. 同一个拼多多订单号禁止绑定到另一笔闲鱼订单（模拟不同 orderId 会话）
        repo.upsert_post("alice", "xianyu", "item_2", set_fields={"listing_id": lst1["listing_id"], "title": "可口可乐18瓶-2", "status": "online", "price": 29.9})
        repo.upsert_conversation_messages("alice", "xianyu", external_item_id="item_2", cid="3003@goofish", peer_user_id="3003", peer_nick="买家C", incoming_messages=[])
        order_svc.record_verified_trade_info(
            "alice",
            "xianyu",
            "item_2",
            "3003@goofish",
            {
                "verified": True,
                "has_order": True,
                "order_id": "5127956677235888888",
                "trade_state": "paid_to_ship",
                "is_paid": True,
                "is_shipped": False,
                "is_refunding": False,
                "is_closed": False,
            },
        )
        # 防止 refresh=True 覆盖 item_2 测试数据，暂返回匹配 orderId 的 headinfo
        orig_head = hub._headinfo_fn
        hub._headinfo_fn = lambda i_id, c_id, **kw: (
            {
                "ok": True,
                "trade_info": {
                    "verified": True, "has_order": True, "order_id": "5127956677235888888",
                    "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False,
                    "is_refunding": False, "is_closed": False, "checked_at": "2026-11-29T09:00:00Z",
                },
            }
            if str(i_id) == "item_2"
            else orig_head(i_id, c_id, **kw)
        )
        assert client_a.post(
            "/api/pdd-buyer/fulfillments/bind",
            json={"external_item_id": "item_2", "cid": "3003@goofish", "pdd_order_sn": "261129-060869906781111"},
        ).status_code == 409

        # 6. 多租户隔离：bob 不能查看、同步或解绑 alice 的记录
        assert client_b.get("/api/pdd-buyer/fulfillments").json()["data"]["fulfillments"] == []
        assert client_b.post(f"/api/pdd-buyer/fulfillments/{fid}/sync").status_code == 404
        assert client_b.delete(f"/api/pdd-buyer/fulfillments/{fid}").status_code == 404

        # 7. 拼多多暂未发货 -> 保持 waiting_pdd_ship，不触发闲鱼发货
        fake_pdd.logistics_by_sn["261129-060869906781111"] = PddOrderLogistics(
            order_sn="261129-060869906781111",
            found=True,
            pay_status=2,
            order_status_prompt="拼单成功，待发货",
        )
        sync1 = client_a.post(f"/api/pdd-buyer/fulfillments/{fid}/sync").json()["data"]
        assert sync1["state"] == "waiting_pdd_ship"
        assert shipped_calls == []

        # 8. 拼多多快递与菜鸟识别不一致 -> Fail-Closed 熔断且不提交发货
        fake_pdd.logistics_by_sn["261129-060869906781111"] = PddOrderLogistics(
            order_sn="261129-060869906781111",
            found=True,
            pay_status=2,
            shipping_status=1,
            tracking_number="79160090578824",
            courier_name="韵达快递",
            is_shipped=True,
            order_status_prompt="已发货",
        )
        pdd_fulfill.col.update_one({"fulfillment_id": fid}, {"$set": {"next_poll_at": None}})
        assert pdd_fulfill.poll_due_once() == 1
        st_mismatch = pdd_fulfill.list_fulfillments("alice", external_item_id="item_1")["fulfillments"][0]
        assert st_mismatch["state"] == "paused_error"
        assert st_mismatch["last_error_code"] == "COURIER_MISMATCH"
        assert shipped_calls == []

        # 9. 拼多多出正常单号「中通快递 79160090578824」-> 点重试后自动完成闲鱼 consign.offline 并回写状态
        fake_pdd.logistics_by_sn["261129-060869906781111"] = PddOrderLogistics(
            order_sn="261129-060869906781111",
            found=True,
            pay_status=2,
            shipping_status=1,
            tracking_number="79160090578824",
            courier_name="中通快递",
            is_shipped=True,
            order_status_prompt="待收货",
        )
        retry_res = client_a.post(f"/api/pdd-buyer/fulfillments/{fid}/retry").json()["data"]
        assert retry_res["state"] == "shipped"
        assert retry_res["xianyu_cp_code"] == "ZTO"
        assert retry_res["xianyu_cp_name"] == "中通快递"
        assert retry_res["pdd_tracking_number"] == "79160090578824"
        assert shipped_calls == [("5127956677235113223", "79160090578824", "ZTO", "ZTO", "24891041378")]
        # 已发货记录不可解绑 (409)
        assert client_a.delete(f"/api/pdd-buyer/fulfillments/{fid}").status_code == 409

        # 10. 测试拼多多退款熔断 + 掉线暂停与重绑自恢复 + 重启中断恢复
        b2 = client_a.post(
            "/api/pdd-buyer/fulfillments/bind",
            json={"external_item_id": "item_2", "cid": "3003@goofish", "pdd_order_sn": "261113-662500852061111"},
        ).json()["data"]
        fid2 = b2["fulfillment_id"]
        fake_pdd.logistics_by_sn["261113-662500852061111"] = PddOrderLogistics(
            order_sn="261113-662500852061111",
            found=True,
            pay_status=4,
            is_refund_or_closed=True,
            order_status_prompt="退款成功",
        )
        s_ref = client_a.post(f"/api/pdd-buyer/fulfillments/{fid2}/sync").json()["data"]
        assert s_ref["state"] == "paused_error" and s_ref["last_error_code"] == "PDD_ORDER_REFUND_OR_CLOSED"

        # 掉线后自动暂停 -> 重绑触发 resume_pdd_offline_for
        fake_pdd.raise_offline_on_logistics = True
        s_off = client_a.post(f"/api/pdd-buyer/fulfillments/{fid2}/retry").json()["data"]
        assert s_off["state"] == "paused_error" and s_off["last_error_code"] == "ACCOUNT_OFFLINE"
        pdd_svc._on_client_bound("alice", "4365968471", "买家")
        resumed = pdd_fulfill.list_fulfillments("alice", external_item_id="item_2")["fulfillments"][0]
        assert resumed["state"] == "waiting_pdd_ship"

        # 崩溃前遗留 shipping_xianyu -> recover_stale_shipping 保守暂停
        pdd_fulfill.col.update_one({"fulfillment_id": fid2}, {"$set": {"fulfillment_state": "shipping_xianyu"}})
        assert pdd_fulfill.recover_stale_shipping() == 1
        rec_doc = pdd_fulfill.col.find_one({"fulfillment_id": fid2})
        assert rec_doc["fulfillment_state"] == "paused_error" and rec_doc["fulfillment_error_code"] == "RESTART_INTERRUPTED"
        assert client_a.delete(f"/api/pdd-buyer/fulfillments/{fid2}").status_code == 200

    order_svc.shutdown()
    im_svc.shutdown()
    hub.shutdown()
