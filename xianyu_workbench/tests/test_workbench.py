# -*- coding: utf-8 -*-
"""帮拍选品工作台端到端离线单元测试（平台无关核心 + 可插拔渠道 + 锁隔离 + 兼容迁移）。"""
from __future__ import annotations

import base64
from copy import deepcopy
import datetime
import io
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, Optional

from fastapi.testclient import TestClient
from PIL import Image
from pymongo.errors import DuplicateKeyError, WriteError
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from xianyu_workbench.api import create_app
from xianyu_workbench.auth import hash_password
from xianyu_workbench.channel_service import ChannelService
from xianyu_workbench.channels import ChannelRegistry
from xianyu_workbench.channels.base import (
    ChannelAccountStatus,
    ChannelCapabilities,
    ChannelSyncResult,
    QrLoginSnapshot,
    SellingChannel,
)
from xianyu_workbench.client import session as xy_session
from xianyu_workbench.config import WorkbenchConfig
from xianyu_workbench.job_runner import ChannelJobRunner
from xianyu_workbench.repo import WorkbenchRepository
from xianyu_workbench.run import cmd_create_user, cmd_list_users, cmd_reset_password
from xianyu_workbench.service import WorkbenchService


class _MemoryCursor:
    def __init__(self, docs):
        self.docs = list(docs)
        self._skip = 0
        self._limit = None

    def sort(self, spec):
        def _key_fn(doc, field):
            val = doc
            for part in str(field).split("."):
                val = val.get(part) if isinstance(val, dict) else None
            if val is None:
                return (0, "")
            if isinstance(val, datetime.datetime):
                dt = val.replace(tzinfo=datetime.timezone.utc) if val.tzinfo is None else val.astimezone(datetime.timezone.utc)
                return (1, dt.timestamp())
            if isinstance(val, bool):
                return (1, int(val))
            if isinstance(val, (int, float)):
                return (1, float(val))
            return (1, str(val))

        for field, direction in reversed(spec):
            self.docs.sort(key=lambda d, f=field: _key_fn(d, f), reverse=direction < 0)
        return self

    def skip(self, count):
        self._skip = int(count or 0)
        return self

    def limit(self, count):
        self._limit = int(count)
        return self

    def __iter__(self):
        end = None if self._limit is None else self._skip + self._limit
        return iter(self.docs[self._skip:end])


def _match_query(doc, query):
    if not query:
        return True
    for k, v in query.items():
        if k == "$or":
            if not any(_match_query(doc, sub) for sub in v):
                return False
            continue
        val = doc.get(k)
        if isinstance(v, dict):
            for op, target in v.items():
                if op == "$in":
                    if val not in target:
                        return False
                elif op == "$nin":
                    if val in target:
                        return False
                elif op == "$gte":
                    if val is None or val < target:
                        return False
                else:
                    return False
        else:
            if val != v:
                return False
    return True


def _set_nested(target, dotted_key, value):
    parts = str(dotted_key).split(".")
    cur = target
    for p in parts[:-1]:
        if not isinstance(cur.get(p), dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = deepcopy(value)


def _unset_nested(target, dotted_key):
    parts = str(dotted_key).split(".")
    cur = target
    for p in parts[:-1]:
        if not isinstance(cur.get(p), dict):
            return
        cur = cur[p]
    cur.pop(parts[-1], None)


def _apply_update(target, update_doc):
    for k, v in (update_doc.get("$set") or {}).items():
        if "." in str(k):
            _set_nested(target, k, v)
        else:
            target[k] = deepcopy(v)
    for k in (update_doc.get("$unset") or {}).keys():
        if "." in str(k):
            _unset_nested(target, k)
        else:
            target.pop(k, None)


class _MemoryCollection:
    def __init__(self, unique_keys=()):
        self._lock = threading.RLock()
        self.docs = []
        self.indexes = []
        self._unique_keys = list(unique_keys)

    def create_index(self, keys, **kwargs):
        with self._lock:
            self.indexes.append((keys, kwargs))
            if kwargs.get("unique"):
                fields = tuple(k for k, _ in keys)
                if fields not in self._unique_keys:
                    self._unique_keys.append(fields)

    def _check_unique(self, candidate, skip_idx=None):
        for fields in self._unique_keys:
            key_tuple = tuple(candidate.get(f) for f in fields)
            for idx, existing in enumerate(self.docs):
                if idx == skip_idx:
                    continue
                if tuple(existing.get(f) for f in fields) == key_tuple:
                    raise DuplicateKeyError(f"duplicate key on {fields}")

    def find_one(self, query=None, projection=None):
        with self._lock:
            for doc in self.docs:
                if _match_query(doc, query or {}):
                    return self._project(doc, projection)
            return None

    def find(self, query=None, projection=None):
        with self._lock:
            matched = [self._project(doc, projection) for doc in self.docs if _match_query(doc, query or {})]
            return _MemoryCursor(matched)

    def count_documents(self, query=None):
        with self._lock:
            return sum(1 for doc in self.docs if _match_query(doc, query or {}))

    def delete_many(self, query=None):
        with self._lock:
            before = len(self.docs)
            self.docs = [doc for doc in self.docs if not _match_query(doc, query or {})]
            return SimpleNamespace(deleted_count=before - len(self.docs))

    def insert_one(self, doc):
        with self._lock:
            stored = deepcopy(doc)
            self._check_unique(stored)
            stored.setdefault("_id", f"id_{len(self.docs) + 1}")
            self.docs.append(stored)
            return SimpleNamespace(inserted_id=stored["_id"])

    def update_one(self, flt, update_doc, upsert=False):
        with self._lock:
            set_map = update_doc.get("$set") or {}
            ins_map = update_doc.get("$setOnInsert") or {}
            conflict_keys = set(set_map.keys()) & set(ins_map.keys())
            if conflict_keys:
                bad = sorted(conflict_keys)[0]
                raise WriteError(
                    f"Updating the path '{bad}' would create a conflict at '{bad}'",
                    code=40,
                )
            for idx, doc in enumerate(self.docs):
                if _match_query(doc, flt):
                    _apply_update(doc, update_doc)
                    self._check_unique(doc, skip_idx=idx)
                    return SimpleNamespace(matched_count=1, modified_count=1)
            if upsert:
                new_doc = deepcopy(flt)
                for k, v in ins_map.items():
                    new_doc[k] = deepcopy(v)
                _apply_update(new_doc, update_doc)
                self._check_unique(new_doc)
                new_doc.setdefault("_id", f"id_{len(self.docs) + 1}")
                self.docs.append(new_doc)
                return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=new_doc["_id"])
            return SimpleNamespace(matched_count=0, modified_count=0)

    def update_many(self, flt, update_doc):
        with self._lock:
            matched = 0
            modified = 0
            for idx, doc in enumerate(self.docs):
                if _match_query(doc, flt):
                    matched += 1
                    _apply_update(doc, update_doc)
                    self._check_unique(doc, skip_idx=idx)
                    modified += 1
            return SimpleNamespace(matched_count=matched, modified_count=modified)

    @staticmethod
    def _project(doc, projection):
        out = deepcopy(doc)
        if projection is None:
            return out
        if projection == {"_id": 0}:
            out.pop("_id", None)
            return out
        include_keys = [k for k, v in projection.items() if v]
        exclude_keys = [k for k, v in projection.items() if not v]
        if include_keys:
            res = {k: out[k] for k in include_keys if k in out}
            if projection.get("_id", 1) and "_id" in out:
                res["_id"] = out["_id"]
            return res
        for k in exclude_keys:
            out.pop(k, None)
        return out


class _MemoryDB:
    def __init__(self):
        self.cols = {
            "xy_users": _MemoryCollection(),
            "xy_listings": _MemoryCollection(),
            "xy_channels": _MemoryCollection(),
            "xy_channel_items": _MemoryCollection(),
            "xy_channel_jobs": _MemoryCollection(),
            "favorites": _MemoryCollection(),
            "products": _MemoryCollection(),
            "xianyu_deal_evaluations": _MemoryCollection(),
            "xianyu_items": _MemoryCollection(),
            "users": _MemoryCollection(),
        }

    def get_collection(self, name):
        if name not in self.cols:
            self.cols[name] = _MemoryCollection()
        return self.cols[name]


class _FakeChannelAdapter(SellingChannel):
    """用于验证渠道低耦合插件化、扫码全流程与状态同步的可控内存适配器。"""

    def __init__(
        self,
        profiles_root: Path,
        *,
        channel_code: str = "xianyu",
        channel_name: str = "闲鱼",
        auto_publish: bool = False,
        auto_downshelf: bool = False,
    ) -> None:
        super().__init__(profiles_root)
        self.channel_code = channel_code
        self.channel_name = channel_name
        self.capabilities = ChannelCapabilities(
            qr_login=True,
            status_check=True,
            sync_selling=True,
            auto_publish=auto_publish,
            auto_downshelf=auto_downshelf,
        )
        self.qr_poll_sequence = ["waiting_scan", "waiting_scan", "scanned", "success"]
        self._poll_idx: Dict[str, int] = {}
        self.online_state = False
        self.account_id = "unb_888999"
        self.nickname = "小王好价帮拍"
        self.online_items = []
        self.sold_items = []
        self.abnormal_items = []
        self.shutdown_called = False
        self.cancelled_sessions = []
        self._pub_seq = 100
        self.published_calls = []
        self.published_payloads = []
        self.downshelved_calls = []
        self.sync_calls = 0
        self.batch_session_entries = 0
        self.force_offline_on_write = False

    def start_qr_login(self, username: str) -> QrLoginSnapshot:
        self.profile_dir_for(username)
        sid = f"qr_test_{self.channel_code}"
        self._poll_idx[sid] = 0
        return QrLoginSnapshot(
            session_id=sid,
            channel=self.channel_code,
            state="waiting_scan",
            message="请扫码",
            has_qr=True,
            expires_in_sec=120,
        )

    def get_qr_login_status(self, username: str, session_id: str) -> Optional[QrLoginSnapshot]:
        if session_id not in self._poll_idx:
            return None
        idx = self._poll_idx[session_id]
        state = self.qr_poll_sequence[min(idx, len(self.qr_poll_sequence) - 1)]
        self._poll_idx[session_id] = idx + 1
        if state == "success":
            self.online_state = True
            return QrLoginSnapshot(
                session_id=session_id,
                channel=self.channel_code,
                state="success",
                message=f"已绑定：{self.nickname}",
                has_qr=False,
                account_id=self.account_id,
                nickname=self.nickname,
            )
        return QrLoginSnapshot(
            session_id=session_id,
            channel=self.channel_code,
            state=state,
            message="已扫码" if state == "scanned" else "等待扫码",
            has_qr=True,
            expires_in_sec=100,
        )

    def get_qr_image_bytes(self, username: str, session_id: str) -> Optional[bytes]:
        if session_id not in self._poll_idx:
            return None
        img = Image.new("RGB", (64, 64), (10, 10, 10))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def cancel_qr_login(self, username: str, session_id: Optional[str] = None) -> bool:
        self.cancelled_sessions.append((username, session_id))
        return True

    def check_status(self, username: str) -> ChannelAccountStatus:
        self.profile_dir_for(username)
        return ChannelAccountStatus(
            channel=self.channel_code,
            online=self.online_state,
            account_id=self.account_id if self.online_state else "",
            nickname=self.nickname if self.online_state else "",
            error_code="" if self.online_state else "ACCOUNT_OFFLINE",
            message="账号在线" if self.online_state else "账号掉线",
            checked_at="2026-11-27T10:00:00Z",
        )

    def sync_selling_items(self, username: str) -> ChannelSyncResult:
        self.profile_dir_for(username)
        self.sync_calls += 1
        if not self.online_state:
            return ChannelSyncResult(
                ok=False,
                channel=self.channel_code,
                online=False,
                error_code="ACCOUNT_OFFLINE",
                message="账号未登录，请重新扫码",
            )
        return ChannelSyncResult(
            ok=True,
            channel=self.channel_code,
            online=True,
            account_id=self.account_id,
            nickname=self.nickname,
            online_items=list(self.online_items),
            sold_items=list(self.sold_items),
            abnormal_items=list(self.abnormal_items),
            group_counts={"在售": len(self.online_items)},
            synced_at="2026-11-27T10:01:00Z",
        )

    def publish_item(self, username: str, item_payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.capabilities.auto_publish:
            raise NotImplementedError("未开启自动上架")
        if self.force_offline_on_write or not self.online_state:
            return {"ok": False, "is_offline": True, "error_code": "ACCOUNT_OFFLINE", "message": "账号掉线"}
        self._pub_seq += 1
        item_id = f"{self.channel_code}_pub_{self._pub_seq}"
        item_url = f"https://www.goofish.com/item?id={item_id}"
        entry = {
            "item_id": item_id,
            "title": str(item_payload.get("title") or ""),
            "price": f"{float(item_payload.get('price') or 0):.2f}",
            "want_info": "",
            "pic_url": "",
            "item_url": item_url,
            "is_online": True,
        }
        self.online_items.insert(0, entry)
        self.published_calls.append(item_payload.get("listing_id"))
        self.published_payloads.append(dict(item_payload))
        return {
            "ok": True,
            "is_offline": False,
            "item_id": item_id,
            "item_url": item_url,
            "title": entry["title"],
            "price": entry["price"],
            "account_id": self.account_id,
            "nickname": self.nickname,
        }

    def downshelf_item(self, username: str, external_item_id: str) -> Dict[str, Any]:
        if not self.capabilities.auto_downshelf:
            raise NotImplementedError("未开启自动下架")
        if self.force_offline_on_write or not self.online_state:
            return {"ok": False, "is_offline": True, "error_code": "ACCOUNT_OFFLINE", "message": "账号掉线"}
        self.online_items = [x for x in self.online_items if str(x.get("item_id")) != str(external_item_id)]
        self.downshelved_calls.append(external_item_id)
        return {
            "ok": True,
            "is_offline": False,
            "item_id": str(external_item_id),
            "account_id": self.account_id,
            "nickname": self.nickname,
        }

    def batch_session(self, username: str):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            self.batch_session_entries += 1
            yield self

        return _cm()

    def shutdown(self) -> None:
        self.shutdown_called = True


def _make_jpeg_base64(width=120, height=80, color=(220, 80, 30)) -> str:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _default_offline_ai(_prompt: str) -> Dict[str, Any]:
    return {
        "status": "✅ 成功",
        "content": json.dumps(
            {
                "title": "默认测试帮拍好价 官旗直发",
                "description": "品牌官旗直发全新正品，支持代下单直发，拍前私聊确认最新库存与价格。",
            },
            ensure_ascii=False,
        ),
        "metrics": {"model_used": "offline-stub"},
    }


def _build_env(tmp_path: Path, ai_generator=None, adapters=None):
    db = _MemoryDB()
    cfg = WorkbenchConfig(
        auth_secret="test_secret_123456",
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "data" / "eval_screenshots",
        upload_dir=tmp_path / "data" / "uploads",
        publish_fail_dir=tmp_path / "data" / "publish_failures",
        channel_profiles_dir=tmp_path / "data" / "channel_profiles",
        deal_image_dir=tmp_path / "deal_images",
        default_official_image_count=3,
        max_images_per_listing=9,
    )
    cfg.screenshot_dir.mkdir(parents=True, exist_ok=True)
    cfg.upload_dir.mkdir(parents=True, exist_ok=True)
    cfg.publish_fail_dir.mkdir(parents=True, exist_ok=True)
    cfg.channel_profiles_dir.mkdir(parents=True, exist_ok=True)
    cfg.deal_image_dir.mkdir(parents=True, exist_ok=True)

    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    svc = WorkbenchService(repo, cfg, ai_generator=(ai_generator or _default_offline_ai))

    registry = ChannelRegistry()
    if adapters is None:
        adapters = [_FakeChannelAdapter(cfg.channel_profiles_dir)]
    for ad in adapters:
        registry.register(ad)
    ch_svc = ChannelService(repo, registry, inter_item_delay_range=(0.0, 0.0))
    job_runner = ChannelJobRunner(repo, ch_svc)

    app = create_app(
        cfg,
        db=db,
        service=svc,
        channel_registry=registry,
        channel_service=ch_svc,
        job_runner=job_runner,
    )
    return db, cfg, repo, svc, registry, ch_svc, app


def _wait_job(client: TestClient, channel: str, job_id: str, timeout: float = 3.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/channels/{channel}/jobs/{job_id}")
        assert resp.status_code == 200
        job = resp.json()["data"]
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.01)
    raise AssertionError(f"后台任务等待超时: {channel}/{job_id}")


def test_auth_cli_and_legacy_document_compatibility(tmp_path):
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path)
    db.cols["users"].docs.append({"uid": "u_d41eadbe", "phone": "15310625037"})

    created = cmd_create_user(repo, username="15310625037", password="secret123", bind_phone="15310625037")
    assert created["bound_shop_uid"] == "u_d41eadbe"
    assert len(cmd_list_users(repo)) == 1
    assert cmd_reset_password(repo, username="15310625037", password="123456") is True

    # 插入一条 v1 遗留字段文档 (sell_price + rejected + online)，验证平滑兼容读取
    db.cols["xy_listings"].docs.extend([
        {
            "listing_id": "xyl_legacy_1",
            "owner": "15310625037",
            "platform": "jd",
            "product_id": "jd_old_1",
            "status": "online",
            "title": "老版本历史商品",
            "description": "老描述",
            "images": [{"url": "https://img.jd.com/old.jpg", "origin": "official"}],
            "sell_price": 19.9,
            "cost_price": 19.9,
            "max_cost_price": 25.0,
        },
        {
            "listing_id": "xyl_legacy_rej",
            "owner": "15310625037",
            "platform": "pdd",
            "product_id": "pdd_old_2",
            "status": "rejected",
            "title": "历史跳过商品",
            "images": [],
            "sell_price": 9.9,
        },
    ])

    with TestClient(app) as client:
        assert client.get("/api/auth/me").status_code == 401
        assert client.post("/api/items/draft", json={"platform": "pdd", "product_id": "1"}).status_code == 401

        login = client.post("/api/auth/login", json={"username": "15310625037", "password": "123456"})
        assert login.status_code == 200
        assert "xy_token" in client.cookies

        me = client.get("/api/auth/me").json()["data"]
        assert me["bound_shop_uid"] == "u_d41eadbe"
        assert me["item_counts"] == {"draft": 0, "ready": 1, "dismissed": 1, "active": 1}

        items = client.get("/api/items?status=active").json()["data"]["items"]
        assert len(items) == 1
        assert items[0]["price"] == 19.9
        assert items[0]["status"] == "ready"
        # 彻底剥离无用字段
        for removed_key in ("cost_price", "max_cost_price", "shipping_fee"):
            assert removed_key not in items[0]

        rebind = client.patch("/api/auth/binding", json={"shop_uid": "u_other01"})
        assert rebind.status_code == 200
        assert rebind.json()["data"]["bound_shop_uid"] == "u_other01"

        client.post("/api/auth/logout")
        assert client.get("/api/auth/me").status_code == 401


def test_candidates_screenshot_and_dismiss(tmp_path):
    db, cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path)
    repo.create_user("bob", hash_password("pass12345"), bound_shop_uid="u_bob_shop")
    (cfg.screenshot_dir / "770011.jpg").write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-data")

    db.cols["products"].docs.extend([
        {
            "platform": "jd",
            "product_id": "jd_noodle_1",
            "name": "康师傅红烧牛肉面整箱24桶",
            "image_url": "https://img.jd.com/main.jpg",
            "price": 59.9,
            "activity_price": 45.9,
            "is_off_promotion": False,
            "deal_info": {"is_deal_tip": True, "deal_price": 39.9, "card_highlight": "合1.66元/桶"},
        },
        {
            "platform": "taobao",
            "product_id": "tb_off_3",
            "name": "已失效商品",
            "image_url": "https://img.tb.com/off.jpg",
            "price": 19.9,
            "is_off_promotion": True,
        },
    ])

    db.cols["xianyu_deal_evaluations"].docs.extend([
        {
            "platform": "jd",
            "product_id": "jd_noodle_1",
            "source_type": "deal_tip",
            "name": "康师傅红烧牛肉面整箱24桶",
            "activity_price": 38.0,
            "evaluated_at": "2026-11-27 10:00:00",
            "final_winner": "my_product",
            "is_my_product_better": True,
            "cost_performance_ratio": 1.45,
            "comparison_result": {"llm_reason": "我方39.9元24桶优于闲鱼55元"},
            "best_xianyu_product": {
                "item_id": "770011",
                "title": "康师傅牛肉面24桶包邮",
                "comparable_price": 55.0,
                "want_cnt": 18,
                "screenshot_file": "770011.jpg",
            },
        },
        {
            "platform": "taobao",
            "product_id": "tb_off_3",
            "is_my_product_better": True,
            "cost_performance_ratio": 2.0,
            "best_xianyu_product": {"item_id": "990033", "comparable_price": 39.8},
        },
    ])

    db.cols["favorites"].docs.append({
        "uid": "u_bob_shop",
        "platform": "jd",
        "product_id": "jd_noodle_1",
        "collected_price": 42.0,
        "snapshot": {"name": "康师傅红烧牛肉面整箱24桶", "image_url": "https://img.jd.com/main.jpg"},
        "created_at": datetime.datetime(2026, 11, 27, 1, 0, 0, tzinfo=datetime.timezone.utc),
    })

    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "bob", "password": "pass12345"})

        ev_res = client.get("/api/candidates/evaluations").json()["data"]
        assert ev_res["total"] == 1
        assert ev_res["items"][0]["price"] == 39.9
        assert ev_res["items"][0]["xianyu_ref"]["screenshot_url"] == "/api/assets/screenshots/770011.jpg"
        assert client.get("/api/assets/screenshots/770011.jpg").status_code == 200
        assert client.get("/api/assets/screenshots/..%2Fsecret.jpg").status_code == 404

        fav_res = client.get("/api/candidates/favorites").json()["data"]
        assert fav_res["total"] == 1
        assert fav_res["items"][0]["price"] == 39.9

        dis = client.post(
            "/api/candidates/dismiss",
            json={"platform": "jd", "product_id": "jd_noodle_1", "source_origin": "xianyu_eval"},
        )
        assert dis.status_code == 200
        assert dis.json()["data"]["status"] == "dismissed"
        # 不再过滤已移除商品：仍可从挑品列表重新找回并带有 was_dismissed 标记，再次选入时自动补全默认价格与图片
        ev_after = client.get("/api/candidates/evaluations").json()["data"]
        assert ev_after["total"] == 1
        assert ev_after["items"][0]["was_dismissed"] is True
        fav_after = client.get("/api/candidates/favorites").json()["data"]
        assert fav_after["total"] == 1
        assert fav_after["items"][0]["was_dismissed"] is True

        repicked = client.post(
            "/api/items/draft",
            json={"platform": "jd", "product_id": "jd_noodle_1", "source_origin": "xianyu_eval"},
        ).json()["data"]
        assert repicked["status"] == "draft"
        assert repicked["price"] == 39.9
        assert len(repicked["images"]) >= 1
        assert client.get("/api/candidates/evaluations").json()["data"]["total"] == 0

        # 从选品库移出后，同样立刻回到挑品列表支持反悔重选，也可直接从 /api/items?status=dismissed 查出并恢复
        assert client.delete(f"/api/items/{repicked['listing_id']}").status_code == 200
        assert client.get("/api/candidates/evaluations").json()["data"]["total"] == 1
        dis_list = client.get("/api/items?status=dismissed").json()["data"]
        assert dis_list["total"] == 1
        assert dis_list["items"][0]["listing_id"] == repicked["listing_id"]
        restored = client.post(
            "/api/items/draft",
            json={"platform": "jd", "product_id": "jd_noodle_1", "source_origin": "xianyu_eval"},
        ).json()["data"]
        assert restored["status"] == "draft"
        assert client.get("/api/items?status=dismissed").json()["data"]["total"] == 0


def test_core_draft_images_proxy_buy_copy_and_upload(tmp_path):
    ai_prompts = []

    def _fake_ai(prompt: str):
        ai_prompts.append(prompt)
        return {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "title": "康师傅牛肉面24桶 官旗代拍直发",
                    "description": "官方旗舰店活动好价，支持帮拍代下单直发，也可以私聊了解同款渠道好价，拍前请先问库存与实时价格。",
                },
                ensure_ascii=False,
            ),
            "metrics": {"model_used": "mock-gemini"},
        }

    db, cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, ai_generator=_fake_ai)
    repo.create_user("curator", hash_password("pass12345"))

    deal_img_id = "dsi_0123456789abcdef0123"
    (cfg.deal_image_dir / f"{deal_img_id}.jpg").write_bytes(b"\xff\xd8\xff\xe0deal")

    db.cols["products"].docs.append({
        "platform": "jd",
        "product_id": "jd_box_9",
        "name": "康师傅红烧牛肉面整箱24桶装",
        "image_url": "https://img.jd.com/1.jpg",
        "carousel_images": [
            "https://img.jd.com/1.jpg",
            "https://img.jd.com/2.jpg",
            "https://img.jd.com/3.jpg",
            "https://img.jd.com/4.jpg",
        ],
        "price": 59.9,
        "activity_price": 45.9,
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 39.9,
            "user_share_images": [f"/api/deals/image/{deal_img_id}"],
        },
    })

    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "curator", "password": "pass12345"})

        draft = client.post(
            "/api/items/draft",
            json={
                "platform": "jd",
                "product_id": "jd_box_9",
                "source_origin": "xianyu_eval",
                "auto_generate_copy": False,
            },
        ).json()["data"]
        lid = draft["listing_id"]
        assert draft["status"] == "draft"
        assert draft["price"] == 39.9
        assert "cost_price" not in draft
        assert "max_cost_price" not in draft
        assert "shipping_fee" not in draft
        assert [x["url"] for x in draft["images"]] == [
            "https://img.jd.com/1.jpg",
            "https://img.jd.com/2.jpg",
            "https://img.jd.com/3.jpg",
            f"/api/deals/image/{deal_img_id}",
        ]

        # 文案为空不能直接标为 ready
        assert client.patch(f"/api/items/{lid}", json={"status": "ready"}).status_code == 400

        # 上传本地图片 + 调用帮拍话术生成（直接落库持久化）
        assert client.post("/api/assets/upload", json={"image_base64": "not-an-image"}).status_code == 400
        up_url = client.post("/api/assets/upload", json={"image_base64": _make_jpeg_base64()}).json()["data"]["url"]
        assert client.get(up_url).status_code == 200

        gen = client.post(f"/api/items/{lid}/generate-copy").json()["data"]
        assert len(ai_prompts) == 1
        assert "买家买这类商品最在意什么" in ai_prompts[0]
        assert "最有说服力" in ai_prompts[0]
        assert "绝对不要写任何交易/物流/售后规则" in ai_prompts[0]
        assert "绝对不要出现任何第三方电商平台名称" in ai_prompts[0]
        assert "40~90" in ai_prompts[0]
        assert "折合单价" in ai_prompts[0]
        assert "代拍、帮拍" in ai_prompts[0]
        assert "个人闲置" in ai_prompts[0]
        assert "Emoji" in ai_prompts[0]
        assert "cost_price" not in ai_prompts[0]
        assert "shipping_fee" not in ai_prompts[0]
        assert gen["copy_status"] == "ready"
        reloaded = client.get(f"/api/items/{lid}").json()["data"]
        assert reloaded["title"] == gen["title"]
        assert reloaded["description"] == gen["description"]
        assert reloaded["template_ids"] == ["direct_fast"]
        assert reloaded["template_id"] == "direct_fast"
        assert "24小时全自动下单系统" in reloaded["full_description"]
        assert reloaded["copy_status"] == "ready"

        ready = client.patch(
            f"/api/items/{lid}",
            json={
                "title": gen["title"],
                "description": gen["description"],
                "images": [draft["images"][0], {"url": up_url, "origin": "upload"}],
                "price": 41.5,
                "status": "ready",
            },
        ).json()["data"]
        assert ready["status"] == "ready"
        assert ready["price"] == 41.5
        assert ready["confirmed_at"] != ""
        assert ready["template_id"] == "direct_fast"
        assert "24小时全自动下单系统" in ready["full_description"]


def test_pluggable_channels_qr_login_sync_reconcile_and_shutdown(tmp_path):
    cfg_dir = tmp_path / "data" / "channel_profiles"
    xianyu_adapter = _FakeChannelAdapter(cfg_dir, channel_code="xianyu", channel_name="闲鱼", auto_publish=False)
    taobao_adapter = _FakeChannelAdapter(
        cfg_dir, channel_code="taobao", channel_name="淘宝", auto_publish=True, auto_downshelf=True
    )
    taobao_adapter.online_state = True

    db, cfg, repo, _svc, registry, _ch_svc, app = _build_env(
        tmp_path,
        adapters=[xianyu_adapter, taobao_adapter],
    )
    repo.create_user("15310625037", hash_password("123456"))

    # 托管目录严格落在 channel_profiles_dir/<channel>/<username>，绝不信任非法路径
    p_dir = xianyu_adapter.profile_dir_for("15310625037")
    assert p_dir == (cfg.channel_profiles_dir / "xianyu" / "15310625037").resolve()
    try:
        xianyu_adapter.profile_dir_for("../escape")
        raise AssertionError("非法用户名应被拦截")
    except ValueError:
        pass

    # 本地商品素材与上游源品
    db.cols["products"].docs.extend([
        {
            "platform": "jd",
            "product_id": "jd_on_1",
            "name": "维达抽纸整箱24包超韧系列",
            "price": 39.9,
            "activity_price": 26.9,
            "is_off_promotion": False,
        },
        {
            "platform": "pdd",
            "product_id": "pdd_off_2",
            "name": "蒙牛纯牛奶250ml*16盒整箱",
            "price": 49.0,
            "activity_price": 32.0,
            "is_off_promotion": True,
        },
    ])
    db.cols["xy_listings"].docs.extend([
        {
            "listing_id": "xyl_auto_match",
            "owner": "15310625037",
            "platform": "jd",
            "product_id": "jd_on_1",
            "status": "ready",
            "title": "维达抽纸整箱24包超韧系列 官旗代拍",
            "description": "官旗直发",
            "images": [{"url": "https://img.jd.com/a.jpg", "origin": "official"}],
            "price": 26.9,
        },
        {
            "listing_id": "xyl_manual_match",
            "owner": "15310625037",
            "platform": "pdd",
            "product_id": "pdd_off_2",
            "status": "ready",
            "title": "纯牛奶整箱好价帮拍",
            "description": "支持帮拍",
            "images": [{"url": "https://img.pdd.com/b.jpg", "origin": "official"}],
            "price": 32.0,
        },
    ])

    xianyu_adapter.online_items = [
        {
            "item_id": "xy_item_1",
            "title": "维达抽纸整箱24包超韧系列 官旗代拍",
            "price": "26.9",
            "want_info": "5人想要",
            "pic_url": "https://img.goofish.com/1.jpg",
            "item_url": "https://www.goofish.com/item?id=xy_item_1",
            "is_online": True,
        },
        {
            "item_id": "xy_item_2",
            "title": "营养早餐奶箱装",
            "price": "32.0",
            "want_info": "2人想要",
            "pic_url": "https://img.goofish.com/2.jpg",
            "item_url": "https://www.goofish.com/item?id=xy_item_2",
            "is_online": True,
        },
    ]
    xianyu_adapter.abnormal_items = [
        {
            "item_id": "xy_item_abn",
            "title": "已下架残留款",
            "price": "19.9",
            "status_label": "已被下架/删除(status=-9)",
            "is_online": False,
        }
    ]

    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "15310625037", "password": "123456"})

        # 1. 多渠道注册表同时支持闲鱼与淘宝，核心未改动
        chs = client.get("/api/channels").json()["data"]["channels"]
        assert [c["channel"] for c in chs] == ["xianyu", "taobao"]
        assert chs[0]["bound"] is False

        # 未登录同步提交返回 202，后台任务失败并标记 ACCOUNT_OFFLINE
        unlogged_sync = client.post("/api/channels/xianyu/sync")
        assert unlogged_sync.status_code == 202
        unlogged_job = _wait_job(client, "xianyu", unlogged_sync.json()["data"]["job"]["job_id"])
        assert unlogged_job["status"] == "failed"
        assert unlogged_job["error_code"] == "ACCOUNT_OFFLINE"

        # 2. 扫码登录全生命周期：start -> qr image -> waiting -> scanned -> success
        start = client.post("/api/channels/xianyu/login/start").json()["data"]
        sid = start["session_id"]
        qr_img_resp = client.get(f"/api/channels/xianyu/login/qr/{sid}")
        assert qr_img_resp.status_code == 200
        assert qr_img_resp.headers["content-type"].startswith("image/png")
        assert "no-store" in qr_img_resp.headers.get("cache-control", "")

        assert client.get(f"/api/channels/xianyu/login/status/{sid}").json()["data"]["state"] == "waiting_scan"
        assert client.get(f"/api/channels/xianyu/login/status/{sid}").json()["data"]["state"] == "scanned"
        done = client.get(f"/api/channels/xianyu/login/status/{sid}").json()["data"]
        assert done["state"] == "success"
        assert done["nickname"] == "小王好价帮拍"

        # 成功后账号状态持久化在统一的 xy_channels 表
        chs_after = client.get("/api/channels").json()["data"]["channels"]
        assert chs_after[0]["bound"] is True
        assert chs_after[0]["online"] is True
        assert chs_after[0]["nickname"] == "小王好价帮拍"

        # 3. 同步闲鱼在售并自动标题对账
        sync_resp = client.post("/api/channels/xianyu/sync")
        assert sync_resp.status_code == 202
        sync_job = _wait_job(client, "xianyu", sync_resp.json()["data"]["job"]["job_id"])
        assert sync_job["status"] == "completed"
        synced = client.get("/api/channels/xianyu/selling").json()["data"]
        assert synced["online_count"] == 2
        assert synced["abnormal_count"] == 1
        assert synced["online_items"][0]["link_mode"] == "auto_title"
        assert synced["online_items"][0]["linked_listing_id"] == "xyl_auto_match"
        assert synced["online_items"][0]["upstream_status"] == "online"
        assert synced["online_items"][0]["upstream_live_price"] == 26.9
        assert synced["online_items"][1]["link_mode"] == "unlinked"

        # 4. 手动关联 xy_item_2 -> xyl_manual_match，立刻识别上游已下架预警
        linked = client.post(
            "/api/channels/xianyu/selling/xy_item_2/link",
            json={"listing_id": "xyl_manual_match"},
        ).json()["data"]
        item2 = next(x for x in linked["online_items"] if x["item_id"] == "xy_item_2")
        assert item2["link_mode"] == "manual"
        assert item2["upstream_status"] == "off_promotion"
        assert item2["off_promotion_alert"] is True
        assert linked["off_promotion_alert_count"] == 1

        # 5. 能力门控：未开启写能力渠道返回 501；开启写能力渠道返回 202 后台任务并记录外部链接
        assert client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_auto_match"}).status_code == 501
        assert client.post("/api/channels/xianyu/downshelf", json={"external_item_id": "xy_item_1"}).status_code == 501
        tb_pub = client.post("/api/channels/taobao/publish", json={"listing_id": "xyl_auto_match"})
        assert tb_pub.status_code == 202
        tb_job = _wait_job(client, "taobao", tb_pub.json()["data"]["job"]["job_id"])
        assert tb_job["status"] == "completed"
        assert tb_job["published"][0]["item_url"].startswith("https://www.goofish.com/item?id=")

        # 取消接口支持无 body 和带 session_id
        assert client.post("/api/channels/xianyu/login/cancel").status_code == 200
        assert client.post("/api/channels/xianyu/login/cancel", json={"session_id": sid}).status_code == 200

    # TestClient 退出 lifespan 时确定性调用 registry.shutdown()
    assert xianyu_adapter.shutdown_called is True
    assert taobao_adapter.shutdown_called is True


def test_profile_lock_scope_isolates_seller_from_global_discovery_lock(tmp_path):
    profile_a = str(tmp_path / "profiles" / "xianyu" / "user_a")
    profile_b = str(tmp_path / "profiles" / "xianyu" / "user_b")
    test_global_lock = str(tmp_path / "global_test.lock")

    # 在全局锁被 discovery 持有的情况下，profile 锁必须零等待直接拿到（故障域隔离）
    entered = threading.Event()
    done = threading.Event()

    with patch.object(xy_session, "_GLOBAL_LOCK_FILE_PATH", test_global_lock):
        def _hold_global():
            with xy_session._acquire_serial_browser_lock(
                "W:\\temp\\xianyu_xiaohao", task_name="discovery", lock_timeout_sec=5.0
            ):
                entered.set()
                done.wait(timeout=3.0)

        t = threading.Thread(target=_hold_global, daemon=True)
        t.start()
        try:
            assert entered.wait(timeout=2.0)

            t0 = time.monotonic()
            with xy_session._acquire_serial_browser_lock(
                profile_a, task_name="qr_login", lock_timeout_sec=1.5, lock_scope="profile"
            ):
                with xy_session._acquire_serial_browser_lock(
                    profile_b, task_name="qr_login", lock_timeout_sec=1.5, lock_scope="profile"
                ):
                    elapsed = time.monotonic() - t0
            assert elapsed < 1.0
        finally:
            done.set()
            t.join(timeout=3.0)


