# -*- coding: utf-8 -*-
"""拼多多网页版买家账号模块单元测试：交互截图登录、点击转发、手动确认完成、状态核验与隔离。"""
from __future__ import annotations

import io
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
from xianyu_workbench.config import WorkbenchConfig
from xianyu_workbench.pdd_buyer import (
    PddAccountStatus,
    PddBuyerClient,
    PddBuyerService,
    PddInteractiveLoginSnapshot,
    PddOfflineError,
)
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