def test_xianyu_qr_worker_keep_login_atomic_replace_and_sanitized_errors(tmp_path):
    from xianyu_workbench.channels.xianyu import (
        XianyuChannelAdapter,
        _XianyuQrLoginWorker,
        _replace_profile_dir,
    )

    class _FakeBtn:
        def __init__(self, visible: bool):
            self._visible = visible
            self.clicked = False

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return self._visible

        def click(self) -> None:
            self.clicked = True

    class _FakeLocator:
        def __init__(self, btns):
            self._btns = btns

        @property
        def first(self):
            return self._btns[0]

        def count(self) -> int:
            return len(self._btns)

    qr_btn = _FakeBtn(visible=True)

    class _FakeLoginFrame:
        def locator(self, selector: str):
            assert selector == ".qrcode-login button.keep-login-confirm-btn.primary"
            return _FakeLocator([qr_btn])

    worker = _XianyuQrLoginWorker(session_id="qr_t1", owner="15310625037", profile_dir=tmp_path / "p")
    assert worker._click_keep_login_if_visible(_FakeLoginFrame()) is True
    assert qr_btn.clicked is True

    # 验证全新扫码临时目录原子替换已有旧目录（清除历史“不保持”污染且无残留目录）
    target = tmp_path / "profiles" / "xianyu" / "15310625037"
    target.mkdir(parents=True)
    (target / "stale_not_keep.txt").write_text("old", encoding="utf-8")

    staging = target.with_name("15310625037.staging_qr123")
    staging.mkdir(parents=True)
    (staging / "fresh_keep.txt").write_text("new", encoding="utf-8")

    _replace_profile_dir(staging, target)
    assert not staging.exists()
    assert not (target / "stale_not_keep.txt").exists()
    assert (target / "fresh_keep.txt").read_text(encoding="utf-8") == "new"
    assert [p.name for p in target.parent.iterdir()] == ["15310625037"]

    # 验证渠道错误文案不透出 open_browser_for_manual_use 或本机目录路径
    adapter = XianyuChannelAdapter(tmp_path / "profiles")
    raw_offline = {
        "ok": False,
        "error_code": "ACCOUNT_OFFLINE",
        "message": "请暂停自动重试并调用 open_browser_for_manual_use(r'W:\\secret\\path') 人工处理",
    }
    with patch("xianyu_workbench.channels.xianyu.check_login_status", return_value=raw_offline), patch(
        "xianyu_workbench.channels.xianyu.get_selling_items", return_value=raw_offline
    ):
        st = adapter.check_status("15310625037")
        assert st.online is False
        assert "open_browser_for_manual_use" not in st.message
        assert "secret" not in st.message
        assert "扫码绑定" in st.message

        sy = adapter.sync_selling_items("15310625037")
        assert sy.ok is False
        assert "open_browser_for_manual_use" not in sy.message
        assert "扫码绑定" in sy.message


def test_manual_publish_downshelf_reconcile_and_multiuser_isolation(tmp_path):
    cfg_dir = tmp_path / "data" / "channel_profiles"
    xianyu_adapter = _FakeChannelAdapter(
        cfg_dir, channel_code="xianyu", channel_name="闲鱼", auto_publish=True, auto_downshelf=True
    )
    xianyu_adapter.online_state = True
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, adapters=[xianyu_adapter])

    repo.create_user("user_a", hash_password("123456"))
    repo.create_user("user_b", hash_password("123456"))

    db.cols["products"].docs.extend([
        {
            "platform": "jd",
            "product_id": "jd_shared_1",
            "name": "共享爆款纸巾整箱",
            "price": 39.9,
            "activity_price": 24.9,
            "is_off_promotion": False,
        },
        {
            "platform": "pdd",
            "product_id": "pdd_new_2",
            "name": "德芙黑巧克力大碗装",
            "price": 45.0,
            "activity_price": 29.9,
            "is_off_promotion": False,
        },
        {
            "platform": "taobao",
            "product_id": "tb_dead_3",
            "name": "已失效商品不应上架",
            "price": 19.9,
            "is_off_promotion": True,
        },
    ])

    # A 和 B 同时挑选同一件商品 (jd, jd_shared_1)，验证多用户完全隔离
    db.cols["xy_listings"].docs.extend([
        {
            "listing_id": "xyl_a1",
            "owner": "user_a",
            "platform": "jd",
            "product_id": "jd_shared_1",
            "status": "ready",
            "title": "共享爆款纸巾整箱 帮拍",
            "description": "官旗直发",
            "images": [{"url": "https://img.jd.com/1.jpg", "origin": "official"}],
            "price": 24.9,
        },
        {
            "listing_id": "xyl_a2",
            "owner": "user_a",
            "platform": "pdd",
            "product_id": "pdd_new_2",
            "status": "ready",
            "title": "德芙黑巧大碗装 帮拍",
            "description": "支持帮拍",
            "images": [{"url": "https://img.pdd.com/2.jpg", "origin": "official"}],
            "price": 29.9,
        },
        {
            "listing_id": "xyl_a3_dead",
            "owner": "user_a",
            "platform": "taobao",
            "product_id": "tb_dead_3",
            "status": "ready",
            "title": "失效商品",
            "description": "已失效",
            "images": [{"url": "https://img.tb.com/3.jpg", "origin": "official"}],
            "price": 19.9,
        },
        {
            "listing_id": "xyl_b1",
            "owner": "user_b",
            "platform": "jd",
            "product_id": "jd_shared_1",
            "status": "ready",
            "title": "B用户的纸巾选品",
            "description": "B专用描述",
            "images": [{"url": "https://img.jd.com/1.jpg", "origin": "official"}],
            "price": 25.5,
        },
    ])

    # 闲鱼上当前有 1 件多余旧商品
    xianyu_adapter.online_items = [
        {
            "item_id": "xy_extra_99",
            "title": "早年多余的杂物商品",
            "price": "12.0",
            "want_info": "",
            "pic_url": "https://img.goofish.com/extra.jpg",
            "item_url": "https://www.goofish.com/item?id=xy_extra_99",
            "is_online": True,
        }
    ]

    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "user_a", "password": "123456"})

        # 1. 手动上架 xyl_a1：后台任务记录 item_id 与可跳转 item_url，禁止重复上架，禁止上架失效商品
        pub = client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_a1"})
        assert pub.status_code == 202
        pub_job = _wait_job(client, "xianyu", pub.json()["data"]["job"]["job_id"])
        assert pub_job["status"] == "completed"
        a1_ext_id = pub_job["published"][0]["item_id"]
        assert pub_job["published"][0]["item_url"] == f"https://www.goofish.com/item?id={a1_ext_id}"
        selling_after_pub = client.get("/api/channels/xianyu/selling").json()["data"]
        assert selling_after_pub["publications"]["xyl_a1"]["status"] == "online"

        assert client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_a1"}).status_code == 409
        assert client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_a3_dead"}).status_code == 400

        # 2. 同步选品库预览：refresh=True 拉取线上 xy_extra_99；区分外部帖子 recommended=False
        prev = client.post("/api/channels/xianyu/reconcile/preview", json={"refresh": True}).json()["data"]
        assert [x["listing_id"] for x in prev["to_publish"]] == ["xyl_a2"]
        assert [x["item_id"] for x in prev["to_downshelf"]] == ["xy_extra_99"]
        assert prev["to_downshelf"][0]["downshelf_category"] == "external_unlinked"
        assert prev["to_downshelf"][0]["recommended"] is False
        assert [x["listing_id"] for x in prev["already_synced"]] == ["xyl_a1"]
        assert [x["listing_id"] for x in prev["skipped_off_promotion"]] == ["xyl_a3_dead"]

        # 3. 执行同步选品库：自动下架 xy_extra_99，自动上架 xyl_a2，且重复传 xyl_a1 幂等跳过
        applied_resp = client.post(
            "/api/channels/xianyu/reconcile/apply",
            json={"publish_listing_ids": ["xyl_a2", "xyl_a1"], "downshelf_item_ids": ["xy_extra_99"]},
        )
        assert applied_resp.status_code == 202
        applied = _wait_job(client, "xianyu", applied_resp.json()["data"]["job"]["job_id"])
        assert len(applied["downshelved"]) == 1 and applied["downshelved"][0]["item_id"] == "xy_extra_99"
        assert len(applied["published"]) == 1 and applied["published"][0]["listing_id"] == "xyl_a2"
        assert applied["published"][0]["item_url"].startswith("https://www.goofish.com/item?id=")
        assert applied["failed"] == []

        # 4. 手动下架刚上架的 xyl_a1，清除在线态
        dw = client.post("/api/channels/xianyu/downshelf", json={"external_item_id": a1_ext_id})
        assert dw.status_code == 202
        dw_job = _wait_job(client, "xianyu", dw.json()["data"]["job"]["job_id"])
        assert dw_job["status"] == "completed"
        dw_selling = client.get("/api/channels/xianyu/selling").json()["data"]
        assert all(x["item_id"] != a1_ext_id for x in dw_selling["online_items"])
        assert dw_selling["publications"]["xyl_a1"]["status"] == "downshelf"

        # 5. 切到 user_b 登录，验证 B 账号选品与渠道快照完全不受 user_a 影响
        client.post("/api/auth/login", json={"username": "user_b", "password": "123456"})
        b_items = client.get("/api/items?status=ready").json()["data"]["items"]
        assert [x["listing_id"] for x in b_items] == ["xyl_b1"]
        b_selling = client.get("/api/channels/xianyu/selling").json()["data"]
        assert b_selling["publications"] == {}
        assert b_selling["online_items"] == []


def test_xianyu_adapter_local_image_resolution_and_profile_lock_scope(tmp_path):
    from xianyu_workbench.channels.xianyu import XianyuChannelAdapter

    upload_dir = tmp_path / "uploads"
    deal_dir = tmp_path / "deal_images"
    upload_dir.mkdir()
    deal_dir.mkdir()

    upl_file = upload_dir / "upl_0123456789abcdef.jpg"
    upl_file.write_bytes(b"\xff\xd8\xff\xd9")
    deal_file = deal_dir / "dsi_0123456789abcdef0123.jpg"
    deal_file.write_bytes(b"\xff\xd8\xff\xd9")

    adapter = XianyuChannelAdapter(tmp_path / "profiles", upload_dir=upload_dir, deal_image_dir=deal_dir)
    assert adapter.capabilities.auto_publish is True
    assert adapter.capabilities.auto_downshelf is True

    resolved = adapter._resolve_publish_images([
        {"url": "https://img.jd.com/remote.jpg", "origin": "official"},
        {"url": "/api/assets/uploads/upl_0123456789abcdef.jpg", "origin": "upload"},
        {"url": "/api/deals/image/dsi_0123456789abcdef0123", "origin": "deal"},
    ])
    assert resolved[0] == "https://img.jd.com/remote.jpg"
    assert Path(resolved[1]) == upl_file.resolve()
    assert Path(resolved[2]) == deal_file.resolve()

    try:
        adapter._resolve_publish_images([{"url": "/api/assets/uploads/../../secret.jpg"}])
        raise AssertionError("非法路径应被拦截")
    except ValueError:
        pass

    pub_calls = []
    dw_calls = []
    with patch(
        "xianyu_workbench.channels.xianyu.publish_item",
        side_effect=lambda **kw: pub_calls.append(kw) or {"ok": True, "item_id": "xy_88", "item_url": "https://www.goofish.com/item?id=xy_88", "title": "t", "price": "9.90"},
    ), patch(
        "xianyu_workbench.channels.xianyu.downshelf_item",
        side_effect=lambda **kw: dw_calls.append(kw) or {"ok": True, "item_id": kw["item_id"]},
    ):
        p_res = adapter.publish_item("user_1", {"title": "测试", "description": "描述", "price": 9.9, "images": [{"url": "https://img.jd.com/a.jpg"}]})
        assert p_res["ok"] is True and pub_calls[0]["lock_scope"] == "profile"
        d_res = adapter.downshelf_item("user_1", "xy_88")
        assert d_res["ok"] is True and dw_calls[0]["lock_scope"] == "profile"


def test_dismiss_is_user_isolated_and_original_urls_returned(tmp_path):
    adapter = _FakeChannelAdapter(
        tmp_path / "data" / "channel_profiles",
        channel_code="xianyu",
        auto_publish=True,
        auto_downshelf=True,
    )
    adapter.online_state = True
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, adapters=[adapter])

    repo.create_user("user_a", hash_password("123456"), bound_shop_uid="uid_shared")
    repo.create_user("user_b", hash_password("123456"), bound_shop_uid="uid_shared")

    db.cols["products"].docs.extend([
        {
            "platform": "jd",
            "product_id": "jd_hash_1",
            "name": "京东测试好价",
            "price": 59.0,
            "activity_price": 29.0,
            "product_url": "https://jingfen.jd.com/detail/ABC123.html",
            "image_url": "https://img14.360buyimg.com/test1.jpg",
            "deal_info": {
                "is_deal_tip": True,
                "deal_price": 29.0,
                "source_url": "https://guangdiu.com/detail.php?id=9001",
            },
        },
        {
            "platform": "pdd",
            "product_id": "729779165834",
            "goods_sign": "E9L2SrLxSignTest",
            "name": "拼多多兜底链接测试",
            "price": 49.0,
            "activity_price": 35.0,
            "image_url": "https://img.pddpic.com/test2.jpg",
        },
        {
            "platform": "taobao",
            "product_id": "26yKM4vTestId",
            "goods_sign": "eQ2Sign-26yKM4vTestId",
            "name": "淘宝兜底链接测试",
            "price": 39.0,
            "activity_price": 19.0,
            "image_url": "https://img.alicdn.com/test3.jpg",
        },
    ])
    db.cols["favorites"].docs.extend([
        {"uid": "uid_shared", "platform": "pdd", "product_id": "729779165834", "collected_price": 35.0, "snapshot": {"name": "拼多多兜底链接测试", "goods_sign": "E9L2SrLxSignTest"}},
        {"uid": "uid_shared", "platform": "taobao", "product_id": "26yKM4vTestId", "collected_price": 19.0, "snapshot": {"name": "淘宝兜底链接测试"}},
    ])
    db.cols["xianyu_deal_evaluations"].docs.extend([
        {
            "platform": "jd",
            "product_id": "jd_hash_1",
            "is_my_product_better": True,
            "final_winner": "my_product",
            "cost_performance_ratio": 1.6,
            "activity_price": 29.0,
            "best_xianyu_product": {
                "item_id": "1072780724261",
                "title": "闲鱼同款比价帖",
                "comparable_price": 45.0,
            },
        },
    ])

    with TestClient(app) as client:
        # 1. A 登录后分别查看比价好货和收藏夹中仅保留的两个链接：本店商品编码(main_item_code) + 闲鱼参考帖(item_url)
        me = client.post("/api/auth/login", json={"username": "user_a", "password": "123456"}).json()["data"]
        assert me["user"]["username"] == "user_a"
        me_info = client.get("/api/auth/me").json()["data"]
        assert int(me_info["main_site_port"]) > 0

        ev_items = client.get("/api/candidates/evaluations").json()["data"]["items"]
        assert len(ev_items) == 1
        assert ev_items[0]["main_item_code"].startswith("p1_")
        assert "product_url" not in ev_items[0] and "deal_source_url" not in ev_items[0]
        assert ev_items[0]["xianyu_ref"]["item_url"] == "https://www.goofish.com/item?id=1072780724261"

        fav_items = client.get("/api/candidates/favorites").json()["data"]["items"]
        by_plat = {x["platform"]: x for x in fav_items}
        assert by_plat["pdd"]["main_item_code"].startswith("p1_")
        assert by_plat["taobao"]["main_item_code"].startswith("p1_")

        from public_boundary import decode_item_code
        assert decode_item_code(ev_items[0]["main_item_code"]) == ("jd", "jd_hash_1")
        assert decode_item_code(by_plat["pdd"]["main_item_code"]) == ("pdd", "729779165834")

        # 2. A 将京东好价选入草稿并上架；将拼多多商品点「不要」
        draft = client.post(
            "/api/items/draft",
            json={"platform": "jd", "product_id": "jd_hash_1", "source_origin": "xianyu_eval"},
        ).json()["data"]
        assert draft["main_item_code"] == ev_items[0]["main_item_code"]
        assert draft["xianyu_ref_url"] == "https://www.goofish.com/item?id=1072780724261"

        # A 的列表与在售视图同样透出本店商品编码
        items_res = client.get("/api/items").json()["data"]["items"]
        assert items_res[0]["main_item_code"] == ev_items[0]["main_item_code"]
        assert items_res[0]["xianyu_ref_url"] == "https://www.goofish.com/item?id=1072780724261"
        client.patch(
            f"/api/items/{draft['listing_id']}",
            json={"status": "ready", "description": "好价帮拍测试"},
        )
        pub = client.post("/api/channels/xianyu/publish", json={"listing_id": draft["listing_id"]})
        assert pub.status_code == 202
        _wait_job(client, "xianyu", pub.json()["data"]["job"]["job_id"])
        selling_data = client.get("/api/channels/xianyu/selling").json()["data"]
        assert selling_data["online_items"][0]["linked_main_item_code"] == ev_items[0]["main_item_code"]

        assert client.post(
            "/api/candidates/dismiss",
            json={"platform": "pdd", "product_id": "729779165834", "source_origin": "favorite"},
        ).status_code == 200
        assert client.post(
            "/api/candidates/dismiss",
            json={"platform": "jd", "product_id": "jd_hash_1", "source_origin": "xianyu_eval"},
        ).status_code == 200

        # 2. A 移除/跳过后，不再从挑品列表中永久过滤（可随时重新选回，并保留个人隔离互不影响）
        ev_items_a = client.get("/api/candidates/evaluations").json()["data"]["items"]
        assert len(ev_items_a) == 1 and ev_items_a[0]["was_dismissed"] is True
        fav_items_a = client.get("/api/candidates/favorites").json()["data"]["items"]
        assert sorted(x["platform"] for x in fav_items_a) == ["pdd", "taobao"]

        # 3. 切换到 B 登录（同主站收藏池）：B 的挑品卡片不受 A 的移除状态影响（was_dismissed=False）
        assert client.post("/api/auth/login", json={"username": "user_b", "password": "123456"}).status_code == 200
        b_eval = client.get("/api/candidates/evaluations").json()["data"]["items"]
        assert len(b_eval) == 1 and b_eval[0]["product_id"] == "jd_hash_1" and b_eval[0]["was_dismissed"] is False
        b_fav = client.get("/api/candidates/favorites").json()["data"]["items"]
        assert sorted(x["platform"] for x in b_fav) == ["pdd", "taobao"]
        assert all(x["was_dismissed"] is False for x in b_fav)


def test_seller_publish_item_captures_bounded_failure_screenshot(tmp_path):
    from contextlib import contextmanager
    from xianyu_workbench.client import seller
    from xianyu_workbench.client.session import XianyuOfflineError

    img_file = tmp_path / "good.jpg"
    img_file.write_bytes(b"\xff\xd8\xff\xd9")
    fail_dir = tmp_path / "publish_failures"
    fail_dir.mkdir()

    # 预填 54 张旧截图，验证有界保留不超过 50 张
    for idx in range(54):
        old_p = fail_dir / f"pubfail_{1700000000 + idx:d}_{idx:08x}.jpg"
        old_p.write_bytes(b"\xff\xd8\xff\xd9")

    class _DummyLocator:
        def __init__(self):
            self.first = self

        def count(self):
            return 1

        def set_input_files(self, files):
            return None

        def click(self):
            return None

        def fill(self, text):
            return None

    class _DummyPage:
        url = "https://www.goofish.com/publish"

        def __init__(self, *, raise_on_fill=False):
            self.raise_on_fill = raise_on_fill
            self.screenshot_calls = 0

        def on(self, evt, cb):
            return None

        def goto(self, url, **kw):
            return None

        def wait_for_timeout(self, ms):
            return None

        def locator(self, sel):
            if self.raise_on_fill and "contenteditable" in sel:
                class _BoomLoc(_DummyLocator):
                    def fill(self, text):
                        raise RuntimeError("富文本编辑器超时")
                return _BoomLoc()
            return _DummyLocator()

        def evaluate(self, script):
            return "标题含不支持词汇"

        def screenshot(self, *, type="jpeg", quality=80):
            self.screenshot_calls += 1
            return b"\xff\xd8\xff\xe0MOCKJPEG\xff\xd9"

    def _run_case(mode: str):
        page = _DummyPage(raise_on_fill=(mode == "boom"))

        @contextmanager
        def _fake_guard(**kw):
            yield object(), page, {"display_name": "测试账号", "user_id": "1001"}

        def _fake_verify(*args, **kw):
            if mode == "offline":
                raise XianyuOfflineError("dummy", "弹窗登录失效", error_code="ACCOUNT_OFFLINE")
            return "1001"

        with patch.object(seller, "_browser_session_guard", _fake_guard), patch.object(
            seller, "_verify_account_online", _fake_verify
        ):
            return page, seller.publish_item(
                "测试商品标题",
                "测试商品描述文案",
                [str(img_file)],
                19.9,
                user_data_dir=str(tmp_path / "profile"),
                failure_screenshot_dir=str(fail_dir),
            )

    page1, res_no_id = _run_case("no_id")
    assert res_no_id["ok"] is False and res_no_id["error_code"] == "PUBLISH_FAILED"
    assert page1.screenshot_calls == 1
    assert res_no_id["screenshot_file"].startswith("pubfail_")
    assert (fail_dir / res_no_id["screenshot_file"]).is_file()

    page2, res_offline = _run_case("offline")
    assert res_offline["ok"] is False and res_offline["is_offline"] is True
    assert page2.screenshot_calls == 1
    assert (fail_dir / res_offline["screenshot_file"]).is_file()

    page3, res_boom = _run_case("boom")
    assert res_boom["ok"] is False and res_boom["error_code"] == "PUBLISH_ERROR"
    assert page3.screenshot_calls == 1
    assert (fail_dir / res_boom["screenshot_file"]).is_file()

    kept = list(fail_dir.glob("pubfail_*.jpg"))
    assert len(kept) <= seller._MAX_PUBLISH_FAILURE_SCREENSHOTS


def test_publish_failure_screenshot_api_persistence_and_clear(tmp_path):
    adapter = _FakeChannelAdapter(
        tmp_path / "data" / "channel_profiles",
        channel_code="xianyu",
        auto_publish=True,
        auto_downshelf=True,
    )
    adapter.online_state = True
    should_fail = {"flag": True}
    shot_name = "pubfail_1700000123_deadbeef.jpg"

    def _custom_publish(username, item_payload):
        if should_fail["flag"]:
            return {
                "ok": False,
                "is_offline": False,
                "error_code": "PUBLISH_FAILED",
                "message": "闲鱼页面拦截：缺少必填属性",
                "failure_screenshot_url": f"/api/assets/publish-failures/{shot_name}",
            }
        return {
            "ok": True,
            "is_offline": False,
            "item_id": "xy_ok_888",
            "item_url": "https://www.goofish.com/item?id=xy_ok_888",
            "title": item_payload["title"],
            "price": "15.00",
            "account_id": "4229872747",
            "nickname": "清和愿ovo",
        }

    adapter.publish_item = _custom_publish
    db, cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, adapters=[adapter])
    (cfg.publish_fail_dir / shot_name).write_bytes(b"\xff\xd8\xff\xe0FAILSHOT\xff\xd9")

    db.cols["products"].docs.append({
        "platform": "pdd",
        "product_id": "p_fail_1",
        "name": "失败演示商品",
        "price": 19.9,
        "activity_price": 19.9,
        "is_off_promotion": False,
    })
    repo.create_user("user_fail", hash_password("123456"))
    db.cols["xy_listings"].docs.append({
        "listing_id": "xyl_fail_1",
        "owner": "user_fail",
        "platform": "pdd",
        "product_id": "p_fail_1",
        "product_name": "失败演示商品",
        "title": "失败演示商品",
        "description": "文案完整",
        "price": 15.0,
        "images": [{"url": "https://img.pddpic.com/1.jpg", "origin": "official"}],
        "status": "ready",
    })
    repo.upsert_channel_account("user_fail", "xianyu", {
        "bound": True,
        "online": True,
        "account_id": "4229872747",
        "nickname": "清和愿ovo",
    })

    with TestClient(app) as client:
        # 未登录禁止读取失败截图
        assert client.get(f"/api/assets/publish-failures/{shot_name}").status_code == 401
        assert client.post("/api/auth/login", json={"username": "user_fail", "password": "123456"}).status_code == 200

        # 非法路径穿越拦截
        assert client.get("/api/assets/publish-failures/..%2Fsecret.jpg").status_code == 404

        # 1. 单品手动上架失败：异步执行后写入该商品本身的 publish_failure 并开放鉴权读图
        pub_fail = client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_fail_1"})
        assert pub_fail.status_code == 202
        pub_fail_job = _wait_job(client, "xianyu", pub_fail.json()["data"]["job"]["job_id"])
        assert pub_fail_job["status"] == "failed"
        item_detail = client.get("/api/items/xyl_fail_1").json()["data"]
        fail_info = item_detail["publish_failure"]
        assert fail_info is not None
        assert fail_info["channel"] == "xianyu"
        assert fail_info["screenshot_url"] == f"/api/assets/publish-failures/{shot_name}"
        assert "缺少必填属性" in fail_info["message"]

        # 选品库列表也能直接看到该商品自身的失败记录
        listed_item = client.get("/api/items").json()["data"]["items"][0]
        assert listed_item["publish_failure"]["screenshot_url"] == fail_info["screenshot_url"]

        img_resp = client.get(fail_info["screenshot_url"])
        assert img_resp.status_code == 200
        assert img_resp.headers["content-type"].startswith("image/jpeg")

        # 2. 对账批量执行失败也附带 screenshot_url，且同样沉淀到对应商品记录
        reconcile_resp = client.post(
            "/api/channels/xianyu/reconcile/apply",
            json={"publish_listing_ids": ["xyl_fail_1"], "downshelf_item_ids": []},
        )
        assert reconcile_resp.status_code == 202
        reconcile_fail = _wait_job(client, "xianyu", reconcile_resp.json()["data"]["job"]["job_id"])
        assert len(reconcile_fail["failed"]) == 1
        assert reconcile_fail["failed"][0]["screenshot_url"] == fail_info["screenshot_url"]

        # 3. 显式清除该商品的失败记录
        cleared = client.post("/api/items/xyl_fail_1/failure/clear").json()["data"]
        assert cleared["publish_failure"] is None

        # 4. 再次失败后成功重试上架 -> 自动清空该商品自身的 publish_failure
        fail_again = client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_fail_1"})
        assert fail_again.status_code == 202
        assert _wait_job(client, "xianyu", fail_again.json()["data"]["job"]["job_id"])["status"] == "failed"
        assert client.get("/api/items/xyl_fail_1").json()["data"]["publish_failure"] is not None
        should_fail["flag"] = False
        pub_ok = client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_fail_1"})
        assert pub_ok.status_code == 202
        pub_ok_job = _wait_job(client, "xianyu", pub_ok.json()["data"]["job"]["job_id"])
        assert pub_ok_job["status"] == "completed"
        assert client.get("/api/items/xyl_fail_1").json()["data"]["publish_failure"] is None


def test_eval_source_type_filter_and_want_cnt_sort(tmp_path):
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path)
    repo.create_user("picker", hash_password("123456"))

    db.cols["products"].docs.extend([
        {"platform": "jd", "product_id": "p_deal_hot", "name": "线报高热度款", "price": 50.0, "activity_price": 29.0, "is_off_promotion": False},
        {"platform": "pdd", "product_id": "p_off_hot", "name": "官方最高想要款", "price": 60.0, "activity_price": 39.0, "is_off_promotion": False},
        {"platform": "taobao", "product_id": "p_deal_ratio", "name": "线报高性价比款", "price": 80.0, "activity_price": 19.0, "is_off_promotion": False},
        {"platform": "jd", "product_id": "p_off_none", "name": "官方无热度款", "price": 40.0, "activity_price": 25.0, "is_off_promotion": False},
    ])
    db.cols["xianyu_deal_evaluations"].docs.extend([
        {
            "platform": "jd",
            "product_id": "p_deal_hot",
            "source_type": "deal_tip",
            "is_my_product_better": True,
            "final_winner": "my_product",
            "cost_performance_ratio": 1.2,
            "activity_price": 29.0,
            "best_xianyu_product": {"item_id": "xy_1", "want_cnt": 520, "comparable_price": 40.0},
        },
        {
            "platform": "pdd",
            "product_id": "p_off_hot",
            "source_type": "official",
            "is_my_product_better": True,
            "final_winner": "my_product",
            "cost_performance_ratio": 1.4,
            "activity_price": 39.0,
            "best_xianyu_product": {"item_id": "xy_2", "want_cnt": 1800, "comparable_price": 58.0},
        },
        {
            "platform": "taobao",
            "product_id": "p_deal_ratio",
            "source_type": "deal_tip",
            "is_my_product_better": True,
            "final_winner": "my_product",
            "cost_performance_ratio": 3.8,
            "activity_price": 19.0,
            "best_xianyu_product": {"item_id": "xy_3", "want_cnt": 45, "comparable_price": 45.0},
        },
        {
            "platform": "jd",
            "product_id": "p_off_none",
            "source_type": "official",
            "is_my_product_better": True,
            "final_winner": "my_product",
            "cost_performance_ratio": 2.5,
            "activity_price": 25.0,
            "best_xianyu_product": {"item_id": "xy_4", "want_cnt": None, "comparable_price": 42.0},
        },
    ])

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "picker", "password": "123456"}).status_code == 200

        # 1. 默认排序 = 按闲鱼想要人数降序 (want_cnt=None 排在最后)
        res_all = client.get("/api/candidates/evaluations").json()["data"]
        assert res_all["total"] == 4
        assert [x["product_id"] for x in res_all["items"]] == [
            "p_off_hot",
            "p_deal_hot",
            "p_deal_ratio",
            "p_off_none",
        ]

        # 2. 按来源筛选 = 仅看线报 (deal_tip)，仍按想要人数降序
        res_deal = client.get("/api/candidates/evaluations?source_type=deal_tip").json()["data"]
        assert res_deal["total"] == 2
        assert [x["product_id"] for x in res_deal["items"]] == ["p_deal_hot", "p_deal_ratio"]
        assert all(x["source_type"] == "deal_tip" for x in res_deal["items"])

        # 3. 线报 + 切换按性价比降序 (ratio)
        res_deal_ratio = client.get("/api/candidates/evaluations?source_type=deal_tip&sort_by=ratio").json()["data"]
        assert [x["product_id"] for x in res_deal_ratio["items"]] == ["p_deal_ratio", "p_deal_hot"]

        # 4. 按来源筛选 = 仅看官方 (official)
        res_off = client.get("/api/candidates/evaluations?source_type=official").json()["data"]
        assert res_off["total"] == 2
        assert [x["product_id"] for x in res_off["items"]] == ["p_off_hot", "p_off_none"]
        assert all(x["source_type"] == "official" for x in res_off["items"])

        # 5. 非法筛选参数拦截 (422)
        assert client.get("/api/candidates/evaluations?source_type=unknown").status_code == 422
        assert client.get("/api/candidates/evaluations?sort_by=invalid").status_code == 422


def _wait_copy_done(client, lid: str, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        d = client.get(f"/api/items/{lid}").json()["data"]
        if d["copy_status"] != "generating":
            return d
        time.sleep(0.02)
    raise AssertionError("后台文案生成等待超时")


def test_background_copy_auto_generation_persistence_and_concurrency_guards(tmp_path):
    """验证选品后后台自动生成文案并落库、并发手动覆盖保护、移出丢弃及失败重试闭环。"""
    call_log = []
    block_event = threading.Event()
    entered_event = threading.Event()
    mode = {"behavior": "instant", "counter": 0}

    def _controlled_ai(prompt: str):
        mode["counter"] += 1
        idx = mode["counter"]
        call_log.append(prompt)
        beh = mode["behavior"]
        if beh == "wait_once":
            entered_event.set()
            block_event.wait(timeout=3.0)
        elif beh == "fail":
            return {"status": "❌ 失败: 上游超时", "content": "", "metrics": {}}
        return {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "title": f"自动文案#{idx} 官旗直发",
                    "description": f"这是后台自动生成的第{idx}版高转化文案，下单发订单截图凭证。",
                },
                ensure_ascii=False,
            ),
            "metrics": {"model_used": "mock-bg"},
        }

    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, ai_generator=_controlled_ai)
    repo.create_user("autopicker", hash_password("123456"))
    db.cols["products"].docs.extend([
        {
            "platform": "jd",
            "product_id": "jd_auto_1",
            "name": "维达超韧抽纸整箱24包",
            "mall_name": "维达京东自营旗舰店",
            "brand": "维达",
            "category": "纸品",
            "service_guarantees": ["7天无理由退货", "闪电发货"],
            "price": 49.9,
            "activity_price": 29.9,
            "image_url": "https://img.jd.com/auto1.jpg",
        },
        {
            "platform": "pdd",
            "product_id": "pdd_manual_2",
            "name": "三只松鼠大礼包150包",
            "price": 39.9,
            "activity_price": 17.9,
            "image_url": "https://img.pdd.com/auto2.jpg",
        },
        {
            "platform": "taobao",
            "product_id": "tb_dismiss_3",
            "name": "并发移出商品测试",
            "price": 29.9,
            "activity_price": 15.9,
            "image_url": "https://img.tb.com/auto3.jpg",
        },
    ])

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "autopicker", "password": "123456"}).status_code == 200

        # 1. 选品即触发后台生成，返回即带 generating 态，稍后直接从库里加载即可读到完整标题与文案
        draft1 = client.post(
            "/api/items/draft",
            json={"platform": "jd", "product_id": "jd_auto_1", "source_origin": "xianyu_eval"},
        ).json()["data"]
        lid1 = draft1["listing_id"]
        assert draft1["copy_status"] in ("generating", "ready")

        done1 = _wait_copy_done(client, lid1)
        assert done1["copy_status"] == "ready"
        assert "自动文案#1" in done1["title"]
        assert "订单截图凭证" in done1["description"]
        # 提示词输入应只保留剥离平台词后的干净官方来源，不传 platform/service_guarantees 与内部成本字段
        product_input_str = call_log[0].split("<product_input>", 1)[1]
        assert "维达官方旗舰店" in product_input_str
        assert "京东" not in product_input_str
        assert "7天无理由退货" not in product_input_str
        assert "cost_price" not in product_input_str

        # 列表接口下次加载也能直接读到数据库里的文案
        listed = client.get("/api/items?status=active").json()["data"]["items"]
        item1 = next(x for x in listed if x["listing_id"] == lid1)
        assert item1["description"] == done1["description"]
        assert item1["copy_status"] == "ready"

        # 再次调用 draft 打开已有文案的商品，不应覆盖已有文案
        prev_cnt = len(call_log)
        reopened = client.post(
            "/api/items/draft",
            json={"platform": "jd", "product_id": "jd_auto_1", "source_origin": "xianyu_eval"},
        ).json()["data"]
        assert reopened["description"] == done1["description"]
        assert len(call_log) == prev_cnt

        # 2. 并发保护：后台生成未完成期间用户手动保存了文案，迟到的 AI 结果不得覆盖用户手写内容
        mode["behavior"] = "wait_once"
        block_event.clear()
        entered_event.clear()
        draft2 = client.post(
            "/api/items/draft",
            json={"platform": "pdd", "product_id": "pdd_manual_2", "source_origin": "favorite"},
        ).json()["data"]
        lid2 = draft2["listing_id"]
        assert entered_event.wait(timeout=2.0)

        manual_desc = "我手写的专用文案，不要被后台覆盖"
        patched = client.patch(
            f"/api/items/{lid2}",
            json={"title": "手写标题", "description": manual_desc, "status": "ready"},
        ).json()["data"]
        assert patched["copy_status"] == "ready"
        assert patched["description"] == manual_desc

        block_event.set()
        time.sleep(0.08)
        after2 = client.get(f"/api/items/{lid2}").json()["data"]
        assert after2["title"] == "手写标题"
        assert after2["description"] == manual_desc

        # 3. 后台异常：生成失败写入 failed + copy_error，且支持后续重跑成功
        mode["behavior"] = "fail"
        draft3 = client.post(
            "/api/items/draft",
            json={"platform": "taobao", "product_id": "tb_dismiss_3", "source_origin": "xianyu_eval"},
        ).json()["data"]
        lid3 = draft3["listing_id"]
        failed3 = _wait_copy_done(client, lid3)
        assert failed3["copy_status"] == "failed"
        assert "超时" in failed3["copy_error"]
        assert failed3["description"] == ""

        mode["behavior"] = "instant"
        retried3 = client.post(f"/api/items/{lid3}/generate-copy").json()["data"]
        assert retried3["copy_status"] == "ready"
        assert "自动文案#" in retried3["title"]
        assert "订单截图凭证" in retried3["description"]
        assert client.get(f"/api/items/{lid3}").json()["data"]["description"] == retried3["description"]

        # 4. 并发移出丢弃保护：生成中若用户在前端点移出，迟到的 AI 结果不得覆盖/伪造就绪状态
        mode["behavior"] = "wait_once"
        block_event.clear()
        entered_event.clear()
        db.cols["products"].docs.append({
            "platform": "jd",
            "product_id": "jd_dismiss_4",
            "name": "生成中点不要的商品",
            "price": 19.9,
            "activity_price": 9.9,
            "image_url": "https://img.jd.com/auto4.jpg",
        })
        draft4 = client.post(
            "/api/items/draft",
            json={"platform": "jd", "product_id": "jd_dismiss_4", "source_origin": "xianyu_eval"},
        ).json()["data"]
        lid4 = draft4["listing_id"]
        assert entered_event.wait(timeout=2.0)

        assert client.post(
            "/api/candidates/dismiss",
            json={"platform": "jd", "product_id": "jd_dismiss_4", "source_origin": "xianyu_eval"},
        ).status_code == 200
        block_event.set()
        time.sleep(0.08)
        after4 = client.get(f"/api/items/{lid4}").json()["data"]
        assert after4["status"] == "dismissed"
        assert after4["description"] == ""


def test_copywriting_newlines_and_contenteditable_publish():
    from xianyu_workbench.client import seller

    raw_title = "维达超韧抽纸整箱24包   京东自营直发包邮测试超长截断标题超过三十个字"
    raw_desc = "第一段：规格 100抽*24包\r\n官旗直发\n\n\n\n第二段：下单提供订单凭证\n\n第三段：拍前私聊确认"
    clean_title, clean_desc, _ = seller.sanitize_content(raw_title, raw_desc)

    assert len(clean_title) == seller.TITLE_MAX_LEN
    assert "\n\n" in clean_desc
    assert "\n\n\n" not in clean_desc
    assert clean_desc.splitlines() == [
        "第一段：规格 100抽*24包",
        "官旗直发",
        "",
        "第二段：下单提供订单凭证",
        "",
        "第三段：拍前私聊确认",
    ]

    full_text = seller.format_publish_text(clean_title, clean_desc)
    assert full_text.startswith(clean_title + "\n\n第一段：")

    events = []

    class _FakeKeyboard:
        def insert_text(self, s):
            events.append(("text", s))

        def press(self, key):
            events.append(("press", key))

    class _FakeEditor:
        def click(self):
            events.append(("click", ""))

        def fill(self, val):
            events.append(("fill", val))

    class _FakePage:
        keyboard = _FakeKeyboard()

    seller._fill_contenteditable_text(_FakePage(), _FakeEditor(), "标题行\n\n正文段1\n正文段2")
    assert events == [
        ("click", ""),
        ("fill", ""),
        ("text", "标题行"),
        ("press", "Enter"),
        ("press", "Enter"),
        ("text", "正文段1"),
        ("press", "Enter"),
        ("text", "正文段2"),
    ]


def test_delete_listing_and_reconcile_anti_false_downshelf(tmp_path):
    adapter = _FakeChannelAdapter(
        tmp_path / "data" / "channel_profiles",
        channel_code="xianyu",
        auto_publish=True,
        auto_downshelf=True,
    )
    adapter.online_state = True
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, adapters=[adapter])
    repo.create_user("alice", hash_password("123456"))

    db.cols["products"].docs.extend([
        {"platform": "jd", "product_id": "jd_del_1", "name": "待删除测试商品", "price": 30.0, "activity_price": 20.0, "is_off_promotion": False},
        {"platform": "pdd", "product_id": "pdd_off_2", "name": "上游失效品", "price": 40.0, "activity_price": 25.0, "is_off_promotion": False},
        {"platform": "taobao", "product_id": "tb_ok_3", "name": "正常在售品", "price": 50.0, "activity_price": 35.0, "is_off_promotion": False},
    ])
    db.cols["xy_listings"].docs.extend([
        {
            "listing_id": "xyl_del_1",
            "owner": "alice",
            "platform": "jd",
            "product_id": "jd_del_1",
            "status": "ready",
            "title": "待删除测试商品",
            "description": "文案1",
            "images": [{"url": "https://img.jd.com/1.jpg", "origin": "official"}],
            "price": 20.0,
        },
        {
            "listing_id": "xyl_off_2",
            "owner": "alice",
            "platform": "pdd",
            "product_id": "pdd_off_2",
            "status": "ready",
            "title": "上游失效品",
            "description": "文案2",
            "images": [{"url": "https://img.pdd.com/2.jpg", "origin": "official"}],
            "price": 25.0,
        },
        {
            "listing_id": "xyl_ok_3",
            "owner": "alice",
            "platform": "taobao",
            "product_id": "tb_ok_3",
            "status": "ready",
            "title": "正常在售品",
            "description": "文案3",
            "images": [{"url": "https://img.tb.com/3.jpg", "origin": "official"}],
            "price": 35.0,
        },
    ])

    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "alice", "password": "123456"})

        # 先上架全部 3 件，再通过同步追加 1 件外部个人闲置帖子
        for lid in ("xyl_del_1", "xyl_off_2", "xyl_ok_3"):
            r = client.post("/api/channels/xianyu/publish", json={"listing_id": lid})
            assert r.status_code == 202
            _wait_job(client, "xianyu", r.json()["data"]["job"]["job_id"])

        adapter.online_items.append({
            "item_id": "xy_personal_999",
            "title": "我自己发的闲置耳机",
            "price": "199.00",
            "want_info": "3人想要",
            "pic_url": "https://img.goofish.com/p.jpg",
            "item_url": "https://www.goofish.com/item?id=xy_personal_999",
            "is_online": True,
        })
        sr = client.post("/api/channels/xianyu/sync")
        _wait_job(client, "xianyu", sr.json()["data"]["job"]["job_id"])

        # 上游 pdd_off_2 在发布后失效
        db.cols["products"].docs[1]["is_off_promotion"] = True

        # 从选品库删除 xyl_del_1
        del_resp = client.delete("/api/items/xyl_del_1")
        assert del_resp.status_code == 200
        assert del_resp.json()["data"]["status"] == "dismissed"

        # 在售快照仍保留被删商品溯源：link_mode="removed", linked_listing_status="dismissed"
        selling = client.get("/api/channels/xianyu/selling").json()["data"]
        removed_on = next(x for x in selling["online_items"] if x["linked_listing_id"] == "xyl_del_1")
        assert removed_on["link_mode"] == "removed"
        assert removed_on["linked_listing_status"] == "dismissed"

        # reconcile/preview 默认 refresh=False 不触发浏览器同步，且精确分类 3 类待下架
        sync_before = adapter.sync_calls
        prev = client.post("/api/channels/xianyu/reconcile/preview").json()["data"]
        assert adapter.sync_calls == sync_before

        by_cat = {x["downshelf_category"]: x for x in prev["to_downshelf"]}
        assert by_cat["removed_from_library"]["recommended"] is True
        assert by_cat["removed_from_library"]["reason"] == "已从选品库删除"
        assert by_cat["off_promotion"]["recommended"] is True
        assert by_cat["off_promotion"]["reason"] == "上游活动已失效"
        assert by_cat["external_unlinked"]["item_id"] == "xy_personal_999"
        assert by_cat["external_unlinked"]["recommended"] is False
        # 推荐下架项排在前面
        assert [x["recommended"] for x in prev["to_downshelf"]] == [True, True, False]


def test_channel_job_runner_queue_dedup_cancel_batch_session_and_recovery(tmp_path):
    adapter = _FakeChannelAdapter(
        tmp_path / "data" / "channel_profiles",
        channel_code="xianyu",
        auto_publish=True,
        auto_downshelf=True,
    )
    adapter.online_state = True
    started_first = threading.Event()
    release_first = threading.Event()
    orig_pub = adapter.publish_item

    def _blocking_publish(username, item_payload):
        if item_payload.get("listing_id") == "xyl_j1":
            started_first.set()
            release_first.wait(timeout=3.0)
        return orig_pub(username, item_payload)

    adapter.publish_item = _blocking_publish

    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, adapters=[adapter])
    repo.create_user("runner_u", hash_password("123456"))
    for idx in (1, 2, 3):
        db.cols["products"].docs.append({
            "platform": "jd",
            "product_id": f"jd_j{idx}",
            "name": f"队列商品{idx}",
            "price": 20.0 + idx,
            "activity_price": 10.0 + idx,
            "is_off_promotion": False,
        })
        db.cols["xy_listings"].docs.append({
            "listing_id": f"xyl_j{idx}",
            "owner": "runner_u",
            "platform": "jd",
            "product_id": f"jd_j{idx}",
            "status": "ready",
            "title": f"队列商品{idx}",
            "description": "文案",
            "images": [{"url": "https://img.jd.com/1.jpg", "origin": "official"}],
            "price": 10.0 + idx,
        })

    # 预插入一条孤儿 running 任务，验证 create_app 初始化自愈标为 failed
    repo.create_channel_job({
        "job_id": "job_orphan_1",
        "owner": "runner_u",
        "channel": "xianyu",
        "kind": "sync",
        "label": "遗留任务",
        "status": "running",
        "total": 1,
        "completed": 0,
        "created_at": datetime.datetime.now(datetime.timezone.utc),
    })
    app_restarted = create_app(_cfg, db=db, channel_registry=_reg)
    orphan_after = repo.get_channel_job("runner_u", "xianyu", "job_orphan_1")
    assert orphan_after["status"] == "failed"
    assert orphan_after["error_code"] == "SERVER_RESTARTED"
    assert app_restarted is not None

    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "runner_u", "password": "123456"})

        # 1. 提交批量同步（阻塞在第一件 xyl_j1），立即返回 202
        r = client.post(
            "/api/channels/xianyu/reconcile/apply",
            json={"publish_listing_ids": ["xyl_j1", "xyl_j2", "xyl_j3"], "downshelf_item_ids": []},
        )
        assert r.status_code == 202
        jid = r.json()["data"]["job"]["job_id"]
        assert started_first.wait(timeout=2.0)

        # 并发再发起第二个 reconcile 应被 409 拦截
        assert client.post(
            "/api/channels/xianyu/reconcile/apply",
            json={"publish_listing_ids": ["xyl_j2"], "downshelf_item_ids": []},
        ).status_code == 409

        # 重复提交同款单品上架应幂等返回已有活跃任务
        dup_pub = client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_j2"})
        assert dup_pub.status_code == 202
        assert dup_pub.json()["data"]["job"]["job_id"] == jid

        # 在执行 xyl_j1 期间请求取消 -> xyl_j1 完成后立即中止剩余 xyl_j2 / xyl_j3
        cancel_res = client.post(f"/api/channels/xianyu/jobs/{jid}/cancel")
        assert cancel_res.status_code == 200
        assert cancel_res.json()["data"]["cancel_requested"] is True
        release_first.set()

        done = _wait_job(client, "xianyu", jid)
        assert done["status"] == "cancelled"
        assert len(done["published"]) == 1
        assert done["published"][0]["listing_id"] == "xyl_j1"
        assert adapter.batch_session_entries == 1

        # 剩余 xyl_j2, xyl_j3 通过一次批量同步一起上架，验证只进入 1 次 batch_session
        r2 = client.post(
            "/api/channels/xianyu/reconcile/apply",
            json={"publish_listing_ids": ["xyl_j2", "xyl_j3"], "downshelf_item_ids": []},
        )
        done2 = _wait_job(client, "xianyu", r2.json()["data"]["job"]["job_id"])
        assert done2["status"] == "completed"
        assert len(done2["published"]) == 2
        assert adapter.batch_session_entries == 2


def test_channel_repo_atomic_updates_and_dynamic_static_version(tmp_path):
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path)
    repo.create_user("atomic_u", hash_password("123456"))

    # 验证 upsert_channel_selling 不会覆盖独立渠道商品表上已存在的关联与扩展字段
    repo.update_channel_manual_link("atomic_u", "xianyu", "ext_1", "xyl_1")
    repo.upsert_channel_selling(
        "atomic_u",
        "xianyu",
        online_items=[{"item_id": "ext_1", "title": "t", "price": "10"}],
        abnormal_items=[],
        group_counts={"在售": 1},
        synced_at=datetime.datetime.now(datetime.timezone.utc),
    )
    acct = repo.get_channel_account("atomic_u", "xianyu")
    assert acct is not None
    for blob_key in ("online_items", "abnormal_items", "manual_links", "publications"):
        assert blob_key not in acct
    ch_item = repo.get_channel_item("atomic_u", "xianyu", "ext_1")
    assert ch_item is not None
    assert ch_item["listing_id"] == "xyl_1"
    assert ch_item["link_source"] == "manual"
    assert ch_item["status"] == "online"

    # 验证 GET / 动态注入 app.js mtime 版本号
    with TestClient(app) as client:
        html = client.get("/").text
        assert "/static/app.js?v=" in html
        assert "/static/app.js?v=10" not in html


def test_sanitize_strips_emojis_and_auto_switches_restricted_category(tmp_path):
    from contextlib import contextmanager
    from xianyu_workbench.client import seller

    raw_title = "🔥脆升升薯条20g*15袋 全新现货包邮✨"
    raw_desc = "第一段：📦全新未拆。\n\n第二段：现货直接拍，下单马上发🚀。"
    clean_t, clean_d, replaced = seller.sanitize_content(raw_title, raw_desc)
    assert "🔥" not in clean_t and "✨" not in clean_t
    assert "📦" not in clean_d and "🚀" not in clean_d
    assert "移除Emoji" in replaced
    assert clean_t == "脆升升薯条20g*15袋 全新现货包邮"
    assert clean_d == "第一段：全新未拆。\n\n第二段：现货直接拍，下单马上发。"

    img_file = tmp_path / "snack.jpg"
    img_file.write_bytes(b"\xff\xd8\xff\xd9")

    class _AutoSwitchPage:
        url = "https://www.goofish.com/publish"
        keyboard = None

        def __init__(self):
            self._cbs = []
            self.switched = False

        def on(self, evt, cb):
            if evt == "response":
                self._cbs.append(cb)

        def remove_listener(self, evt, cb):
            if cb in self._cbs:
                self._cbs.remove(cb)

        def goto(self, url, **kw):
            return None

        def wait_for_timeout(self, ms):
            return None

        def evaluate(self, script):
            if "preview-container" in script:
                return {"uploading": 0, "uploaded": 1, "error_img": 0, "error_msg": ""}
            if "tips--" in script:
                return "" if self.switched else "网页版暂不支持发布此分类，请使用闲鱼APP扫码继续发布 点击展示二维码"
            return ""

        def locator(self, sel):
            page_ref = self

            class _Loc:
                def __init__(self):
                    self.first = self

                def count(self):
                    return 1

                def set_input_files(self, files):
                    return None

                def click(self):
                    if "其他闲置" in sel:
                        page_ref.switched = True

                        class _RecResp:
                            url = "https://h5api.m.goofish.com/h5/mtop.taobao.idle.kgraph.property.recommend/2.0/"

                            def json(self_inner):
                                return {"ret": ["SUCCESS::调用成功"], "data": {"cardList": [{"cardType": "20401", "cardData": {"propertyName": "分类", "propertyId": "-10000", "valuesList": [{"catName": "其他闲置", "isClicked": "1"}]}}]}}

                        for cb in list(page_ref._cbs):
                            cb(_RecResp())
                    elif "发布" in sel and page_ref.switched:
                        class _PubResp:
                            url = "https://h5api.m.goofish.com/h5/mtop.idle.pc.idleitem.publish/1.0/"

                            def json(self_inner):
                                return {"ret": ["SUCCESS::调用成功"], "data": {"itemId": "110999888"}}

                        for cb in list(page_ref._cbs):
                            cb(_PubResp())

                def fill(self, val):
                    return None

            return _Loc()

    page = _AutoSwitchPage()

    @contextmanager
    def _mock_guard(**kw):
        yield object(), page, {"display_name": "清和愿ovo", "user_id": "4229872747"}

    with patch.object(seller, "_browser_session_guard", _mock_guard), patch.object(
        seller, "_verify_account_online", return_value="4229872747"
    ):
        res = seller.publish_item(
            "脆升升薯条15袋",
            "全新未拆\n\n现货直接拍下单马上发",
            [str(img_file)],
            11.0,
            user_data_dir=str(tmp_path / "p"),
        )
    assert page.switched is True
    assert res["ok"] is True
    assert res["item_id"] == "110999888"

    # 验证「同步在售」匹配后自动清除遗留 publish_failure
    adapter = _FakeChannelAdapter(
        tmp_path / "data" / "channel_profiles",
        channel_code="xianyu",
        auto_publish=True,
        auto_downshelf=True,
    )
    adapter.online_state = True
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, adapters=[adapter])
    db.cols["products"].docs.append({
        "platform": "pdd",
        "product_id": "pdd_snack_1",
        "name": "脆升升薯条",
        "price": 19.9,
        "activity_price": 11.0,
        "is_off_promotion": False,
    })
    repo.create_user("snack_u", hash_password("123456"))
    db.cols["xy_listings"].docs.append({
        "listing_id": "xyl_snack_1",
        "owner": "snack_u",
        "platform": "pdd",
        "product_id": "pdd_snack_1",
        "title": "脆升升薯条15袋",
        "description": "现货直接拍",
        "price": 11.0,
        "images": [{"url": "https://img.pddpic.com/1.jpg", "origin": "official"}],
        "status": "ready",
        "publish_failure": {"message": "历史失败", "error_code": "PUBLISH_FAILED"},
    })
    adapter.online_items = [{
        "item_id": "xy_live_1",
        "title": "脆升升薯条15袋",
        "price": "11.00",
        "want_info": "",
        "pic_url": "https://img.goofish.com/a.jpg",
        "item_url": "https://www.goofish.com/item?id=xy_live_1",
        "is_online": True,
    }]
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "snack_u", "password": "123456"}).status_code == 200
        s_res = client.post("/api/channels/xianyu/sync")
        _wait_job(client, "xianyu", s_res.json()["data"]["job"]["job_id"])
        assert client.get("/api/items/xyl_snack_1").json()["data"]["publish_failure"] is None


def test_copy_templates_scrubber_and_publish_composition(tmp_path):
    from xianyu_workbench.copy_templates import (
        DEFAULT_TEMPLATE_ID,
        compose_full_description,
        list_copy_templates,
        strip_platform_names,
    )

    templates = list_copy_templates()
    assert [t["id"] for t in templates] == [
        "direct_fast",
        "brand_auth",
        "spec_note",
        "fresh_batch",
        "vip_service",
        "no_refund",
        "shipping_extra",
        "order_guide",
    ]
    assert len([t for t in templates if t["group"] == "attract"]) == 5
    assert len([t for t in templates if t["group"] == "rules"]) == 3
    assert "unbox_proof" not in [t["id"] for t in templates]
    for tpl in templates:
        assert 25 <= len(tpl["content"]) <= 80
        for forbidden in ("拼多多", "淘宝", "天猫", "京东", "代拍", "PDD", "JD", "三五块", "吃进嘴", "贴身", "赔付", "破损", "开箱", "口味"):
            assert forbidden not in tpl["content"]

    assert strip_platform_names("洽洽京东自营官方旗舰店") == "洽洽官方旗舰店"
    assert strip_platform_names("拼多多百亿补贴天猫超市直发（JD）") == "官方旗舰店官方直发" or (
        "拼多多" not in strip_platform_names("拼多多百亿补贴天猫超市直发（JD）")
        and "天猫" not in strip_platform_names("拼多多百亿补贴天猫超市直发（JD）")
        and "JD" not in strip_platform_names("拼多多百亿补贴天猫超市直发（JD）")
    )

    # 验证 AI 生成、模板切换、默认回退以及发布器拼装全链路
    adapter = _FakeChannelAdapter(
        tmp_path / "data" / "channel_profiles",
        channel_code="xianyu",
        auto_publish=True,
        auto_downshelf=True,
    )
    adapter.online_state = True
    captured_prompts = []

    def _dirty_ai(prompt: str):
        captured_prompts.append(prompt)
        return {
            "status": "生成成功",
            "content": json.dumps({
                "title": "洽洽每日坚果30包（京东自营直发）",
                "description": "30包整箱全新未拆，日期新鲜好口感。\n\n淘宝拼多多同款贵很多，独立小包每天一袋很方便。",
            }, ensure_ascii=False),
            "metrics": {"model_used": "mock-clean"},
        }

    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(
        tmp_path, adapters=[adapter], ai_generator=_dirty_ai
    )
    repo.create_user("tpl_user", hash_password("123456"))
    db.cols["products"].docs.append({
        "platform": "jd",
        "product_id": "jd_nuts_1",
        "name": "洽洽每日坚果30袋京东自营礼盒",
        "mall_name": "洽洽京东自营旗舰店",
        "brand": "洽洽",
        "category": "坚果炒货",
        "service_guarantees": ["7天无理由退货"],
        "specs": [{"店铺名称": "洽洽京东自营旗舰店"}, {"净含量": "750g/30袋"}],
        "price": 79.0,
        "activity_price": 46.8,
        "image_url": "https://img.jd.com/nuts1.jpg",
    })

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "tpl_user", "password": "123456"}).status_code == 200
        me = client.get("/api/auth/me").json()["data"]
        assert me["default_template_id"] == "direct_fast"
        assert me["default_template_ids"] == ["direct_fast"]
        assert len(me["copy_templates"]) == 8

        tpl_res = client.get("/api/copy-templates").json()["data"]
        assert len(tpl_res["templates"]) == 8
        assert tpl_res["default_template_id"] == "direct_fast"
        assert tpl_res["default_template_ids"] == ["direct_fast"]

        draft = client.post(
            "/api/items/draft",
            json={"platform": "jd", "product_id": "jd_nuts_1", "source_origin": "favorite"},
        ).json()["data"]
        lid = draft["listing_id"]
        done = _wait_copy_done(client, lid)

        # Prompt 输入块不得携带外部平台名称和 7天无理由保障，title/description 不得残留第三方平台词
        assert len(captured_prompts) == 1
        prod_in = captured_prompts[0].split("<product_input>", 1)[1]
        assert "京东" not in prod_in
        assert "7天无理由退货" not in prod_in
        assert "洽洽官方旗舰店" in prod_in
        assert "京东" not in done["title"]
        assert "淘宝" not in done["description"] and "拼多多" not in done["description"]
        assert done["template_ids"] == ["direct_fast"]
        assert done["template_id"] == "direct_fast"
        assert "24小时全自动下单系统" in done["full_description"]

        # 校验不支持模板拒绝
        assert client.patch(f"/api/items/{lid}", json={"template_id": "bad_tpl"}).status_code == 400
        assert client.patch(f"/api/items/{lid}", json={"template_ids": ["direct_fast", "bad_tpl"]}).status_code == 400

        # 多选按点击先后顺序叠加组合，并按空行 (\n\n) 清晰分段持久化与发布
        switched = client.patch(
            f"/api/items/{lid}",
            json={"template_ids": ["direct_fast", "vip_service", "spec_note", "no_refund"], "status": "ready"},
        ).json()["data"]
        assert switched["template_ids"] == ["direct_fast", "vip_service", "spec_note", "no_refund"]
        assert switched["template_id"] == "direct_fast"
        assert switched["template_name"] == "全自动秒发 + 其他商品问价 + 规格款式任选 + 特价不议不退"
        assert "24小时全自动下单系统" in switched["full_description"]
        assert "其他想买的商品" in switched["full_description"]
        assert "主图经典款" in switched["full_description"]
        assert "本身微利走量" in switched["full_description"]
        assert (
            switched["full_description"].index("24小时全自动下单系统")
            < switched["full_description"].index("其他想买的商品")
            < switched["full_description"].index("主图经典款")
            < switched["full_description"].index("本身微利走量")
        )
        # 校验多选模板正文之间存在空行分隔（不密密麻麻）
        assert "\n\n平时有其他想买的商品" in switched["full_description"]
        assert "\n\n有多种款式、型号或规格" in switched["full_description"]
        assert "\n\n本身微利走量" in switched["full_description"]

        pub = client.post(
            "/api/channels/xianyu/publish",
            json={"listing_id": lid},
        ).json()["data"]
        job = _wait_job(client, "xianyu", pub["job"]["job_id"])
        assert job["status"] == "completed"
        assert len(adapter.published_payloads) == 1
        sent = adapter.published_payloads[0]
        assert sent["description"] == compose_full_description(
            switched["description"],
            ["direct_fast", "vip_service", "spec_note", "no_refund"],
        )
        assert "惊喜好价" in sent["description"]
        for forbidden in ("京东", "淘宝", "拼多多"):
            assert forbidden not in sent["title"]
            assert forbidden not in sent["description"]

        # 测试取消所有选中（[]）时不拼任何模板
        cleared_res = client.patch(f"/api/items/{lid}", json={"template_ids": []}).json()["data"]
        assert cleared_res["template_ids"] == []
        assert cleared_res["template_id"] == "none"
        assert cleared_res["template_name"] == "不用模板"
        assert cleared_res["full_description"] == cleared_res["description"]

        # 单独再次点击一个模板可重新启用
        repicked = client.patch(f"/api/items/{lid}", json={"template_ids": ["order_guide"]}).json()["data"]
        assert repicked["template_ids"] == ["order_guide"]
        assert "拍前先私聊问我一声" in repicked["full_description"]


def test_sync_fail_closed_preserves_snapshot_and_handles_personal_dom(tmp_path, monkeypatch):
    """验证新版闲鱼 /personal 页面无「在售」Tab 仍可完整抓数，且抓数失败时严格 Fail-Closed 不误报 0 件。"""
    from xianyu_workbench.channels.base import ChannelSyncResult
    from xianyu_workbench.client import seller

    class _FakeResp:
        def __init__(self, url, body):
            self.url = url
            self._body = body

        def json(self):
            return self._body

    class _EmptyLocator:
        def count(self):
            return 0

    class _FakeContext:
        def cookies(self):
            return [{"name": "unb", "value": "u_422"}, {"name": "cookie2", "value": "c_ok"}]

    class _FakePage:
        def __init__(self, scenario: str):
            self.url = "https://www.goofish.com/personal"
            self.frames = []
            self._cbs = []
            self.scenario = scenario
            self.scroll_calls = 0

        def on(self, ev, cb):
            if ev == "response":
                self._cbs.append(cb)

        def remove_listener(self, ev, cb):
            if ev == "response" and cb in self._cbs:
                self._cbs.remove(cb)

        def get_by_text(self, *_args, **_kwargs):
            return _EmptyLocator()

        def wait_for_timeout(self, _ms):
            return None

        def evaluate(self, script):
            if "scrollTo" in str(script):
                self.scroll_calls += 1
                return None
            if self.scenario == "mismatch_zero":
                return "清和愿ovo\n宝贝\n6\n信用及评价"
            return "清和愿ovo\n宝贝\n0" if self.scenario == "genuine_zero" else "清和愿ovo\n宝贝\n2"

        def goto(self, _url, **_kwargs):
            if self.scenario == "personal_no_tab":
                pkt = {
                    "ret": ["SUCCESS::调用成功"],
                    "data": {
                        "nextPage": False,
                        "cardList": [
                            {"cardData": {"id": "111", "itemStatus": 0, "title": "正常商品A", "priceInfo": {"price": "19.9"}}},
                            {"cardData": {"id": "222", "itemStatus": 1, "title": "已售出B", "priceInfo": {"price": "0.01"}}},
                            {"cardData": {"id": "333", "itemStatus": -9, "title": "被平台下架C", "priceInfo": {"price": "9.90"}}},
                        ],
                    },
                }
                for cb in list(self._cbs):
                    cb(_FakeResp("https://h5api.m.goofish.com/h5/mtop.idle.web.xyh.item.list/1.0/", pkt))
            elif self.scenario == "empty_packets":
                return None
            elif self.scenario == "pagination_stall":
                pkt = {
                    "ret": ["SUCCESS::调用成功"],
                    "data": {
                        "nextPage": True,
                        "cardList": [
                            {"cardData": {"id": "111", "itemStatus": 0, "title": "第一页商品", "priceInfo": {"price": "9.9"}}},
                        ],
                    },
                }
                for cb in list(self._cbs):
                    cb(_FakeResp("https://h5api.m.goofish.com/h5/mtop.idle.web.xyh.item.list/1.0/", pkt))
            elif self.scenario in ("mismatch_zero", "genuine_zero"):
                pkt = {"ret": ["SUCCESS::调用成功"], "data": {"nextPage": False, "cardList": []}}
                for cb in list(self._cbs):
                    cb(_FakeResp("https://h5api.m.goofish.com/h5/mtop.idle.web.xyh.item.list/1.0/", pkt))

    monkeypatch.setattr(seller, "_verify_account_online", lambda ctx, pg, trk, d, task_name="": "u_422")
    ctx = _FakeContext()

    # 1. 新版 /personal 无「在售」Tab 时直接抓取初始包，且精确区分 在售(0) / 已卖出(1) / 异常(-9)
    pg1 = _FakePage("personal_no_tab")
    r1 = seller._get_selling_items_on_page(ctx, pg1, {"display_name": "清和愿ovo"}, user_data_dir="u1")
    assert r1["ok"] is True
    assert r1["online_count"] == 1
    assert r1["online_items"][0]["item_id"] == "111"
    assert r1["sold_count"] == 1
    assert r1["sold_items"][0]["item_id"] == "222"
    assert r1["sold_items"][0]["status_label"] == "已卖出"
    assert r1["abnormal_count"] == 1
    assert r1["abnormal_items"][0]["item_id"] == "333"
    assert "已被下架/删除" in r1["abnormal_items"][0]["status_label"]

    # 2. 未抓到任何 mtop.idle.web.xyh.item.list 响应 -> Fail-Closed 报错而非返回 0 件
    pg2 = _FakePage("empty_packets")
    r2 = seller._get_selling_items_on_page(ctx, pg2, {"display_name": "清和愿ovo"}, user_data_dir="u1")
    assert r2["ok"] is False
    assert r2["is_offline"] is False
    assert r2["error_code"] == "SYNC_EMPTY_RESPONSE"

    # 3. nextPage=True 分页中断 -> 拒绝残缺列表
    pg3 = _FakePage("pagination_stall")
    r3 = seller._get_selling_items_on_page(ctx, pg3, {"display_name": "清和愿ovo"}, user_data_dir="u1")
    assert r3["ok"] is False
    assert r3["error_code"] == "SYNC_INCOMPLETE_PAGINATION"

    # 4. 页面写着 宝贝 6 却返回 0 条 -> 矛盾拦截
    pg4 = _FakePage("mismatch_zero")
    r4 = seller._get_selling_items_on_page(ctx, pg4, {"display_name": "清和愿ovo"}, user_data_dir="u1")
    assert r4["ok"] is False
    assert r4["error_code"] == "SYNC_MISMATCH_ERROR"

    # 5. 真正的新空号（API SUCCESS=[] 且 DOM 宝贝 0）允许成功返回 0
    pg5 = _FakePage("genuine_zero")
    r5 = seller._get_selling_items_on_page(ctx, pg5, {"display_name": "清和愿ovo"}, user_data_dir="u1")
    assert r5["ok"] is True
    assert r5["online_count"] == 0

    # 6. 验证渠道同步失败时，绝不覆盖现有 online_items、绝不把已发布标成 downshelf、也不会把在线账号误标成掉线
    adapter = _FakeChannelAdapter(
        tmp_path / "data" / "channel_profiles",
        channel_code="xianyu",
        auto_publish=True,
        auto_downshelf=True,
    )
    adapter.online_state = True
    sync_mode = {"fail": False}

    def _custom_sync(username: str) -> ChannelSyncResult:
        if sync_mode["fail"]:
            return ChannelSyncResult(
                ok=False,
                channel="xianyu",
                online=True,
                account_id="422",
                nickname="清和愿ovo",
                error_code="SYNC_EMPTY_RESPONSE",
                message="未拉取到闲鱼在售商品列表，已保留原快照",
            )
        return ChannelSyncResult(
            ok=True,
            channel="xianyu",
            online=True,
            account_id="422",
            nickname="清和愿ovo",
            online_items=list(adapter.online_items),
        )

    adapter.sync_selling_items = _custom_sync
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, adapters=[adapter])
    repo.create_user("sync_guard_u", hash_password("123456"))
    db.cols["products"].docs.append({
        "platform": "pdd",
        "product_id": "pdd_guard_1",
        "name": "防误杀商品测试",
        "price": 29.0,
        "activity_price": 15.0,
        "is_off_promotion": False,
    })
    db.cols["xy_listings"].docs.append({
        "listing_id": "xyl_guard_1",
        "owner": "sync_guard_u",
        "platform": "pdd",
        "product_id": "pdd_guard_1",
        "title": "防误杀商品测试",
        "description": "规格真实清晰",
        "price": 15.0,
        "images": [{"url": "https://img.pddpic.com/g1.jpg", "origin": "official"}],
        "status": "ready",
    })
    adapter.online_items = [{
        "item_id": "999888777",
        "title": "防误杀商品测试",
        "price": "15.00",
        "want_info": "",
        "pic_url": "https://img.goofish.com/g1.jpg",
        "item_url": "https://www.goofish.com/item?id=999888777",
        "is_online": True,
    }]

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "sync_guard_u", "password": "123456"}).status_code == 200
        # 先成功同步 1 件商品并完成手动关联
        j1 = _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        assert j1["status"] == "completed"
        snap1 = client.get("/api/channels/xianyu/selling").json()["data"]
        assert snap1["online_count"] == 1

        # 触发一次拉取接口异常（SYNC_EMPTY_RESPONSE）
        sync_mode["fail"] = True
        j2 = _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        assert j2["status"] == "failed"
        assert j2["error_code"] == "SYNC_FAILED"

        # 关键断言：账号仍在线，原有 1 件在售快照完整保留，同步预览不会重复待上架！
        chs = client.get("/api/channels").json()["data"]["channels"]
        assert chs[0]["online"] is True
        snap2 = client.get("/api/channels/xianyu/selling").json()["data"]
        assert snap2["online_count"] == 1
        assert snap2["online_items"][0]["item_id"] == "999888777"
        diff = client.post("/api/channels/xianyu/reconcile/preview", json={"refresh": False}).json()["data"]
        assert diff["to_publish"] == []


def test_channel_items_granularity_downshelf_republish_and_legacy_migration(tmp_path):
    """验证 xy_channel_items 一品一记录、下架/同步消失保留记录与字段、重发共存、及旧版 xy_channels 平滑迁移。"""
    adapter = _FakeChannelAdapter(
        tmp_path / "data" / "channel_profiles",
        channel_code="xianyu",
        auto_publish=True,
        auto_downshelf=True,
    )
    adapter.online_state = True
    db, _cfg, repo, _svc, _reg, _ch_svc, app = _build_env(tmp_path, adapters=[adapter])
    repo.create_user("gran_u", hash_password("123456"))

    db.cols["products"].docs.append({
        "platform": "jd",
        "product_id": "jd_gran_1",
        "name": "维达抽纸整箱24包",
        "price": 39.9,
        "activity_price": 25.9,
        "is_off_promotion": False,
    })
    db.cols["xy_listings"].docs.append({
        "listing_id": "xyl_gran_1",
        "owner": "gran_u",
        "platform": "jd",
        "product_id": "jd_gran_1",
        "status": "ready",
        "title": "维达抽纸整箱24包 官旗直发",
        "description": "全新未拆封整箱",
        "images": [{"url": "https://img.jd.com/v1.jpg", "origin": "official"}],
        "price": 25.9,
    })
    # 预先带入 1 件外部自发闲置商品
    adapter.online_items = [{
        "item_id": "xy_ext_manual_1",
        "title": "我自己发的耳机闲置",
        "price": "99.00",
        "want_info": "4人想要",
        "pic_url": "https://img.goofish.com/ear.jpg",
        "item_url": "https://www.goofish.com/item?id=xy_ext_manual_1",
        "is_online": True,
    }]

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "gran_u", "password": "123456"}).status_code == 200

        # 1. 同步外部商品 + 上架选品商品，验证 xy_channel_items 一品一文档且 xy_channels 不存商品大数组
        s1 = _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        assert s1["status"] == "completed"
        p1 = _wait_job(
            client,
            "xianyu",
            client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_gran_1"}).json()["data"]["job"]["job_id"],
        )
        assert p1["status"] == "completed"
        first_pub_id = p1["published"][0]["item_id"]

        acct_doc = db.cols["xy_channels"].find_one({"owner": "gran_u", "channel": "xianyu"}, {"_id": 0})
        for blob_key in ("online_items", "abnormal_items", "manual_links", "publications"):
            assert blob_key not in acct_doc
        assert db.cols["xy_channel_items"].count_documents({"owner": "gran_u", "channel": "xianyu"}) == 2

        # 模拟未来单品扩展挂载字段（如话术/对话），验证下架与同步绝对不会清除或覆写
        db.cols["xy_channel_items"].update_one(
            {"owner": "gran_u", "channel": "xianyu", "external_item_id": first_pub_id},
            {"$set": {"custom_reply_note": "老链接专属备注"}},
        )
        db.cols["xy_channel_items"].update_one(
            {"owner": "gran_u", "channel": "xianyu", "external_item_id": "xy_ext_manual_1"},
            {"$set": {"custom_reply_note": "外部商品专属备注"}},
        )

        # 2. 主动下架 first_pub_id：记录保留、状态变 downshelf、关联与扩展字段完整留存，且可通过 API 读取
        dw1 = _wait_job(
            client,
            "xianyu",
            client.post("/api/channels/xianyu/downshelf", json={"external_item_id": first_pub_id}).json()["data"]["job"]["job_id"],
        )
        assert dw1["status"] == "completed"
        item_after_dw = db.cols["xy_channel_items"].find_one(
            {"owner": "gran_u", "channel": "xianyu", "external_item_id": first_pub_id},
            {"_id": 0},
        )
        assert item_after_dw["status"] == "downshelf"
        assert item_after_dw["is_online"] is False
        assert item_after_dw["listing_id"] == "xyl_gran_1"
        assert item_after_dw["downshelved_at"] is not None
        assert item_after_dw["custom_reply_note"] == "老链接专属备注"

        dw_list = client.get("/api/channels/xianyu/items?status=downshelf").json()["data"]
        assert dw_list["total"] == 1
        assert dw_list["items"][0]["external_item_id"] == first_pub_id
        assert dw_list["items"][0]["linked_listing_id"] == "xyl_gran_1"
        assert dw_list["counts"] == {"online": 1, "sold": 0, "abnormal": 0, "downshelf": 1, "total": 2}

        detail_res = client.get(f"/api/channels/xianyu/items/{first_pub_id}").json()["data"]
        assert detail_res["status"] == "downshelf"
        assert detail_res["downshelved_at"] != ""

        # 3. 同一选品重发生成全新 second_pub_id：新旧两代闲鱼商品各自独立保留一行
        p2 = _wait_job(
            client,
            "xianyu",
            client.post("/api/channels/xianyu/publish", json={"listing_id": "xyl_gran_1"}).json()["data"]["job"]["job_id"],
        )
        assert p2["status"] == "completed"
        second_pub_id = p2["published"][0]["item_id"]
        assert second_pub_id != first_pub_id
        assert db.cols["xy_channel_items"].count_documents({"owner": "gran_u", "channel": "xianyu"}) == 3

        selling = client.get("/api/channels/xianyu/selling").json()["data"]
        assert selling["publications"]["xyl_gran_1"]["external_item_id"] == second_pub_id
        assert selling["publications"]["xyl_gran_1"]["status"] == "online"
        assert [x["external_item_id"] for x in selling["downshelf_items"]] == [first_pub_id]

        # 4. 外部自发商品在闲鱼 App 端下架消失后同步 -> 转标 downshelf 不删记录；重新上架后同步 -> 恢复 online 且保留扩展字段
        adapter.online_items = [x for x in adapter.online_items if x["item_id"] != "xy_ext_manual_1"]
        _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        ext_dw = repo.get_channel_item("gran_u", "xianyu", "xy_ext_manual_1")
        assert ext_dw["status"] == "downshelf"
        assert ext_dw["custom_reply_note"] == "外部商品专属备注"

        adapter.online_items.append({
            "item_id": "xy_ext_manual_1",
            "title": "我自己发的耳机闲置",
            "price": "88.00",
            "want_info": "6人想要",
            "pic_url": "https://img.goofish.com/ear.jpg",
            "item_url": "https://www.goofish.com/item?id=xy_ext_manual_1",
            "is_online": True,
        })
        _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        ext_back = repo.get_channel_item("gran_u", "xianyu", "xy_ext_manual_1")
        assert ext_back["status"] == "online"
        assert ext_back["price"] == "88.00"
        assert ext_back["downshelved_at"] is None
        assert ext_back["custom_reply_note"] == "外部商品专属备注"

        # 5b. 已卖出商品 (item_status=1) 独立归为 sold 不标红警，消失后也不降级为 downshelf，且可修复历史误标异常数据
        adapter.sold_items = [
            {
                "item_id": "xy_sold_real_1",
                "title": "卖出去的好东西",
                "price": "19.90",
                "item_status": 1,
                "is_online": False,
                "status_label": "已卖出",
                "item_url": "https://www.goofish.com/item?id=xy_sold_real_1",
            }
        ]
        _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        sold_res = client.get("/api/channels/xianyu/items?status=sold").json()["data"]
        assert sold_res["total"] == 1
        assert sold_res["items"][0]["external_item_id"] == "xy_sold_real_1"
        assert sold_res["items"][0]["status"] == "sold"
        assert sold_res["counts"]["sold"] == 1
        assert sold_res["counts"]["abnormal"] == 0
        selling_with_sold = client.get("/api/channels/xianyu/selling").json()["data"]
        assert selling_with_sold["sold_count"] == 1
        assert selling_with_sold["abnormal_count"] == 0

        # 当已卖出记录以后不再出现在个人列表里时，保持 sold 状态不误改为 downshelf
        adapter.sold_items = []
        _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        assert repo.get_channel_item("gran_u", "xianyu", "xy_sold_real_1")["status"] == "sold"

        # 模拟历史上被错标为 abnormal 且 item_status=1 的库内旧记录，调用 normalize_sold_channel_items 自动纠偏
        db.cols["xy_channel_items"].update_one(
            {"owner": "gran_u", "channel": "xianyu", "external_item_id": "xy_sold_real_1"},
            {"$set": {"status": "abnormal", "status_label": "非在售(status=1)", "item_status": 1}},
        )
        assert repo.normalize_sold_channel_items() == 1
        healed = repo.get_channel_item("gran_u", "xianyu", "xy_sold_real_1")
        assert healed["status"] == "sold"
        assert healed["status_label"] == "已卖出"

        # 5. 验证链接不存在商品返回 404
        assert client.post(
            "/api/channels/xianyu/selling/non_existent_999/link",
            json={"listing_id": "xyl_gran_1"},
        ).status_code == 404
        assert client.get("/api/channels/xianyu/items/non_existent_999").status_code == 404

    # 6. 验证遗留旧版 xy_channels 大文档无损迁移并剥离旧数组字段
    repo.create_user("legacy_u", hash_password("123456"))
    db.cols["xy_channels"].insert_one({
        "owner": "legacy_u",
        "channel": "xianyu",
        "bound": True,
        "online": True,
        "account_id": "422001",
        "nickname": "遗留账号",
        "synced_at": datetime.datetime(2026, 11, 27, 20, 0, 0, tzinfo=datetime.timezone.utc),
        "online_items": [
            {
                "item_id": "leg_on_1",
                "title": "遗留在线商品",
                "price": "19.90",
                "item_status": 0,
                "is_online": True,
                "status_label": "在售(正常)",
                "item_url": "https://www.goofish.com/item?id=leg_on_1",
            }
        ],
        "abnormal_items": [
            {
                "item_id": "leg_abn_1",
                "title": "遗留真异常商品",
                "price": "0.01",
                "item_status": -9,
                "is_online": False,
                "status_label": "已被下架/删除(status=-9)",
            },
            {
                "item_id": "leg_sold_from_abn",
                "title": "遗留误标已卖出商品",
                "price": "9.90",
                "item_status": 1,
                "is_online": False,
                "status_label": "非在售(status=1)",
            },
        ],
        "manual_links": {"leg_on_1": "xyl_leg_1"},
        "publications": {
            "xyl_leg_1": {
                "listing_id": "xyl_leg_1",
                "external_item_id": "leg_on_1",
                "published_at": "2026-11-27T19:00:00Z",
                "status": "online",
            },
            "xyl_leg_old": {
                "listing_id": "xyl_leg_old",
                "external_item_id": "leg_dw_1",
                "title": "遗留已下架商品",
                "price": "9.90",
                "item_url": "https://www.goofish.com/item?id=leg_dw_1",
                "published_at": "2026-11-27T18:00:00Z",
                "downshelved_at": "2026-11-27T18:30:00Z",
                "status": "downshelf",
            },
        },
    })
    migrated_cnt = repo.migrate_legacy_channel_docs()
    assert migrated_cnt == 1
    cleaned_legacy = repo.get_channel_account("legacy_u", "xianyu")
    for blob_key in ("online_items", "abnormal_items", "manual_links", "publications"):
        assert blob_key not in cleaned_legacy
    leg_items = {x["external_item_id"]: x for x in repo.list_channel_items("legacy_u", "xianyu")}
    assert set(leg_items.keys()) == {"leg_on_1", "leg_abn_1", "leg_sold_from_abn", "leg_dw_1"}
    assert leg_items["leg_on_1"]["status"] == "online" and leg_items["leg_on_1"]["listing_id"] == "xyl_leg_1"
    assert leg_items["leg_abn_1"]["status"] == "abnormal" and leg_items["leg_abn_1"]["listing_id"] == ""
    assert leg_items["leg_sold_from_abn"]["status"] == "sold" and leg_items["leg_sold_from_abn"]["status_label"] == "已卖出"
    assert leg_items["leg_dw_1"]["status"] == "downshelf" and leg_items["leg_dw_1"]["listing_id"] == "xyl_leg_old"
    assert leg_items["leg_dw_1"]["downshelved_at"] is not None


# ==============================================================================
# 实时消息长连接、合规门禁、防闲鱼币抵扣与工作台对话回复测试
# ==============================================================================
import asyncio
from xianyu_workbench.client.im_ws import (
    XianyuIMHub,
    build_text_send_payload,
    parse_conversations_payload,
)
from xianyu_workbench.client.seller import _disable_coin_deduction_if_present, validate_reply_text
from xianyu_workbench.im_service import ChannelIMService


def test_reply_compliance_and_coin_deduction_guard():
    ok, clean = validate_reply_text("  亲，全新未拆封，今天就能发出\r\n可放心拍  ")
    assert ok is True
    assert clean == "亲，全新未拆封，今天就能发出\n可放心拍"

    for bad_text in (
        "",
        "   ",
        "加我微信详细聊",
        "可以走vx交易",
        "加wx私发给你",
        "我给你发个https://example.com/item",
        "领券戳 u.jd.com/abcdef",
        "拼多多那边更便宜",
        "<think>思考过程不能发出去</think>你好",
        "a" * 501,
    ):
        is_ok, reason = validate_reply_text(bad_text)
        assert is_ok is False, f"应拦截违规回复: {bad_text!r}"
        assert reason

    # 闲鱼币抵扣开关：勾选状态可被关闭
    class _FakePage:
        def __init__(self, stay_checked: bool = False):
            self.checked = True
            self.stay_checked = stay_checked

        def evaluate(self, _script, do_click=False):
            if do_click and not self.stay_checked:
                self.checked = False
            return {"found": True, "checked": self.checked, "label": "闲鱼币抵扣"}

        def wait_for_timeout(self, _ms):
            return None

    res_ok = _disable_coin_deduction_if_present(_FakePage(stay_checked=False))
    assert res_ok["found"] is True and res_ok["unchecked"] is True and res_ok["failed"] is False

    # 若未能成功取消勾选，必须 Fail-Closed 报错阻断发布
    res_fail = _disable_coin_deduction_if_present(_FakePage(stay_checked=True))
    assert res_fail["found"] is True and res_fail["failed"] is True

    # 对返回字符串的简陋 Mock 页面安全跳过
    class _StringEvalPage:
        def evaluate(self, _script, _do_click=False):
            return "ignored"

    res_str = _disable_coin_deduction_if_present(_StringEvalPage())
    assert res_str == {"found": False, "unchecked": False, "failed": False}


def test_repo_conversations_dedup_and_survival_across_selling_sync(tmp_path):
    _db, _cfg, repo, _svc, _reg, _ch_svc, _app = _build_env(tmp_path)
    repo.upsert_channel_selling(
        "u_im",
        "xianyu",
        online_items=[{
            "item_id": "item_im_1",
            "title": "蓝牙降噪耳机",
            "price": "199.00",
            "item_url": "https://www.goofish.com/item?id=item_im_1",
        }],
        abnormal_items=[],
        group_counts={"online": 1, "abnormal": 0, "downshelf": 0},
        synced_at=datetime.datetime(2026, 11, 28, 10, 0, tzinfo=datetime.timezone.utc),
    )

    base_ts = 1764300000000
    many_msgs = [
        {
            "message_id": f"m_{i}",
            "client_uuid": f"c_{i}",
            "sender": "peer" if i % 2 == 0 else "me",
            "msg_type": "text",
            "text": f"买家咨询第{i}条",
            "created_at_ms": base_ts + i * 1000,
        }
        for i in range(95)
    ]
    # 故意带一条重复 message_id 验证去重
    many_msgs.append({
        "message_id": "m_94",
        "client_uuid": "c_94",
        "sender": "peer",
        "msg_type": "text",
        "text": "买家咨询第94条",
        "created_at_ms": base_ts + 94 * 1000,
    })

    repo.upsert_channel_item_conversations(
        "u_im",
        "xianyu",
        "item_im_1",
        conversations=[{
            "cid": "cid_buyer_1@goofish",
            "peer_user_id": "buyer_1001",
            "peer_nick": "测试买家",
            "unread_count": 2,
            "has_gap": False,
            "last_message_at": datetime.datetime.fromtimestamp((base_ts + 94000) / 1000.0, tz=datetime.timezone.utc),
            "messages": many_msgs,
        }],
    )
    doc = repo.get_channel_item("u_im", "xianyu", "item_im_1")
    assert doc["conversation_count"] == 1
    assert doc["unread_message_count"] == 2
    assert len(doc["conversations"][0]["messages"]) == 80  # 上限 80 条有序保留最新
    assert doc["conversations"][0]["messages"][-1]["message_id"] == "m_94"

    # 发送前先写 sending -> 收到回执升级为 sent，不应重复一条
    pending = {
        "message_id": "-tmp_uuid_1",
        "client_uuid": "-tmp_uuid_1",
        "sender": "me",
        "msg_type": "text",
        "text": "包邮马上发货",
        "created_at_ms": base_ts + 120000,
        "delivery_status": "sending",
    }
    repo.append_channel_item_message("u_im", "xianyu", "item_im_1", "cid_buyer_1@goofish", pending)
    repo.update_channel_item_message_status(
        "u_im",
        "xianyu",
        "item_im_1",
        "cid_buyer_1@goofish",
        "-tmp_uuid_1",
        delivery_status="sent",
        message_id="srv_real_888",
        created_at_ms=base_ts + 120050,
    )
    doc_after_send = repo.get_channel_item("u_im", "xianyu", "item_im_1")
    matched = [m for m in doc_after_send["conversations"][0]["messages"] if m.get("client_uuid") == "-tmp_uuid_1"]
    assert len(matched) == 1
    assert matched[0]["delivery_status"] == "sent" and matched[0]["message_id"] == "srv_real_888"

    # 在售同步 & 下架重上绝不能抹掉已沉淀的买家对话
    repo.upsert_channel_selling(
        "u_im",
        "xianyu",
        online_items=[{
            "item_id": "item_im_1",
            "title": "蓝牙降噪耳机-改价后",
            "price": "188.00",
        }],
        abnormal_items=[],
        group_counts={"online": 1, "abnormal": 0, "downshelf": 0},
        synced_at=datetime.datetime(2026, 11, 28, 10, 5, tzinfo=datetime.timezone.utc),
    )
    repo.mark_channel_downshelf("u_im", "xianyu", "item_im_1")
    doc_after_down = repo.get_channel_item("u_im", "xianyu", "item_im_1")
    assert doc_after_down["status"] == "downshelf"
    assert doc_after_down["conversation_count"] == 1
    assert doc_after_down["unread_message_count"] == 0
    assert doc_after_down["conversations"][0]["messages"][-1]["message_id"] == "srv_real_888"


def _make_b64_text_content(text: str) -> Dict[str, Any]:
    inner = json.dumps({"contentType": 1, "text": {"text": text}}, ensure_ascii=False)
    return {
        "contentType": 101,
        "custom": {"type": 1, "data": base64.b64encode(inner.encode("utf-8")).decode("ascii")},
    }


class _FakeLwpWebSocket:
    """模拟闲鱼 DingTalk LWP WebSocket 服务端行为（支持推包顺序检查与超时模式）。"""

    def __init__(self, *, my_uid: str = "my_uid_1", send_mode: str = "ok", event_log=None) -> None:
        self.my_uid = my_uid
        self.send_mode = send_mode  # ok | timeout_missing | timeout_server_has
        self.event_log = event_log
        self.incoming: Optional[asyncio.Queue] = None
        self.sent_packets = []
        self.events = []
        self.closed = False
        self.unread_count = 1
        self.modify_time_ms = 1764310001000
        self.peer_msgs = [
            {
                "message": {
                    "messageId": "msg_peer_1",
                    "senderId": "buyer_9001@goofish",
                    "createAt": 1764310001000,
                    "content": _make_b64_text_content("在吗，能少点吗？"),
                    "extension": {"reminderTitle": "爽快买家", "reminderContent": "在吗，能少点吗？"},
                }
            }
        ]

    def _ensure_q(self) -> None:
        if self.incoming is None:
            self.incoming = asyncio.Queue()

    async def recv(self) -> str:
        self._ensure_q()
        item = await self.incoming.get()
        if item is None:
            raise ConnectionError("ws closed")
        return json.dumps(item, ensure_ascii=False)

    async def send(self, raw: str) -> None:
        self._ensure_q()
        pkt = json.loads(raw)
        self.sent_packets.append(pkt)
        lwp = pkt.get("lwp")
        headers = pkt.get("headers") or {}
        mid = headers.get("mid")

        if "code" in pkt and mid:
            self.events.append(("ws_ack", mid))
            if self.event_log is not None:
                self.event_log.append(("ws_ack", mid))
            return
        if lwp == "/r/SyncStatus/ackDiff":
            self.events.append(("ws_ack_diff", pkt.get("body")))
            if mid:
                await self.incoming.put({"code": 200, "headers": {"mid": mid}, "body": {}})
            return

        if lwp == "/reg":
            await self.incoming.put({
                "code": 200,
                "headers": {"mid": mid, "sid": "sid_test_1"},
                "body": {},
            })
        elif lwp == "/!":
            await self.incoming.put({"code": 200, "headers": {"mid": mid}, "body": {}})
        elif lwp == "/r/SyncStatus/getState":
            await self.incoming.put({"code": 200, "headers": {"mid": mid}, "body": {"pts": 100}})
        elif lwp == "/r/Conversation/listNewestPagination":
            latest_msg = self.peer_msgs[-1]
            await self.incoming.put({
                "code": 200,
                "headers": {"mid": mid},
                "body": {
                    "userConvs": [
                        {
                            "singleChatUserConversation": {
                                "visible": 1,
                                "redPoint": self.unread_count,
                                "modifyTime": self.modify_time_ms,
                                "lastMessage": latest_msg,
                                "singleChatConversation": {
                                    "cid": "cid_9001@goofish",
                                    "bizType": "1",
                                    "pairFirst": f"{self.my_uid}@goofish",
                                    "pairSecond": "buyer_9001@goofish",
                                    "extension": {
                                        "itemId": "ext_item_100",
                                        "itemSellerId": self.my_uid,
                                        "itemTitle": "全新无线键鼠",
                                        "itemMainPic": "https://img.example.com/kb.jpg",
                                    },
                                },
                            }
                        },
                        # 卖家咨询别人的商品（应过滤）
                        {
                            "singleChatUserConversation": {
                                "visible": 1,
                                "redPoint": 3,
                                "modifyTime": 1764310002000,
                                "singleChatConversation": {
                                    "cid": "cid_other_seller@goofish",
                                    "bizType": "1",
                                    "pairFirst": f"{self.my_uid}@goofish",
                                    "pairSecond": "other_seller@goofish",
                                    "extension": {
                                        "itemId": "ext_other_999",
                                        "itemSellerId": "other_seller",
                                    },
                                },
                            }
                        },
                        # AI 助手通知（bizType=57，应过滤）
                        {
                            "singleChatUserConversation": {
                                "visible": 1,
                                "redPoint": 1,
                                "singleChatConversation": {
                                    "cid": "cid_ai_57@goofish",
                                    "bizType": "57",
                                    "extension": {"itemId": "ext_item_100", "itemSellerId": self.my_uid},
                                },
                            }
                        },
                    ]
                },
            })
        elif lwp == "/r/MessageManager/listUserMessages":
            msgs = list(self.peer_msgs)
            if self.send_mode == "timeout_server_has":
                # 模拟消息其实已送达服务端只是回执丢了
                msgs.append({
                    "message": {
                        "messageId": "srv_recovered_77",
                        "senderId": f"{self.my_uid}@goofish",
                        "createAt": int(time.time() * 1000),
                        "content": _make_b64_text_content("可以包邮出"),
                        "extension": {"senderUserId": self.my_uid},
                    }
                })
            await self.incoming.put({
                "code": 200,
                "headers": {"mid": mid},
                "body": {"userMessageModels": msgs},
            })
        elif lwp == "/r/MessageSend/sendByReceiverScope":
            if self.send_mode == "ok":
                body_msg = (pkt.get("body") or [{}])[0]
                await self.incoming.put({
                    "code": 200,
                    "headers": {"mid": mid},
                    "body": {
                        "messageId": "srv_msg_555",
                        "uuid": body_msg.get("uuid"),
                        "createAt": 1764310005000,
                    },
                })
            else:
                # 故意不回包触发发送超时分支
                pass

    async def push_sync(self, max_pts: int = 202) -> None:
        self._ensure_q()
        self.unread_count += 1
        self.modify_time_ms += 8000
        self.peer_msgs.append({
            "message": {
                "messageId": f"msg_peer_push_{max_pts}",
                "senderId": "buyer_9001@goofish",
                "createAt": self.modify_time_ms,
                "content": _make_b64_text_content("请问什么时候能发？"),
                "extension": {"reminderTitle": "爽快买家", "reminderContent": "请问什么时候能发？"},
            }
        })
        await self.incoming.put({
            "lwp": "/s/sync",
            "headers": {"mid": "srv_push_9"},
            "body": {"syncPushPackage": {"data": [{"objectType": 4}], "maxPts": max_pts}},
        })

    async def close(self) -> None:
        self.closed = True
        if self.incoming is not None:
            await self.incoming.put(None)


def test_im_ws_hub_sync_persist_before_ack_send_and_breakers():
    # 先校验发消息载荷严格遵循闲鱼网页版红点与双接收人协议
    cuuid, msg_obj, scope_obj = build_text_send_payload(
        cid="cid_9001@goofish",
        peer_user_id="buyer_9001",
        my_user_id="my_uid_1",
        text="明天可发",
    )
    assert msg_obj["uuid"] == cuuid
    assert msg_obj["redPointPolicy"] == 0
    assert msg_obj["msgReadStatusSetting"] == 1
    assert scope_obj["actualReceivers"] == ["buyer_9001@goofish", "my_uid_1@goofish"]
    decoded = json.loads(base64.b64decode(msg_obj["content"]["custom"]["data"]).decode("utf-8"))
    assert decoded == {"contentType": 1, "text": {"text": "明天可发"}}

    ws_holder: Dict[str, _FakeLwpWebSocket] = {}
    events_log = []

    def fake_mint(profile_dir: str) -> Dict[str, Any]:
        if "risk_user" in profile_dir:
            return {"ok": False, "error_code": "RISK_CONTROL_BLOCKED", "message": "触发滑块验证"}
        return {
            "ok": True,
            "user_id": "my_uid_1",
            "nickname": "掌柜测试",
            "access_token": "tok_ok_1",
            "device_id": "dev_1",
            "app_key": "444e9908a51d1cb236a27862abc769c9",
            "expired_ms": 86400000,
            "ding_ua": "TestDingUA",
        }

    async def fake_connect(_headers: Dict[str, str]):
        ws = _FakeLwpWebSocket(my_uid="my_uid_1", send_mode="ok", event_log=events_log)
        ws_holder["ws"] = ws
        return ws

    states: Dict[str, Dict[str, Any]] = {}
    synced_convs = []

    def on_convs(_key: str, convs):
        events_log.append(("persisted", len(convs)))
        synced_convs.extend(convs)

    def on_state(key: str, info: Dict[str, Any]):
        states[key] = dict(info)

    hub = XianyuIMHub(
        mint_fn=fake_mint,
        ws_connect_fn=fake_connect,
        send_delay_range=(0.0, 0.0),
        max_sends_per_minute=2,
    )
    try:
        hub.ensure_started(
            "xianyu::u_ok",
            profile_dir="/tmp/ok_user",
            owner="u_ok",
            channel="xianyu",
            on_conversations=on_convs,
            on_state_change=on_state,
        )
        hub.ensure_started(
            "xianyu::u_risk",
            profile_dir="/tmp/risk_user",
            owner="u_risk",
            channel="xianyu",
            on_conversations=lambda *_a: None,
            on_state_change=on_state,
        )

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if (
                states.get("xianyu::u_ok", {}).get("im_state") == "online"
                and states.get("xianyu::u_risk", {}).get("im_state") == "paused_risk"
                and synced_convs
            ):
                break
            time.sleep(0.02)

        # 风控仅熔断 u_risk，绝不连坐 u_ok
        assert states["xianyu::u_ok"]["im_state"] == "online"
        assert states["xianyu::u_risk"]["im_state"] == "paused_risk"
        assert len(synced_convs) == 1
        assert synced_convs[0]["cid"] == "cid_9001@goofish"
        assert synced_convs[0]["messages"][0]["text"] == "在吗，能少点吗？"

        # 测试 Persist-Before-Ack：服务端推送 /s/sync 后，必须先落盘回调再发 WS ACK
        ws = ws_holder["ws"]
        ws.events.clear()
        events_log.clear()
        fut_push = asyncio.run_coroutine_threadsafe(ws.push_sync(max_pts=333), hub._loop)
        fut_push.result(timeout=2.0)
        ack_deadline = time.monotonic() + 2.0
        while time.monotonic() < ack_deadline:
            if any(ev[0] == "ws_ack" for ev in ws.events):
                break
            time.sleep(0.01)
        kinds = [ev[0] for ev in events_log]
        assert "persisted" in kinds and "ws_ack" in kinds
        assert kinds.index("persisted") < kinds.index("ws_ack")

        # 正常发送拿到真实服务端回执 + 触发每分钟防刷限流
        send1 = hub.send_message("xianyu::u_ok", cid="cid_9001@goofish", peer_user_id="buyer_9001", text="可以包邮")
        assert send1["ok"] is True and send1["delivery_status"] == "sent"
        assert send1["message_id"] == "srv_msg_555"

        send2 = hub.send_message("xianyu::u_ok", cid="cid_9001@goofish", peer_user_id="buyer_9001", text="今天发")
        assert send2["ok"] is True

        send_limited = hub.send_message("xianyu::u_ok", cid="cid_9001@goofish", peer_user_id="buyer_9001", text="第3条限流")
        assert send_limited["ok"] is False and send_limited["error_code"] == "RATE_LIMITED"

        # 回执超时分支：先模拟超时，若查不到线上记录 -> 严禁撒谎，明确标为 uncertain
        ws.send_mode = "timeout_missing"
        rt_ok = hub._accounts["xianyu::u_ok"]
        rt_ok.send_timestamps.clear()

        async def _fast_timeout_rpc(rt, pkt, timeout=10.0):
            if pkt.get("lwp") == "/r/MessageSend/sendByReceiverScope":
                raise asyncio.TimeoutError("simulated send timeout")
            return await orig_send_rpc(rt, pkt, timeout=timeout)

        orig_send_rpc = hub._send_rpc
        with patch.object(hub, "_send_rpc", side_effect=_fast_timeout_rpc):
            unc_res = hub.send_message("xianyu::u_ok", cid="cid_9001@goofish", peer_user_id="buyer_9001", text="状态存疑测试")
            assert unc_res["ok"] is False
            assert unc_res["delivery_status"] == "uncertain"
            assert unc_res["error_code"] == "SEND_ACK_TIMEOUT"

            # 若回执超时但服务端 listUserMessages 已查到该条记录 -> 自动校准为 sent
            ws.send_mode = "timeout_server_has"
            rt_ok.send_timestamps.clear()
            rec_res = hub.send_message("xianyu::u_ok", cid="cid_9001@goofish", peer_user_id="buyer_9001", text="可以包邮出")
            assert rec_res["ok"] is True and rec_res["delivery_status"] == "sent"
            assert rec_res["message_id"] == "srv_recovered_77"
    finally:
        hub.shutdown()


def test_im_api_endpoints_reply_flow_and_isolation(tmp_path):
    db = _MemoryDB()
    cfg = WorkbenchConfig(
        auth_secret="test_secret_im_123",
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "data" / "eval_screenshots",
        upload_dir=tmp_path / "data" / "uploads",
        publish_fail_dir=tmp_path / "data" / "publish_failures",
        channel_profiles_dir=tmp_path / "data" / "channel_profiles",
        deal_image_dir=tmp_path / "deal_images",
    )
    for d in (cfg.screenshot_dir, cfg.upload_dir, cfg.publish_fail_dir, cfg.channel_profiles_dir, cfg.deal_image_dir):
        d.mkdir(parents=True, exist_ok=True)

    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    svc = WorkbenchService(repo, cfg, ai_generator=_default_offline_ai)
    registry = ChannelRegistry()
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    registry.register(adapter)

    ws_ref: Dict[str, _FakeLwpWebSocket] = {}

    def _mint_ok(_dir: str) -> Dict[str, Any]:
        return {
            "ok": True,
            "user_id": "my_uid_1",
            "nickname": "工作台掌柜",
            "access_token": "tok_api_1",
            "device_id": "dev_api",
            "app_key": "444e9908a51d1cb236a27862abc769c9",
            "expired_ms": 86400000,
            "ding_ua": "TestDingUA",
        }

    async def _connect_ok(_headers):
        ws = _FakeLwpWebSocket(my_uid="my_uid_1", send_mode="ok")
        ws_ref["ws"] = ws
        return ws

    hub = XianyuIMHub(mint_fn=_mint_ok, ws_connect_fn=_connect_ok, send_delay_range=(0.0, 0.0))
    ch_svc = ChannelService(repo, registry, inter_item_delay_range=(0.0, 0.0))
    im_svc = ChannelIMService(repo, registry, hub=hub, auto_start=True)
    job_runner = ChannelJobRunner(repo, ch_svc)

    app = create_app(
        cfg,
        db=db,
        service=svc,
        channel_registry=registry,
        channel_service=ch_svc,
        job_runner=job_runner,
        im_service=im_svc,
    )

    db.cols["users"].docs.extend([
        {"uid": "u_seller_a", "phone": "15310625037"},
        {"uid": "u_seller_b", "phone": "15310625038"},
    ])
    cmd_create_user(repo, username="seller_a", password="password123", bind_phone="15310625037")
    cmd_create_user(repo, username="seller_b", password="password456", bind_phone="15310625038")
    repo.upsert_channel_account("seller_a", "xianyu", {"bound": True, "online": True, "account_id": "my_uid_1", "nickname": "工作台掌柜"})
    repo.upsert_channel_selling(
        "seller_a",
        "xianyu",
        online_items=[{
            "item_id": "ext_item_100",
            "title": "全新无线键鼠",
            "price": "99.00",
            "item_url": "https://www.goofish.com/item?id=ext_item_100",
        }],
        abnormal_items=[],
        group_counts={"online": 1, "abnormal": 0, "downshelf": 0},
        synced_at=datetime.datetime(2026, 11, 28, 12, 0, tzinfo=datetime.timezone.utc),
    )

    with TestClient(app) as client_a, TestClient(app) as client_b:
        assert client_a.post("/api/auth/login", json={"username": "seller_a", "password": "password123"}).status_code == 200
        assert client_b.post("/api/auth/login", json={"username": "seller_b", "password": "password456"}).status_code == 200

        # 等待启动后 WS 完成首次同步
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            st = client_a.get("/api/channels/xianyu/im/status").json()["data"]
            it = repo.get_channel_item("seller_a", "xianyu", "ext_item_100") or {}
            if st["im_state"] == "online" and it.get("conversation_count", 0) > 0:
                break
            time.sleep(0.02)

        st_resp = client_a.get("/api/channels/xianyu/im/status")
        assert st_resp.status_code == 200
        st_data = st_resp.json()["data"]
        assert st_data["im_state"] == "online" and st_data["total_unread_messages"] == 1

        # B 用户严禁跨账号访问 A 商品对话
        assert client_b.get("/api/channels/xianyu/items/ext_item_100/conversations").status_code == 404

        conv_resp = client_a.get("/api/channels/xianyu/items/ext_item_100/conversations")
        assert conv_resp.status_code == 200
        conv_data = conv_resp.json()["data"]
        assert conv_data["conversation_count"] == 1
        assert conv_data["conversations"][0]["cid"] == "cid_9001@goofish"
        assert conv_data["conversations"][0]["messages"][0]["text"] == "在吗，能少点吗？"

        # 站外引流违规拦截 -> HTTP 400
        bad_reply = client_a.post(
            "/api/channels/xianyu/items/ext_item_100/conversations/cid_9001@goofish/reply",
            json={"text": "加我vx发定位给你"},
        )
        assert bad_reply.status_code == 400

        # 正常手动回复 -> 真实送达 + 持久化 + 在售列表摘要更新
        ok_reply = client_a.post(
            "/api/channels/xianyu/items/ext_item_100/conversations/cid_9001@goofish/reply",
            json={"text": "亲，诚心要可以包邮，今天下午发出"},
        )
        assert ok_reply.status_code == 200
        ok_data = ok_reply.json()["data"]
        assert ok_data["ok"] is True and ok_data["delivery_status"] == "sent"
        assert ok_data["conversation"]["messages"][-1]["text"] == "亲，诚心要可以包邮，今天下午发出"
        assert ok_data["conversation"]["messages"][-1]["message_id"] == "srv_msg_555"

        selling_resp = client_a.get("/api/channels/xianyu/selling").json()["data"]
        assert selling_resp["im_state"] == "online"
        assert selling_resp["total_unread_messages"] == 0
        assert selling_resp["online_items"][0]["conversation_count"] == 1
        assert "包邮" in selling_resp["online_items"][0]["last_message_preview"]

        # 熔断状态下拒绝盲目发消息 (HTTP 409)
        rt = hub._accounts["xianyu::seller_a"]
        hub._emit_state(rt, "paused_risk", "触发滑块风控暂停", error_code="RISK_CONTROL_BLOCKED")
        blocked_reply = client_a.post(
            "/api/channels/xianyu/items/ext_item_100/conversations/cid_9001@goofish/reply",
            json={"text": "恢复测试"},
        )
        assert blocked_reply.status_code == 409

        # 手动重连接口可重新拉起监控
        reconn = client_a.post("/api/channels/xianyu/im/reconnect", json={"force_refresh": False})
        assert reconn.status_code == 200


def test_im_system_message_classification_and_nick_sanitization(tmp_path):
    from xianyu_workbench.client.im_ws import (
        normalize_lwp_message,
        parse_messages_payload,
        sanitize_peer_nick,
    )
    from xianyu_workbench.im_service import _serialize_conversation

    sys_raw_1 = {
        "message": {
            "messageId": "m_sys_1",
            "senderId": "3365477897@goofish",
            "createAt": 1764320001000,
            "content": _make_b64_text_content("快给ta一个评价吧～"),
            "extension": {"senderUserId": "3365477897", "reminderTitle": "快给ta一个评价吧～"},
        }
    }
    sys_raw_2 = {
        "message": {
            "messageId": "m_sys_2",
            "senderId": "4229872747@goofish",
            "createAt": 1764320002000,
            "content": _make_b64_text_content("[我已发货，请查看发货凭证]"),
            "extension": {"senderUserId": "4229872747"},
        }
    }
    real_peer_raw = {
        "message": {
            "messageId": "m_peer_real",
            "senderId": "3365477897@goofish",
            "createAt": 1764320003000,
            "content": _make_b64_text_content("你好，今天能发吗"),
            "extension": {"senderUserId": "3365477897", "reminderTitle": "爱逛街的猫"},
        }
    }
    assert normalize_lwp_message(sys_raw_1, "4229872747")["sender"] == "system"
    assert normalize_lwp_message(sys_raw_2, "4229872747")["sender"] == "system"
    msgs, extracted_nick = parse_messages_payload(
        {"userMessageModels": [sys_raw_1, sys_raw_2, real_peer_raw]},
        "4229872747",
    )
    assert [m["sender"] for m in msgs] == ["system", "system", "peer"]
    assert extracted_nick == "爱逛街的猫"
    assert sanitize_peer_nick("我完成了评价", "3365477897") == "买家7897"

    # 历史库里已写入的污名会在合并或序列化时自动清洗
    _db, _cfg, repo, _svc, _reg, _ch_svc, _app = _build_env(tmp_path)
    repo.upsert_channel_item_conversations(
        "u_nick",
        "xianyu",
        "item_nick_1",
        conversations=[{
            "cid": "cid_nick@goofish",
            "peer_user_id": "3365477897",
            "peer_nick": "快给ta一个评价吧～",
            "unread_count": 0,
            "messages": [msgs[0]],
        }],
    )
    doc = repo.get_channel_item("u_nick", "xianyu", "item_nick_1")
    assert doc["conversations"][0]["peer_nick"] == "买家7897"
    ser = _serialize_conversation({"cid": "c1", "peer_user_id": "3365477897", "peer_nick": "我完成了评价", "messages": []})
    assert ser["peer_nick"] == "买家7897"


def test_im_image_payload_upload_retry_and_manual_send_latency():
    from xianyu_workbench.client.im_ws import build_image_send_payload

    cuuid, msg_obj, scope_obj = build_image_send_payload(
        cid="cid_9001@goofish",
        peer_user_id="buyer_9001",
        my_user_id="my_uid_1",
        image_url="https://img.alicdn.com/xy_chat_test.jpg",
        width=640,
        height=480,
    )
    assert msg_obj["uuid"] == cuuid and msg_obj["redPointPolicy"] == 0
    inner = json.loads(base64.b64decode(msg_obj["content"]["custom"]["data"]).decode("utf-8"))
    assert inner == {
        "contentType": 2,
        "image": {"pics": [{"height": 480, "type": 0, "url": "https://img.alicdn.com/xy_chat_test.jpg", "width": 640}]},
    }
    assert scope_obj["actualReceivers"] == ["buyer_9001@goofish", "my_uid_1@goofish"]

    mint_calls = {"count": 0}
    upload_calls = {"count": 0}

    def fake_mint(_dir: str) -> Dict[str, Any]:
        mint_calls["count"] += 1
        return {
            "ok": True,
            "user_id": "my_uid_1",
            "nickname": "掌柜测试",
            "access_token": "tok_img_1",
            "device_id": "dev_img",
            "app_key": "444e9908a51d1cb236a27862abc769c9",
            "expired_ms": 86400000,
            "ding_ua": "TestDingUA",
            "cookies": {"cookie2": f"ck_{mint_calls['count']}"},
        }

    def fake_upload(_img_bytes: bytes, *, cookies=None, **_kw) -> Dict[str, Any]:
        upload_calls["count"] += 1
        if upload_calls["count"] == 1:
            return {"ok": False, "auth_expired": True, "error_code": "UPLOAD_AUTH_EXPIRED", "message": "expired"}
        assert cookies and cookies.get("cookie2") == "ck_2"
        return {"ok": True, "url": "https://img.alicdn.com/xy_chat_test.jpg", "width": 120, "height": 90}

    async def fake_connect(_headers):
        return _FakeLwpWebSocket(my_uid="my_uid_1", send_mode="ok")

    hub = XianyuIMHub(
        mint_fn=fake_mint,
        ws_connect_fn=fake_connect,
        upload_image_fn=fake_upload,
        min_send_interval_sec=0.05,
    )
    try:
        hub.ensure_started(
            "xianyu::u_img",
            profile_dir="/tmp/img_user",
            owner="u_img",
            channel="xianyu",
            on_conversations=lambda *_a: None,
            on_state_change=lambda *_a: None,
        )
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            if hub.get_status("xianyu::u_img")["im_state"] == "online":
                break
            time.sleep(0.01)

        # 人工默认配置下发文字零人工睡等，瞬间完成
        t0 = time.monotonic()
        res_txt = hub.send_message("xianyu::u_img", cid="cid_9001@goofish", peer_user_id="buyer_9001", text="你好马上发")
        assert res_txt["ok"] is True and (time.monotonic() - t0) < 0.6

        # 图片上传 Cookie 过期时自动静默换证一次后重传成功
        res_img = hub.send_image_message(
            "xianyu::u_img",
            cid="cid_9001@goofish",
            peer_user_id="buyer_9001",
            image_bytes=b"fake_jpeg_bytes",
        )
        assert res_img["ok"] is True
        assert res_img["delivery_status"] == "sent"
        assert res_img["image_url"] == "https://img.alicdn.com/xy_chat_test.jpg"
        assert mint_calls["count"] == 2 and upload_calls["count"] == 2
    finally:
        hub.shutdown()


def test_im_image_reply_endpoint_live_probe_and_isolation(tmp_path):
    db = _MemoryDB()
    cfg = WorkbenchConfig(
        auth_secret="test_secret_img_123",
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "data" / "eval_screenshots",
        upload_dir=tmp_path / "data" / "uploads",
        publish_fail_dir=tmp_path / "data" / "publish_failures",
        channel_profiles_dir=tmp_path / "data" / "channel_profiles",
        deal_image_dir=tmp_path / "deal_images",
    )
    for d in (cfg.screenshot_dir, cfg.upload_dir, cfg.publish_fail_dir, cfg.channel_profiles_dir, cfg.deal_image_dir):
        d.mkdir(parents=True, exist_ok=True)

    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    svc = WorkbenchService(repo, cfg, ai_generator=_default_offline_ai)
    registry = ChannelRegistry()
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    # 模拟 _live_status_probe_cb（测试实时刷新时间同步）
    live_probe_ts = "2026-11-28T13:15:00Z"
    adapter._live_status_probe_cb = lambda _owner: {
        "im_state": "online",
        "im_message": "实时消息监控中",
        "im_error_code": "",
        "im_last_sync_at": live_probe_ts,
    }
    registry.register(adapter)

    async def _async_ws(_hdrs):
        return _FakeLwpWebSocket(my_uid="my_uid_1", send_mode="ok")

    hub = XianyuIMHub(
        mint_fn=lambda _dir: {
            "ok": True,
            "user_id": "my_uid_1",
            "nickname": "掌柜图",
            "access_token": "tok_img_api",
            "device_id": "dev_api",
            "app_key": "444e9908a51d1cb236a27862abc769c9",
            "expired_ms": 86400000,
            "ding_ua": "TestDingUA",
            "cookies": {"cookie2": "ck_api"},
        },
        ws_connect_fn=_async_ws,
        upload_image_fn=lambda *_a, **_kw: {"ok": True, "url": "https://img.alicdn.com/xy_chat_api.jpg", "width": 64, "height": 64},
        min_send_interval_sec=0.0,
    )
    ch_svc = ChannelService(repo, registry, inter_item_delay_range=(0.0, 0.0))
    im_svc = ChannelIMService(repo, registry, hub=hub, auto_start=True)
    job_runner = ChannelJobRunner(repo, ch_svc)
    app = create_app(
        cfg,
        db=db,
        service=svc,
        channel_registry=registry,
        channel_service=ch_svc,
        job_runner=job_runner,
        im_service=im_svc,
    )

    db.cols["users"].docs.extend([
        {"uid": "u_img_a", "phone": "15310625037"},
        {"uid": "u_img_b", "phone": "15310625038"},
    ])
    cmd_create_user(repo, username="img_a", password="password123", bind_phone="15310625037")
    cmd_create_user(repo, username="img_b", password="password456", bind_phone="15310625038")
    repo.upsert_channel_account("img_a", "xianyu", {"bound": True, "online": True, "account_id": "my_uid_1", "nickname": "掌柜图"})
    repo.upsert_channel_selling(
        "img_a",
        "xianyu",
        online_items=[{"item_id": "ext_item_100", "title": "测试发图商品", "price": "50.00"}],
        abnormal_items=[],
        group_counts={"online": 1, "abnormal": 0, "downshelf": 0},
        synced_at=datetime.datetime(2026, 11, 28, 12, 0, tzinfo=datetime.timezone.utc),
    )

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(255, 200, 0)).save(buf, format="PNG")
    b64_img = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    with TestClient(app) as client_a, TestClient(app) as client_b:
        assert client_a.post("/api/auth/login", json={"username": "img_a", "password": "password123"}).status_code == 200
        assert client_b.post("/api/auth/login", json={"username": "img_b", "password": "password456"}).status_code == 200

        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            it = repo.get_channel_item("img_a", "xianyu", "ext_item_100") or {}
            if it.get("conversation_count", 0) > 0 and hub.get_status("xianyu::img_a")["im_state"] == "online":
                break
            time.sleep(0.02)

        # 非法图片 -> HTTP 400
        bad_img = client_a.post(
            "/api/channels/xianyu/items/ext_item_100/conversations/cid_9001@goofish/reply-image",
            json={"image_base64": "not-an-image!!"},
        )
        assert bad_img.status_code == 400

        # 跨账号禁止操作 -> HTTP 404
        iso_img = client_b.post(
            "/api/channels/xianyu/items/ext_item_100/conversations/cid_9001@goofish/reply-image",
            json={"image_base64": b64_img},
        )
        assert iso_img.status_code == 404

        # 合法图片 -> HTTP 200，写入 CDN 图片地址与已送达状态
        ok_img = client_a.post(
            "/api/channels/xianyu/items/ext_item_100/conversations/cid_9001@goofish/reply-image",
            json={"image_base64": b64_img},
        )
        assert ok_img.status_code == 200
        res_data = ok_img.json()["data"]
        assert res_data["ok"] is True and res_data["delivery_status"] == "sent"
        last_m = res_data["conversation"]["messages"][-1]
        assert last_m["msg_type"] == "image" and last_m["image_url"] == "https://img.alicdn.com/xy_chat_api.jpg"

        # 验证 selling & channels 接口直接叠加实时探针 im_last_sync_at
        selling = client_a.get("/api/channels/xianyu/selling").json()["data"]
        assert selling["im_last_sync_at"] == live_probe_ts


def _seed_auto_reply_env(tmp_path, ai_fn):
    db = _MemoryDB()
    cfg = WorkbenchConfig(
        auth_secret="test_secret_autoreply_123",
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "data" / "eval_screenshots",
        upload_dir=tmp_path / "data" / "uploads",
        publish_fail_dir=tmp_path / "data" / "publish_failures",
        channel_profiles_dir=tmp_path / "data" / "channel_profiles",
        deal_image_dir=tmp_path / "deal_images",
    )
    for d in (cfg.screenshot_dir, cfg.upload_dir, cfg.publish_fail_dir, cfg.channel_profiles_dir, cfg.deal_image_dir):
        d.mkdir(parents=True, exist_ok=True)

    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    svc = WorkbenchService(repo, cfg, ai_generator=_default_offline_ai)
    registry = ChannelRegistry()
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    registry.register(adapter)

    ws_holder: Dict[str, _FakeLwpWebSocket] = {}

    def _mint_ok(_dir: str) -> Dict[str, Any]:
        return {
            "ok": True,
            "user_id": "my_uid_1",
            "nickname": "掌柜测试",
            "access_token": "tok_ar_1",
            "device_id": "dev_ar",
            "app_key": "444e9908a51d1cb236a27862abc769c9",
            "expired_ms": 86400000,
            "ding_ua": "TestDingUA",
        }

    async def _connect_ok(_headers):
        ws = _FakeLwpWebSocket(my_uid="my_uid_1", send_mode="ok")
        now_ms = int(time.time() * 1000) - 3600_000  # 1小时前发送，模拟服务宕机重启后仍在1天内
        ws.modify_time_ms = now_ms
        ws.peer_msgs[0]["message"]["createAt"] = now_ms
        ws.peer_msgs[0]["message"]["content"] = _make_b64_text_content("在吗，这个包邮吗？")
        ws.peer_msgs[0]["message"]["extension"]["reminderContent"] = "在吗，这个包邮吗？"
        ws_holder["ws"] = ws
        return ws

    hub = XianyuIMHub(mint_fn=_mint_ok, ws_connect_fn=_connect_ok, send_delay_range=(0.0, 0.0), min_send_interval_sec=0.0)
    ch_svc = ChannelService(repo, registry, inter_item_delay_range=(0.0, 0.0))

    from xianyu_workbench.auto_reply import AutoReplyService

    im_ref: Dict[str, ChannelIMService] = {}
    ar_svc = AutoReplyService(
        repo,
        send_reply_fn=lambda owner, ch, ext_id, cid, text: im_ref["svc"].send_item_reply(
            owner, ch, ext_id, cid, text, reply_source="auto"
        ),
        sync_now_fn=lambda owner, ch: hub.sync_now(f"{ch}::{owner}"),
        ai_generator=ai_fn,
        min_reply_delay_sec=0.0,
    )
    im_svc = ChannelIMService(repo, registry, hub=hub, auto_start=True, auto_reply_service=ar_svc)
    im_ref["svc"] = im_svc
    job_runner = ChannelJobRunner(repo, ch_svc)
    app = create_app(
        cfg,
        db=db,
        service=svc,
        channel_registry=registry,
        channel_service=ch_svc,
        job_runner=job_runner,
        im_service=im_svc,
    )
    return db, cfg, repo, svc, registry, ch_svc, im_svc, ar_svc, hub, ws_holder, app


def test_auto_reply_context_sanitization_and_eligibility_guards(tmp_path):
    from xianyu_workbench.auto_reply import AutoReplyService, build_reply_context

    captured_prompts = []
    sent_calls = []

    def _fake_ai(prompt: str) -> Dict[str, Any]:
        captured_prompts.append(prompt)
        return {
            "status": "✅ 成功",
            "content": json.dumps({"reply": "在的，12盒装非偏远包邮的", "reason": "商品背景已明确规格和包邮"}, ensure_ascii=False),
            "metrics": {"model_used": "fake-flash"},
        }

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    repo.upsert_channel_account("seller_x", "xianyu", {"bound": True, "online": True, "im_state": "online", "account_id": "my_1"})

    # 上游商品含敏感平台词与内部凑单逻辑，必须严格脱敏且剔除 tutorial_text/price_logic
    db.cols["products"].insert_one({
        "platform": "pdd",
        "product_id": "p_100",
        "name": "拼多多百亿补贴XX纯牛奶250ml*12盒",
        "brand": "XX乳业",
        "category": "乳制品",
        "mall_name": "XX拼多多官方旗舰店",
        "activity_price": 25.0,
        "is_off_promotion": False,
        "specs": [{"label": "规格", "value": "250ml*12盒"}, {"label": "店铺名称", "value": "拼多多自营"}],
        "format_info": {"p_100_0": {"core_entities": [{"brand": "XX", "name": "纯牛奶", "spec": "12盒"}]}},
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 24.5,
            "card_highlight": "拼多多旗舰店直发新鲜日期",
            "tutorial_text": "先领拼多多10元券再去凑单",
            "price_logic": "淘宝百亿补贴凑单2件",
        },
    })
    now = datetime.datetime.now(datetime.timezone.utc)
    db.cols["listings_unused"] = _MemoryCollection()
    repo.upsert_listing(
        "seller_x",
        "pdd",
        "p_100",
        set_fields={"updated_at": now},
        set_on_insert={
            "listing_id": "lst_100",
            "owner": "seller_x",
            "platform": "pdd",
            "product_id": "p_100",
            "status": "ready",
            "title": "XX纯牛奶250ml*12盒全新",
            "description": "全新未拆封，日期新鲜。",
            "template_ids": ["direct_fast", "no_refund"],
            "price": 32.0,
            "images": [{"url": "https://img.example.com/1.jpg", "origin": "official"}],
            "created_at": now,
        },
    )
    repo.record_channel_publication(
        "seller_x",
        "xianyu",
        listing_id="lst_100",
        external_item_id="xy_100",
        item_url="https://www.goofish.com/item?id=xy_100",
        title="XX纯牛奶250ml*12盒全新",
        price="32.00",
    )

    def _send_fn(owner, ch, ext_id, cid, text):
        sent_calls.append((owner, ch, ext_id, cid, text))
        repo.append_channel_item_message(
            owner,
            ch,
            ext_id,
            cid,
            {
                "message_id": f"auto_srv_{len(sent_calls)}",
                "client_uuid": f"auto_uuid_{len(sent_calls)}",
                "sender": "me",
                "msg_type": "text",
                "text": text,
                "created_at": datetime.datetime.now(datetime.timezone.utc),
                "delivery_status": "sent",
                "reply_source": "auto",
            },
        )
        return {"ok": True, "delivery_status": "sent"}

    ar = AutoReplyService(repo, send_reply_fn=_send_fn, ai_generator=_fake_ai, min_reply_delay_sec=0.0)
    try:
        # 1. 验证上下文脱敏：绝不出现拼多多/淘宝/凑单教程
        ctx = build_reply_context(
            repo.get_channel_item("seller_x", "xianyu", "xy_100"),
            repo.get_listing_by_id("seller_x", "lst_100"),
            repo.get_product_one("pdd", "p_100"),
            {"messages": [{"sender": "peer", "msg_type": "text", "text": "在吗"}]},
        )
        ctx_str = json.dumps(ctx, ensure_ascii=False)
        assert "拼多多" not in ctx_str and "淘宝" not in ctx_str and "凑单" not in ctx_str
        assert "250ml*12盒" in ctx_str and "微利走量" in ctx_str and "官方旗舰店" in ctx_str

        # 2. 正常 1 小时内待回复文本 -> 成功自动回复，并写复盘日志
        msg_1h = now - datetime.timedelta(hours=1)
        repo.upsert_channel_item_conversations(
            "seller_x",
            "xianyu",
            "xy_100",
            conversations=[{
                "cid": "cid_ok",
                "peer_user_id": "buyer_1",
                "peer_nick": "买家A",
                "unread_count": 1,
                "last_message_at": msg_1h,
                "messages": [{"message_id": "m_1", "sender": "peer", "msg_type": "text", "text": "几盒装，包邮吗？", "created_at": msg_1h}],
            }],
        )
        assert ar.process_conversation("seller_x", "xianyu", "xy_100", "cid_ok") == "sent"
        assert len(sent_calls) == 1
        assert "12盒" in sent_calls[0][4]
        assert "句句有回音" in captured_prompts[0] and "拉回不顺从" in captured_prompts[0] and "极简口语像真人" in captured_prompts[0]

        # 3. 同一条对话同步回流（无 reply_source）后，_merge_conv_messages 保留 reply_source="auto"；买家再追问仍可继续自动回复
        msg_now = datetime.datetime.now(datetime.timezone.utc)
        repo.upsert_channel_item_conversations(
            "seller_x",
            "xianyu",
            "xy_100",
            conversations=[{
                "cid": "cid_ok",
                "peer_user_id": "buyer_1",
                "peer_nick": "买家A",
                "unread_count": 1,
                "last_message_at": msg_now,
                "messages": [
                    {"message_id": "m_1", "sender": "peer", "msg_type": "text", "text": "几盒装，包邮吗？", "created_at": msg_1h},
                    {"message_id": "auto_srv_1", "client_uuid": "auto_uuid_1", "sender": "me", "msg_type": "text", "text": "在的，12盒装非偏远包邮的", "created_at": msg_now},
                    {"message_id": "m_2", "sender": "peer", "msg_type": "text", "text": "全新未拆的吧？", "created_at": msg_now},
                ],
            }],
        )
        assert ar.process_conversation("seller_x", "xianyu", "xy_100", "cid_ok") == "sent"
        assert len(sent_calls) == 2

        # 4. 超过 1 天（25小时前）的消息 -> 跳过不回
        old_dt = now - datetime.timedelta(hours=25)
        repo.upsert_channel_item_conversations(
            "seller_x",
            "xianyu",
            "xy_100",
            conversations=[{
                "cid": "cid_old",
                "peer_user_id": "buyer_old",
                "peer_nick": "旧买家",
                "unread_count": 1,
                "last_message_at": old_dt,
                "messages": [{"message_id": "m_old", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at": old_dt}],
            }],
        )
        assert ar.process_conversation("seller_x", "xianyu", "xy_100", "cid_old") == "message_older_than_1d"
        assert len(sent_calls) == 2

        # 5. 会话中出现非纯文本（图片）-> 跳过并记 blocked_guard
        repo.upsert_channel_item_conversations(
            "seller_x",
            "xianyu",
            "xy_100",
            conversations=[{
                "cid": "cid_img",
                "peer_user_id": "buyer_img",
                "peer_nick": "发图买家",
                "unread_count": 1,
                "last_message_at": msg_now,
                "messages": [
                    {"message_id": "m_img1", "sender": "peer", "msg_type": "image", "text": "[图片]", "created_at": msg_1h},
                    {"message_id": "m_img2", "sender": "peer", "msg_type": "text", "text": "看看这个", "created_at": msg_now},
                ],
            }],
        )
        assert ar.process_conversation("seller_x", "xianyu", "xy_100", "cid_img") == "non_text_peer_message"
        assert len(sent_calls) == 2

        # 6. 卖家曾手动回复过的会话 -> 拦截不再自动插话
        repo.upsert_channel_item_conversations(
            "seller_x",
            "xianyu",
            "xy_100",
            conversations=[{
                "cid": "cid_human",
                "peer_user_id": "buyer_h",
                "peer_nick": "人工买家",
                "unread_count": 1,
                "last_message_at": msg_now,
                "messages": [
                    {"message_id": "m_h1", "sender": "me", "msg_type": "text", "text": "我帮你查一下", "created_at": msg_1h},
                    {"message_id": "m_h2", "sender": "peer", "msg_type": "text", "text": "好的谢谢", "created_at": msg_now},
                ],
            }],
        )
        assert ar.process_conversation("seller_x", "xianyu", "xy_100", "cid_human") == "manual_replied"
        assert len(sent_calls) == 2

        # 7. 未在工作台记录的外部商品 -> 跳过（同时保持 xy_100 仍在售）
        repo.upsert_channel_selling(
            "seller_x",
            "xianyu",
            online_items=[
                {"item_id": "xy_100", "title": "XX纯牛奶250ml*12盒全新", "price": "32.00"},
                {"item_id": "xy_external_only", "title": "个人闲置旧耳机", "price": "50.00"},
            ],
            abnormal_items=[],
            group_counts={"online": 2, "abnormal": 0, "downshelf": 0},
            synced_at=now,
        )
        repo.upsert_channel_item_conversations(
            "seller_x",
            "xianyu",
            "xy_external_only",
            conversations=[{
                "cid": "cid_ext",
                "peer_user_id": "buyer_ext",
                "peer_nick": "外部买家",
                "unread_count": 1,
                "last_message_at": msg_now,
                "messages": [{"message_id": "m_ext1", "sender": "peer", "msg_type": "text", "text": "还在吗", "created_at": msg_now}],
            }],
        )
        assert ar.process_conversation("seller_x", "xianyu", "xy_external_only", "cid_ext") == "unlinked_item"
        assert len(sent_calls) == 2

        # 8. 上游价格倒挂（涨价高于闲鱼价）或失效 -> 拦截
        db.cols["products"].update_one({"platform": "pdd", "product_id": "p_100"}, {"$set": {"deal_info.deal_price": 40.0}})
        repo.upsert_channel_item_conversations(
            "seller_x",
            "xianyu",
            "xy_100",
            conversations=[{
                "cid": "cid_loss",
                "peer_user_id": "buyer_loss",
                "peer_nick": "买家L",
                "unread_count": 1,
                "last_message_at": msg_now,
                "messages": [{"message_id": "m_loss1", "sender": "peer", "msg_type": "text", "text": "有货吗", "created_at": msg_now}],
            }],
        )
        assert ar.process_conversation("seller_x", "xianyu", "xy_100", "cid_loss") == "price_inverted"
        assert len(sent_calls) == 2

        # 9. 商品已下架 -> 跳过
        repo.mark_channel_downshelf("seller_x", "xianyu", "xy_100")
        assert ar.process_conversation("seller_x", "xianyu", "xy_100", "cid_loss") == "item_not_online"

        logs = repo.list_auto_reply_logs("seller_x", "xianyu", limit=20)
        outcomes = [x["outcome"] for x in logs]
        assert outcomes.count("sent") == 2
        assert "blocked_guard" in outcomes
    finally:
        ar.shutdown()


def test_auto_reply_presend_reverify_burst_and_human_takeover(tmp_path):
    from xianyu_workbench.auto_reply import AutoReplyService

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    repo.upsert_channel_account("seller_r", "xianyu", {"bound": True, "online": True, "im_state": "online", "account_id": "my_r"})
    now = datetime.datetime.now(datetime.timezone.utc)
    db.cols["products"].insert_one({
        "platform": "jd",
        "product_id": "jd_1",
        "name": "品牌抽纸20包",
        "activity_price": 19.9,
        "is_off_promotion": False,
    })
    repo.upsert_listing(
        "seller_r",
        "jd",
        "jd_1",
        set_fields={"updated_at": now},
        set_on_insert={
            "listing_id": "lst_r1",
            "owner": "seller_r",
            "platform": "jd",
            "product_id": "jd_1",
            "status": "ready",
            "title": "品牌抽纸20包整箱",
            "description": "整箱20包，全新未拆。",
            "template_ids": ["direct_fast"],
            "price": 25.0,
            "images": [{"url": "https://img.example.com/p.jpg", "origin": "official"}],
            "created_at": now,
        },
    )
    repo.record_channel_publication(
        "seller_r",
        "xianyu",
        listing_id="lst_r1",
        external_item_id="xy_r1",
        item_url="https://www.goofish.com/item?id=xy_r1",
        title="品牌抽纸20包整箱",
        price="25.00",
    )

    sent_calls = []
    ai_calls = {"n": 0}
    mode = {"scenario": "burst"}

    def _ai_dynamic(prompt: str) -> Dict[str, Any]:
        ai_calls["n"] += 1
        call_no = ai_calls["n"]
        if mode["scenario"] == "burst" and call_no == 1:
            # 模拟生成期间买家紧接着发来第2句
            t2 = datetime.datetime.now(datetime.timezone.utc)
            repo.upsert_channel_item_conversations(
                "seller_r",
                "xianyu",
                "xy_r1",
                conversations=[{
                    "cid": "cid_burst",
                    "peer_user_id": "b_r",
                    "peer_nick": "连发买家",
                    "unread_count": 2,
                    "last_message_at": t2,
                    "messages": [
                        {"message_id": "mr_1", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at": now},
                        {"message_id": "mr_2", "sender": "peer", "msg_type": "text", "text": "一箱几包？", "created_at": t2},
                    ],
                }],
            )
            return {"status": "✅ 成功", "content": json.dumps({"reply": "在的", "reason": "打招呼"}), "metrics": {"model_used": "m1"}}
        if mode["scenario"] == "burst" and call_no == 2:
            assert "一箱几包" in prompt
            return {"status": "✅ 成功", "content": json.dumps({"reply": "在的，整箱20包，非偏远包邮", "reason": "合并回答规格和包邮"}), "metrics": {"model_used": "m1"}}
        if mode["scenario"] == "human":
            # 模拟生成期间卖家本人在手机端抢先回复
            t_me = datetime.datetime.now(datetime.timezone.utc)
            repo.append_channel_item_message(
                "seller_r",
                "xianyu",
                "xy_r1",
                "cid_takeover",
                {
                    "message_id": "me_phone_1",
                    "sender": "me",
                    "msg_type": "text",
                    "text": "我手机回你了",
                    "created_at": t_me,
                    "delivery_status": "sent",
                },
            )
            return {"status": "✅ 成功", "content": json.dumps({"reply": "整箱20包的", "reason": "常规规格"}), "metrics": {"model_used": "m1"}}
        if mode["scenario"] == "abstain":
            return {"status": "✅ 成功", "content": json.dumps({"reply": None, "reason": "背景未说明具体保质期"}), "metrics": {"model_used": "m1"}}
        # compliance blocked test
        return {"status": "✅ 成功", "content": json.dumps({"reply": "加我vx聊", "reason": "测试拦截"}), "metrics": {"model_used": "m1"}}

    ar = AutoReplyService(
        repo,
        send_reply_fn=lambda o, c, e, cid, txt: (sent_calls.append(txt) or {"ok": True}),
        ai_generator=_ai_dynamic,
        min_reply_delay_sec=0.0,
    )
    try:
        # 1. 买家连发：作废第1版"在的"，重生成合并回复
        repo.upsert_channel_item_conversations(
            "seller_r",
            "xianyu",
            "xy_r1",
            conversations=[{
                "cid": "cid_burst",
                "peer_user_id": "b_r",
                "peer_nick": "连发买家",
                "unread_count": 1,
                "last_message_at": now,
                "messages": [{"message_id": "mr_1", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at": now}],
            }],
        )
        assert ar.process_conversation("seller_r", "xianyu", "xy_r1", "cid_burst") == "sent"
        assert sent_calls == ["在的，整箱20包，非偏远包邮"]

        # 2. 生成期间人工手机抢答 -> 中止发送
        mode["scenario"] = "human"
        repo.upsert_channel_item_conversations(
            "seller_r",
            "xianyu",
            "xy_r1",
            conversations=[{
                "cid": "cid_takeover",
                "peer_user_id": "b_t",
                "peer_nick": "抢答买家",
                "unread_count": 1,
                "last_message_at": now,
                "messages": [{"message_id": "mt_1", "sender": "peer", "msg_type": "text", "text": "几包", "created_at": now}],
            }],
        )
        assert ar.process_conversation("seller_r", "xianyu", "xy_r1", "cid_takeover") == "aborted_last_not_peer"
        assert sent_calls == ["在的，整箱20包，非偏远包邮"]

        # 3. 模型主动放弃（reply=null）-> 不发送，记 abstained，同消息不重复触发
        mode["scenario"] = "abstain"
        repo.upsert_channel_item_conversations(
            "seller_r",
            "xianyu",
            "xy_r1",
            conversations=[{
                "cid": "cid_abs",
                "peer_user_id": "b_abs",
                "peer_nick": "问日期买家",
                "unread_count": 1,
                "last_message_at": now,
                "messages": [{"message_id": "ma_1", "sender": "peer", "msg_type": "text", "text": "哪天生产的？", "created_at": now}],
            }],
        )
        assert ar.process_conversation("seller_r", "xianyu", "xy_r1", "cid_abs") == "abstained"
        assert ar.process_conversation("seller_r", "xianyu", "xy_r1", "cid_abs") == "already_handled"
        assert len(sent_calls) == 1

        # 4. 合规拦截：模型返回违禁词 -> 不发送，记 blocked_guard + generated_reply
        mode["scenario"] = "bad_compliance"
        repo.upsert_channel_item_conversations(
            "seller_r",
            "xianyu",
            "xy_r1",
            conversations=[{
                "cid": "cid_bad",
                "peer_user_id": "b_bad",
                "peer_nick": "拦截测试",
                "unread_count": 1,
                "last_message_at": now,
                "messages": [{"message_id": "mb_1", "sender": "peer", "msg_type": "text", "text": "怎么联系", "created_at": now}],
            }],
        )
        assert ar.process_conversation("seller_r", "xianyu", "xy_r1", "cid_bad") == "blocked_compliance"
        assert len(sent_calls) == 1

        logs = repo.list_auto_reply_logs("seller_r", "xianyu", limit=20)
        outcomes = [x["outcome"] for x in logs]
        assert "aborted_changed" in outcomes
        assert "abstained" in outcomes
        assert "blocked_guard" in outcomes
        assert "sent" in outcomes
    finally:
        ar.shutdown()


def test_auto_reply_e2e_ws_toggle_downtime_recovery_and_logs_api(tmp_path):
    ai_calls = []

    def _fake_ai(prompt: str) -> Dict[str, Any]:
        ai_calls.append(prompt)
        return {
            "status": "✅ 成功",
            "content": json.dumps({"reply": "在的，非偏远包邮，喜欢直接拍就行", "reason": "商品背景已标注包邮"}, ensure_ascii=False),
            "metrics": {"model_used": "fake-medium"},
        }

    db, _cfg, repo, _svc, _reg, _ch_svc, _im_svc, _ar_svc, _hub, _ws_holder, app = _seed_auto_reply_env(tmp_path, _fake_ai)
    db.cols["users"].docs.extend([
        {"uid": "u_ar_a", "phone": "15310625037"},
        {"uid": "u_ar_b", "phone": "15310625038"},
    ])
    cmd_create_user(repo, username="ar_a", password="password123", bind_phone="15310625037")
    cmd_create_user(repo, username="ar_b", password="password456", bind_phone="15310625038")

    now = datetime.datetime.now(datetime.timezone.utc)
    db.cols["products"].insert_one({
        "platform": "pdd",
        "product_id": "p_e2e",
        "name": "无线机械键盘87键",
        "activity_price": 75.0,
        "is_off_promotion": False,
    })
    repo.upsert_listing(
        "ar_a",
        "pdd",
        "p_e2e",
        set_fields={"updated_at": now},
        set_on_insert={
            "listing_id": "lst_e2e",
            "owner": "ar_a",
            "platform": "pdd",
            "product_id": "p_e2e",
            "status": "ready",
            "title": "全新无线键鼠",
            "description": "全新未拆，87键。",
            "template_ids": ["direct_fast"],
            "price": 99.0,
            "images": [{"url": "https://img.example.com/k.jpg", "origin": "official"}],
            "created_at": now,
        },
    )
    repo.record_channel_publication(
        "ar_a",
        "xianyu",
        listing_id="lst_e2e",
        external_item_id="ext_item_100",
        item_url="https://www.goofish.com/item?id=ext_item_100",
        title="全新无线键鼠",
        price="99.00",
    )
    # 模拟重启前曾关闭自动回复（或测试先关后开）
    repo.upsert_channel_account(
        "ar_a",
        "xianyu",
        {"bound": True, "online": True, "account_id": "my_uid_1", "nickname": "掌柜测试", "auto_reply_enabled": False},
    )

    with TestClient(app) as client_a, TestClient(app) as client_b:
        assert client_a.post("/api/auth/login", json={"username": "ar_a", "password": "password123"}).status_code == 200
        assert client_b.post("/api/auth/login", json={"username": "ar_b", "password": "password456"}).status_code == 200

        # 等待 WS 同步完成（1小时前消息落库），但此时自动回复关闭，不应发消息
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            it = repo.get_channel_item("ar_a", "xianyu", "ext_item_100") or {}
            if it.get("conversation_count", 0) > 0:
                break
            time.sleep(0.02)
        time.sleep(0.1)
        assert len(ai_calls) == 0

        st0 = client_a.get("/api/channels/xianyu/auto-reply").json()["data"]
        assert st0["enabled"] is False

        # 打开自动回复开关 -> 自动扫描1天内待回复历史消息并完成自动回复
        tog = client_a.patch("/api/channels/xianyu/auto-reply", json={"enabled": True})
        assert tog.status_code == 200 and tog.json()["data"]["enabled"] is True

        dl2 = time.monotonic() + 4.0
        sent_ok = False
        while time.monotonic() < dl2:
            logs_res = client_a.get("/api/channels/xianyu/auto-reply/logs?outcome=sent").json()["data"]
            if logs_res["logs"]:
                sent_ok = True
                break
            time.sleep(0.03)
        assert sent_ok is True
        assert len(ai_calls) == 1

        conv_res = client_a.get("/api/channels/xianyu/items/ext_item_100/conversations").json()["data"]
        last_msg = conv_res["conversations"][0]["messages"][-1]
        assert last_msg["sender"] == "me"
        assert last_msg["reply_source"] == "auto"
        assert "非偏远包邮" in last_msg["text"]

        # 账号隔离：B 无法看 A 的日志（只看到自己的空日志）
        b_logs = client_b.get("/api/channels/xianyu/auto-reply/logs").json()["data"]
        assert b_logs["logs"] == []


def test_per_item_auto_reply_toggle_isolation_sync_survival_and_item_logs_api(tmp_path):
    ai_calls = []

    def _fake_ai(prompt: str) -> Dict[str, Any]:
        ai_calls.append(prompt)
        return {
            "status": "✅ 成功",
            "content": json.dumps({"reply": "在的，正品全新包邮", "reason": "商品卡片明确包邮"}, ensure_ascii=False),
            "metrics": {"model_used": "fake-flash"},
        }

    db, _cfg, repo, _svc, _reg, _ch_svc, im_svc, ar_svc, _hub, _ws_holder, app = _seed_auto_reply_env(tmp_path, _fake_ai)
    db.cols["users"].docs.extend([
        {"uid": "u_pi_x", "phone": "15310625039"},
        {"uid": "u_pi_y", "phone": "15310625040"},
    ])
    cmd_create_user(repo, username="pi_x", password="password123", bind_phone="15310625039")
    cmd_create_user(repo, username="pi_y", password="password456", bind_phone="15310625040")

    now = datetime.datetime.now(datetime.timezone.utc)
    for pid, lid, ext_id, title in [
        ("p_a", "lst_a", "ext_item_100", "商品A机械键盘"),
        ("p_b", "lst_b", "ext_item_200", "商品B静音鼠标"),
    ]:
        db.cols["products"].insert_one({
            "platform": "pdd",
            "product_id": pid,
            "name": title,
            "activity_price": 40.0,
            "is_off_promotion": False,
        })
        repo.upsert_listing(
            "pi_x",
            "pdd",
            pid,
            set_fields={"updated_at": now},
            set_on_insert={
                "listing_id": lid,
                "owner": "pi_x",
                "platform": "pdd",
                "product_id": pid,
                "status": "ready",
                "title": title,
                "description": "全新未拆，全国包邮。",
                "template_ids": ["direct_fast"],
                "price": 69.0,
                "images": [{"url": "https://img.example.com/item.jpg", "origin": "official"}],
                "created_at": now,
            },
        )
        repo.record_channel_publication(
            "pi_x",
            "xianyu",
            listing_id=lid,
            external_item_id=ext_id,
            item_url=f"https://www.goofish.com/item?id={ext_id}",
            title=title,
            price="69.00",
        )

    # 模拟历史存量商品文档缺少 auto_reply_enabled 字段 -> 默认应视为 True
    repo.channel_items_col.update_one(
        {"owner": "pi_x", "channel": "xianyu", "external_item_id": "ext_item_200"},
        {"$set": {"auto_reply_enabled": None}},
    )
    assert repo.is_item_auto_reply_enabled(repo.get_channel_item("pi_x", "xianyu", "ext_item_200")) is True

    # 先以 bound=False 启动 TestClient 避免测试夹具自带 WS 自动灌入默认消息；随后再置为在线受托账号
    repo.upsert_channel_account(
        "pi_x",
        "xianyu",
        {"bound": False, "online": True, "account_id": "my_uid_1", "nickname": "掌柜测试"},
    )

    with TestClient(app) as client_x, TestClient(app) as client_y:
        repo.upsert_channel_account(
            "pi_x",
            "xianyu",
            {"bound": True, "online": True, "im_state": "online", "account_id": "my_uid_1", "nickname": "掌柜测试"},
        )
        assert client_x.post("/api/auth/login", json={"username": "pi_x", "password": "password123"}).status_code == 200
        assert client_y.post("/api/auth/login", json={"username": "pi_y", "password": "password456"}).status_code == 200

        # 仅关闭 ext_item_100，保留 ext_item_200 开启
        r_off = client_x.patch("/api/channels/xianyu/items/ext_item_100/auto-reply", json={"enabled": False})
        assert r_off.status_code == 200
        assert r_off.json()["data"]["enabled"] is False

        # 同步在售刷新不可覆盖已保存的单品开关
        repo.upsert_channel_selling(
            "pi_x",
            "xianyu",
            online_items=[
                {
                    "item_id": "ext_item_100",
                    "title": "商品A机械键盘",
                    "price": "69.00",
                    "pic_url": "",
                    "item_url": "https://www.goofish.com/item?id=ext_item_100",
                },
                {
                    "item_id": "ext_item_200",
                    "title": "商品B静音鼠标",
                    "price": "69.00",
                    "pic_url": "",
                    "item_url": "https://www.goofish.com/item?id=ext_item_200",
                },
            ],
            abnormal_items=[],
            group_counts={"在售": 2},
            synced_at=now,
        )
        selling_0 = client_x.get("/api/channels/xianyu/selling").json()["data"]
        map_0 = {it["item_id"]: it for it in selling_0["online_items"]}
        assert map_0["ext_item_100"]["auto_reply_enabled"] is False
        assert map_0["ext_item_200"]["auto_reply_enabled"] is True

        # 跨账号隔离：Y 无权开关 X 的商品
        r_cross = client_y.patch("/api/channels/xianyu/items/ext_item_100/auto-reply", json={"enabled": True})
        assert r_cross.status_code == 404

        # 写入两个商品的买家 1 天内纯文字首条消息（用 fake send 拦截真正 WS 发包）
        sent_payloads = []
        ar_svc._send_reply_fn = lambda o, ch, eid, cid, txt: (
            sent_payloads.append((eid, cid, txt)) or {"ok": True, "message_id": f"auto_{eid}"}
        )
        msg_ts = now - datetime.timedelta(minutes=5)
        for ext_id, cid, nick, text in [
            ("ext_item_100", "cid_100", "买家甲", "键盘能便宜吗包邮吗"),
            ("ext_item_200", "cid_200", "买家乙", "鼠标全新包邮吗"),
        ]:
            repo.upsert_channel_item_conversations(
                "pi_x",
                "xianyu",
                ext_id,
                conversations=[
                    {
                        "cid": cid,
                        "peer_user_id": f"peer_{ext_id}",
                        "peer_nick": nick,
                        "unread_count": 1,
                        "has_gap": False,
                        "last_message_at": msg_ts,
                        "last_message_preview": text,
                        "messages": [
                            {
                                "message_id": f"m_{ext_id}",
                                "sender": "peer",
                                "msg_type": "text",
                                "text": text,
                                "created_at": msg_ts,
                            }
                        ],
                    }
                ],
            )
            ar_svc.notify_conversations("pi_x", "xianyu", ext_id, [cid])

        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            if any(eid == "ext_item_200" for eid, _, _ in sent_payloads):
                break
            time.sleep(0.02)
        time.sleep(0.08)

        # 只有 B 被自动回复；A 保持静默且未写入任何噪声日志
        assert [x[0] for x in sent_payloads] == ["ext_item_200"]
        logs_a0 = client_x.get("/api/channels/xianyu/auto-reply/logs?external_item_id=ext_item_100").json()["data"]["logs"]
        logs_b0 = client_x.get("/api/channels/xianyu/auto-reply/logs?external_item_id=ext_item_200").json()["data"]["logs"]
        assert logs_a0 == []
        assert len(logs_b0) == 1 and logs_b0[0]["external_item_id"] == "ext_item_200" and logs_b0[0]["outcome"] == "sent"

        # 重新打开 ext_item_100 的单品开关 -> 自动扫描该品待回复历史咨询并补发
        r_on = client_x.patch("/api/channels/xianyu/items/ext_item_100/auto-reply", json={"enabled": True})
        assert r_on.status_code == 200
        assert r_on.json()["data"]["enabled"] is True
        assert r_on.json()["data"]["scanned"] == 1

        dl2 = time.monotonic() + 3.0
        while time.monotonic() < dl2:
            if any(eid == "ext_item_100" for eid, _, _ in sent_payloads):
                break
            time.sleep(0.02)
        assert sorted(x[0] for x in sent_payloads) == ["ext_item_100", "ext_item_200"]

        # 验证 /selling 与 /items 上的单品绑定 auto_reply_summary 字段结构完全对齐，以及按商品筛选日志隔离
        selling_1 = client_x.get("/api/channels/xianyu/selling").json()["data"]
        map_1 = {it["item_id"]: it for it in selling_1["online_items"]}
        sum_a = map_1["ext_item_100"]["auto_reply_summary"]
        assert map_1["ext_item_100"]["auto_reply_enabled"] is True
        assert sum_a["total_count"] == 1 and sum_a["sent_count"] == 1
        assert sum_a["last_log"]["outcome"] == "sent"
        assert sum_a["last_log"]["peer_nick"] == "买家甲"
        assert sum_a["last_log"]["last_buyer_text"] == "键盘能便宜吗包邮吗"
        assert sum_a["last_log"]["final_reply_text"] == "在的，正品全新包邮"
        assert sum_a["last_log"]["created_at"]

        items_res = client_x.get("/api/channels/xianyu/items?status=online").json()["data"]["items"]
        assert {it["item_id"]: it["auto_reply_summary"]["sent_count"] for it in items_res} == {
            "ext_item_100": 1,
            "ext_item_200": 1,
        }

        conv_a = client_x.get("/api/channels/xianyu/items/ext_item_100/conversations").json()["data"]
        assert conv_a["auto_reply_enabled"] is True
        assert conv_a["account_auto_reply_enabled"] is True

        logs_a1 = client_x.get("/api/channels/xianyu/auto-reply/logs?external_item_id=ext_item_100").json()["data"]["logs"]
        assert len(logs_a1) == 1 and logs_a1[0]["external_item_id"] == "ext_item_100"
        assert client_y.get("/api/channels/xianyu/auto-reply/logs?external_item_id=ext_item_100").json()["data"]["logs"] == []


def test_per_item_auto_reply_midflight_disable_aborts_presend(tmp_path):
    from xianyu_workbench.auto_reply import AutoReplyService

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    now = datetime.datetime.now(datetime.timezone.utc)
    db.cols["products"].insert_one({
        "platform": "taobao",
        "product_id": "p_mid",
        "name": "便携风扇",
        "activity_price": 20.0,
        "is_off_promotion": False,
    })
    repo.upsert_listing(
        "u1",
        "taobao",
        "p_mid",
        set_fields={"updated_at": now},
        set_on_insert={
            "listing_id": "lst_mid",
            "owner": "u1",
            "platform": "taobao",
            "product_id": "p_mid",
            "status": "ready",
            "title": "便携小风扇",
            "description": "静音三档调节，全新。",
            "price": 39.0,
            "images": [{"url": "https://img.example.com/f.jpg", "origin": "official"}],
            "created_at": now,
        },
    )
    repo.record_channel_publication(
        "u1",
        "xianyu",
        listing_id="lst_mid",
        external_item_id="ext_mid",
        item_url="https://www.goofish.com/item?id=ext_mid",
        title="便携小风扇",
        price="39.00",
    )
    repo.upsert_channel_account(
        "u1",
        "xianyu",
        {"bound": True, "online": True, "im_state": "online", "account_id": "acc_mid", "nickname": "掌柜mid"},
    )
    repo.upsert_channel_item_conversations(
        "u1",
        "xianyu",
        "ext_mid",
        conversations=[
            {
                "cid": "cid_mid",
                "peer_user_id": "b_mid",
                "peer_nick": "买家丙",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=2),
                "last_message_preview": "风扇有几档",
                "messages": [
                    {
                        "message_id": "m_mid_1",
                        "sender": "peer",
                        "msg_type": "text",
                        "text": "风扇有几档",
                        "created_at": now - datetime.timedelta(minutes=2),
                    }
                ],
            }
        ],
    )

    sent = []

    def _ai_while_user_toggles_off(_prompt: str) -> Dict[str, Any]:
        # 模拟生成期间用户在商品卡片上关掉该商品的自动回复开关
        repo.set_channel_item_auto_reply("u1", "xianyu", "ext_mid", False)
        return {
            "status": "✅ 成功",
            "content": json.dumps({"reply": "支持三档风速调节", "reason": "文案写明三档"}, ensure_ascii=False),
            "metrics": {"model_used": "fake"},
        }

    ar = AutoReplyService(
        repo,
        send_reply_fn=lambda *a: sent.append(a) or {"ok": True},
        ai_generator=_ai_while_user_toggles_off,
        min_reply_delay_sec=0.0,
    )
    try:
        res = ar.process_conversation("u1", "xianyu", "ext_mid", "cid_mid")
        assert res == "aborted_item_auto_reply_disabled"
        assert sent == []
        logs = repo.list_auto_reply_logs("u1", "xianyu", external_item_id="ext_mid")
        assert len(logs) == 1 and logs[0]["outcome"] == "aborted_changed"
    finally:
        ar.shutdown()


def test_auto_reply_ai_retries_recovery_exhaustion_and_abort(tmp_path):
    from xianyu_workbench.auto_reply import AutoReplyService

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    now = datetime.datetime.now(datetime.timezone.utc)
    db.cols["products"].insert_one({
        "platform": "pdd",
        "product_id": "p_retry",
        "name": "便携保温杯",
        "activity_price": 25.0,
        "is_off_promotion": False,
    })
    repo.upsert_listing(
        "u_retry",
        "pdd",
        "p_retry",
        set_fields={"updated_at": now},
        set_on_insert={
            "listing_id": "lst_retry",
            "owner": "u_retry",
            "platform": "pdd",
            "product_id": "p_retry",
            "status": "ready",
            "title": "便携保温杯500ml",
            "description": "316不锈钢内胆，非偏远包邮。",
            "price": 49.0,
            "images": [{"url": "https://img.example.com/cup.jpg", "origin": "official"}],
            "created_at": now,
        },
    )
    repo.record_channel_publication(
        "u_retry",
        "xianyu",
        listing_id="lst_retry",
        external_item_id="ext_retry",
        item_url="https://www.goofish.com/item?id=ext_retry",
        title="便携保温杯500ml",
        price="49.00",
    )
    repo.upsert_channel_account(
        "u_retry",
        "xianyu",
        {"bound": True, "online": True, "im_state": "online", "account_id": "acc_r", "nickname": "掌柜R"},
    )

    scenario = {"mode": "succeed_on_4th"}
    ai_calls = []
    sent = []

    def _flaky_ai(prompt: str) -> Dict[str, Any]:
        ai_calls.append(prompt)
        n = len(ai_calls)
        if scenario["mode"] == "succeed_on_4th":
            if n == 1:
                raise RuntimeError("gateway 502")
            if n == 2:
                return {"status": "❌ 失败", "content": "", "metrics": {"model_used": "m1"}}
            if n == 3:
                return {"status": "✅ 成功", "content": "not-json-output", "metrics": {"model_used": "m2"}}
            return {
                "status": "✅ 成功",
                "content": json.dumps({"reply": "316不锈钢内胆，非偏远包邮的", "reason": "商品文案写明材质与包邮"}, ensure_ascii=False),
                "metrics": {"model_used": "m3"},
            }
        if scenario["mode"] == "always_fail":
            if n % 2 == 1:
                raise TimeoutError("upstream timeout")
            return {"status": "❌ 失败", "content": "", "metrics": {"model_used": "m_fail"}}
        if scenario["mode"] == "manual_during_retry":
            repo.append_channel_item_message(
                "u_retry",
                "xianyu",
                "ext_retry",
                "cid_r3",
                {
                    "message_id": "me_manual_retry",
                    "sender": "me",
                    "msg_type": "text",
                    "text": "我这边发你实拍",
                    "created_at": datetime.datetime.now(datetime.timezone.utc),
                    "delivery_status": "sent",
                },
            )
            raise RuntimeError("transient error")
        # new_msg_during_retry
        if n == 1:
            t_new = datetime.datetime.now(datetime.timezone.utc)
            repo.upsert_channel_item_conversations(
                "u_retry",
                "xianyu",
                "ext_retry",
                conversations=[{
                    "cid": "cid_r4",
                    "peer_user_id": "b4",
                    "peer_nick": "追问买家",
                    "unread_count": 2,
                    "has_gap": False,
                    "last_message_at": t_new,
                    "last_message_preview": "能刻字吗",
                    "messages": [
                        {"message_id": "mr4_1", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at": now - datetime.timedelta(minutes=2)},
                        {"message_id": "mr4_2", "sender": "peer", "msg_type": "text", "text": "能刻字吗", "created_at": t_new},
                    ],
                }],
            )
            return {"status": "❌ 失败", "content": "", "metrics": {"model_used": "m1"}}
        assert "能刻字吗" in prompt
        return {
            "status": "✅ 成功",
            "content": json.dumps({"reply": None, "reason": "商品背景未提及刻字服务"}, ensure_ascii=False),
            "metrics": {"model_used": "m2"},
        }

    ar = AutoReplyService(
        repo,
        send_reply_fn=lambda o, c, e, cid, txt: (sent.append((cid, txt)) or {"ok": True}),
        ai_generator=_flaky_ai,
        min_reply_delay_sec=0.0,
        ai_retry_delay_sec=0.0,
    )
    assert ar.max_ai_retries == 3
    try:
        # 1. 第1次抛异常、第2次返回失败、第3次返回非法JSON、第4次(第3次重试机会)成功恢复发送
        repo.upsert_channel_item_conversations(
            "u_retry",
            "xianyu",
            "ext_retry",
            conversations=[{
                "cid": "cid_r1",
                "peer_user_id": "b1",
                "peer_nick": "耐心买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "last_message_preview": "什么材质包邮吗",
                "messages": [{"message_id": "mr1", "sender": "peer", "msg_type": "text", "text": "什么材质包邮吗", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        assert ar.process_conversation("u_retry", "xianyu", "ext_retry", "cid_r1") == "sent"
        assert len(ai_calls) == 4
        assert sent == [("cid_r1", "316不锈钢内胆，非偏远包邮的")]
        logs_1 = repo.list_auto_reply_logs("u_retry", "xianyu", external_item_id="ext_retry")
        assert logs_1[0]["outcome"] == "sent" and logs_1[0]["ai_attempts"] == 4

        # 2. 连续失败耗尽本轮 3 次立即重试机会（关闭跨轮延迟重试）-> 记 ai_failed 且不混淆为 abstained
        ai_calls.clear()
        scenario["mode"] = "always_fail"
        ar.max_deferred_retries = 0
        repo.upsert_channel_item_conversations(
            "u_retry",
            "xianyu",
            "ext_retry",
            conversations=[{
                "cid": "cid_r2",
                "peer_user_id": "b2",
                "peer_nick": "连续失败买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "last_message_preview": "有优惠吗",
                "messages": [{"message_id": "mr2", "sender": "peer", "msg_type": "text", "text": "有优惠吗", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        assert ar.process_conversation("u_retry", "xianyu", "ext_retry", "cid_r2") == "ai_failed"
        assert len(ai_calls) == 4
        assert ar.process_conversation("u_retry", "xianyu", "ext_retry", "cid_r2") == "already_handled"
        logs_2 = repo.list_auto_reply_logs("u_retry", "xianyu", external_item_id="ext_retry")
        assert logs_2[0]["outcome"] == "ai_failed"
        assert logs_2[0]["ai_attempts"] == 4
        assert "重试 3 次" in logs_2[0]["outcome_reason"]
        ar.max_deferred_retries = 3

        # 3. 首次调用失败期间卖家本人已人工回复 -> 立即中止重试，不浪费后续 3 次 AI 调用
        ai_calls.clear()
        scenario["mode"] = "manual_during_retry"
        repo.upsert_channel_item_conversations(
            "u_retry",
            "xianyu",
            "ext_retry",
            conversations=[{
                "cid": "cid_r3",
                "peer_user_id": "b3",
                "peer_nick": "人工接管买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "last_message_preview": "发实拍看看",
                "messages": [{"message_id": "mr3", "sender": "peer", "msg_type": "text", "text": "发实拍看看", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        assert ar.process_conversation("u_retry", "xianyu", "ext_retry", "cid_r3") == "last_not_peer"
        assert len(ai_calls) == 1

        # 4. 首次调用失败期间买家发来新追问 -> 放弃旧重试，切到最新追问重新决策
        ai_calls.clear()
        scenario["mode"] = "new_msg_during_retry"
        repo.upsert_channel_item_conversations(
            "u_retry",
            "xianyu",
            "ext_retry",
            conversations=[{
                "cid": "cid_r4",
                "peer_user_id": "b4",
                "peer_nick": "追问买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=2),
                "last_message_preview": "在吗",
                "messages": [{"message_id": "mr4_1", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at": now - datetime.timedelta(minutes=2)}],
            }],
        )
        assert ar.process_conversation("u_retry", "xianyu", "ext_retry", "cid_r4") == "abstained"
        assert len(ai_calls) == 2
        assert len(sent) == 1
    finally:
        ar.shutdown()


def test_auto_reply_deferred_5min_retries_and_business_abstain_separation(tmp_path):
    state = {"mode": "outage"}
    round_calls = []

    def _ai_router(prompt: str) -> Dict[str, Any]:
        round_calls.append(prompt)
        if state["mode"] == "abstain":
            return {
                "status": "✅ 成功",
                "content": json.dumps({"reply": None, "reason": "商品未标注具体生产日期"}, ensure_ascii=False),
                "metrics": {"model_used": "m_biz"},
            }
        if state["mode"] == "outage":
            return {"status": "❌ 失败", "content": "", "metrics": {"model_used": "m_down"}}
        if state["mode"] == "recover_on_round_3":
            # max_ai_retries=0 下每次延迟调度调用 1 次：第 1 次(初始)失败，第 2 次(重试1)失败，第 3 次(重试2)恢复
            if len(round_calls) < 3:
                return {"status": "❌ 失败", "content": "", "metrics": {"model_used": "m_down"}}
            return {
                "status": "✅ 成功",
                "content": json.dumps({"reply": "在的，全新原装非偏远包邮", "reason": "恢复后正常回答"}, ensure_ascii=False),
                "metrics": {"model_used": "m_ok"},
            }
        return {
            "status": "✅ 成功",
            "content": json.dumps({"reply": "在的，全新未拆包邮", "reason": "背景信息充分"}, ensure_ascii=False),
            "metrics": {"model_used": "m_ok"},
        }

    db, _cfg, repo, _svc, _reg, _ch_svc, _im_svc, ar_default, _hub, _ws_holder, app = _seed_auto_reply_env(
        tmp_path, _ai_router
    )
    # 校验生产默认延迟重试配置：5 分钟（300秒），最多延迟重试 3 次
    assert ar_default.deferred_retry_delay_sec == 300.0
    assert ar_default.max_deferred_retries == 3

    db.cols["users"].docs.append({"uid": "u_sep", "phone": "15310625041"})
    cmd_create_user(repo, username="sep_u", password="password123", bind_phone="15310625041")
    now = datetime.datetime.now(datetime.timezone.utc)
    db.cols["products"].insert_one({
        "platform": "pdd",
        "product_id": "p_sep",
        "name": "蓝牙降噪耳机",
        "activity_price": 80.0,
        "is_off_promotion": False,
    })
    repo.upsert_listing(
        "sep_u",
        "pdd",
        "p_sep",
        set_fields={"updated_at": now},
        set_on_insert={
            "listing_id": "lst_sep",
            "owner": "sep_u",
            "platform": "pdd",
            "product_id": "p_sep",
            "status": "ready",
            "title": "蓝牙降噪耳机全新",
            "description": "全新未拆封，全国非偏远包邮。",
            "price": 129.0,
            "images": [{"url": "https://img.example.com/ear.jpg", "origin": "official"}],
            "created_at": now,
        },
    )
    repo.record_channel_publication(
        "sep_u",
        "xianyu",
        listing_id="lst_sep",
        external_item_id="ext_sep",
        item_url="https://www.goofish.com/item?id=ext_sep",
        title="蓝牙降噪耳机全新",
        price="129.00",
    )
    repo.upsert_channel_account(
        "sep_u",
        "xianyu",
        {"bound": False, "online": True, "account_id": "my_uid_1", "nickname": "掌柜测试"},
    )

    from xianyu_workbench.auto_reply import AutoReplyService

    sent_msgs = []
    # A. 测试默认 5 分钟冷却持久化、同步存活、3 次重试耗尽转人工、业务放弃完全分离、新消息打破冷却
    ar_sync = AutoReplyService(
        repo,
        send_reply_fn=lambda o, c, e, cid, txt: (sent_msgs.append((cid, txt)) or {"ok": True}),
        ai_generator=_ai_router,
        min_reply_delay_sec=0.0,
        max_ai_retries=0,  # 每次调用代表 1 轮，聚焦验证 5 分钟跨轮延迟重试逻辑
        ai_retry_delay_sec=0.0,
    )
    try:
        repo.upsert_channel_account(
            "sep_u",
            "xianyu",
            {"bound": True, "online": True, "im_state": "online", "account_id": "my_uid_1", "nickname": "掌柜测试"},
        )

        # 1) 业务主动放弃（reply=null）-> outcome=abstained，立即永久标记已处理，绝不排 5 分钟重试
        state["mode"] = "abstain"
        repo.upsert_channel_item_conversations(
            "sep_u",
            "xianyu",
            "ext_sep",
            conversations=[{
                "cid": "cid_biz",
                "peer_user_id": "bp1",
                "peer_nick": "问日期买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "messages": [{"message_id": "m_biz_1", "sender": "peer", "msg_type": "text", "text": "几月生产的", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        assert ar_sync.process_conversation("sep_u", "xianyu", "ext_sep", "cid_biz") == "abstained"
        assert ar_sync.process_conversation("sep_u", "xianyu", "ext_sep", "cid_biz") == "already_handled"
        item_doc = repo.get_channel_item("sep_u", "xianyu", "ext_sep")
        c_biz = next(c for c in item_doc["conversations"] if c["cid"] == "cid_biz")
        assert c_biz["auto_handled_msg_id"] == "m_biz_1"
        assert c_biz.get("ai_retry_after") is None

        # 2) 模型技术故障（初始失败 + 最多 3 次 5 分钟后重试 = 共 4 轮）
        round_calls.clear()
        state["mode"] = "outage"
        repo.upsert_channel_item_conversations(
            "sep_u",
            "xianyu",
            "ext_sep",
            conversations=[{
                "cid": "cid_tech",
                "peer_user_id": "bp2",
                "peer_nick": "故障重试买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "messages": [{"message_id": "m_tech_1", "sender": "peer", "msg_type": "text", "text": "全新包邮吗", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        # 初始轮失败 -> 排第 1/3 次 5 分钟后重试，不可标 auto_handled_msg_id
        assert ar_sync.process_conversation("sep_u", "xianyu", "ext_sep", "cid_tech") == "ai_failed_retry_scheduled"
        assert len(round_calls) == 1
        assert ar_sync.process_conversation("sep_u", "xianyu", "ext_sep", "cid_tech") == "ai_retry_cooldown"
        assert len(round_calls) == 1  # 5 分钟冷却期内绝不提前重调 AI

        # 验证会商同步刷新保留 ai_fail_* 与 ai_retry_after，且约 300s 后重试
        repo.upsert_channel_item_conversations(
            "sep_u",
            "xianyu",
            "ext_sep",
            conversations=[{
                "cid": "cid_tech",
                "peer_user_id": "bp2",
                "peer_nick": "故障重试买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "messages": [{"message_id": "m_tech_1", "sender": "peer", "msg_type": "text", "text": "全新包邮吗", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        c_tech = next(c for c in repo.get_channel_item("sep_u", "xianyu", "ext_sep")["conversations"] if c["cid"] == "cid_tech")
        assert c_tech["auto_handled_msg_id"] == ""
        assert c_tech["ai_fail_msg_id"] == "m_tech_1" and c_tech["ai_fail_count"] == 1
        retry_delta = (c_tech["ai_retry_after"] - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        assert 280.0 <= retry_delta <= 305.0

        # 模拟冷却到期执行第 1、2、3 次延迟重试并连续失败
        for expected_round in (2, 3, 4):
            doc = repo.get_channel_item("sep_u", "xianyu", "ext_sep")
            for c in doc["conversations"]:
                if c["cid"] == "cid_tech":
                    c["ai_retry_after"] = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
            repo._upsert_channel_item("sep_u", "xianyu", "ext_sep", set_fields={"conversations": doc["conversations"]})
            res = ar_sync.process_conversation("sep_u", "xianyu", "ext_sep", "cid_tech")
            expected_status = "ai_failed_retry_scheduled" if expected_round <= 3 else "ai_failed"
            assert res == expected_status

        assert len(round_calls) == 4  # 1 初始轮 + 3 次 5 分钟重试
        assert ar_sync.process_conversation("sep_u", "xianyu", "ext_sep", "cid_tech") == "already_handled"

        # 3) 冷却期收到买家新追问 -> 立即无视旧冷却、使用最新消息恢复正常回复
        repo.upsert_channel_item_conversations(
            "sep_u",
            "xianyu",
            "ext_sep",
            conversations=[{
                "cid": "cid_new",
                "peer_user_id": "bp3",
                "peer_nick": "追问破冷却买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "messages": [{"message_id": "m_new_1", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        assert ar_sync.process_conversation("sep_u", "xianyu", "ext_sep", "cid_new") == "ai_failed_retry_scheduled"
        state["mode"] = "ok"
        t_new = datetime.datetime.now(datetime.timezone.utc)
        repo.upsert_channel_item_conversations(
            "sep_u",
            "xianyu",
            "ext_sep",
            conversations=[{
                "cid": "cid_new",
                "peer_user_id": "bp3",
                "peer_nick": "追问破冷却买家",
                "unread_count": 2,
                "has_gap": False,
                "last_message_at": t_new,
                "messages": [
                    {"message_id": "m_new_1", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at": now - datetime.timedelta(minutes=1)},
                    {"message_id": "m_new_2", "sender": "peer", "msg_type": "text", "text": "耳机包邮吗", "created_at": t_new},
                ],
            }],
        )
        assert ar_sync.process_conversation("sep_u", "xianyu", "ext_sep", "cid_new") == "sent"
        assert sent_msgs == [("cid_new", "在的，全新未拆包邮")]
    finally:
        ar_sync.shutdown()

    # B. 测试真实后台 Timer 自动唤醒并完成延迟重试恢复（用 0.05s 模拟 5 分钟定时器）
    round_calls.clear()
    state["mode"] = "recover_on_round_3"
    ar_timer = AutoReplyService(
        repo,
        send_reply_fn=lambda o, c, e, cid, txt: (sent_msgs.append((cid, txt)) or {"ok": True}),
        ai_generator=_ai_router,
        min_reply_delay_sec=0.0,
        max_ai_retries=0,
        ai_retry_delay_sec=0.0,
        max_deferred_retries=3,
        deferred_retry_delay_sec=0.05,
    )
    try:
        repo.upsert_channel_item_conversations(
            "sep_u",
            "xianyu",
            "ext_sep",
            conversations=[{
                "cid": "cid_timer",
                "peer_user_id": "bp4",
                "peer_nick": "定时恢复买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "messages": [{"message_id": "m_tm_1", "sender": "peer", "msg_type": "text", "text": "全新原装吗", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        ar_timer.notify_conversations("sep_u", "xianyu", "ext_sep", ["cid_timer"])
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            if any(cid == "cid_timer" for cid, _ in sent_msgs):
                break
            time.sleep(0.02)
        assert ("cid_timer", "在的，全新原装非偏远包邮") in sent_msgs
        assert len(round_calls) == 3  # 初始失败 -> Timer重试1失败 -> Timer重试2恢复成功
        c_tm = next(c for c in repo.get_channel_item("sep_u", "xianyu", "ext_sep")["conversations"] if c["cid"] == "cid_timer")
        assert c_tm["auto_handled_msg_id"] == "m_tm_1"
        assert int(c_tm.get("ai_fail_count") or 0) == 0 and c_tm.get("ai_retry_after") is None
    finally:
        ar_timer.shutdown()

    # C. 验证日志查询 API 与 /selling 摘要已将 ai_failed 与 abstained 彻底分离
    repo.upsert_channel_account(
        "sep_u",
        "xianyu",
        {"bound": False, "online": True, "account_id": "my_uid_1", "nickname": "掌柜测试"},
    )
    with TestClient(app) as client_sep:
        assert client_sep.post("/api/auth/login", json={"username": "sep_u", "password": "password123"}).status_code == 200
        logs_abs = client_sep.get("/api/channels/xianyu/auto-reply/logs?outcome=abstained&external_item_id=ext_sep").json()["data"]["logs"]
        logs_fail = client_sep.get("/api/channels/xianyu/auto-reply/logs?outcome=ai_failed&external_item_id=ext_sep").json()["data"]["logs"]
        assert len(logs_abs) == 1 and logs_abs[0]["cid"] == "cid_biz"
        assert len(logs_fail) >= 4
        assert all(x["outcome"] == "ai_failed" for x in logs_fail)

        selling = client_sep.get("/api/channels/xianyu/selling").json()["data"]
        sep_item = next(x for x in selling["online_items"] if x["item_id"] == "ext_sep")
        assert sep_item["auto_reply_summary"]["abstained_count"] == 1
        assert sep_item["auto_reply_summary"]["ai_failed_count"] >= 4
        assert sep_item["auto_reply_summary"]["sent_count"] == 2


def test_auto_reply_real_trade_headinfo_order_truth_and_refund_guard(tmp_path):
    from unittest.mock import patch
    from xianyu_workbench.auto_reply import AutoReplyService, build_reply_context
    from xianyu_workbench.client.im_ws import fetch_im_trade_headinfo, parse_trade_headinfo

    # 1. 验证 parse_trade_headinfo 对闲鱼真实返回的各类状态精确归类
    no_order_info = parse_trade_headinfo({
        "commonData": {"itemId": 1101842015798, "supportPCTrade": True},
        "middle": {"data": {"price": "11.00", "tips": "四川·成都"}},
    })
    assert no_order_info["verified"] is True and no_order_info["has_order"] is False
    assert no_order_info["trade_state"] == "no_order" and no_order_info["status_name"] == "未下单"

    unpaid_info = parse_trade_headinfo({
        "commonData": {
            "itemId": "1101842015798",
            "orderId": "3316609454076010001",
            "utArgs": {"orderStatus": "1", "orderStatusName": "等待买家付款"},
        },
        "middle": {"data": {"tips": "等待付款"}},
        "right": {"data": {"btnList": [{"name": "修改价格", "tradeAction": "MODIFY_PRICE"}]}},
    })
    assert unpaid_info["verified"] is True and unpaid_info["has_order"] is True
    assert unpaid_info["trade_state"] == "unpaid" and unpaid_info["is_paid"] is False

    paid_ship_info = parse_trade_headinfo({
        "commonData": {
            "itemId": "1101842015798",
            "orderId": "3316609454076010002",
            "utArgs": {"orderStatus": "2", "orderStatusName": "等待卖家发货"},
        },
        "middle": {"data": {"tips": "买家已付款"}},
        "right": {"data": {"btnList": [{"name": "去发货", "tradeAction": "DELIVER"}]}},
    })
    assert paid_ship_info["trade_state"] == "paid_to_ship" and paid_ship_info["is_paid"] is True
    assert paid_ship_info["is_shipped"] is False and paid_ship_info["is_refunding"] is False

    refund_info = parse_trade_headinfo({
        "commonData": {
            "itemId": "1101842015798",
            "orderId": "3316609454076010003",
            "utArgs": {"orderStatus": "6", "orderStatusName": "退款中"},
        },
        "middle": {"data": {"tips": "买家申请退款"}},
        "right": {"data": {"btnList": [{"name": "处理退款", "tradeAction": "VIEW_REFUND"}]}},
    })
    assert refund_info["trade_state"] == "refunding" and refund_info["is_refunding"] is True

    # 2. 验证 fetch_im_trade_headinfo 纯 HTTP 签名、token 自动刷新及返回规范化
    calls_http = []

    class _FakeResp:
        def __init__(self, body, ck=None):
            self._body = body
            self.cookies = ck or {}

        def json(self):
            return self._body

    def _fake_requests_get(url, params=None, cookies=None, headers=None, timeout=8.0):
        calls_http.append({"params": dict(params or {}), "cookies": dict(cookies or {})})
        if len(calls_http) == 1:
            return _FakeResp(
                {"ret": ["FAIL_SYS_TOKEN_EXPIRED::令牌过期"], "data": {}},
                ck={"_m_h5_tk": "fresh999_1799999999999", "_m_h5_tk_enc": "enc999"},
            )
        return _FakeResp({
            "ret": ["SUCCESS::调用成功"],
            "data": {"commonData": {"itemId": 1101842015798}, "middle": {"data": {"tips": "四川·成都"}}},
        })

    with patch("xianyu_workbench.client.im_ws.requests.get", side_effect=_fake_requests_get):
        http_res = fetch_im_trade_headinfo(
            "1101842015798",
            "69790228630@goofish",
            cookies={"_m_h5_tk": "oldtok_1700000000000", "cookie2": "c2"},
        )
    assert http_res["ok"] is True and len(calls_http) == 2
    assert http_res["trade_info"]["trade_state"] == "no_order"
    assert http_res["updated_cookies"]["_m_h5_tk"] == "fresh999_1799999999999"

    # 3. 验证全链路：XianyuIMHub.query_trade_headinfo -> im_svc -> repo 落库存活 & /conversations 返回 -> AutoReplyService 强校验
    trade_scenario = {"state": "no_order"}

    def _mock_headinfo(item_id: str, cid: str, **_kw) -> Dict[str, Any]:
        if trade_scenario["state"] == "no_order":
            info = dict(no_order_info)
        elif trade_scenario["state"] == "paid_to_ship":
            info = dict(paid_ship_info)
        elif trade_scenario["state"] == "refunding":
            info = dict(refund_info)
        else:
            return {"ok": False, "auth_expired": False, "error_code": "ERR", "message": "down"}
        return {"ok": True, "trade_info": info}

    ai_seen_order_ctx = []
    sent_texts = []

    def _ai_inspect(prompt: str) -> Dict[str, Any]:
        marker = "<reply_context>\n"
        payload = json.loads(prompt.split(marker, 1)[1].rsplit("\n</reply_context>", 1)[0])
        ai_seen_order_ctx.append(payload["order_status"])
        if payload["order_status"].get("verified") and not payload["order_status"].get("has_order"):
            return {"status": "✅ 成功", "content": json.dumps({"reply": "系统看着还没下单呢 拍下再发", "reason": "后台核实未下单"}, ensure_ascii=False), "metrics": {"model_used": "m1"}}
        if payload["order_status"].get("trade_state") == "paid_to_ship":
            # 在首次从 no_order 切换时模拟生成期间买家刚好付款，测试发送前二次核验重跑！
            return {"status": "✅ 成功", "content": json.dumps({"reply": "看到了 这边按规则安排发出", "reason": "核实已付款待发货"}, ensure_ascii=False), "metrics": {"model_used": "m1"}}
        return {"status": "✅ 成功", "content": json.dumps({"reply": None, "reason": "订单核验不可用"}, ensure_ascii=False), "metrics": {"model_used": "m1"}}

    db, cfg, repo, _svc, registry, _ch_svc, _im_old, _ar_old, _hub_old, _ws_holder, _app_old = _seed_auto_reply_env(
        tmp_path, _ai_inspect
    )
    _ar_old.shutdown()
    _hub_old.shutdown()

    async def _connect_tr(_headers):
        return _FakeLwpWebSocket(my_uid="my_uid_1", send_mode="ok")

    hub2 = XianyuIMHub(
        mint_fn=lambda _d: {
            "ok": True,
            "user_id": "my_uid_1",
            "nickname": "掌柜T",
            "access_token": "tok_t",
            "device_id": "dev_t",
            "app_key": "444e9908a51d1cb236a27862abc769c9",
            "cookies": {"_m_h5_tk": "t_1"},
        },
        ws_connect_fn=_connect_tr,
        headinfo_fn=_mock_headinfo,
        send_delay_range=(0.0, 0.0),
        min_send_interval_sec=0.0,
    )
    im2 = ChannelIMService(repo, registry, hub=hub2, auto_start=False)
    ar2 = AutoReplyService(
        repo,
        send_reply_fn=lambda o, c, e, cid, txt: (sent_texts.append((cid, txt)) or {"ok": True}),
        fetch_trade_info_fn=im2.query_conversation_trade_info,
        ai_generator=_ai_inspect,
        min_reply_delay_sec=0.0,
        ai_retry_delay_sec=0.0,
    )
    db.cols["users"].docs.append({"uid": "u_tr", "phone": "15310625042"})
    cmd_create_user(repo, username="tr_u", password="password123", bind_phone="15310625042")
    now = datetime.datetime.now(datetime.timezone.utc)
    db.cols["products"].insert_one({
        "platform": "pdd",
        "product_id": "p_tr",
        "name": "脆升升薯条",
        "activity_price": 6.0,
        "is_off_promotion": False,
    })
    repo.upsert_listing(
        "tr_u",
        "pdd",
        "p_tr",
        set_fields={"updated_at": now},
        set_on_insert={
            "listing_id": "lst_tr",
            "owner": "tr_u",
            "platform": "pdd",
            "product_id": "p_tr",
            "status": "ready",
            "title": "脆升升薯条20g*15袋",
            "description": "全新未拆，非偏远包邮。",
            "price": 11.0,
            "images": [{"url": "https://img.example.com/s.jpg", "origin": "official"}],
            "created_at": now,
        },
    )
    repo.record_channel_publication(
        "tr_u",
        "xianyu",
        listing_id="lst_tr",
        external_item_id="1101842015798",
        item_url="https://www.goofish.com/item?id=1101842015798",
        title="脆升升薯条20g*15袋",
        price="11.00",
    )
    repo.upsert_channel_account(
        "tr_u",
        "xianyu",
        {"bound": True, "online": True, "im_state": "online", "account_id": "my_uid_1", "nickname": "掌柜T"},
    )
    im2.ensure_account_monitoring("tr_u", "xianyu")
    dl = time.monotonic() + 3.0
    while time.monotonic() < dl:
        if hub2.get_status("xianyu::tr_u").get("im_state") == "online":
            break
        time.sleep(0.02)

    try:
        # 场景A：买家假称“我已经拍了，请你发货”，后台实时核验为未下单 -> 绝不附和发货，准确拆穿未下单，并写入会话 trade_info
        repo.upsert_channel_item_conversations(
            "tr_u",
            "xianyu",
            "1101842015798",
            conversations=[{
                "cid": "69790228630@goofish",
                "peer_user_id": "buyer_fake",
                "peer_nick": "假拍买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "messages": [{"message_id": "mf_1", "sender": "peer", "msg_type": "text", "text": "我已经拍了，请你发货。", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        assert ar2.process_conversation("tr_u", "xianyu", "1101842015798", "69790228630@goofish") == "sent"
        assert ai_seen_order_ctx[-1]["verified"] is True and ai_seen_order_ctx[-1]["has_order"] is False
        assert sent_texts[-1] == ("69790228630@goofish", "系统看着还没下单呢 拍下再发")

        # 会话增量合并后 trade_info 依然保留
        repo.upsert_channel_item_conversations(
            "tr_u",
            "xianyu",
            "1101842015798",
            conversations=[{
                "cid": "69790228630@goofish",
                "peer_user_id": "buyer_fake",
                "peer_nick": "假拍买家",
                "unread_count": 0,
                "last_message_at": now,
                "messages": [{"message_id": "mf_1", "sender": "peer", "msg_type": "text", "text": "我已经拍了，请你发货。", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        conv_data = im2.get_item_conversations("tr_u", "xianyu", "1101842015798")
        assert conv_data["conversations"][0]["trade_info"]["trade_state"] == "no_order"

        # 场景B：实时处于退款中 -> 直接拦截并转人工，绝不调用 AI
        trade_scenario["state"] = "refunding"
        prev_ai_cnt = len(ai_seen_order_ctx)
        repo.upsert_channel_item_conversations(
            "tr_u",
            "xianyu",
            "1101842015798",
            conversations=[{
                "cid": "69790228631@goofish",
                "peer_user_id": "buyer_ref",
                "peer_nick": "退款买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "messages": [{"message_id": "mr_ref1", "sender": "peer", "msg_type": "text", "text": "同意一下退款", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        assert ar2.process_conversation("tr_u", "xianyu", "1101842015798", "69790228631@goofish") == "refund_in_progress"
        assert len(ai_seen_order_ctx) == prev_ai_cnt

        # 场景C：生成期间订单状态从“未下单”变为“已付款待发货” -> 发前二次核验拦截旧回复并按新状态重新生成
        flip_calls = [0]

        def _ai_midflight_paid(prompt: str) -> Dict[str, Any]:
            flip_calls[0] += 1
            if flip_calls[0] == 1:
                # 首次 AI 生成时买家正好付款了！
                trade_scenario["state"] = "paid_to_ship"
                return {"status": "✅ 成功", "content": json.dumps({"reply": "系统看着还没下单呢 拍下再发", "reason": "生成前未下单"}, ensure_ascii=False), "metrics": {"model_used": "m1"}}
            return _ai_inspect(prompt)

        trade_scenario["state"] = "no_order"
        ar2._ai_generator = _ai_midflight_paid
        repo.upsert_channel_item_conversations(
            "tr_u",
            "xianyu",
            "1101842015798",
            conversations=[{
                "cid": "69790228632@goofish",
                "peer_user_id": "buyer_flip",
                "peer_nick": "卡点付款买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now - datetime.timedelta(minutes=1),
                "messages": [{"message_id": "mf_flip", "sender": "peer", "msg_type": "text", "text": "我拍了啥时候发", "created_at": now - datetime.timedelta(minutes=1)}],
            }],
        )
        assert ar2.process_conversation("tr_u", "xianyu", "1101842015798", "69790228632@goofish") == "sent"
        assert sent_texts[-1] == ("69790228632@goofish", "看到了 这边按规则安排发出")
    finally:
        ar2.shutdown()
        im2.shutdown()


def test_auto_republish_on_sold_guards_upstream_and_im_payment(tmp_path):
    """验证售罄自动补架：默认关闭、防历史误触发、实时官方验价防倒挂/失效、防死循环与 IM 实付即时触发。"""
    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    repo.create_user("rep_u", hash_password("123456"), bound_shop_uid="shop_rep")

    for prod_doc in (
        {
            "platform": "pdd",
            "product_id": "p_rep_1",
            "goods_sign": "gs_rep_1",
            "name": "高性价比抽纸箱装",
            "price": 19.90,
            "activity_price": 11.50,
            "is_off_promotion": False,
        },
        {
            "platform": "jd",
            "product_id": "j_rep_2",
            "goods_sign": "gs_rep_2",
            "name": "便携风扇",
            "price": 39.90,
            "activity_price": 22.00,
            "is_off_promotion": False,
        },
    ):
        db.cols["products"].insert_one(prod_doc)
    now = datetime.datetime.now(datetime.timezone.utc)
    for lid, plat, pid, title, price in (
        ("xyl_rep_1", "pdd", "p_rep_1", "抽纸整箱24包 活动好价", 19.90),
        ("xyl_rep_2", "jd", "j_rep_2", "便携小风扇 超长续航", 29.90),
    ):
        db.cols["xy_listings"].insert_one({
            "listing_id": lid,
            "owner": "rep_u",
            "platform": plat,
            "product_id": pid,
            "status": "ready",
            "title": title,
            "description": "全新现货 24小时发出",
            "price": price,
            "images": [{"url": f"https://img.example.com/{lid}.jpg", "origin": "official"}],
            "created_at": now,
            "updated_at": now,
        })

    reg = ChannelRegistry()
    adapter = _FakeChannelAdapter(tmp_path / "profiles", auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    reg.register(adapter)

    upstream_state = {
        "mode": "ok",  # ok | inverted | off_promotion | error
        "live_price": 11.50,
        "calls": [],
    }

    def _fake_upstream_verifier(platform: str, product_id: str, goods_sign: str = "") -> Dict[str, Any]:
        upstream_state["calls"].append((platform, product_id, goods_sign))
        m = upstream_state["mode"]
        if m == "inverted":
            return {"ok": True, "live_price": 35.00}
        if m == "off_promotion":
            return {"ok": False, "off_promotion": True, "error_code": "PRODUCT_OFF_PROMOTION", "error_msg": "上游已下架"}
        if m == "error":
            return {"ok": False, "off_promotion": False, "error_code": "NETWORK_ERROR", "error_msg": "接口超时"}
        return {"ok": True, "live_price": float(upstream_state["live_price"])}

    class _FakeHeadHub(XianyuIMHub):
        def __init__(self):
            self.pay_state = "unpaid"
            super().__init__()

        def query_trade_headinfo(self, account_key: str, *, item_id: str, cid: str, timeout_sec: float = 15.0) -> Dict[str, Any]:
            if self.pay_state == "paid":
                return {
                    "ok": True,
                    "trade_info": {
                        "verified": True,
                        "has_order": True,
                        "order_id": "ORD_PAID_888",
                        "trade_state": "paid_to_ship",
                        "status_name": "买家已付款",
                        "is_paid": True,
                        "is_shipped": False,
                        "is_refunding": False,
                        "is_closed": False,
                    },
                }
            return {
                "ok": True,
                "trade_info": {
                    "verified": True,
                    "has_order": True,
                    "order_id": "ORD_UNPAID_777",
                    "trade_state": "unpaid",
                    "status_name": "等待买家付款",
                    "is_paid": False,
                    "is_shipped": False,
                    "is_refunding": False,
                    "is_closed": False,
                },
            }

        def ensure_started(self, *args, **kwargs):
            return {"im_state": "online"}

    hub = _FakeHeadHub()
    cfg = WorkbenchConfig(
        data_dir=tmp_path / "data",
        upload_dir=tmp_path / "uploads",
        screenshot_dir=tmp_path / "shots",
        publish_fail_dir=tmp_path / "fail_shots",
        channel_profiles_dir=tmp_path / "profiles",
    )
    csvc = ChannelService(repo, reg, inter_item_delay_range=(0.0, 0.0), upstream_verifier=_fake_upstream_verifier)
    jr = ChannelJobRunner(repo, csvc)
    im = ChannelIMService(repo, reg, hub=hub, auto_start=False)
    app = create_app(cfg, db=db, channel_registry=reg, channel_service=csvc, job_runner=jr, im_service=im)

    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "rep_u", "password": "123456"})

        # 1. 默认严格关闭（Fail-Closed）
        st0 = client.get("/api/channels/xianyu/auto-republish").json()["data"]
        assert st0["enabled"] is False

        # 先造一条历史已售出商品 + 一条当前在线商品，并做首次同步
        adapter.online_items = [
            {
                "item_id": "xy_live_1",
                "title": "抽纸整箱24包 活动好价",
                "price": "19.90",
                "item_status": 0,
                "is_online": True,
                "status_label": "在售(正常)",
                "item_url": "https://www.goofish.com/item?id=xy_live_1",
            }
        ]
        adapter.sold_items = [
            {
                "item_id": "xy_hist_sold_1",
                "title": "历史早卖出的老品",
                "price": "9.90",
                "item_status": 1,
                "is_online": False,
                "status_label": "已卖出",
                "item_url": "https://www.goofish.com/item?id=xy_hist_sold_1",
            }
        ]
        repo.upsert_channel_account("rep_u", "xianyu", {"bound": True, "online": True})
        _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])

        # 2. 开启开关时，历史已售出记录绝不触发追溯补架
        toggled = client.patch("/api/channels/xianyu/auto-republish", json={"enabled": True}).json()["data"]
        assert toggled["enabled"] is True
        hist_doc = repo.get_channel_item("rep_u", "xianyu", "xy_hist_sold_1")
        assert hist_doc["auto_republish_status"] == "skipped_historical"
        assert len(adapter.published_calls) == 0

        # 3. 原本在线的 xy_live_1 同步转为已卖出，且上游实时价 ¥11.50 <= ¥19.90 -> 自动核验并补架新链接
        adapter.online_items = []
        adapter.sold_items.append({
            "item_id": "xy_live_1",
            "title": "抽纸整箱24包 活动好价",
            "price": "19.90",
            "item_status": 1,
            "is_online": False,
            "status_label": "已卖出",
            "item_url": "https://www.goofish.com/item?id=xy_live_1",
        })
        _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        deadline = time.time() + 4.0
        repub_id = ""
        while time.time() < deadline:
            sold_now = repo.get_channel_item("rep_u", "xianyu", "xy_live_1")
            if sold_now.get("auto_republish_status") == "published":
                repub_id = sold_now.get("auto_republish_new_item_id") or ""
                break
            time.sleep(0.05)
        assert repub_id != ""
        assert len(adapter.published_calls) == 1
        assert ("pdd", "p_rep_1", "gs_rep_1") in upstream_state["calls"]

        # 4. 补架出的新品若后来被手动下架，再刷新同步时 old sold 记录绝不死循环重复补架！
        _wait_job(client, "xianyu", client.post("/api/channels/xianyu/downshelf", json={"external_item_id": repub_id}).json()["data"]["job"]["job_id"])
        _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
        time.sleep(0.1)
        assert len(adapter.published_calls) == 1

        # 5. 上游价格倒挂 / 失效 / 异常时严格拦截，零浏览器发布调用！
        for bad_mode, expected_status in (
            ("inverted", "blocked_price_inverted"),
            ("off_promotion", "blocked_off_promotion"),
            ("error", "blocked_upstream_unverified"),
        ):
            ext_bad = f"xy_bad_{bad_mode}"
            repo.record_channel_publication(
                "rep_u",
                "xianyu",
                listing_id="xyl_rep_2",
                external_item_id=ext_bad,
                item_url=f"https://www.goofish.com/item?id={ext_bad}",
                title="便携小风扇 超长续航",
                price="29.90",
            )
            upstream_state["mode"] = bad_mode
            adapter.online_items = [x for x in adapter.online_items if x["item_id"] != ext_bad]
            adapter.sold_items.append({
                "item_id": ext_bad,
                "title": "便携小风扇 超长续航",
                "price": "29.90",
                "item_status": 1,
                "is_online": False,
                "status_label": "已卖出",
                "item_url": f"https://www.goofish.com/item?id={ext_bad}",
            })
            _wait_job(client, "xianyu", client.post("/api/channels/xianyu/sync").json()["data"]["job"]["job_id"])
            dl = time.time() + 4.0
            got_st = ""
            while time.time() < dl:
                doc_bad = repo.get_channel_item("rep_u", "xianyu", ext_bad)
                got_st = str((doc_bad or {}).get("auto_republish_status") or "")
                if got_st == expected_status:
                    break
                time.sleep(0.05)
            assert got_st == expected_status
            assert len(adapter.published_calls) == 1

        # 6. IM 实时订单付款触发：未付款(unpaid) 不补架；实付(paid) 秒级转 sold 并自动补架
        upstream_state["mode"] = "ok"
        upstream_state["live_price"] = 18.00
        repo.record_channel_publication(
            "rep_u",
            "xianyu",
            listing_id="xyl_rep_2",
            external_item_id="xy_im_live_2",
            item_url="https://www.goofish.com/item?id=xy_im_live_2",
            title="便携小风扇 超长续航",
            price="29.90",
        )
        hub.pay_state = "unpaid"
        im.query_conversation_trade_info("rep_u", "xianyu", "xy_im_live_2", "cid_unpaid_1")
        assert repo.get_channel_item("rep_u", "xianyu", "xy_im_live_2")["status"] == "online"
        assert len(adapter.published_calls) == 1

        # 确保对话记录存在，切到实付订单并触发 IM 查询
        repo.upsert_channel_item_conversations(
            "rep_u",
            "xianyu",
            "xy_im_live_2",
            conversations=[{
                "cid": "cid_paid_2",
                "peer_user_id": "b_paid",
                "peer_nick": "实付买家",
                "unread_count": 1,
                "has_gap": False,
                "last_message_at": now,
                "messages": [{"message_id": "m_sys_1", "sender": "system", "msg_type": "system", "text": "买家已付款", "created_at": now}],
            }],
        )
        hub.pay_state = "paid"
        im.query_conversation_trade_info("rep_u", "xianyu", "xy_im_live_2", "cid_paid_2")
        dl2 = time.time() + 4.0
        while time.time() < dl2:
            d_im = repo.get_channel_item("rep_u", "xianyu", "xy_im_live_2")
            if d_im and d_im.get("auto_republish_status") == "published":
                break
            time.sleep(0.05)
        d_im_final = repo.get_channel_item("rep_u", "xianyu", "xy_im_live_2")
        assert d_im_final["status"] == "sold"
        assert d_im_final["auto_republish_status"] == "published"
        assert len(adapter.published_calls) == 2

        # 7. 单品排除开关：PATCH /api/items/{listing_id} 设为 False 后即使卖出也跳过自动补架
        patch_res = client.patch("/api/items/xyl_rep_2", json={"auto_republish_enabled": False}).json()["data"]
        assert patch_res["auto_republish_enabled"] is False
        new_ext_id = d_im_final["auto_republish_new_item_id"]
        im.query_conversation_trade_info("rep_u", "xianyu", new_ext_id, "cid_paid_3")
        dl3 = time.time() + 4.0
        while time.time() < dl3:
            d_skip = repo.get_channel_item("rep_u", "xianyu", new_ext_id)
            if d_skip and d_skip.get("auto_republish_status") == "skipped_listing_disabled":
                break
            time.sleep(0.05)
        assert repo.get_channel_item("rep_u", "xianyu", new_ext_id)["auto_republish_status"] == "skipped_listing_disabled"
        assert len(adapter.published_calls) == 2


def test_auto_republish_deal_tip_retry_and_im_self_healing(monkeypatch, tmp_path):
    """验证 4 项修复：线报补贴价保护防亏损、重试被拦截补架、IM 慢重试自愈及未付款定时复核。"""
    import asyncio
    from datetime import datetime, timedelta, timezone
    import json
    import time
    from fastapi.testclient import TestClient
    from xianyu_workbench.api import create_app
    from xianyu_workbench.auth import COOKIE_NAME, create_token
    from xianyu_workbench.channel_service import ChannelService
    from xianyu_workbench.channels import ChannelRegistry
    from xianyu_workbench.channels.base import ChannelCapabilities
    from xianyu_workbench.client import im_ws as im_ws_mod
    from xianyu_workbench.client.im_ws import XianyuIMHub
    from xianyu_workbench.config import WorkbenchConfig
    from xianyu_workbench.im_service import ChannelIMService
    from xianyu_workbench.job_runner import ChannelJobRunner
    from xianyu_workbench.repo import WorkbenchRepository

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    cfg = WorkbenchConfig(
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "up",
        publish_fail_dir=tmp_path / "fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    registry = ChannelRegistry()
    registry.register(adapter)

    now = datetime.now(timezone.utc)
    future_iso = (now + timedelta(hours=6)).isoformat()
    past_iso = (now - timedelta(minutes=5)).isoformat()
    repo.products_col.insert_one(
        {
            "product_id": "663508084573",
            "platform": "pdd",
            "title": "可口可乐 330ml*24罐",
            "price": 33.4,
            "activity_price": 33.4,
            "is_off_promotion": False,
            "main_image": "https://img.example.com/cola.jpg",
            "images": ["https://img.example.com/cola.jpg"],
            "deal_info": {
                "is_deal_tip": True,
                "deal_price": 29.4,
                "official_price": 33.4,
                "expire_time": future_iso,
            },
        }
    )
    listing_doc = {
        "owner": "deal_u",
        "listing_id": "xyl_deal_1",
        "product_id": "663508084573",
        "platform": "pdd",
        "title": "可口可乐 330ml*24罐 整箱特价",
        "description": "全新整箱包邮",
        "sell_price": 30.40,
        "images": ["https://img.example.com/cola.jpg"],
        "status": "ready",
        "auto_republish_enabled": True,
        "created_at": now,
        "updated_at": now,
    }
    repo.listings_col.insert_one(dict(listing_doc))

    upstream_state = {"ok": True, "live_price": 33.4}
    ch_svc = ChannelService(
        repo,
        registry,
        upstream_verifier=lambda plat, pid, gs: dict(upstream_state),
    )

    # 1. 有效未过期线报且官方现价未涨超参考官价：采用线报价 ¥29.40 放行补架
    v_ok = ch_svc.verify_live_upstream_for_listing("deal_u", listing_doc)
    assert v_ok["ok"] is True
    assert v_ok["live_price"] == 29.4
    assert v_ok["official_live_price"] == 33.4

    # 2. 官方基础价涨超参考官价(¥35.00 > ¥33.40+0.01)：拒绝采信旧线报，按¥35.00拦截防亏损
    upstream_state["live_price"] = 35.0
    v_hike = ch_svc.verify_live_upstream_for_listing("deal_u", listing_doc)
    assert v_hike["ok"] is False
    assert v_hike["status"] == "blocked_price_inverted"

    # 3. 线报已过期：回落到官方价 ¥33.40 > ¥30.40 严格拦截
    upstream_state["live_price"] = 33.4
    repo.products_col.update_one(
        {"platform": "pdd", "product_id": "663508084573"},
        {"$set": {"deal_info.expire_time": past_iso}},
    )
    v_exp = ch_svc.verify_live_upstream_for_listing("deal_u", listing_doc)
    assert v_exp["ok"] is False
    assert v_exp["status"] == "blocked_price_inverted"

    # 4. 恢复有效线报后，人工点击重试补架端点：从 blocked_price_inverted 解锁并成功补架
    repo.products_col.update_one(
        {"platform": "pdd", "product_id": "663508084573"},
        {"$set": {"deal_info.expire_time": future_iso}},
    )
    repo.upsert_channel_account(
        "deal_u",
        "xianyu",
        {
            "bound": True,
            "online": True,
            "account_id": adapter.account_id,
            "nickname": adapter.nickname,
        },
    )
    repo.set_auto_republish_enabled("deal_u", "xianyu", True)
    adapter.sold_items = [
        {
            "item_id": "ext_blocked_1",
            "title": "可口可乐 330ml*24罐 整箱特价",
            "price": "30.40",
            "pic_url": "https://img.example.com/cola.jpg",
            "item_url": "https://www.goofish.com/item?id=ext_blocked_1",
            "status_label": "已卖出",
        }
    ]
    ch_svc.sync_selling("deal_u", "xianyu")
    ch_svc.link_selling_item("deal_u", "xianyu", "ext_blocked_1", "xyl_deal_1")
    repo.update_sold_item_auto_republish_outcome(
        "deal_u",
        "xianyu",
        "ext_blocked_1",
        status="blocked_price_inverted",
        reason="上游实时价 ¥33.40 高于闲鱼售价 ¥30.40，已拦截防亏损",
    )

    class _NoopHub:
        def ensure_started(self, *args, **kwargs):
            return {"im_state": "online", "im_message": "ok", "im_error_code": ""}

        def get_status(self, *args, **kwargs):
            return {"im_state": "online", "im_message": "ok", "im_error_code": ""}

        def stop_account(self, *args, **kwargs):
            return None

        def shutdown(self):
            return None

    jr = ChannelJobRunner(repo, ch_svc)
    im_noop = ChannelIMService(repo, registry, hub=_NoopHub(), auto_start=False)
    app = create_app(
        cfg,
        db=db,
        channel_registry=registry,
        channel_service=ch_svc,
        job_runner=jr,
        im_service=im_noop,
    )
    try:
        with TestClient(app) as client:
            tok = create_token("deal_u", cfg.auth_secret)
            client.cookies.set(COOKIE_NAME, tok)
            retry_resp = client.post("/api/channels/xianyu/selling/ext_blocked_1/retry-republish")
            assert retry_resp.status_code == 202
            dl = time.time() + 4.0
            done_doc = None
            while time.time() < dl:
                cur = repo.get_channel_item("deal_u", "xianyu", "ext_blocked_1")
                if cur and cur.get("auto_republish_status") == "published":
                    done_doc = cur
                    break
                time.sleep(0.05)
            assert done_doc is not None
            assert done_doc.get("auto_republish_new_item_id")
            assert "xyl_deal_1" in adapter.published_calls
            # 已发布完成再点重试返回 409 拒绝重复补架
            dup_resp = client.post("/api/channels/xianyu/selling/ext_blocked_1/retry-republish")
            assert dup_resp.status_code == 409
    finally:
        im_noop.shutdown()
        jr.shutdown(wait=True)

    # 5. IM 守护协程：断网/换证失败后进入 IM_SLOW_RECOVERING 慢自愈并在网络恢复时自动回到 online；风控仍硬停
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(im_ws_mod.asyncio, "sleep", lambda sec: orig_sleep(min(float(sec), 0.01)))

    class _MinimalWs:
        def __init__(self) -> None:
            self._q: asyncio.Queue = asyncio.Queue()
            self._closed = False

        async def send(self, raw: str) -> None:
            pkt = json.loads(raw)
            lwp = pkt.get("lwp") or ""
            mid = str((pkt.get("headers") or {}).get("mid") or "")
            if lwp == "/reg":
                await self._q.put(json.dumps({"code": 200, "headers": {"mid": mid, "sid": "sid_heal"}}))
            elif lwp == "/r/SyncStatus/getState":
                await self._q.put(json.dumps({"code": 200, "headers": {"mid": mid}, "body": {"pts": 1}}))
            else:
                await self._q.put(json.dumps({"code": 200, "headers": {"mid": mid}, "body": {"userConvs": []}}))

        async def recv(self) -> str:
            return await self._q.get()

        async def close(self) -> None:
            self._closed = True
            await self._q.put("{}")

    mint_calls = {"n": 0}
    seen_codes: list[str] = []

    def _heal_mint(_profile_dir: str) -> dict:
        mint_calls["n"] += 1
        if mint_calls["n"] <= 3:
            return {"ok": False, "error_code": "NET_TEMP", "message": "temporary offline"}
        return {
            "ok": True,
            "user_id": "uid_heal",
            "nickname": "小王",
            "access_token": "tok_heal",
            "device_id": "dev_heal",
            "cookies": {"unb": "uid_heal"},
        }

    async def _heal_connect(_creds: dict):
        return _MinimalWs()

    hub = XianyuIMHub(
        mint_fn=_heal_mint,
        ws_connect_fn=_heal_connect,
        max_recovering_sec=1.0,
        slow_recover_interval_sec=0.05,
    )
    try:
        hub.ensure_started(
            "xianyu::deal_u",
            profile_dir=str(cfg.channel_profiles_dir / "xianyu" / "deal_u"),
            owner="deal_u",
            channel="xianyu",
            on_conversations=lambda _k, _convs: None,
            on_state_change=lambda _k, st: seen_codes.append(str(st.get("im_error_code") or st.get("im_state") or "")),
        )
        dl_heal = time.time() + 4.0
        while time.time() < dl_heal:
            if hub.get_status("xianyu::deal_u").get("im_state") == "online":
                break
            time.sleep(0.02)
        assert hub.get_status("xianyu::deal_u").get("im_state") == "online"
        assert "IM_SLOW_RECOVERING" in seen_codes
        assert mint_calls["n"] >= 4
    finally:
        hub.shutdown()

    # 风控账号仍必须 Fail-Closed 硬退出，不可死循环自愈
    risk_hub = XianyuIMHub(
        mint_fn=lambda _p: {"ok": False, "error_code": "RISK_CONTROL_BLOCKED", "message": "需要滑块验证"},
        ws_connect_fn=_heal_connect,
        max_recovering_sec=1.0,
        slow_recover_interval_sec=0.05,
    )
    try:
        risk_hub.ensure_started(
            "xianyu::risk_u",
            profile_dir=str(cfg.channel_profiles_dir / "xianyu" / "risk_u"),
            owner="risk_u",
            channel="xianyu",
            on_conversations=lambda _k, _convs: None,
            on_state_change=lambda _k, _st: None,
        )
        dl_risk = time.time() + 3.0
        while time.time() < dl_risk:
            if risk_hub.get_status("xianyu::risk_u").get("im_state") == "paused_risk":
                break
            time.sleep(0.02)
        assert risk_hub.get_status("xianyu::risk_u").get("im_state") == "paused_risk"
    finally:
        risk_hub.shutdown()

    # 6. IM 定时维护周期兜底复核未付款会话：买家延迟付款后自动捕获并转 sold
    class _ProbeHub:
        def __init__(self) -> None:
            self.calls = 0

        def ensure_started(self, *args, **kwargs):
            return {"im_state": "online", "im_message": "ok", "im_error_code": ""}

        def query_trade_headinfo(self, _key: str, *, item_id: str, cid: str, **_kwargs):
            self.calls += 1
            return {
                "ok": True,
                "trade_info": {
                    "verified": True,
                    "has_order": True,
                    "order_id": "ord_maint_5566",
                    "trade_state": "paid",
                    "status_text": "等待卖家发货",
                    "is_paid": True,
                    "is_shipped": False,
                    "is_refunding": False,
                    "is_closed": False,
                },
            }

        def shutdown(self):
            return None

    probe_hub = _ProbeHub()
    triggered_maint: list[tuple[str, str, str]] = []
    im_maint = ChannelIMService(repo, registry, hub=probe_hub, auto_start=False)
    im_maint.set_auto_republish_trigger(lambda o, c, e: triggered_maint.append((o, c, e)))
    try:
        adapter.sold_items = []
        adapter.online_items = [
            {
                "item_id": "ext_maint_1",
                "title": "可口可乐 330ml*24罐 整箱特价",
                "price": "30.40",
                "pic_url": "https://img.example.com/cola.jpg",
                "item_url": "https://www.goofish.com/item?id=ext_maint_1",
            }
        ]
        ch_svc.sync_selling("deal_u", "xianyu")
        ch_svc.link_selling_item("deal_u", "xianyu", "ext_maint_1", "xyl_deal_1")
        repo.upsert_channel_item_conversations(
            "deal_u",
            "xianyu",
            "ext_maint_1",
            conversations=[
                {
                    "cid": "cid_maint_1",
                    "peer_user_id": "buyer_9",
                    "peer_nickname": "买家九",
                    "unread_count": 0,
                    "last_message": "[买家已拍下，待付款]",
                    "last_message_at": now - timedelta(minutes=2),
                    "messages": [
                        {
                            "message_id": "sys_m1",
                            "sender": "system",
                            "msg_type": "system",
                            "text": "买家已拍下，待付款",
                            "created_at": now - timedelta(minutes=2),
                        }
                    ],
                }
            ],
        )
        repo.update_conv_trade_info(
            "deal_u",
            "xianyu",
            "ext_maint_1",
            "cid_maint_1",
            {
                "verified": True,
                "has_order": True,
                "order_id": "ord_maint_5566",
                "trade_state": "unpaid",
                "is_paid": False,
                "checked_at": (now - timedelta(seconds=120)).isoformat(),
            },
        )
        im_maint._on_im_maintenance_tick("xianyu::deal_u")
        dl_m = time.time() + 3.0
        while time.time() < dl_m:
            cur_m = repo.get_channel_item("deal_u", "xianyu", "ext_maint_1")
            if cur_m and cur_m.get("status") == "sold":
                break
            time.sleep(0.03)
        final_m = repo.get_channel_item("deal_u", "xianyu", "ext_maint_1")
        assert probe_hub.calls >= 1
        assert final_m is not None
        assert final_m["status"] == "sold"
        assert final_m["sold_order_id"] == "ord_maint_5566"
        assert ("deal_u", "xianyu", "ext_maint_1") in triggered_maint
    finally:
        im_maint.shutdown()


def test_unified_ssot_price_inversion_alert_scan_and_reconcile_downshelf(tmp_path):
    """验证全站唯一 SSOT 价态判定、选品/在售/同步高亮预警、扫一遍上游及安全下架，且不污染共享 products。"""
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from xianyu_workbench.api import create_app
    from xianyu_workbench.auth import COOKIE_NAME, create_token
    from xianyu_workbench.channel_service import ChannelService
    from xianyu_workbench.channels import ChannelRegistry
    from xianyu_workbench.channels.base import ChannelCapabilities
    from xianyu_workbench.config import WorkbenchConfig
    from xianyu_workbench.im_service import ChannelIMService
    from xianyu_workbench.job_runner import ChannelJobRunner
    from xianyu_workbench.repo import WorkbenchRepository
    from xianyu_workbench.service import WorkbenchService

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    cfg = WorkbenchConfig(
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "up",
        publish_fail_dir=tmp_path / "fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=False,
    )
    adapter.online_state = True
    registry = ChannelRegistry()
    registry.register(adapter)

    now = datetime.now(timezone.utc)
    future_iso = (now + timedelta(hours=6)).isoformat()
    past_iso = (now - timedelta(minutes=10)).isoformat()

    # 3 个测试商品：线报正常(A)、稍后实时扫码涨价(B)、实时扫码瞬断但库态正常(C)
    for _pdoc in (
        {
            "platform": "pdd",
            "product_id": "p_deal_a",
            "name": "可乐线报款",
            "price": 33.4,
            "activity_price": 33.4,
            "is_off_promotion": False,
            "updated_at": now - timedelta(minutes=30),
            "deal_info": {
                "is_deal_tip": True,
                "deal_price": 29.4,
                "official_price": 33.4,
                "expire_time": future_iso,
            },
        },
        {
            "platform": "jd",
            "product_id": "j_hike_b",
            "name": "抽纸原好价",
            "price": 45.0,
            "activity_price": 24.0,
            "is_off_promotion": False,
            "updated_at": now - timedelta(minutes=30),
        },
        {
            "platform": "taobao",
            "product_id": "t_flaky_c",
            "name": "巧克力稳定款",
            "price": 35.0,
            "activity_price": 25.0,
            "is_off_promotion": False,
            "updated_at": now - timedelta(minutes=30),
        },
    ):
        repo.products_col.insert_one(_pdoc)
    for _ldoc in (
        {
            "owner": "u_ssot",
            "listing_id": "xyl_a_deal",
            "platform": "pdd",
            "product_id": "p_deal_a",
            "status": "ready",
            "title": "可乐线报款",
            "description": "包邮直发",
            "price": 30.40,
            "images": [{"url": "https://img.example.com/a.jpg", "origin": "official"}],
            "created_at": now,
            "updated_at": now,
        },
        {
            "owner": "u_ssot",
            "listing_id": "xyl_b_hike",
            "platform": "jd",
            "product_id": "j_hike_b",
            "status": "ready",
            "title": "抽纸原好价",
            "description": "包邮直发",
            "price": 28.00,
            "images": [{"url": "https://img.example.com/b.jpg", "origin": "official"}],
            "created_at": now,
            "updated_at": now,
        },
        {
            "owner": "u_ssot",
            "listing_id": "xyl_c_flaky",
            "platform": "taobao",
            "product_id": "t_flaky_c",
            "status": "ready",
            "title": "巧克力稳定款",
            "description": "包邮直发",
            "price": 29.00,
            "images": [{"url": "https://img.example.com/c.jpg", "origin": "official"}],
            "created_at": now,
            "updated_at": now,
        },
    ):
        repo.listings_col.insert_one(_ldoc)

    live_responses = {
        ("pdd", "p_deal_a"): {"ok": True, "live_price": 33.4},
        ("jd", "j_hike_b"): {"ok": True, "live_price": 36.0},
        ("taobao", "t_flaky_c"): {"ok": False, "off_promotion": False, "error_msg": "TIMEOUT"},
    }
    svc = WorkbenchService(repo, cfg)
    ch_svc = ChannelService(
        repo,
        registry,
        upstream_verifier=lambda plat, pid, _gs: dict(live_responses[(plat, pid)]),
    )
    repo.upsert_channel_account(
        "u_ssot",
        "xianyu",
        {"bound": True, "online": True, "account_id": adapter.account_id, "nickname": adapter.nickname},
    )
    adapter.online_items = [
        {"item_id": "ext_a", "title": "可乐线报款", "price": "30.40", "pic_url": "https://img.example.com/a.jpg", "item_url": "https://www.goofish.com/item?id=ext_a", "is_online": True},
        {"item_id": "ext_b", "title": "抽纸原好价", "price": "28.00", "pic_url": "https://img.example.com/b.jpg", "item_url": "https://www.goofish.com/item?id=ext_b", "is_online": True},
        {"item_id": "ext_c", "title": "巧克力稳定款", "price": "29.00", "pic_url": "https://img.example.com/c.jpg", "item_url": "https://www.goofish.com/item?id=ext_c", "is_online": True},
    ]
    ch_svc.sync_selling("u_ssot", "xianyu")
    ch_svc.link_selling_item("u_ssot", "xianyu", "ext_a", "xyl_a_deal")
    ch_svc.link_selling_item("u_ssot", "xianyu", "ext_b", "xyl_b_hike")
    ch_svc.link_selling_item("u_ssot", "xianyu", "ext_c", "xyl_c_flaky")

    jr = ChannelJobRunner(repo, ch_svc)
    im = ChannelIMService(repo, registry, auto_start=False)
    app = create_app(
        cfg,
        db=db,
        service=svc,
        channel_registry=registry,
        channel_service=ch_svc,
        job_runner=jr,
        im_service=im,
    )
    try:
        with TestClient(app) as client:
            client.cookies.set(COOKIE_NAME, create_token("u_ssot", cfg.auth_secret))

            # 1. 扫价前：A 按有效线报 29.4 计算，A/B/C 全部健康
            items_before = {x["listing_id"]: x for x in client.get("/api/items").json()["data"]["items"]}
            assert items_before["xyl_a_deal"]["live_price"] == 29.4
            assert items_before["xyl_a_deal"]["price_inverted_alert"] is False

            # 2. 执行“扫一遍上游”(scan_upstream=True)：B 实时价 ¥36.0 > ¥28.0 倒挂；C 瞬断保持不误杀；products 原表不被篡改
            scan_prev = client.post(
                "/api/channels/xianyu/reconcile/preview",
                json={"refresh": False, "scan_upstream": True},
            ).json()["data"]
            assert scan_prev["scan_summary"]["price_inverted_count"] == 1
            assert scan_prev["scan_summary"]["failed_count"] == 1
            # 共享 products 未被篡改
            assert repo.get_product_one("jd", "j_hike_b")["activity_price"] == 24.0

            # B 立刻进入建议下架清单 (recommended=True, downshelf_category='price_inverted')，A 与 C 仍在健康在售
            dw_ids = [x["item_id"] for x in scan_prev["to_downshelf"] if x.get("recommended")]
            assert dw_ids == ["ext_b"]
            dw_b = scan_prev["to_downshelf"][0]
            assert dw_b["downshelf_category"] == "price_inverted"
            assert "36.00" in dw_b["reason"] and "28.00" in dw_b["reason"]

            # 选品库与在售列表完全同源高亮（SSOT）
            items_after = {x["listing_id"]: x for x in client.get("/api/items").json()["data"]["items"]}
            assert items_after["xyl_b_hike"]["price_inverted_alert"] is True
            assert items_after["xyl_b_hike"]["live_price"] == 36.0
            assert items_after["xyl_a_deal"]["price_inverted_alert"] is False
            assert items_after["xyl_c_flaky"]["price_inverted_alert"] is False

            selling_after = client.get("/api/channels/xianyu/selling").json()["data"]
            assert selling_after["price_inverted_alert_count"] == 1
            assert selling_after["upstream_alert_count"] == 1
            on_by_id = {x["item_id"]: x for x in selling_after["online_items"]}
            assert on_by_id["ext_b"]["price_inverted_alert"] is True
            assert on_by_id["ext_b"]["upstream_live_price"] == 36.0
            assert on_by_id["ext_c"]["price_inverted_alert"] is False

            # 3. 线报 A 过期后，选品库、在售与同步三处同时自动识别倒挂 (¥33.4 > ¥30.4)
            repo.products_col.update_one(
                {"platform": "pdd", "product_id": "p_deal_a"},
                {"$set": {"deal_info.expire_time": past_iso}},
            )
            items_exp = {x["listing_id"]: x for x in client.get("/api/items").json()["data"]["items"]}
            assert items_exp["xyl_a_deal"]["price_inverted_alert"] is True
            assert items_exp["xyl_a_deal"]["live_price"] == 33.4

            # 若把未在售但价格倒挂的选品也放到 ready 校验，同步时不会进入 to_publish 而是进入 skipped_off_promotion
            app_res = client.post(
                "/api/channels/xianyu/reconcile/apply",
                json={"publish_listing_ids": [], "downshelf_item_ids": ["ext_b"]},
            )
            assert app_res.status_code == 202
            _wait_job(client, "xianyu", app_res.json()["data"]["job"]["job_id"])
            prev_after_dw = client.post(
                "/api/channels/xianyu/reconcile/preview",
                json={"refresh": False, "scan_upstream": False},
            ).json()["data"]
            assert [x["listing_id"] for x in prev_after_dw["to_publish"]] == []
            assert any(
                x["listing_id"] == "xyl_b_hike" and x.get("alert_type") == "price_inverted"
                for x in prev_after_dw["skipped_off_promotion"]
            )

            # 4. 运营手动把 xyl_b_hike 售价提高至 ¥39.0 > ¥36.0 后，倒挂预警自动解除并可同步上架
            patch_b = client.patch("/api/items/xyl_b_hike", json={"price": 39.0}).json()["data"]
            assert patch_b["price_inverted_alert"] is False
            prev_recovered = client.post(
                "/api/channels/xianyu/reconcile/preview",
                json={"refresh": False, "scan_upstream": False},
            ).json()["data"]
            assert [x["listing_id"] for x in prev_recovered["to_publish"]] == ["xyl_b_hike"]
    finally:
        im.shutdown()
        jr.shutdown(wait=True)


def test_listing_full_history_posts_inquiries_and_sold_buyers(tmp_path):
    """验证单品全周期历史档案 API：汇总同一商品历史上架的全部闲鱼帖、价格、咨询买家、成交对象与跨用户隔离。"""
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from xianyu_workbench.api import create_app
    from xianyu_workbench.auth import COOKIE_NAME, create_token
    from xianyu_workbench.channel_service import ChannelService
    from xianyu_workbench.channels import ChannelRegistry
    from xianyu_workbench.channels.base import ChannelCapabilities
    from xianyu_workbench.config import WorkbenchConfig
    from xianyu_workbench.im_service import ChannelIMService
    from xianyu_workbench.job_runner import ChannelJobRunner
    from xianyu_workbench.repo import WorkbenchRepository

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    cfg = WorkbenchConfig(
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "up",
        publish_fail_dir=tmp_path / "fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    registry = ChannelRegistry()
    registry.register(adapter)

    now = datetime.now(timezone.utc)
    repo.listings_col.insert_one({
        "owner": "hist_u",
        "listing_id": "xyl_hist_cola",
        "platform": "pdd",
        "product_id": "p_hist_1",
        "status": "ready",
        "title": "可口可乐 330ml*24罐",
        "description": "全新整箱",
        "price": 30.40,
        "images": [{"url": "https://img.example.com/cola.jpg", "origin": "official"}],
        "created_at": now - timedelta(days=5),
        "updated_at": now,
    })
    repo.listings_col.insert_one({
        "owner": "hist_u",
        "listing_id": "xyl_other",
        "platform": "pdd",
        "product_id": "p_other_2",
        "status": "ready",
        "title": "其他商品不混入",
        "description": "其他描述",
        "price": 19.90,
        "images": [{"url": "https://img.example.com/other.jpg", "origin": "official"}],
        "created_at": now - timedelta(days=2),
        "updated_at": now,
    })

    # 1. 已售历史帖 ext_old_sold（两个买家咨询，其中李四实付成交，关联拼多多快递）
    repo._upsert_channel_item(
        "hist_u",
        "xianyu",
        "ext_old_sold",
        set_fields={
            "listing_id": "xyl_hist_cola",
            "status": "sold",
            "is_online": False,
            "status_label": "已卖出",
            "title": "可口可乐 330ml*24罐",
            "price": "30.40",
            "item_url": "https://www.goofish.com/item?id=ext_old_sold",
            "link_source": "published",
            "published_at": now - timedelta(days=3),
            "sold_at": now - timedelta(days=2),
            "sold_order_id": "xy_ord_1",
        },
    )
    repo.upsert_channel_item_conversations(
        "hist_u",
        "xianyu",
        "ext_old_sold",
        conversations=[
            {
                "cid": "cid_z1",
                "peer_user_id": "buyer_z",
                "peer_nick": "张三",
                "unread_count": 0,
                "last_message_at": now - timedelta(days=2, hours=5),
                "messages": [{"message_id": "m1", "sender": "peer", "msg_type": "text", "text": "能便宜吗", "created_at": now - timedelta(days=2, hours=5)}],
            },
            {
                "cid": "cid_l1",
                "peer_user_id": "buyer_l",
                "peer_nick": "李四",
                "unread_count": 0,
                "last_message_at": now - timedelta(days=2, hours=1),
                "messages": [
                    {"message_id": "m2", "sender": "peer", "msg_type": "text", "text": "直接拍了", "created_at": now - timedelta(days=2, hours=1)},
                    {"message_id": "m3", "sender": "me", "msg_type": "text", "text": "已安排发出", "created_at": now - timedelta(days=2)},
                ],
            },
        ],
    )
    repo.update_conv_trade_info(
        "hist_u",
        "xianyu",
        "ext_old_sold",
        "cid_l1",
        {
            "verified": True,
            "has_order": True,
            "order_id": "xy_ord_1",
            "trade_state": "shipped",
            "is_paid": True,
            "is_shipped": True,
            "is_refunding": False,
            "is_closed": False,
        },
    )
    db.get_collection("xy_pdd_fulfillments").insert_one({
        "owner": "hist_u",
        "channel": "xianyu",
        "external_item_id": "ext_old_sold",
        "cid": "cid_l1",
        "xianyu_order_id": "xy_ord_1",
        "pdd_order_sn": "261129-111222",
        "pdd_tracking_number": "SF123456",
        "pdd_courier_name": "顺丰速运",
        "state": "shipped",
    })

    # 2. 已下架历史帖 ext_old_dw（标价 32.00，张三再次来问）
    repo._upsert_channel_item(
        "hist_u",
        "xianyu",
        "ext_old_dw",
        set_fields={
            "listing_id": "xyl_hist_cola",
            "status": "downshelf",
            "is_online": False,
            "status_label": "已下架",
            "title": "可口可乐 330ml*24罐",
            "price": "32.00",
            "item_url": "https://www.goofish.com/item?id=ext_old_dw",
            "published_at": now - timedelta(days=1, hours=6),
            "downshelved_at": now - timedelta(days=1),
        },
    )
    repo.upsert_channel_item_conversations(
        "hist_u",
        "xianyu",
        "ext_old_dw",
        conversations=[
            {
                "cid": "cid_z2",
                "peer_user_id": "buyer_z",
                "peer_nick": "张三",
                "unread_count": 0,
                "last_message_at": now - timedelta(days=1, hours=2),
                "messages": [{"message_id": "m4", "sender": "peer", "msg_type": "text", "text": "涨价了吗", "created_at": now - timedelta(days=1, hours=2)}],
            }
        ],
    )

    # 3. 当前在售新帖 ext_cur_on
    repo._upsert_channel_item(
        "hist_u",
        "xianyu",
        "ext_cur_on",
        set_fields={
            "listing_id": "xyl_hist_cola",
            "status": "online",
            "is_online": True,
            "status_label": "在售(正常)",
            "title": "可口可乐 330ml*24罐",
            "price": "30.40",
            "item_url": "https://www.goofish.com/item?id=ext_cur_on",
            "published_at": now - timedelta(hours=3),
        },
    )

    # 4. 其他选品帖子绝不混入
    repo._upsert_channel_item(
        "hist_u",
        "xianyu",
        "ext_other",
        set_fields={
            "listing_id": "xyl_other",
            "status": "sold",
            "is_online": False,
            "title": "其他商品",
            "price": "19.90",
        },
    )

    ch_svc = ChannelService(repo, registry)
    jr = ChannelJobRunner(repo, ch_svc)
    im = ChannelIMService(repo, registry, auto_start=False)
    app = create_app(
        cfg,
        db=db,
        channel_registry=registry,
        channel_service=ch_svc,
        job_runner=jr,
        im_service=im,
    )
    try:
        with TestClient(app) as client:
            client.cookies.set(COOKIE_NAME, create_token("hist_u", cfg.auth_secret))
            resp = client.get("/api/items/xyl_hist_cola/history")
            assert resp.status_code == 200
            data = resp.json()["data"]
            assert data["summary"]["total_posts"] == 3
            assert data["summary"]["online_count"] == 1
            assert data["summary"]["sold_count"] == 1
            assert data["summary"]["downshelf_count"] == 1
            assert data["summary"]["paid_count"] == 1
            assert data["summary"]["total_inquiries"] == 3
            assert data["summary"]["unique_inquirers"] == 2

            # 当前在售帖排最前，其余历史帖按时间倒序且不混入 ext_other
            assert [p["item_id"] for p in data["posts"]] == ["ext_cur_on", "ext_old_dw", "ext_old_sold"]
            assert [p["price"] for p in data["posts"]] == ["30.40", "32.00", "30.40"]

            # 成交买家明确记录“卖给了李四”、订单号与拼多多运单号
            assert len(data["sold_buyers"]) == 1
            sb = data["sold_buyers"][0]
            assert sb["peer_nick"] == "李四"
            assert sb["order_id"] == "xy_ord_1"
            assert sb["pdd_order_sn"] == "261129-111222"
            assert sb["pdd_tracking_number"] == "SF123456"
            assert sb["pdd_courier_name"] == "顺丰速运"

            # 历史咨询人按买家去重汇总（李四已成交排前，张三问过 2 篇帖共 2 条消息）
            inq_by_uid = {x["peer_user_id"]: x for x in data["inquirers"]}
            assert inq_by_uid["buyer_l"]["has_paid"] is True
            assert inq_by_uid["buyer_l"]["post_count"] == 1
            assert inq_by_uid["buyer_z"]["has_paid"] is False
            assert inq_by_uid["buyer_z"]["post_count"] == 2
            assert inq_by_uid["buyer_z"]["message_count"] == 2

            # 其他用户无权访问
            client.cookies.set(COOKIE_NAME, create_token("stranger_u", cfg.auth_secret))
            assert client.get("/api/items/xyl_hist_cola/history").status_code == 404
    finally:
        im.shutdown()
        jr.shutdown(wait=True)


def test_pending_pdd_order_alert_and_lifecycle_transitions(tmp_path):
    """验证买家下单/付款后未代拍绑单强提醒、待付款/暂停/已发货全流转，及退款/已手发不误报。"""
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from xianyu_workbench.api import create_app
    from xianyu_workbench.auth import COOKIE_NAME, create_token
    from xianyu_workbench.channel_service import ChannelService
    from xianyu_workbench.channels import ChannelRegistry
    from xianyu_workbench.channels.base import ChannelCapabilities
    from xianyu_workbench.config import WorkbenchConfig
    from xianyu_workbench.im_service import ChannelIMService
    from xianyu_workbench.job_runner import ChannelJobRunner
    from xianyu_workbench.repo import WorkbenchRepository

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    cfg = WorkbenchConfig(
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "up",
        publish_fail_dir=tmp_path / "fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    registry = ChannelRegistry()
    registry.register(adapter)
    repo.upsert_channel_account(
        "pdd_alert_u",
        "xianyu",
        {"bound": True, "online": True, "account_id": adapter.account_id, "nickname": adapter.nickname},
    )

    now = datetime.now(timezone.utc)
    # 1. 在售但买家已拍下待付款
    repo._upsert_channel_item(
        "pdd_alert_u",
        "xianyu",
        "ext_unpaid",
        set_fields={"status": "online", "is_online": True, "title": "待付款商品", "price": "25.00"},
    )
    repo.upsert_channel_item_conversations(
        "pdd_alert_u",
        "xianyu",
        "ext_unpaid",
        conversations=[{
            "cid": "cid_unpaid",
            "peer_user_id": "u_wait",
            "peer_nick": "犹豫买家",
            "last_message_at": now,
            "messages": [{"message_id": "m_u1", "sender": "system", "msg_type": "system", "text": "已拍下", "created_at": now}],
        }],
    )
    repo.update_conv_trade_info(
        "pdd_alert_u",
        "xianyu",
        "ext_unpaid",
        "cid_unpaid",
        {"verified": True, "has_order": True, "order_id": "ord_unpaid_1", "trade_state": "unpaid", "is_paid": False},
    )

    # 2. 已卖出且实付未绑拼多多单号
    repo._upsert_channel_item(
        "pdd_alert_u",
        "xianyu",
        "ext_need_pdd",
        set_fields={"status": "sold", "is_online": False, "title": "已付款待代拍可乐", "price": "30.40", "sold_order_id": "ord_need_1"},
    )
    repo.upsert_channel_item_conversations(
        "pdd_alert_u",
        "xianyu",
        "ext_need_pdd",
        conversations=[{
            "cid": "cid_paid",
            "peer_user_id": "u_paid",
            "peer_nick": "实付买家",
            "last_message_at": now,
            "messages": [{"message_id": "m_p1", "sender": "system", "msg_type": "system", "text": "已付款", "created_at": now}],
        }],
    )
    repo.update_conv_trade_info(
        "pdd_alert_u",
        "xianyu",
        "ext_need_pdd",
        "cid_paid",
        {"verified": True, "has_order": True, "order_id": "ord_need_1", "trade_state": "paid", "is_paid": True, "is_shipped": False},
    )

    # 3. 退款中 & 已手工发货订单绝不误报未代拍
    repo._upsert_channel_item(
        "pdd_alert_u",
        "xianyu",
        "ext_refunded",
        set_fields={"status": "sold", "is_online": False, "title": "已退款商品", "price": "20.00"},
    )
    repo.upsert_channel_item_conversations(
        "pdd_alert_u",
        "xianyu",
        "ext_refunded",
        conversations=[{"cid": "cid_ref", "peer_user_id": "u_ref", "peer_nick": "退款人", "last_message_at": now, "messages": []}],
    )
    repo.update_conv_trade_info(
        "pdd_alert_u",
        "xianyu",
        "ext_refunded",
        "cid_ref",
        {"verified": True, "has_order": True, "order_id": "ord_ref", "is_paid": True, "is_refunding": True},
    )

    repo._upsert_channel_item(
        "pdd_alert_u",
        "xianyu",
        "ext_manual_ship",
        set_fields={"status": "sold", "is_online": False, "title": "已手发商品", "price": "22.00"},
    )
    repo.upsert_channel_item_conversations(
        "pdd_alert_u",
        "xianyu",
        "ext_manual_ship",
        conversations=[{"cid": "cid_ms", "peer_user_id": "u_ms", "peer_nick": "手发买家", "last_message_at": now, "messages": []}],
    )
    repo.update_conv_trade_info(
        "pdd_alert_u",
        "xianyu",
        "ext_manual_ship",
        "cid_ms",
        {"verified": True, "has_order": True, "order_id": "ord_ms", "trade_state": "shipped", "is_paid": True, "is_shipped": True},
    )

    ch_svc = ChannelService(repo, registry)
    jr = ChannelJobRunner(repo, ch_svc)
    im = ChannelIMService(repo, registry, auto_start=False)
    app = create_app(cfg, db=db, channel_registry=registry, channel_service=ch_svc, job_runner=jr, im_service=im)
    try:
        with TestClient(app) as client:
            client.cookies.set(COOKIE_NAME, create_token("pdd_alert_u", cfg.auth_secret))

            s1 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s1["pending_pdd_order_count"] == 1
            assert s1["unpaid_order_count"] == 1
            assert s1["pending_fulfillment_attention_count"] == 2

            chs1 = client.get("/api/channels").json()["data"]["channels"]
            assert chs1[0]["pending_pdd_order_count"] == 1

            on_unpaid = next(x for x in s1["online_items"] if x["item_id"] == "ext_unpaid")
            assert on_unpaid["fulfillment_todo"] == "unpaid_order"
            assert on_unpaid["unpaid_order_alert"] is True
            assert on_unpaid["pending_pdd_cid"] == "cid_unpaid"

            sold_map = {x["item_id"]: x for x in s1["sold_items"]}
            need_pdd = sold_map["ext_need_pdd"]
            assert need_pdd["fulfillment_todo"] == "needs_pdd_order"
            assert need_pdd["needs_pdd_order_alert"] is True
            assert need_pdd["pending_pdd_cid"] == "cid_paid"
            assert need_pdd["pending_pdd_peer_nick"] == "实付买家"
            assert need_pdd["pending_pdd_order_id"] == "ord_need_1"
            assert sold_map["ext_refunded"]["fulfillment_todo"] == ""
            assert sold_map["ext_manual_ship"]["fulfillment_todo"] == "shipped"

            # 绑定拼多多单号 waiting_pdd_ship -> 清除“未代拍”红警
            fcol = db.get_collection("xy_pdd_fulfillments")
            fcol.insert_one({
                "fulfillment_id": "pf_test_1",
                "owner": "pdd_alert_u",
                "channel": "xianyu",
                "external_item_id": "ext_need_pdd",
                "cid": "cid_paid",
                "peer_nick": "实付买家",
                "xianyu_order_id": "ord_need_1",
                "pdd_order_sn": "261129-888999",
                "state": "waiting_pdd_ship",
            })
            s2 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s2["pending_pdd_order_count"] == 0
            need_after_bind = next(x for x in s2["sold_items"] if x["item_id"] == "ext_need_pdd")
            assert need_after_bind["fulfillment_todo"] == "waiting_pdd_ship"
            assert need_after_bind["needs_pdd_order_alert"] is False
            assert need_after_bind["pdd_order_sn"] == "261129-888999"

            # 履约异常暂停 -> 转入 fulfillment_paused 提醒处理
            fcol.update_one(
                {"fulfillment_id": "pf_test_1"},
                {"$set": {"state": "paused_error", "last_message": "快递识别不一致"}},
            )
            s3 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s3["fulfillment_paused_count"] == 1
            paused_item = next(x for x in s3["sold_items"] if x["item_id"] == "ext_need_pdd")
            assert paused_item["fulfillment_todo"] == "fulfillment_paused"

            # 完成发货 -> shipped
            fcol.update_one(
                {"fulfillment_id": "pf_test_1"},
                {"$set": {"state": "shipped", "pdd_tracking_number": "YT998877", "pdd_courier_name": "圆通速递"}},
            )
            s4 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s4["pending_pdd_order_count"] == 0
            assert s4["fulfillment_paused_count"] == 0
            shipped_item = next(x for x in s4["sold_items"] if x["item_id"] == "ext_need_pdd")
            assert shipped_item["fulfillment_todo"] == "shipped"
            assert shipped_item["pdd_tracking_number"] == "YT998877"
    finally:
        im.shutdown()
        jr.shutdown(wait=True)


def test_fulfillment_excludes_history_non_pdd_and_supports_ignore_restore(tmp_path):
    """验证历史已完结/无核验旧单、非拼多多货源不误报待代拍，且支持忽略与恢复绑单提醒。"""
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from xianyu_workbench.api import create_app
    from xianyu_workbench.auth import COOKIE_NAME, create_token
    from xianyu_workbench.channel_service import ChannelService
    from xianyu_workbench.channels import ChannelRegistry
    from xianyu_workbench.channels.base import ChannelCapabilities
    from xianyu_workbench.config import WorkbenchConfig
    from xianyu_workbench.im_service import ChannelIMService
    from xianyu_workbench.job_runner import ChannelJobRunner
    from xianyu_workbench.repo import WorkbenchRepository

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    cfg = WorkbenchConfig(
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "up",
        publish_fail_dir=tmp_path / "fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    registry = ChannelRegistry()
    registry.register(adapter)
    owner = "pdd_ignore_u"
    repo.upsert_channel_account(
        owner,
        "xianyu",
        {"bound": True, "online": True, "account_id": adapter.account_id, "nickname": adapter.nickname},
    )

    now = datetime.now(timezone.utc)
    older = now - timedelta(hours=2)

    # 1. 历史已完结旧单（trade_info=None，仅对话系统卡有「你已发货 / 买家已确认收货，交易成功」）
    repo.listings_col.insert_one({
        "owner": owner,
        "listing_id": "xyl_hist_done",
        "platform": "pdd",
        "product_id": "p_hd_1",
        "status": "ready",
        "title": "历史薯条",
        "price": 11.0,
        "images": [],
        "created_at": older,
        "updated_at": now,
    })
    repo._upsert_channel_item(
        owner,
        "xianyu",
        "ext_hist_done",
        set_fields={"status": "sold", "is_online": False, "title": "历史薯条", "price": "11.00", "listing_id": "xyl_hist_done"},
    )
    repo.upsert_channel_item_conversations(
        owner,
        "xianyu",
        "ext_hist_done",
        conversations=[{
            "cid": "cid_hist",
            "peer_user_id": "u_hist",
            "peer_nick": "老买家",
            "last_message_at": older,
            "messages": [
                {"message_id": "m_h1", "sender": "system", "msg_type": "system", "text": "你已发货", "created_at": older},
                {"message_id": "m_h2", "sender": "system", "msg_type": "system", "text": "买家已确认收货，交易成功", "created_at": older},
            ],
        }],
    )

    # 2. 缓存 trade_info 过期但对话后续已有「你已发货」系统消息 -> 不可误报待代拍
    repo._upsert_channel_item(
        owner,
        "xianyu",
        "ext_stale_shipped",
        set_fields={"status": "sold", "is_online": False, "title": "手发可乐", "price": "29.40", "sold_order_id": "ord_stale_1"},
    )
    repo.upsert_channel_item_conversations(
        owner,
        "xianyu",
        "ext_stale_shipped",
        conversations=[{
            "cid": "cid_stale",
            "peer_user_id": "u_stale",
            "peer_nick": "手发哥",
            "last_message_at": now,
            "messages": [
                {"message_id": "m_s1", "sender": "system", "msg_type": "card", "text": "[我已付款，等待你发货]", "created_at": older - timedelta(minutes=10)},
                {"message_id": "m_s2", "sender": "system", "msg_type": "system", "text": "你已发货", "created_at": now},
            ],
        }],
    )
    repo.update_conv_trade_info(
        owner,
        "xianyu",
        "ext_stale_shipped",
        "cid_stale",
        {
            "verified": True,
            "has_order": True,
            "order_id": "ord_stale_1",
            "trade_state": "paid_to_ship",
            "is_paid": True,
            "is_shipped": False,
            "checked_at": older,
        },
    )

    # 3. 京东非拼多多商品即使已付款也绝不进入「待去拼多多代拍」红警
    repo.listings_col.insert_one({
        "owner": owner,
        "listing_id": "xyl_jd_paid",
        "platform": "jd",
        "product_id": "p_jd_1",
        "status": "ready",
        "title": "京造7号电池40节",
        "price": 29.99,
        "images": [],
        "created_at": older,
        "updated_at": now,
    })
    repo._upsert_channel_item(
        owner,
        "xianyu",
        "ext_jd_paid",
        set_fields={"status": "sold", "is_online": False, "title": "京造7号电池40节", "price": "29.99", "listing_id": "xyl_jd_paid", "sold_order_id": "ord_jd_1"},
    )
    repo.upsert_channel_item_conversations(
        owner,
        "xianyu",
        "ext_jd_paid",
        conversations=[{"cid": "cid_jd", "peer_user_id": "u_jd", "peer_nick": "京东买家", "last_message_at": now, "messages": []}],
    )
    repo.update_conv_trade_info(
        owner,
        "xianyu",
        "ext_jd_paid",
        "cid_jd",
        {"verified": True, "has_order": True, "order_id": "ord_jd_1", "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False},
    )

    # 4. 拼多多已付款待代拍商品（支持忽略与恢复，即使未绑拼多多买手号也可忽略）
    repo.listings_col.insert_one({
        "owner": owner,
        "listing_id": "xyl_pdd_paid",
        "platform": "pdd",
        "product_id": "p_pdd_1",
        "status": "ready",
        "title": "可口可乐500ml*18瓶",
        "price": 30.40,
        "images": [],
        "created_at": older,
        "updated_at": now,
    })
    repo._upsert_channel_item(
        owner,
        "xianyu",
        "ext_pdd_paid",
        set_fields={"status": "sold", "is_online": False, "title": "可口可乐500ml*18瓶", "price": "30.40", "listing_id": "xyl_pdd_paid", "sold_order_id": "ord_pdd_1"},
    )
    repo.upsert_channel_item_conversations(
        owner,
        "xianyu",
        "ext_pdd_paid",
        conversations=[{"cid": "cid_pdd", "peer_user_id": "u_pdd", "peer_nick": "可乐买家", "last_message_at": now, "messages": []}],
    )
    repo.update_conv_trade_info(
        owner,
        "xianyu",
        "ext_pdd_paid",
        "cid_pdd",
        {"verified": True, "has_order": True, "order_id": "ord_pdd_1", "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False},
    )

    # 5. 已自动发货订单不可被忽略
    db.get_collection("xy_pdd_fulfillments").insert_one({
        "fulfillment_id": "pf_already_shipped",
        "owner": owner,
        "channel": "xianyu",
        "external_item_id": "ext_shipped_locked",
        "cid": "cid_locked",
        "xianyu_order_id": "ord_shipped_locked",
        "pdd_order_sn": "261129-77788899900",
        "state": "shipped",
    })

    ch_svc = ChannelService(repo, registry)
    jr = ChannelJobRunner(repo, ch_svc)
    im = ChannelIMService(repo, registry, auto_start=False)
    app = create_app(cfg, db=db, channel_registry=registry, channel_service=ch_svc, job_runner=jr, im_service=im)
    try:
        with TestClient(app) as client:
            client.cookies.set(COOKIE_NAME, create_token(owner, cfg.auth_secret))

            s1 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s1["pending_pdd_order_count"] == 1
            sold_map = {x["item_id"]: x for x in s1["sold_items"]}
            assert sold_map["ext_hist_done"]["fulfillment_todo"] == "shipped"
            assert sold_map["ext_stale_shipped"]["fulfillment_todo"] == "shipped"
            assert sold_map["ext_jd_paid"]["fulfillment_todo"] == ""
            assert sold_map["ext_pdd_paid"]["fulfillment_todo"] == "needs_pdd_order"

            # 验证单品历史对无 trade_info 但有已发货/成功消息的旧单也能准确识别为已成交
            hist_res = client.get("/api/items/xyl_hist_done/history").json()["data"]
            assert hist_res["summary"]["paid_count"] == 1

            # 已自动发货订单不可忽略
            locked_res = client.post(
                "/api/pdd-buyer/fulfillments/ignore",
                json={"channel": "xianyu", "external_item_id": "ext_shipped_locked", "cid": "cid_locked", "xianyu_order_id": "ord_shipped_locked"},
            )
            assert locked_res.status_code == 409

            # 忽略拼多多待代拍提醒（无需绑定拼多多账号即可生效）
            ign_res = client.post(
                "/api/pdd-buyer/fulfillments/ignore",
                json={"channel": "xianyu", "external_item_id": "ext_pdd_paid", "cid": "cid_pdd", "xianyu_order_id": "ord_pdd_1"},
            )
            assert ign_res.status_code == 200
            fid = ign_res.json()["data"]["fulfillment_id"]
            assert ign_res.json()["data"]["state"] == "ignored"

            # 无单号连续忽略两件商品不会触发唯一索引冲突
            ign_no_oid_1 = client.post("/api/pdd-buyer/fulfillments/ignore", json={"channel": "xianyu", "external_item_id": "ext_no_oid_a"})
            ign_no_oid_2 = client.post("/api/pdd-buyer/fulfillments/ignore", json={"channel": "xianyu", "external_item_id": "ext_no_oid_b"})
            assert ign_no_oid_1.status_code == 200 and ign_no_oid_2.status_code == 200

            s2 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s2["pending_pdd_order_count"] == 0
            assert s2["pending_fulfillment_attention_count"] == 0
            pdd_after_ign = next(x for x in s2["sold_items"] if x["item_id"] == "ext_pdd_paid")
            assert pdd_after_ign["fulfillment_todo"] == ""
            assert pdd_after_ign["pdd_fulfillment_state"] == "ignored"

            # 恢复绑单提醒
            del_res = client.delete(f"/api/pdd-buyer/fulfillments/{fid}")
            assert del_res.status_code == 200
            s3 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s3["pending_pdd_order_count"] == 1
    finally:
        im.shutdown()
        jr.shutdown(wait=True)


def test_human_read_watermark_ai_reply_distinction_and_reopen_alerts(tmp_path):
    """验证 AI 已回与待回复文案分离、本人标为已看过后免疫闲鱼陈年 redPoint 复活、及新消息再提醒与跨用户隔离。"""
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from xianyu_workbench.api import create_app
    from xianyu_workbench.auth import COOKIE_NAME, create_token
    from xianyu_workbench.channel_service import ChannelService
    from xianyu_workbench.channels import ChannelRegistry
    from xianyu_workbench.channels.base import ChannelCapabilities
    from xianyu_workbench.config import WorkbenchConfig
    from xianyu_workbench.im_service import ChannelIMService
    from xianyu_workbench.job_runner import ChannelJobRunner
    from xianyu_workbench.repo import WorkbenchRepository

    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    cfg = WorkbenchConfig(
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "up",
        publish_fail_dir=tmp_path / "fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    registry = ChannelRegistry()
    registry.register(adapter)
    owner = "read_wm_u"
    repo.upsert_channel_account(
        owner,
        "xianyu",
        {"bound": True, "online": True, "account_id": adapter.account_id, "nickname": adapter.nickname},
    )

    now = datetime.now(timezone.utc)
    t1_ms = int((now - timedelta(minutes=5)).timestamp() * 1000)
    t2_ms = int((now - timedelta(minutes=4)).timestamp() * 1000)
    t3_ms = int((now - timedelta(minutes=1)).timestamp() * 1000)
    t4_ms = int(now.timestamp() * 1000)

    repo._upsert_channel_item(
        owner,
        "xianyu",
        "ext_wm_1",
        set_fields={"status": "online", "is_online": True, "title": "测试气泡可乐", "price": "30.40"},
    )
    # 1. 买家发送 M1 -> 未看 1 条且待回复 1 条
    repo.upsert_channel_item_conversations(
        owner,
        "xianyu",
        "ext_wm_1",
        conversations=[{
            "cid": "cid_wm_1",
            "peer_user_id": "u_wm",
            "peer_nick": "A巧克力",
            "unread_count": 1,
            "last_message_at": now - timedelta(minutes=5),
            "messages": [{
                "message_id": "m_peer_1",
                "client_uuid": "c_peer_1",
                "sender": "peer",
                "msg_type": "text",
                "text": "你好有货吗",
                "created_at_ms": t1_ms,
                "created_at": now - timedelta(minutes=5),
            }],
        }],
    )

    ch_svc = ChannelService(repo, registry)
    jr = ChannelJobRunner(repo, ch_svc)
    im = ChannelIMService(repo, registry, auto_start=False)
    app = create_app(cfg, db=db, channel_registry=registry, channel_service=ch_svc, job_runner=jr, im_service=im)
    try:
        with TestClient(app) as client:
            client.cookies.set(COOKIE_NAME, create_token(owner, cfg.auth_secret))

            s1 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s1["total_unread_messages"] == 1
            assert s1["total_awaiting_reply"] == 1
            assert s1["online_items"][0]["awaiting_reply_count"] == 1

            # 2. AI 自动回复 M2（reply_source="auto"）-> 绝不代劳标为本人已看，但 awaiting_reply 清零（显示 AI已回·待看）
            repo.append_channel_item_message(
                owner,
                "xianyu",
                "ext_wm_1",
                "cid_wm_1",
                {
                    "message_id": "-tmp_auto_1",
                    "client_uuid": "-tmp_auto_1",
                    "sender": "me",
                    "msg_type": "text",
                    "text": "在的 有货直接拍就行",
                    "created_at_ms": t2_ms,
                    "created_at": now - timedelta(minutes=4),
                    "delivery_status": "sending",
                    "reply_source": "auto",
                },
            )
            repo.update_channel_item_message_status(
                owner,
                "xianyu",
                "ext_wm_1",
                "cid_wm_1",
                "-tmp_auto_1",
                delivery_status="sent",
                message_id="m_auto_2",
                created_at_ms=t2_ms,
            )

            s2 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s2["total_unread_messages"] == 1
            assert s2["total_awaiting_reply"] == 0
            assert s2["online_items"][0]["awaiting_reply_count"] == 0
            convs2 = client.get("/api/channels/xianyu/items/ext_wm_1/conversations").json()["data"]
            assert convs2["unread_message_count"] == 1
            assert convs2["awaiting_reply_count"] == 0
            assert convs2["conversations"][0]["awaiting_reply"] is False
            assert convs2["conversations"][0]["human_read_at"] == ""

            # 跨用户无权标为已读
            stranger_res = client.post(
                "/api/channels/xianyu/items/ext_wm_1/conversations/cid_wm_1/read",
                cookies={COOKIE_NAME: create_token("stranger_wm", cfg.auth_secret)},
            )
            assert stranger_res.status_code == 404

            # 3. 卖家本人点击「✓ 标为已看过」-> 红点归零，并免疫后续闲鱼服务端 redPoint=1 重复推送
            read_res = client.post("/api/channels/xianyu/items/ext_wm_1/conversations/cid_wm_1/read")
            assert read_res.status_code == 200
            read_data = read_res.json()["data"]
            assert read_data["unread_message_count"] == 0
            assert read_data["awaiting_reply_count"] == 0
            assert read_data["conversation"]["human_read_at"] != ""

            repo.upsert_channel_item_conversations(
                owner,
                "xianyu",
                "ext_wm_1",
                conversations=[{
                    "cid": "cid_wm_1",
                    "peer_user_id": "u_wm",
                    "peer_nick": "A巧克力",
                    "unread_count": 1,
                    "last_message_at": now - timedelta(minutes=4),
                    "messages": [],
                }],
            )
            s3 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s3["total_unread_messages"] == 0
            assert s3["total_awaiting_reply"] == 0

            # 4. 水位线之后买家又发来一条新消息 M3 -> 精确重新触发 1 条未看且待回复（忽略闲鱼累计 5 条）
            repo.upsert_channel_item_conversations(
                owner,
                "xianyu",
                "ext_wm_1",
                conversations=[{
                    "cid": "cid_wm_1",
                    "peer_user_id": "u_wm",
                    "peer_nick": "A巧克力",
                    "unread_count": 5,
                    "last_message_at": now - timedelta(minutes=1),
                    "messages": [{
                        "message_id": "m_peer_3",
                        "client_uuid": "c_peer_3",
                        "sender": "peer",
                        "msg_type": "text",
                        "text": "什么时候发货呀",
                        "created_at_ms": t3_ms,
                        "created_at": now - timedelta(minutes=1),
                    }],
                }],
            )
            s4 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s4["total_unread_messages"] == 1
            assert s4["total_awaiting_reply"] == 1

            # 5. 真人卖家手动回复 M4 -> 自动推进人类已读水位线，红点清零且继续防复活
            repo.append_channel_item_message(
                owner,
                "xianyu",
                "ext_wm_1",
                "cid_wm_1",
                {
                    "message_id": "-tmp_human_1",
                    "client_uuid": "-tmp_human_1",
                    "sender": "me",
                    "msg_type": "text",
                    "text": "今天下午安排发出",
                    "created_at_ms": t4_ms,
                    "created_at": now,
                    "delivery_status": "sending",
                    "reply_source": "human",
                },
            )
            repo.update_channel_item_message_status(
                owner,
                "xianyu",
                "ext_wm_1",
                "cid_wm_1",
                "-tmp_human_1",
                delivery_status="sent",
                message_id="m_human_4",
                created_at_ms=t4_ms,
            )
            repo.upsert_channel_item_conversations(
                owner,
                "xianyu",
                "ext_wm_1",
                conversations=[{
                    "cid": "cid_wm_1",
                    "peer_user_id": "u_wm",
                    "peer_nick": "A巧克力",
                    "unread_count": 5,
                    "last_message_at": now,
                    "messages": [],
                }],
            )
            s5 = client.get("/api/channels/xianyu/selling").json()["data"]
            assert s5["total_unread_messages"] == 0
            assert s5["total_awaiting_reply"] == 0
    finally:
        im.shutdown()
        jr.shutdown(wait=True)


def test_persist_cloud_detail_url_in_listings_and_channel_items(tmp_path):
    """xy_listings 与 xy_channel_items 应统一持久化 main_item_code 与 cloud_detail_url，并在启动时幂等回填。"""
    from fastapi.testclient import TestClient
    from xianyu_workbench.auth import COOKIE_NAME, create_token
    from xianyu_workbench.bridge import encode_main_site_item_code

    db = _MemoryDB()
    owner = "site_link_u"
    now = datetime.datetime.now(datetime.timezone.utc)

    db.get_collection("products").insert_one({
        "platform": "pdd",
        "product_id": "99887766",
        "goods_sign": "E9r_test_sign",
        "name": "测试拼多多爆款蓝牙耳机",
        "price": 19.9,
        "is_valid": True,
    })
    db.get_collection("products").insert_one({
        "platform": "taobao",
        "product_id": "tb_123456",
        "name": "测试淘宝高品质机械键盘",
        "price": 88.0,
        "is_valid": True,
    })

    # 1. 插入无 main_item_code / cloud_detail_url 的历史遗留文档，验证启动/显式回填
    db.get_collection("xy_listings").insert_one({
        "listing_id": "xyl_legacy_pdd",
        "owner": owner,
        "platform": "pdd",
        "product_id": "99887766",
        "status": "ready",
        "title": "历史拼多多耳机",
        "price": 29.9,
        "created_at": now,
        "updated_at": now,
    })
    for ch_doc in [
        {
            "owner": owner,
            "channel": "xianyu",
            "external_item_id": "ext_legacy_explicit",
            "listing_id": "xyl_legacy_pdd",
            "status": "online",
            "is_online": True,
            "title": "历史显式关联耳机",
            "price": "29.90",
            "updated_at": now,
        },
        {
            "owner": owner,
            "channel": "xianyu",
            "external_item_id": "ext_manual_bind",
            "status": "online",
            "is_online": True,
            "title": "等待人工绑定的闲鱼商品",
            "price": "31.00",
            "updated_at": now,
        },
        {
            "owner": owner,
            "channel": "xianyu",
            "external_item_id": "ext_title_matched",
            "status": "online",
            "is_online": True,
            "title": "高颜值客制化机械键盘 现货秒发",
            "price": "118.00",
            "updated_at": now,
        },
    ]:
        db.get_collection("xy_channel_items").insert_one(ch_doc)

    repo = WorkbenchRepository(db)
    cfg = WorkbenchConfig(
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "shots",
        upload_dir=tmp_path / "up",
        publish_fail_dir=tmp_path / "fail",
        channel_profiles_dir=tmp_path / "profiles",
    )
    adapter = _FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)
    adapter.capabilities = ChannelCapabilities(
        qr_login=True,
        status_check=True,
        sync_selling=True,
        auto_publish=True,
        auto_downshelf=True,
        im_messaging=True,
    )
    adapter.online_state = True
    registry = ChannelRegistry()
    registry.register(adapter)
    repo.upsert_channel_account(
        owner,
        "xianyu",
        {"bound": True, "online": True, "account_id": adapter.account_id, "nickname": adapter.nickname},
    )

    ch_svc = ChannelService(repo, registry)
    jr = ChannelJobRunner(repo, ch_svc)
    im = ChannelIMService(repo, registry, auto_start=False)
    # create_app 在挂载 db 时会自动执行启动期幂等回填
    app = create_app(cfg, db=db, channel_registry=registry, channel_service=ch_svc, job_runner=jr, im_service=im)
    try:
        from xianyu_workbench.bridge import encode_main_site_item_code

        expected_pdd_code = encode_main_site_item_code("pdd", "99887766", "E9r_test_sign")
        expected_pdd_url = f"https://www.shop.easyeverything.cn/detail?item={expected_pdd_code}"
        expected_tb_code = encode_main_site_item_code("taobao", "tb_123456")
        expected_tb_url = f"https://www.shop.easyeverything.cn/detail?item={expected_tb_code}"
        assert expected_pdd_code.startswith("p1_")
        assert expected_tb_code.startswith("p1_")

        legacy_lst = db.get_collection("xy_listings").find_one({"listing_id": "xyl_legacy_pdd"})
        assert legacy_lst["main_item_code"] == expected_pdd_code
        assert legacy_lst["cloud_detail_url"] == expected_pdd_url

        legacy_ch = db.get_collection("xy_channel_items").find_one({"external_item_id": "ext_legacy_explicit"})
        assert legacy_ch["main_item_code"] == expected_pdd_code
        assert legacy_ch["cloud_detail_url"] == expected_pdd_url

        # 2. 新增 listing（upsert_listing）直接落库两字段
        repo.upsert_listing(
            owner,
            "taobao",
            "tb_123456",
            set_fields={
                "status": "ready",
                "title": "高颜值客制化机械键盘 现货秒发",
                "price": 118.0,
                "updated_at": now,
            },
            set_on_insert={
                "listing_id": "xyl_new_tb",
                "created_at": now,
            },
        )
        new_lst = db.get_collection("xy_listings").find_one({"listing_id": "xyl_new_tb"})
        assert new_lst["main_item_code"] == expected_tb_code
        assert new_lst["cloud_detail_url"] == expected_tb_url

        # 3. 渠道发布记录（record_channel_publication）直接落库两字段
        repo.record_channel_publication(
            owner,
            "xianyu",
            listing_id="xyl_new_tb",
            external_item_id="ext_pub_direct",
            item_url="https://www.goofish.com/item?id=ext_pub_direct",
            title="高颜值客制化机械键盘 现货秒发",
            price=118.0,
        )
        pub_doc = db.get_collection("xy_channel_items").find_one({"external_item_id": "ext_pub_direct"})
        assert pub_doc["main_item_code"] == expected_tb_code
        assert pub_doc["cloud_detail_url"] == expected_tb_url

        with TestClient(app) as client:
            client.cookies.set(COOKIE_NAME, create_token(owner, cfg.auth_secret))

            # 4. 手工绑定渠道商品到 PDD listing，立即持久化到 xy_channel_items
            link_res = client.post(
                "/api/channels/xianyu/selling/ext_manual_bind/link",
                json={"listing_id": "xyl_legacy_pdd"},
            )
            assert link_res.status_code == 200
            manual_doc = db.get_collection("xy_channel_items").find_one({"external_item_id": "ext_manual_bind"})
            assert manual_doc["main_item_code"] == expected_pdd_code
            assert manual_doc["cloud_detail_url"] == expected_pdd_url

            # 5. 获取在售快照，标题匹配的 ext_title_matched 也同步持久化到 xy_channel_items 并返回接口字段
            selling_res = client.get("/api/channels/xianyu/selling")
            assert selling_res.status_code == 200
            online_items = selling_res.json()["data"]["online_items"]
            by_ext = {x["external_item_id"]: x for x in online_items}
            assert by_ext["ext_title_matched"]["main_item_code"] == expected_tb_code
            assert by_ext["ext_title_matched"]["linked_main_item_code"] == expected_tb_code
            assert by_ext["ext_title_matched"]["cloud_detail_url"] == expected_tb_url
            assert by_ext["ext_title_matched"]["linked_cloud_detail_url"] == expected_tb_url

            title_doc = db.get_collection("xy_channel_items").find_one({"external_item_id": "ext_title_matched"})
            assert title_doc["main_item_code"] == expected_tb_code
            assert title_doc["cloud_detail_url"] == expected_tb_url

            # 6. 选品台 listing 详情接口同步暴露 cloud_detail_url
            lst_res = client.get("/api/items/xyl_new_tb")
            assert lst_res.status_code == 200
            assert lst_res.json()["data"]["main_item_code"] == expected_tb_code
            assert lst_res.json()["data"]["cloud_detail_url"] == expected_tb_url
    finally:
        im.shutdown()
        jr.shutdown(wait=True)



















