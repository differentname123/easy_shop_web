# -*- coding: utf-8 -*-
"""帮拍选品工作台 V2 端到端离线单元测试（高内聚低耦合 · 零历史包袱）。"""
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
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient
from PIL import Image
from pymongo.errors import DuplicateKeyError, WriteError

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from xianyu_workbench.api import create_app
from xianyu_workbench.auth import hash_password
from xianyu_workbench.auto_reply import AutoReplyService, PAID_NOTICE_TEXT
from xianyu_workbench.channels import ChannelRegistry
from xianyu_workbench.channels.base import (
    ChannelAccountStatus,
    ChannelCapabilities,
    ChannelSyncResult,
    QrLoginSnapshot,
    SellingChannel,
)
from xianyu_workbench.client.im_ws import XianyuIMHub, _AccountRuntime, normalize_lwp_message
from xianyu_workbench.client.seller import _prepare_local_image_files, sanitize_content, validate_reply_text
from xianyu_workbench.config import WorkbenchConfig
from xianyu_workbench.events import (
    EVENT_IM_CONVERSATIONS_SYNCED,
    EVENT_ORDER_PAID,
    EVENT_SHELF_POST_SOLD,
    EventBus,
)
from xianyu_workbench.im_service import ChannelIMService
from xianyu_workbench.order_service import OrderService
from xianyu_workbench.repo import WorkbenchRepository, reset_v2_operational_collections
from xianyu_workbench.run import cmd_create_user, cmd_list_users, cmd_reset_password
from xianyu_workbench.service import WorkbenchService
from xianyu_workbench.shelf_service import ShelfService
from xianyu_workbench.upstream_guard import UpstreamGuard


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
                elif op == "$lte":
                    if val is None or val > target:
                        return False
                elif op == "$ne":
                    if val == target:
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
            "xy_channels": _MemoryCollection(),
            "xy_listings": _MemoryCollection(),
            "xy_posts": _MemoryCollection(),
            "xy_conversations": _MemoryCollection(),
            "xy_orders": _MemoryCollection(),
            "xy_jobs": _MemoryCollection(),
            "xy_logs": _MemoryCollection(),
            "xy_pdd_accounts": _MemoryCollection(),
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

    def list_collection_names(self):
        return list(self.cols.keys())


class _FakeChannelAdapter(SellingChannel):
    """用于验证渠道低耦合插件化、扫码全流程与上下架管道的可控内存适配器。"""

    def __init__(
        self,
        profiles_root: Path,
        *,
        channel_code: str = "xianyu",
        channel_name: str = "闲鱼",
        auto_publish: bool = False,
        auto_downshelf: bool = False,
        im_messaging: bool = True,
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
            im_messaging=im_messaging,
        )
        self.qr_poll_sequence = ["waiting_scan", "waiting_scan", "scanned", "success"]
        self._poll_idx: Dict[str, int] = {}
        self.online_state = False
        self.account_id = "unb_888999"
        self.nickname = "小王好价帮拍"
        self.online_items: List[Dict[str, Any]] = []
        self.sold_items: List[Dict[str, Any]] = []
        self.abnormal_items: List[Dict[str, Any]] = []
        self.shutdown_called = False
        self.cancelled_sessions = []
        self._pub_seq = 100
        self.published_calls: List[Any] = []
        self.published_payloads: List[Dict[str, Any]] = []
        self.downshelved_calls: List[str] = []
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
            checked_at="2026-11-29T10:00:00Z",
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
            synced_at="2026-11-29T10:01:00Z",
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


def _build_env(
    tmp_path: Path,
    *,
    ai_generator=None,
    adapters=None,
    single_verifier=None,
    batch_verifier=None,
    hub=None,
    reply_ai_fn=None,
):
    db = _MemoryDB()
    cfg = WorkbenchConfig(
        auth_secret="test_secret_v2_123456",
        data_dir=tmp_path / "data",
        screenshot_dir=tmp_path / "data" / "eval_screenshots",
        upload_dir=tmp_path / "data" / "uploads",
        publish_fail_dir=tmp_path / "data" / "publish_failures",
        channel_profiles_dir=tmp_path / "data" / "channel_profiles",
        deal_image_dir=tmp_path / "deal_images",
        default_official_image_count=3,
        max_images_per_listing=9,
    )
    for d in (cfg.screenshot_dir, cfg.upload_dir, cfg.publish_fail_dir, cfg.channel_profiles_dir, cfg.deal_image_dir):
        d.mkdir(parents=True, exist_ok=True)

    repo = WorkbenchRepository(db)
    repo.ensure_indexes()
    bus = EventBus()
    guard = UpstreamGuard(
        repo,
        single_verifier=single_verifier or (lambda *a, **kw: {"ok": True, "live_price": 49.0}),
        batch_verifier=batch_verifier or (lambda *a, **kw: {}),
    )
    svc = WorkbenchService(repo, cfg, ai_generator=(ai_generator or _default_offline_ai))
    registry = ChannelRegistry()
    if adapters is None:
        adapters = [_FakeChannelAdapter(cfg.channel_profiles_dir, auto_publish=True, auto_downshelf=True)]
    for ad in adapters:
        registry.register(ad)

    im_svc = ChannelIMService(repo, registry, bus, hub=hub, auto_start=False)
    order_svc = OrderService(repo, im_svc, bus)
    shelf_svc = ShelfService(repo, registry, guard, bus, op_delay_range=(0.0, 0.0))
    auto_reply_svc = AutoReplyService(
        repo,
        im_svc,
        order_svc,
        guard,
        bus,
        ai_generator=(reply_ai_fn or (lambda _p: {"status": "✅ 成功", "content": "全新未拆封，现在还有现货，可直接拍。"})),
        min_reply_delay_sec=0.0,
        ai_retry_delay_sec=0.0,
        multi_msg_gap_sec=0.0,
    )

    app = create_app(
        cfg,
        db=db,
        event_bus=bus,
        upstream_guard=guard,
        service=svc,
        channel_registry=registry,
        shelf_service=shelf_svc,
        im_service=im_svc,
        order_service=order_svc,
        auto_reply_service=auto_reply_svc,
    )
    return {
        "db": db,
        "cfg": cfg,
        "repo": repo,
        "bus": bus,
        "guard": guard,
        "svc": svc,
        "registry": registry,
        "shelf": shelf_svc,
        "im": im_svc,
        "orders": order_svc,
        "auto_reply": auto_reply_svc,
        "app": app,
    }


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


def test_cli_user_management_and_v2_clean_reset(tmp_path):
    env = _build_env(tmp_path)
    db, repo = env["db"], env["repo"]
    db.cols["users"].docs.append({"uid": "u_d41eadbe", "phone": "15310625037"})

    created = cmd_create_user(repo, username="15310625037", password="secret123", bind_phone="15310625037")
    assert created["bound_shop_uid"] == "u_d41eadbe"
    assert len(cmd_list_users(repo)) == 1
    assert cmd_reset_password(repo, username="15310625037", password="123456") is True

    # 造一些 V1 遗留表和 V2 运营表数据，测试 reset_v2_operational_collections 零包袱清理且保留主站/账号表
    db.get_collection("xy_channel_items").insert_one({"owner": "15310625037", "item_id": "old_1"})
    db.get_collection("xy_channel_jobs").insert_one({"job_id": "old_job_1"})
    db.get_collection("xy_listings").insert_one({"listing_id": "xyl_1"})
    db.get_collection("xy_posts").insert_one({"external_item_id": "p_1"})
    db.get_collection("xy_conversations").insert_one({"cid": "1@goofish"})
    db.get_collection("xy_orders").insert_one({"cid": "1@goofish"})
    db.get_collection("xy_channels").insert_one({"owner": "15310625037", "channel": "xianyu", "bound": True})
    db.get_collection("products").insert_one({"platform": "jd", "product_id": "100"})

    summary = reset_v2_operational_collections(db)
    assert summary["xy_channel_items"] == 1
    assert summary["xy_channel_jobs"] == 1
    assert summary["xy_listings"] == 1
    assert summary["xy_posts"] == 1
    assert summary["xy_conversations"] == 1
    assert summary["xy_orders"] == 1
    # 账号、渠道绑定、主站底表完好无损
    assert db.get_collection("xy_users").count_documents() == 1
    assert db.get_collection("xy_channels").count_documents() == 1
    assert db.get_collection("users").count_documents() == 1
    assert db.get_collection("products").count_documents() == 1


def test_copywriting_preserves_attractive_words_and_original_jpeg_bytes(tmp_path):
    # 1. 不再把 最便宜/顶级/极品/专柜正品 改写成 性价比不错/高品质；但严格拦截违禁黑话与平台导流词
    clean_title, clean_desc, _ = sanitize_content(
        "专柜正品 顶级好货 最便宜清仓🎉 加我wx拼多多代发 https://u.jd.com/abc",
        "京东同款比价低价描述",
    )
    assert "专柜正品" in clean_title
    assert "顶级" in clean_title
    assert "最便宜" in clean_title
    assert "拼多多" not in clean_title
    assert "京东" not in clean_desc
    assert "https://" not in clean_title
    assert "🎉" not in clean_title

    import pytest
    with pytest.raises(ValueError):
        sanitize_content("加微信联系下单", "描述正常")

    # 2. 图片文件准备不再追加 b"\xff\xfe" MD5 扰动字节
    raw_b64 = _make_jpeg_base64()
    raw_bytes = base64.b64decode(raw_b64.split(",", 1)[1])
    up_dir = tmp_path / "uploads"
    up_dir.mkdir(parents=True, exist_ok=True)
    img_path = up_dir / "sample.jpg"
    img_path.write_bytes(raw_bytes)
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    files = _prepare_local_image_files([str(img_path)], str(out_dir))
    try:
        assert Path(files[0]).read_bytes() == raw_bytes
    finally:
        for f in files:
            Path(f).unlink(missing_ok=True)


def test_upstream_guard_two_modes_and_deal_expiry_fallback(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    live_calls = []

    def verifier(platform, product_id, goods_sign="", *, caller_mode="background"):
        live_calls.append((platform, product_id, caller_mode))
        return {"ok": True, "live_price": 59.0}

    env = _build_env(tmp_path, single_verifier=verifier)
    db, repo, guard = env["db"], env["repo"], env["guard"]

    # 过期线报 -> 应回落到官方价 official_live_price=55.0，且当闲鱼售价 50.0 < 55.0 时报倒挂
    expired_prod = {
        "platform": "jd",
        "product_id": "jd_exp",
        "price": 69.0,
        "activity_price": 55.0,
        "updated_at": now - datetime.timedelta(minutes=5),
        "deal_info": {
            "is_deal_tip": True,
            "deal_price": 39.9,
            "official_price": 55.0,
            "expire_time": now - datetime.timedelta(minutes=1),
        },
    }
    db.get_collection("products").insert_one(expired_prod)
    listing = repo.upsert_listing(
        "alice",
        "jd",
        "jd_exp",
        set_fields={
            "price": 50.0,
            "upstream_price": 39.9,
            "title": "过期线报测试",
            "description": "测试",
            "images": [{"url": "https://img.jd.com/a.jpg"}],
        },
        set_on_insert={"listing_id": "xyl_exp"},
    )

    # 模式 A（读缓存零联网）
    cached = guard.check_cached(listing, expired_prod)
    assert live_calls == []
    assert cached["live_price"] == 55.0
    assert cached["official_live_price"] == 55.0
    assert cached["is_active_deal"] is False
    assert cached["price_inverted_alert"] is True

    # 模式 B（强联网实测并写回 upstream_check，新官方实价 59.0 覆盖旧记录）
    live = guard.check_live("alice", listing, caller_mode="foreground")
    assert len(live_calls) == 1
    assert live["live_price"] == 59.0
    assert live["price_inverted_alert"] is True
    saved_listing = repo.get_listing_by_id("alice", "xyl_exp")
    assert saved_listing["upstream_cache"]["official_live_price"] == 59.0


def test_unified_publish_gate_blocks_manual_inversion_and_reconcile(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    live_map = {"jd_bad": {"ok": True, "live_price": 80.0}, "jd_good": {"ok": True, "live_price": 30.0}}

    def single_ver(_plat, pid, _gs="", *, caller_mode="background"):
        return live_map[pid]

    def batch_ver(entries, *, caller_mode="foreground"):
        return {(p, pid): live_map[pid] for p, pid, _gs in entries}

    env = _build_env(tmp_path, single_verifier=single_ver, batch_verifier=batch_ver)
    db, repo, app = env["db"], env["repo"], env["app"]
    adapter = env["registry"].get("xianyu")
    adapter.online_state = True
    repo.create_user("alice", hash_password("pass123"))

    db.get_collection("products").insert_one({"platform": "jd", "product_id": "jd_bad", "activity_price": 40.0, "updated_at": now})
    db.get_collection("products").insert_one({"platform": "jd", "product_id": "jd_good", "activity_price": 30.0, "updated_at": now})

    bad = repo.upsert_listing(
        "alice",
        "jd",
        "jd_bad",
        set_fields={
            "status": "ready",
            "title": "倒挂测试商品",
            "description": "描述",
            "price": 55.0,
            "upstream_price": 40.0,
            "images": [{"url": _make_jpeg_base64(), "origin": "manual"}],
            "auto_reply_enabled": True,
            "auto_republish_enabled": True,
        },
        set_on_insert={"listing_id": "xyl_bad"},
    )
    good = repo.upsert_listing(
        "alice",
        "jd",
        "jd_good",
        set_fields={
            "status": "ready",
            "title": "正常测试商品",
            "description": "描述",
            "price": 45.0,
            "upstream_price": 30.0,
            "images": [{"url": _make_jpeg_base64(), "origin": "manual"}],
            "auto_reply_enabled": True,
            "auto_republish_enabled": False,
        },
        set_on_insert={"listing_id": "xyl_good"},
    )

    # 店铺里还有 1 个未关联的外部帖子
    adapter.online_items = [{"item_id": "ext_manual_1", "title": "老李自发耳机", "price": "199.00", "is_online": True}]

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200

        # 1. 手动上架也必须过货源守门员：jd_bad 实时涨价至 80 > 55 -> 拒绝上架并记录 last_publish_error
        r_pub = client.post("/api/channels/xianyu/publish", json={"listing_id": bad["listing_id"]})
        assert r_pub.status_code == 202
        job = _wait_job(client, "xianyu", r_pub.json()["data"]["job"]["job_id"])
        assert job["status"] == "failed"
        assert adapter.published_calls == []
        bad_after = client.get(f"/api/items/{bad['listing_id']}").json()["data"]
        assert bad_after["last_publish_error"]["error_code"] == "BLOCKED_PRICE_INVERTED"

        # 2. 对账预览仅纳入待架/在售显式关联，绝不误下架未关联外部帖子 ext_manual_1
        prev = client.post("/api/channels/xianyu/reconcile/preview", json={"refresh": True, "scan_upstream": True}).json()["data"]
        assert any(p["listing_id"] == good["listing_id"] for p in prev["to_publish"])
        assert prev["to_downshelf"] == []
        posts = client.get("/api/channels/xianyu/posts").json()["data"]["items"]
        assert posts[0]["link_state"] == "external"

        # 3. 上架正常商品 good 成功
        r_good = client.post("/api/channels/xianyu/publish", json={"listing_id": good["listing_id"]})
        job_g = _wait_job(client, "xianyu", r_good.json()["data"]["job"]["job_id"])
        assert job_g["status"] == "completed"
        assert adapter.published_calls == [good["listing_id"]]

        # 4. 旧全局开关接口彻底废除 (404)
        assert client.post("/api/channels/xianyu/auto-reply", json={"enabled": True}).status_code == 404
        assert client.post("/api/channels/xianyu/auto-republish", json={"enabled": True}).status_code == 404


def test_im_order_auto_reply_and_republish_event_chain(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    head_state = {
        "order_state": "unpaid",
    }
    ai_seen_prompts: List[str] = []

    def fake_headinfo(item_id, cid, *, cookies=None, desktop_ua=""):
        if head_state["order_state"] == "unpaid":
            return {
                "ok": True,
                "trade_info": {
                    "verified": True,
                    "has_order": True,
                    "order_id": "900111222",
                    "trade_state": "unpaid",
                    "status_name": "等待买家付款",
                    "tips": "等待买家付款",
                    "actions": [],
                    "is_paid": False,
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
                "order_id": "900111222",
                "trade_state": "paid_to_ship",
                "status_name": "买家已付款",
                "tips": "等待卖家发货",
                "actions": [{"name": "去发货", "tradeAction": "LOGISTICS_SEND"}],
                "is_paid": True,
                "is_shipped": False,
                "is_refunding": False,
                "is_closed": False,
            },
        }

    sent_texts: List[tuple] = []

    hub = XianyuIMHub(headinfo_fn=fake_headinfo)
    hub._ensure_loop()
    rt = _AccountRuntime(
        account_key="xianyu::alice",
        profile_dir=str(tmp_path / "profiles" / "xianyu" / "alice"),
        owner="alice",
        channel="xianyu",
        on_conversations=lambda *_: None,
        on_state_change=lambda *_: None,
        state="online",
        credentials={"cookies": {"_m_h5_tk": "tok"}, "desktop_ua": "UA"},
    )
    with hub._guard:
        hub._accounts["xianyu::alice"] = rt
    hub.send_message = lambda *a, **kw: sent_texts.append((a, kw)) or {"ok": True, "message_id": "m_ai_1"}
    hub.mark_read = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("绝不可调用闲鱼服务端已读清空手机红点！"))

    def fake_ai_reply(prompt: str) -> Dict[str, Any]:
        ai_seen_prompts.append(prompt)
        return {
            "status": "✅ 成功",
            "content": json.dumps({"reply": "有现货，拍下后今天就能安排发货。", "reason": "常规库存咨询"}, ensure_ascii=False),
        }

    env = _build_env(
        tmp_path,
        single_verifier=lambda *a, **kw: {"ok": True, "live_price": 20.0},
        hub=hub,
        reply_ai_fn=fake_ai_reply,
    )
    db, repo, im_svc, order_svc, shelf_svc, app = (
        env["db"],
        env["repo"],
        env["im"],
        env["orders"],
        env["shelf"],
        env["app"],
    )
    adapter = env["registry"].get("xianyu")
    adapter.online_state = True
    repo.create_user("alice", hash_password("pass123"))
    repo.upsert_channel_account("alice", "xianyu", {"bound": True, "online": True, "im_state": "online"})

    # 准备 1 个 JD 商品（允许自动回复 & 自动补架）和 1 个 PDD 商品
    db.get_collection("products").insert_one({"platform": "jd", "product_id": "jd_1", "activity_price": 20.0, "updated_at": now})
    db.get_collection("products").insert_one({"platform": "pdd", "product_id": "pdd_1", "activity_price": 20.0, "updated_at": now})

    jd_lst = repo.upsert_listing(
        "alice",
        "jd",
        "jd_1",
        set_fields={
            "status": "ready",
            "title": "京东百亿好价",
            "description": "全新未拆封",
            "price": 35.0,
            "upstream_price": 20.0,
            "images": [{"url": _make_jpeg_base64(), "origin": "manual"}],
            "auto_reply_enabled": True,
            "auto_republish_enabled": True,
        },
        set_on_insert={"listing_id": "xyl_jd_1"},
    )
    pdd_lst = repo.upsert_listing(
        "alice",
        "pdd",
        "pdd_1",
        set_fields={
            "status": "ready",
            "title": "拼多多好价",
            "description": "百亿补贴",
            "price": 35.0,
            "upstream_price": 20.0,
            "images": [{"url": _make_jpeg_base64(), "origin": "manual"}],
            "auto_reply_enabled": True,
            "auto_republish_enabled": False,
        },
        set_on_insert={"listing_id": "xyl_pdd_1"},
    )

    repo.upsert_post("alice", "xianyu", "item_jd", set_fields={"listing_id": jd_lst["listing_id"], "status": "online", "title": "京东百亿好价", "price": "35.00"})
    repo.upsert_post("alice", "xianyu", "item_pdd", set_fields={"listing_id": pdd_lst["listing_id"], "status": "online", "title": "拼多多好价", "price": "35.00"})

    # 1. 协议层消息识别（区分 system / card / text），且未读数完全按本地水位计算、绝不消除手机红点
    now_ms = int(time.time() * 1000)
    b64_custom = base64.b64encode(
        json.dumps({"contentType": 99, "title": "买家已拍下"}, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    card_msg = normalize_lwp_message(
        {
            "messageId": "msg_card_1",
            "createAt": now_ms - 2000,
            "extension": {"senderUserId": "1001"},
            "content": {"contentType": 101, "custom": {"summary": "买家已拍下，待付款", "data": b64_custom}},
        },
        "seller",
    )
    assert card_msg is not None and card_msg["msg_type"] == "card"
    text_msg = {
        "message_id": "msg_txt_1",
        "sender": "peer",
        "msg_type": "text",
        "text": "请问有货吗，多久发货？",
        "created_at_ms": now_ms - 1000,
    }
    im_svc._on_conversations_sync(
        "xianyu::alice",
        [
            {
                "cid": "1001@goofish",
                "external_item_id": "item_jd",
                "peer_user_id": "1001",
                "peer_nick": "小明",
                "unread_count": 1,
                "messages": [text_msg],
            }
        ],
    )
    # 等待 AI 回复（由于有未付订单存在，prompt 中必须包含真实订单状态 "等待买家付款"）
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not sent_texts:
        time.sleep(0.01)
    assert len(sent_texts) == 1
    assert "等待买家付款" in ai_seen_prompts[0]

    # 标记本地网页已读（仅写本地 unread_count=0 / human_read_watermark_ms，绝不调 hub.mark_read）
    read_res = im_svc.mark_conversation_read("alice", "xianyu", "1001@goofish")
    assert read_res["conversation"]["unread_count"] == 0

    # 2. 主动防漏单心跳（模拟买家静默付款后无新消息 -> 60s 心跳抓取未结待付款订单 -> 状态跃迁 paid -> 触发 JD 自动补架，但不进拼多多单号催填！）
    head_state["order_state"] = "paid"
    repo.orders_col.update_one(
        {"owner": "alice", "channel": "xianyu", "cid": "1001@goofish"},
        {"$set": {"checked_at": now - datetime.timedelta(seconds=120)}},
    )
    order_svc.run_maintenance_tick("alice", "xianyu")
    deadline = time.monotonic() + 3.0
    jd_order = None
    while time.monotonic() < deadline:
        jd_order = order_svc.get_order("alice", "xianyu", "1001@goofish")
        if jd_order and jd_order.get("is_paid"):
            break
        time.sleep(0.01)
    assert jd_order is not None and jd_order["is_paid"] is True
    assert jd_order["fulfillment_state"] == "not_required"  # 京东绝不要求填拼多多单号！

    # 等待 ShelfService 串行队列执行完自动补架
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if jd_lst["listing_id"] in adapter.published_calls:
            break
        time.sleep(0.01)
    assert jd_lst["listing_id"] in adapter.published_calls

    # 3. 拼多多货源收到卡片付款事件 -> 自动进入 needs_pdd_order，并进入 /api/workbench/overview 待办
    im_svc._on_conversations_sync(
        "xianyu::alice",
        [
            {
                "cid": "2002@goofish",
                "external_item_id": "item_pdd",
                "peer_user_id": "2002",
                "peer_nick": "拼单买家",
                "unread_count": 1,
                "messages": [card_msg],
            }
        ],
    )
    deadline = time.monotonic() + 3.0
    pdd_order = None
    while time.monotonic() < deadline:
        pdd_order = order_svc.get_order("alice", "xianyu", "2002@goofish")
        if pdd_order and pdd_order.get("is_paid"):
            break
        time.sleep(0.01)
    assert pdd_order is not None and pdd_order["is_paid"] is True
    assert pdd_order["fulfillment_state"] == "not_required"

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        ov = client.get("/api/workbench/overview").json()["data"]
        assert ov["counts"]["fulfillment_todos"] == 2
        assert ov["counts"]["order_reminders"] == 2
        assert ov["counts"]["active_orders"] == 2
        assert {x["cid"] for x in ov["active_orders"]} == {"1001@goofish", "2002@goofish"}
        assert {x["cid"] for x in ov["fulfillment_todos"]} == {"1001@goofish", "2002@goofish"}
        assert ov["counts"]["chats_attention"] >= 1
        logs = client.get("/api/channels/xianyu/logs?kind=all").json()["data"]["logs"]
        assert any(l["kind"] == "ai_reply" and l["outcome"] == "sent" for l in logs)
        page_html = client.get("/").text
        assert "待办" in page_html and "选品" in page_html and "店铺" in page_html and "我的" in page_html

    order_svc.shutdown()
    env["auto_reply"].shutdown()
    im_svc.shutdown()
    shelf_svc.shutdown()
    hub.shutdown()


def test_conversation_human_read_without_order_and_phone_replied_unread(tmp_path):
    env = _build_env(tmp_path)
    repo, im_svc, app = env["repo"], env["im"], env["app"]
    repo.create_user("alice", hash_password("pass123"))
    repo.upsert_post("alice", "xianyu", "item_no_ord", set_fields={"status": "online", "title": "无订单测试品", "price": "19.90"})

    now_ms = int(time.time() * 1000)
    # 1. 手机端真人卖家已手动回复过的历史对话：同步后应自动认定已看（unread_count == 0，不进 inbox_chats）
    replied_conv = repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="item_no_ord",
        cid="3001@goofish",
        peer_user_id="3001",
        peer_nick="手机已回买家",
        incoming_messages=[
            {"message_id": "m1", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at_ms": now_ms - 5000},
            {"message_id": "m2", "sender": "me", "msg_type": "text", "text": "在的，拍下就发", "created_at_ms": now_ms - 3000},
        ],
    )
    assert replied_conv["unread_count"] == 0
    assert replied_conv["human_intervened"] is True

    # 2. 只有买家新消息且无任何订单记录的对话（含一条 AI 自动回复后仍未人工看过）：应进 inbox_chats，点 /read 后彻底消除
    unread_conv = repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="item_no_ord",
        cid="3002@goofish",
        peer_user_id="3002",
        peer_nick="无订单待看买家",
        incoming_messages=[
            {"message_id": "u1", "sender": "peer", "msg_type": "text", "text": "这个全新吗", "created_at_ms": now_ms - 4000},
            {"message_id": "u2", "sender": "me", "msg_type": "text", "text": "全新正品", "reply_source": "auto", "created_at_ms": now_ms - 2000},
        ],
    )
    assert unread_conv["unread_count"] == 1
    assert unread_conv["ai_replied_unread"] is True

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        ov1 = client.get("/api/workbench/overview").json()["data"]
        cids1 = [c["cid"] for c in ov1["inbox_chats"]]
        assert "3001@goofish" not in cids1
        assert "3002@goofish" in cids1

        # 无订单对话调用 /read -> 立即清零并从待办收件箱移除
        rd = client.post("/api/channels/xianyu/conversations/3002@goofish/read")
        assert rd.status_code == 200
        conv_after = rd.json()["data"]["conversation"]
        assert conv_after["order"] is None
        assert conv_after["unread_count"] == 0
        assert conv_after["ai_replied_unread"] is False

        ov2 = client.get("/api/workbench/overview").json()["data"]
        assert all(c["cid"] != "3002@goofish" for c in ov2["inbox_chats"])

        # 验证前端页面已修复无订单已看状态栏与浏览器返回手势拦截
        html = client.get("/").text
        assert 'v-if="activeConv"' in html
        assert 'v-if="activeConv && activeConv.order"' not in html
        assert "✓ 已看" in html
        app_js = (REPO_ROOT / "xianyu_workbench" / "static" / "app.js").read_text(encoding="utf-8")
        assert "popstate" in app_js and "ensureHistoryGuard" in app_js and "markChatRead" in app_js and "openZoom" in app_js

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    im_svc.shutdown()
    env["shelf"].shutdown()


def test_downshelf_failure_error_cleaning_and_editor_ux_assets(tmp_path):
    env = _build_env(tmp_path)
    repo, app = env["repo"], env["app"]
    adapter = env["registry"].get("xianyu")
    adapter.online_state = True
    repo.create_user("alice", hash_password("pass123"))

    repo.upsert_post(
        "alice",
        "xianyu",
        "1102845826876",
        set_fields={"status": "online", "title": "憨仕绿茶豆腐混合猫砂10斤装", "price": "10.70"},
    )

    def _fail_downshelf(_owner: str, _ext_id: str) -> Dict[str, Any]:
        return {
            "ok": False,
            "is_offline": False,
            "error_code": "DOWNSHELF_FAILED",
            "message": "下架失败：FAIL_BIZ_BAD_REQUEST::为保障无忧卖流量推广效果，请前往「无忧卖-售卖中」修改价格和库存||DOWN_SHELF_FAIL",
        }

    adapter.downshelf_item = _fail_downshelf

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        res = client.post("/api/channels/xianyu/downshelf", json={"external_item_id": "1102845826876"})
        assert res.status_code == 202
        job = _wait_job(client, "xianyu", res.json()["data"]["job"]["job_id"])
        assert job["status"] == "failed"
        assert job["error"] == "为保障无忧卖流量推广效果，请前往「无忧卖-售卖中」修改价格和库存"
        assert "FAIL_BIZ_BAD_REQUEST" not in job["error"]

        posts = client.get("/api/channels/xianyu/posts?status=online").json()["data"]["items"]
        assert posts[0]["last_downshelf_error"]["message"] == "为保障无忧卖流量推广效果，请前往「无忧卖-售卖中」修改价格和库存"

        logs = client.get("/api/channels/xianyu/logs?kind=downshelf").json()["data"]["logs"]
        assert len(logs) == 1 and logs[0]["outcome"] == "failed"

        clr = client.post("/api/channels/xianyu/posts/1102845826876/downshelf-error/clear")
        assert clr.status_code == 200
        posts_after = client.get("/api/channels/xianyu/posts?status=online").json()["data"]["items"]
        assert posts_after[0]["last_downshelf_error"] is None

        html = client.get("/").text
        for token in ("unusedPoolImages", "setEditorCover", "selectedTemplateText", "editorFormattedPreview", "last_downshelf_error"):
            assert token in html
        assert "cancelJob" not in html
        assert 'class="job-banner"' not in html

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()



def test_auto_reply_retry_on_format_error_and_human_abort(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    prompts: List[str] = []
    responses: List[Dict[str, Any]] = [
        {"status": "✅ 成功", "content": "在的"},
        {"status": "✅ 成功", "content": json.dumps({"reply": "在的 现货直接拍", "reason": "常规问候"}, ensure_ascii=False), "metrics": {"model_used": "stub-ok"}},
    ]
    sent: List[Any] = []
    human_intervene_on_first_call = {"flag": False}

    hub = XianyuIMHub(
        headinfo_fn=lambda *a, **kw: {
            "ok": True,
            "trade_info": {"verified": True, "has_order": False, "trade_state": "no_order", "is_paid": False, "is_shipped": False, "is_refunding": False, "is_closed": False},
        }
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
        credentials={"cookies": {"_m_h5_tk": "t"}, "desktop_ua": "UA"},
    )
    with hub._guard:
        hub._accounts["xianyu::alice"] = rt
    hub.send_message = lambda *a, **kw: sent.append(kw.get("text")) or {"ok": True, "message_id": "m_ai_ok"}

    env_holder: Dict[str, Any] = {}

    def ai_fn(prompt: str) -> Dict[str, Any]:
        prompts.append(prompt)
        res = responses.pop(0)
        if human_intervene_on_first_call["flag"]:
            human_intervene_on_first_call["flag"] = False
            env_holder["repo"].append_local_message(
                "alice",
                "xianyu",
                "4002@goofish",
                {"message_id": "m_human_1", "sender": "me", "msg_type": "text", "text": "我来了", "reply_source": "human", "delivery_status": "sent"},
            )
        return res

    env = _build_env(
        tmp_path,
        single_verifier=lambda *a, **kw: {"ok": True, "live_price": 15.0},
        hub=hub,
        reply_ai_fn=ai_fn,
    )
    env_holder["repo"] = env["repo"]
    repo, ar, db = env["repo"], env["auto_reply"], env["db"]
    repo.create_user("alice", hash_password("pass123"))
    repo.upsert_channel_account("alice", "xianyu", {"bound": True, "online": True, "im_state": "online"})
    db.get_collection("products").insert_one({"platform": "jd", "product_id": "jd_r1", "activity_price": 15.0, "updated_at": now})
    lst = repo.upsert_listing(
        "alice",
        "jd",
        "jd_r1",
        set_fields={"status": "ready", "title": "重试测试品", "description": "全新未拆封", "price": 25.0, "upstream_price": 15.0, "images": [], "auto_reply_enabled": True},
        set_on_insert={"listing_id": "xyl_r1"},
    )
    repo.upsert_post("alice", "xianyu", "item_r1", set_fields={"listing_id": lst["listing_id"], "status": "online", "title": "重试测试品", "price": "25.00"})

    # 1. 第 1 次返回纯文本 "在的" -> 自动格式纠错重试第 2 次成功
    repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="item_r1",
        cid="4001@goofish",
        peer_user_id="4001",
        peer_nick="买家1",
        incoming_messages=[{"message_id": "p1", "sender": "peer", "msg_type": "text", "text": "在吗？"}],
    )
    assert ar.process_conversation("alice", "xianyu", "item_r1", "4001@goofish") == "sent"
    assert len(prompts) == 2
    assert "<reply_context>" in prompts[0] and "<chat_context>" not in prompts[0]
    assert "【格式纠错重试】" in prompts[1]
    assert sent == ["在的 现货直接拍"]

    # 2. 失败后重试前人工已回复 -> 立刻中止且不再二调大模型
    prompts.clear()
    responses[:] = [{"status": "❌ 失败", "error": "timeout"}]
    human_intervene_on_first_call["flag"] = True
    repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="item_r1",
        cid="4002@goofish",
        peer_user_id="4002",
        peer_nick="买家2",
        incoming_messages=[{"message_id": "p2", "sender": "peer", "msg_type": "text", "text": "发货吗"}],
    )
    assert ar.process_conversation("alice", "xianyu", "item_r1", "4002@goofish") == "aborted_changed"
    assert len(prompts) == 1

    # 3. 连续 3 次格式异常 -> 落盘保留原始输出预览与重试次数（不吞错误成 Expecting value line 1）
    prompts.clear()
    responses[:] = [
        {"status": "✅ 成功", "content": "亲在的哦"},
        {"status": "✅ 成功", "content": "亲在的哦2"},
        {"status": "✅ 成功", "content": "亲在的哦3"},
    ]
    repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="item_r1",
        cid="4003@goofish",
        peer_user_id="4003",
        peer_nick="买家3",
        incoming_messages=[{"message_id": "p3", "sender": "peer", "msg_type": "text", "text": "你好"}],
    )
    assert ar.process_conversation("alice", "xianyu", "item_r1", "4003@goofish") == "ai_failed"
    assert len(prompts) == 3
    fail_log = repo.list_logs("alice", "xianyu", kind="ai_reply", outcome="ai_failed", limit=1)[0]
    assert fail_log["detail"]["attempts"] == 3
    assert "亲在的哦3" in fail_log["detail"]["raw_preview"]
    assert "Expecting value" not in fail_log["reason"]

    env["orders"].shutdown()
    ar.shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()
    hub.shutdown()


def test_product_jump_links_and_safe_self_buy_link_reply(tmp_path):
    from xianyu_workbench.auto_reply import SELF_BUY_LINK_SUFFIX
    from xianyu_workbench.client.seller import validate_reply_text

    now = datetime.datetime.now(datetime.timezone.utc)
    cloud_url = "https://www.shop.easyeverything.cn/detail?item=p1_wwszVReX5-jd-wx"

    # 1. 合规门禁放行合法 URL（含 URL 参数中随机字母 -jd-/-wx- 绝不误杀），仍严格拦截正文违禁导流/平台词
    ok_url, cleaned = validate_reply_text(cloud_url)
    assert ok_url is True and cleaned == cloud_url
    assert validate_reply_text("加微信联系看链接")[0] is False
    assert validate_reply_text("拼多多同款看这里")[0] is False

    # 2. 端到端走真实 XianyuIMHub.send_message（不绕过底层 im_ws 合规检查）：先发链接再发固定话术两条消息，且不去重
    sent_texts: List[str] = []

    def headinfo_fn(_item_id, _cid, **kw):
        return {
            "ok": True,
            "trade_info": {
                "verified": True,
                "has_order": False,
                "order_id": "",
                "trade_state": "no_order",
                "is_paid": False,
                "is_shipped": False,
                "is_refunding": False,
                "is_closed": False,
            },
        }

    hub = XianyuIMHub(headinfo_fn=headinfo_fn)
    hub._ensure_loop()
    rt = _AccountRuntime(
        account_key="xianyu::alice",
        profile_dir=str(tmp_path / "profiles" / "xianyu" / "alice"),
        owner="alice",
        channel="xianyu",
        on_conversations=lambda *_: None,
        on_state_change=lambda *_: None,
        state="online",
        credentials={"cookies": {"_m_h5_tk": "t"}, "desktop_ua": "UA"},
    )
    with hub._guard:
        hub._accounts["xianyu::alice"] = rt

    env_holder: Dict[str, Any] = {}

    async def fake_async_send(_rt, *, cid, peer_user_id, text, delay_range=None):
        sent_texts.append(text)
        return {"ok": True, "delivery_status": "sent", "message_id": f"m_sent_{len(sent_texts)}"}

    hub._async_send_message = fake_async_send

    llm_queue: List[Dict[str, Any]] = [
        {"status": "✅ 成功", "content": json.dumps({"reply": "在的 现货直接拍", "send_product_link": False, "reason": "普通咨询"}, ensure_ascii=False)},
        {"status": "✅ 成功", "content": json.dumps({"reply": "", "send_product_link": True, "reason": "买家要链接自行下单"}, ensure_ascii=False)},
        {"status": "✅ 成功", "content": json.dumps({"reply": "链接再发你一遍", "send_product_link": True, "reason": "买家再次要链接，照发不误"}, ensure_ascii=False)},
    ]

    env = _build_env(
        tmp_path,
        single_verifier=lambda *a, **kw: {"ok": True, "live_price": 19.0},
        hub=hub,
        reply_ai_fn=lambda _p: llm_queue.pop(0),
    )
    repo, ar, db, app = env["repo"], env["auto_reply"], env["db"], env["app"]
    env_holder["repo"] = repo
    repo.create_user("alice", hash_password("pass123"))
    repo.upsert_channel_account("alice", "xianyu", {"bound": True, "online": True, "im_state": "online"})
    db.get_collection("products").insert_one({"platform": "jd", "product_id": "jd_link_1", "activity_price": 19.0, "updated_at": now})

    lst = repo.upsert_listing(
        "alice",
        "jd",
        "jd_link_1",
        set_fields={
            "status": "ready",
            "title": "链接直达测试品",
            "description": "全新官旗直发",
            "price": 29.0,
            "upstream_price": 19.0,
            "cloud_detail_url": cloud_url,
            "images": [],
            "auto_reply_enabled": True,
        },
        set_on_insert={"listing_id": "xyl_link_1"},
    )
    repo.upsert_post("alice", "xianyu", "item_link_1", set_fields={"listing_id": lst["listing_id"], "status": "online", "title": "链接直达测试品", "price": "29.00"})

    # A. send_product_link=False -> 只发普通短句，绝不附带链接
    repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="item_link_1",
        cid="5001@goofish",
        peer_user_id="5001",
        peer_nick="买家甲",
        incoming_messages=[{"message_id": "q1", "sender": "peer", "msg_type": "text", "text": "在吗"}],
    )
    assert ar.process_conversation("alice", "xianyu", "item_link_1", "5001@goofish") == "sent"
    assert sent_texts[-1] == "在的 现货直接拍"

    # B. 买家要求发链接 -> send_product_link=True -> 走真实 hub.send_message 先发纯链接再发固定话术（两条独立消息）
    repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="item_link_1",
        cid="5001@goofish",
        peer_user_id="5001",
        peer_nick="买家甲",
        incoming_messages=[{"message_id": "q2", "sender": "peer", "msg_type": "text", "text": "把链接发我我自己拍", "created_at_ms": int(time.time() * 1000) + 1000}],
    )
    assert ar.process_conversation("alice", "xianyu", "item_link_1", "5001@goofish") == "sent"
    assert sent_texts[-2:] == [cloud_url, SELF_BUY_LINK_SUFFIX]
    link_log = repo.list_logs("alice", "xianyu", kind="ai_reply", outcome="sent", limit=1)[0]
    assert link_log["detail"]["sent_product_link"] is True
    assert link_log["detail"]["message_count"] == 2

    # C. 同一会话买家再次要求发链接 -> 不去重、照样先发链接再发固定话术共两条消息
    repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="item_link_1",
        cid="5001@goofish",
        peer_user_id="5001",
        peer_nick="买家甲",
        incoming_messages=[{"message_id": "q3", "sender": "peer", "msg_type": "text", "text": "你倒是给我链接呀", "created_at_ms": int(time.time() * 1000) + 2000}],
    )
    assert ar.process_conversation("alice", "xianyu", "item_link_1", "5001@goofish") == "sent"
    assert len(sent_texts) == 5
    assert sent_texts[-2:] == [cloud_url, SELF_BUY_LINK_SUFFIX]

    # 3. API & 前端全页面原商品跳转链接暴露检查
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        posts = client.get("/api/channels/xianyu/posts?status=online").json()["data"]["items"]
        assert posts[0]["cloud_detail_url"] == cloud_url
        convs = client.get("/api/channels/xianyu/posts/item_link_1/conversations").json()["data"]
        assert convs["cloud_detail_url"] == cloud_url
        ov = client.get("/api/workbench/overview").json()["data"]
        assert any(c.get("cloud_detail_url") == cloud_url for c in ov["inbox_chats"])
        html = client.get("/").text
        assert html.count("cloud_detail_url") >= 7

    env["orders"].shutdown()
    ar.shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()
    hub.shutdown()


def test_evaluation_pool_filters_sort_evidence_and_dual_links(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    env = _build_env(tmp_path)
    db, repo, app = env["db"], env["repo"], env["app"]
    repo.create_user("alice", hash_password("pass123"))

    db.get_collection("products").insert_one({"platform": "jd", "product_id": "eval_deal_1", "activity_price": 29.9, "name": "线报好货A", "updated_at": now})
    db.get_collection("products").insert_one({"platform": "pdd", "product_id": "eval_off_1", "activity_price": 45.0, "name": "官方好货B", "updated_at": now})
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "jd",
        "product_id": "eval_deal_1",
        "source_type": "deal_tip",
        "activity_price": 29.9,
        "is_my_product_better": True,
        "final_winner": "my_product",
        "cost_performance_ratio": 2.40,
        "evaluated_at": "2026-11-29T10:00:00Z",
        "comparison_result": {"llm_reason": "同规格官方旗舰直发仅29.9元，比闲鱼热卖参考低一半以上，性价比极高。"},
        "best_xianyu_product": {"item_id": "xy_cmp_1", "title": "闲鱼参考A", "comparable_price": 68.0, "want_cnt": 12},
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "pdd",
        "product_id": "eval_off_1",
        "source_type": "official",
        "activity_price": 45.0,
        "is_my_product_better": True,
        "final_winner": "my_product",
        "cost_performance_ratio": 1.35,
        "evaluated_at": "2026-11-29T11:00:00Z",
        "comparison_result": {"llm_reason": "想要人数更高但价差略小，适合刚需走量。"},
        "best_xianyu_product": {"item_id": "xy_cmp_2", "title": "闲鱼参考B", "comparable_price": 59.0, "want_cnt": 85},
    })

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200

        # 1. 默认按想要数降序：eval_off_1 (85想要) 排在前面，且返回完整比价理由、性价比与双端直达链接
        res_want = client.get("/api/candidates/evaluations?source_type=all&sort_by=want").json()["data"]
        assert res_want["total"] == 2
        assert res_want["items"][0]["product_id"] == "eval_off_1"
        assert res_want["items"][0]["cost_performance_ratio"] == 1.35
        assert "想要人数更高" in res_want["items"][0]["llm_reason"]
        assert res_want["items"][0]["cloud_detail_url"].startswith("https://")
        assert res_want["items"][0]["xianyu_ref"]["item_url"] == "https://www.goofish.com/item?id=xy_cmp_2"

        # 2. 按性价比降序：eval_deal_1 (2.40x) 排第一
        res_ratio = client.get("/api/candidates/evaluations?source_type=all&sort_by=ratio").json()["data"]
        assert res_ratio["items"][0]["product_id"] == "eval_deal_1"

        # 3. 线报 vs 官方筛选
        res_deal = client.get("/api/candidates/evaluations?source_type=deal_tip").json()["data"]
        assert len(res_deal["items"]) == 1 and res_deal["items"][0]["product_id"] == "eval_deal_1"
        res_off = client.get("/api/candidates/evaluations?source_type=official").json()["data"]
        assert len(res_off["items"]) == 1 and res_off["items"][0]["product_id"] == "eval_off_1"

        # 4. 页面模板包含完整的筛选、排序（含佣金）、比价理由框与双端链接
        html = client.get("/").text
        for token in ("evalSourceType", "evalSortBy", "setEvalSortBy", "setFavSortBy", "setListingSortBy", "commission_amount", "eval-box", "llm_reason", "cost_performance_ratio", "本店商品详情", "闲鱼参考帖", "佣金"):
            assert token in html

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()



def test_default_dual_templates_and_compliance_pass_through(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    env = _build_env(tmp_path)
    db, repo, app = env["db"], env["repo"], env["app"]
    repo.create_user("alice", hash_password("pass123"))
    db.get_collection("products").insert_one({
        "platform": "jd",
        "product_id": "tpl_item_1",
        "name": "官旗直发洗衣液",
        "activity_price": 29.9,
        "updated_at": now,
    })

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        me = client.get("/api/auth/me").json()["data"]
        assert me["default_template_ids"] == ["self_buy_save", "direct_fast"]
        tpls = client.get("/api/copy-templates").json()["data"]
        assert tpls["default_template_ids"] == ["self_buy_save", "direct_fast"]
        assert [t["id"] for t in tpls["templates"][:2]] == ["self_buy_save", "direct_fast"]
        tpl_map = {t["id"]: t for t in tpls["templates"]}
        assert tpl_map["self_buy_save"]["is_default"] is True
        assert tpl_map["direct_fast"]["is_default"] is True
        assert tpl_map["buy_options"]["is_default"] is False
        assert tpl_map["detail_link"]["is_default"] is False

        draft = client.post(
            "/api/items/draft",
            json={"platform": "jd", "product_id": "tpl_item_1", "auto_generate_copy": False},
        ).json()["data"]
        assert draft["template_ids"] == ["self_buy_save", "direct_fast"]
        assert "在架就有货，下单秒发，下单秒发！非偏远包邮，单号立马同步！" in draft["full_description"]
        assert "{save_diff_yuan}" not in draft["full_description"]
        assert "代下单" not in draft["full_description"]
        assert "优惠入口" not in draft["full_description"]

        # 差价（售价 35.9 - 上游 29.9 = 6）实时渲染为「自己拍还能再省6元」；零差价时保守显示「自己拍更划算」
        updated_diff = client.patch(
            f"/api/items/{draft['listing_id']}",
            json={"price": 35.9},
        ).json()["data"]
        assert "想看详细参数、评价或自己买，私我发你链接和教程，自己拍还能再省6元。" in updated_diff["full_description"]
        assert (
            updated_diff["full_description"].index("私我发你链接和教程")
            < updated_diff["full_description"].index("下单秒发，下单秒发！")
        )

        updated_zero = client.patch(
            f"/api/items/{draft['listing_id']}",
            json={"price": 29.9},
        ).json()["data"]
        assert "自己拍更划算。" in updated_zero["full_description"]
        assert "再省0元" not in updated_zero["full_description"]

        clean_t, clean_d, replaced = sanitize_content(updated_diff["title"] or "测试商品", updated_diff["full_description"])
        assert clean_d == updated_diff["full_description"]
        assert replaced == []

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()



def test_listing_online_state_hydration_and_ux_state_cleanup(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    live_map = {
        "ux_p1": {"ok": True, "live_price": 25.0},
        "ux_p2": {"ok": True, "live_price": 80.0},
    }
    env = _build_env(
        tmp_path,
        single_verifier=lambda _p, pid, _g="", *, caller_mode="background": live_map[pid],
        batch_verifier=lambda entries, *, caller_mode="foreground": {(p, pid): live_map[pid] for p, pid, _g in entries},
    )
    db, repo, app = env["db"], env["repo"], env["app"]
    adapter = env["registry"].get("xianyu")
    adapter.online_state = True
    repo.create_user("alice", hash_password("pass123"))

    db.get_collection("products").insert_one({"platform": "jd", "product_id": "ux_p1", "activity_price": 25.0, "updated_at": now})
    db.get_collection("products").insert_one({"platform": "jd", "product_id": "ux_p2", "activity_price": 30.0, "updated_at": now})

    lst_on = repo.upsert_listing(
        "alice",
        "jd",
        "ux_p1",
        set_fields={
            "status": "ready",
            "title": "在售状态透传测试商品",
            "description": "全新未拆封测试文案",
            "price": 39.9,
            "images": [{"url": _make_jpeg_base64(), "origin": "manual"}],
            "auto_reply_enabled": True,
            "auto_republish_enabled": True,
        },
        set_on_insert={"listing_id": "xyl_ux1"},
    )
    lst_fail = repo.upsert_listing(
        "alice",
        "jd",
        "ux_p2",
        set_fields={
            "status": "ready",
            "title": "改价清错与补架提醒清理商品",
            "description": "全新未拆封测试文案",
            "price": 45.0,
            "images": [{"url": _make_jpeg_base64(), "origin": "manual"}],
            "auto_reply_enabled": True,
            "auto_republish_enabled": True,
        },
        set_on_insert={"listing_id": "xyl_ux2"},
    )
    lst_dis = repo.upsert_listing(
        "alice",
        "jd",
        "ux_p3",
        set_fields={
            "status": "dismissed",
            "title": "曾移出商品",
            "description": "恢复测试",
            "price": 19.9,
            "images": [{"url": _make_jpeg_base64(), "origin": "manual"}],
        },
        set_on_insert={"listing_id": "xyl_ux3"},
    )

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200

        # 1. 上架 lst_on 后，list_items 与 get_item_detail 必须同步透传闲鱼在售态，下架后立即回落为 False
        r_pub = client.post("/api/channels/xianyu/publish", json={"listing_id": lst_on["listing_id"]})
        assert r_pub.status_code == 202
        job = _wait_job(client, "xianyu", r_pub.json()["data"]["job"]["job_id"])
        assert job["status"] == "completed"
        pub_ext_id = job["published"][0]["item_id"]

        items_res = client.get("/api/items?status=active").json()["data"]["items"]
        by_lid = {it["listing_id"]: it for it in items_res}
        assert by_lid[lst_on["listing_id"]]["is_published_online"] is True
        assert by_lid[lst_on["listing_id"]]["online_item_id"] == pub_ext_id
        assert by_lid[lst_on["listing_id"]]["online_item_url"]
        assert by_lid[lst_on["listing_id"]]["online_price"] == 39.9
        assert by_lid[lst_fail["listing_id"]]["is_published_online"] is False

        detail_on = client.get(f"/api/items/{lst_on['listing_id']}").json()["data"]
        assert detail_on["is_published_online"] is True
        assert detail_on["online_item_id"] == pub_ext_id

        r_dw = client.post("/api/channels/xianyu/downshelf", json={"external_item_id": pub_ext_id})
        assert r_dw.status_code == 202
        job_dw = _wait_job(client, "xianyu", r_dw.json()["data"]["job"]["job_id"])
        assert job_dw["status"] == "completed"
        detail_after_dw = client.get(f"/api/items/{lst_on['listing_id']}").json()["data"]
        assert detail_after_dw["is_published_online"] is False
        assert detail_after_dw["online_item_id"] == ""

        # 2. 上架受阻后，编辑售价自动清除过时的 last_publish_error
        r_fail = client.post("/api/channels/xianyu/publish", json={"listing_id": lst_fail["listing_id"]})
        job_fail = _wait_job(client, "xianyu", r_fail.json()["data"]["job"]["job_id"])
        assert job_fail["status"] == "failed"
        assert client.get(f"/api/items/{lst_fail['listing_id']}").json()["data"]["last_publish_error"] is not None

        patched_fail = client.patch(f"/api/items/{lst_fail['listing_id']}", json={"price": 99.0}).json()["data"]
        assert patched_fail["last_publish_error"] is None

        # 3. 关闭某商品自动补架开关时，同步清理其在售转已售帖子遗留的 republish_alerts
        repo.upsert_post(
            "alice",
            "xianyu",
            "sold_blocked_1",
            set_fields={
                "listing_id": lst_fail["listing_id"],
                "status": "sold",
                "title": lst_fail["title"],
                "price": "45.00",
                "republish_claimed": True,
                "republish_state": "blocked",
                "republish_reason": "上游价高于当前标价",
            },
        )
        ov1 = client.get("/api/workbench/overview?channel=xianyu").json()["data"]
        assert len(ov1["republish_alerts"]) == 1

        client.patch(f"/api/items/{lst_fail['listing_id']}", json={"auto_republish_enabled": False})
        ov2 = client.get("/api/workbench/overview?channel=xianyu").json()["data"]
        assert ov2["republish_alerts"] == []

        # 4. 已移出商品可恢复为草稿
        restored = client.patch(f"/api/items/{lst_dis['listing_id']}", json={"status": "draft"}).json()["data"]
        assert restored["status"] == "draft"

        # 5. 前端模板与 JS 已修复反人类交互细节且无破损 Mustache 绑定
        html = client.get("/").text
        app_js = (REPO_ROOT / "xianyu_workbench" / "static" / "app.js").read_text(encoding="utf-8")
        assert 'placeholder="主站手机号或 UID（当前: {{' not in html
        for token in (
            "is_published_online",
            "🟢 闲鱼在售",
            "保存本地修改",
            "去完善素材",
            "恢复到商品库",
            "onChatEnter",
            "disableItemRepublish",
            "实时抓店铺再对账",
        ):
            assert token in html
        for js_token in ("ensureXianyuBound", "scrollChatToBottom", "onChatEnter", "disableItemRepublish", "logOutcomeText"):
            assert js_token in app_js

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()



def test_auto_reply_zero_delay_and_low_model_first_two_turns(tmp_path):
    from xianyu_workbench.auto_reply import count_buyer_turns, select_reply_model_group

    # 1. 所有人为延迟默认值必须已清零（零故意等待）
    hub = XianyuIMHub(
        headinfo_fn=lambda *a, **kw: {
            "ok": True,
            "trade_info": {"verified": True, "has_order": False, "trade_state": "no_order", "is_paid": False, "is_shipped": False, "is_refunding": False, "is_closed": False},
        }
    )
    assert hub._send_delay_range == (0.0, 0.0)
    assert hub._min_send_interval_sec == 0.0
    hub._ensure_loop()
    rt = _AccountRuntime(
        account_key="xianyu::alice",
        profile_dir=str(tmp_path / "profiles" / "xianyu" / "alice"),
        owner="alice",
        channel="xianyu",
        on_conversations=lambda *_: None,
        on_state_change=lambda *_: None,
        state="online",
        credentials={"cookies": {"_m_h5_tk": "t"}, "desktop_ua": "UA"},
    )
    with hub._guard:
        hub._accounts["xianyu::alice"] = rt

    sent_texts: List[str] = []

    async def fake_async_send(_rt, *, cid, peer_user_id, text, delay_range=None):
        sent_texts.append(text)
        return {"ok": True, "delivery_status": "sent", "message_id": f"m_{len(sent_texts)}"}

    hub._async_send_message = fake_async_send

    called_groups: List[str] = []

    def ai_with_group(prompt: str, *, preset_model_group: str = "medium") -> Dict[str, Any]:
        called_groups.append(preset_model_group)
        turn = len(called_groups)
        if turn == 2:
            return {"status": "✅ 成功", "content": json.dumps({"reply": "", "send_product_link": True, "reason": "第2轮发链"}, ensure_ascii=False)}
        return {"status": "✅ 成功", "content": json.dumps({"reply": f"第{turn}轮回复", "send_product_link": False, "reason": f"turn {turn}"}, ensure_ascii=False)}

    env = _build_env(
        tmp_path,
        single_verifier=lambda *a, **kw: {"ok": True, "live_price": 19.0},
        hub=hub,
        reply_ai_fn=ai_with_group,
    )
    repo, db = env["repo"], env["db"]
    env["auto_reply"].shutdown()
    ar = AutoReplyService(repo, env["im"], env["orders"], env["guard"], env["bus"], ai_generator=ai_with_group)

    assert ar.min_reply_delay_sec == 0.0
    assert ar.ai_retry_delay_sec == 0.0
    assert ar.multi_msg_gap_sec == 0.0

    # 2. 轮次计数校验：连续买家消息合并为1轮、多条回复合并分隔、系统与失败消息不计轮
    assert count_buyer_turns({"messages": [{"sender": "peer", "text": "你好"}, {"sender": "peer", "text": "在吗"}]}) == 1
    assert select_reply_model_group({"messages": [{"sender": "peer", "text": "你好"}]}) == "low"
    assert select_reply_model_group({
        "messages": [
            {"sender": "peer", "text": "1"},
            {"sender": "me", "text": "失败记录", "delivery_status": "failed"},
            {"sender": "system", "text": "[卡片]"},
            {"sender": "peer", "text": "补充"},
        ]
    }) == "low"
    assert select_reply_model_group({
        "messages": [
            {"sender": "peer", "text": "t1"},
            {"sender": "me", "text": "r1", "delivery_status": "sent"},
            {"sender": "peer", "text": "t2"},
            {"sender": "me", "text": "r2a", "delivery_status": "sent"},
            {"sender": "me", "text": "r2b", "delivery_status": "sent"},
            {"sender": "peer", "text": "t3"},
        ]
    }) == "medium"

    now = datetime.datetime.now(datetime.timezone.utc)
    repo.create_user("alice", hash_password("pass123"))
    repo.upsert_channel_account("alice", "xianyu", {"bound": True, "online": True, "im_state": "online"})
    db.get_collection("products").insert_one({"platform": "jd", "product_id": "jd_g1", "activity_price": 19.0, "updated_at": now})
    lst = repo.upsert_listing(
        "alice",
        "jd",
        "jd_g1",
        set_fields={"status": "ready", "title": "分层模型测试", "description": "全新包邮", "price": 29.0, "upstream_price": 19.0, "cloud_detail_url": "https://www.shop.easyeverything.cn/detail?item=p1_test", "images": [], "auto_reply_enabled": True},
        set_on_insert={"listing_id": "xyl_g1"},
    )
    repo.upsert_post("alice", "xianyu", "item_g1", set_fields={"listing_id": lst["listing_id"], "status": "online", "title": "分层模型测试", "price": "29.00"})

    base_ms = int(time.time() * 1000) - 5000

    # 第 1 轮（含连发2条买家消息） -> low
    repo.upsert_conversation_messages(
        "alice", "xianyu", external_item_id="item_g1", cid="6001@goofish", peer_user_id="6001", peer_nick="买家",
        incoming_messages=[
            {"message_id": "g1a", "sender": "peer", "msg_type": "text", "text": "在吗", "created_at_ms": base_ms},
            {"message_id": "g1b", "sender": "peer", "msg_type": "text", "text": "包邮吗", "created_at_ms": base_ms + 500},
        ],
    )
    assert ar.process_conversation("alice", "xianyu", "item_g1", "6001@goofish") == "sent"
    time.sleep(0.01)

    # 第 2 轮（发了2条气泡回复，仍属第 2 轮） -> low
    repo.upsert_conversation_messages(
        "alice", "xianyu", external_item_id="item_g1", cid="6001@goofish", peer_user_id="6001", peer_nick="买家",
        incoming_messages=[{"message_id": "g2", "sender": "peer", "msg_type": "text", "text": "链接发我", "created_at_ms": int(time.time() * 1000)}],
    )
    time.sleep(0.01)
    assert ar.process_conversation("alice", "xianyu", "item_g1", "6001@goofish") == "sent"
    time.sleep(0.01)

    # 第 3 轮 -> 切换 medium
    repo.upsert_conversation_messages(
        "alice", "xianyu", external_item_id="item_g1", cid="6001@goofish", peer_user_id="6001", peer_nick="买家",
        incoming_messages=[{"message_id": "g3", "sender": "peer", "msg_type": "text", "text": "怎么价格不一样", "created_at_ms": int(time.time() * 1000)}],
    )
    assert ar.process_conversation("alice", "xianyu", "item_g1", "6001@goofish") == "sent"

    assert called_groups == ["low", "low", "medium"]

    env["orders"].shutdown()
    ar.shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()
    hub.shutdown()


def test_workbench_ux_sold_order_dismiss_and_chat_pdd_panel(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    headinfo_calls = []

    def _headinfo(item_id: str, cid: str):
        headinfo_calls.append((item_id, cid))
        return {
            "ok": True,
            "trade_info": {
                "verified": True,
                "has_order": True,
                "order_id": "3317038213120069782",
                "trade_state": "paid_to_ship",
                "status_name": "买家拍下了宝贝，并且已经付款",
                "tips": "等待卖家发货",
                "is_paid": True,
                "is_shipped": False,
                "is_refunding": False,
                "is_closed": False,
                "actions": [{"name": "去发货", "action": "LOGISTICS_SEND"}],
            },
        }

    hub = XianyuIMHub(headinfo_fn=lambda item_id, cid, **kw: _headinfo(item_id, cid))
    env = _build_env(tmp_path, hub=hub)
    db, repo, app = env["db"], env["repo"], env["app"]
    repo.create_user("alice", hash_password("pass123"))

    # 1. 已售列表按 sold_at 倒序排列，且同步店铺不覆写未变更已售帖的 updated_at
    t_old_sold = now - datetime.timedelta(hours=3)
    t_new_sold = now - datetime.timedelta(minutes=5)
    t_old_upd = now - datetime.timedelta(hours=3)
    repo.upsert_post(
        "alice",
        "xianyu",
        "post_sold_old",
        set_fields={
            "status": "sold",
            "title": "较早卖出的老可乐",
            "price": "8.90",
            "sold_at": t_old_sold,
            "updated_at": t_old_upd,
        },
    )
    repo.upsert_post(
        "alice",
        "xianyu",
        "post_sold_new",
        set_fields={
            "listing_id": "xyl_cola_5",
            "status": "sold",
            "title": "刚刚卖出的5瓶可乐",
            "price": "8.90",
            "sold_at": t_new_sold,
            "updated_at": t_new_sold,
            "republish_claimed": True,
            "republish_state": "published",
            "republish_new_item_id": "post_repub_online",
            "republish_reason": "上游实价 ¥8.90 正常，已补架 post_repub_online",
        },
    )
    repo.upsert_post(
        "alice",
        "xianyu",
        "post_repub_online",
        set_fields={
            "listing_id": "xyl_cola_5",
            "status": "online",
            "title": "刚刚卖出的5瓶可乐",
            "price": "8.90",
            "first_seen_at": now - datetime.timedelta(minutes=4),
            "updated_at": now - datetime.timedelta(minutes=4),
        },
    )
    repo.upsert_synced_posts(
        "alice",
        "xianyu",
        online_entries=[{"item_id": "post_repub_online", "title": "刚刚卖出的5瓶可乐", "price": "8.90", "pic_url": "", "item_url": "", "post_info": "", "want_info": ""}],
        sold_entries=[
            {"item_id": "post_sold_new", "title": "刚刚卖出的5瓶可乐", "price": "8.90", "pic_url": "", "item_url": "", "post_info": "", "want_info": ""},
            {"item_id": "post_sold_old", "title": "较早卖出的老可乐", "price": "8.90", "pic_url": "", "item_url": "", "post_info": "", "want_info": ""},
        ],
        abnormal_entries=[],
    )
    old_doc_after = repo.get_post("alice", "xianyu", "post_sold_old")
    assert old_doc_after is not None and old_doc_after["updated_at"] == t_old_upd

    # 2. 订单与会话（含 PDD 上次拉取时间）
    last_pdd_chk = now - datetime.timedelta(minutes=2)
    next_pdd_poll = now + datetime.timedelta(minutes=1)
    repo.upsert_conversation_messages(
        "alice",
        "xianyu",
        external_item_id="post_sold_new",
        cid="69856763234@goofish",
        peer_user_id="3365",
        peer_nick="Hsiaohuchu",
        incoming_messages=[{"message_id": "m1", "sender": "peer", "msg_type": "text", "text": "发货了吗？", "created_at_ms": int(now.timestamp() * 1000)}],
    )
    repo.orders_col.insert_one({
        "owner": "alice",
        "channel": "xianyu",
        "cid": "69856763234@goofish",
        "external_item_id": "post_sold_new",
        "listing_id": "xyl_cola_5",
        "platform": "pdd",
        "fulfillment_id": "pf_ux_1",
        "order_id": "3317038213120069782",
        "has_order": True,
        "peer_nick": "Hsiaohuchu",
        "trade_state": "paid_to_ship",
        "status_name": "买家拍下了宝贝，并且已经付款",
        "fulfillment_state": "waiting_pdd_ship",
        "pdd_order_sn": "261129-436092322141111",
        "pdd_status_prompt": "拼单成功，待发货",
        "pdd_goods_name": "可口可乐500ML*5瓶",
        "pdd_spec": "5瓶装",
        "fulfillment_message": "拼单成功，待发货",
        "is_paid": True,
        "is_shipped": False,
        "is_refunding": False,
        "is_closed": False,
        "verified": True,
        "poll_count": 3,
        "checked_at": now - datetime.timedelta(minutes=3),
        "last_checked_at": last_pdd_chk,
        "next_poll_at": next_pdd_poll,
        "created_at": now - datetime.timedelta(minutes=5),
        "updated_at": last_pdd_chk,
    })

    # 3. 选品与移出：移出后不在商品库展示，但也不永久拉黑，挑品池依然可选且支持恢复/再录用
    db.get_collection("products").insert_one({"platform": "pdd", "product_id": "ux_keep_1", "name": "可重新选用商品", "activity_price": 12.9, "updated_at": now})
    db.get_collection("products").insert_one({"platform": "pdd", "product_id": "ux_cola_5", "name": "刚刚卖出的5瓶可乐", "activity_price": 8.9, "updated_at": now})
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "pdd",
        "product_id": "ux_keep_1",
        "source_type": "official",
        "activity_price": 12.9,
        "is_my_product_better": True,
        "final_winner": "my_product",
        "cost_performance_ratio": 1.8,
        "evaluated_at": "2026-11-30T01:00:00Z",
        "best_xianyu_product": {"item_id": "xy_u1", "comparable_price": 22.0, "want_cnt": 10},
    })
    repo.upsert_listing(
        "alice",
        "pdd",
        "ux_cola_5",
        set_fields={"status": "ready", "title": "刚刚卖出的5瓶可乐", "description": "官方直发", "price": 8.9, "images": [{"url": _make_jpeg_base64(), "origin": "manual"}]},
        set_on_insert={"listing_id": "xyl_cola_5"},
    )

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200

        sold_res = client.get("/api/channels/xianyu/posts?status=sold").json()["data"]["items"]
        assert [p["external_item_id"] for p in sold_res] == ["post_sold_new", "post_sold_old"]
        assert sold_res[0]["sold_at"]
        assert sold_res[0]["republish_new_item_id"] == "post_repub_online"
        assert sold_res[0]["latest_pdd_order_sn"] == "261129-436092322141111"
        assert sold_res[0]["latest_pdd_checked_at"]

        new_post_chat = client.get("/api/channels/xianyu/posts/post_repub_online/conversations").json()["data"]
        assert new_post_chat["conversations"] == []
        assert len(new_post_chat["related_posts"]) == 1
        assert new_post_chat["related_posts"][0]["external_item_id"] == "post_sold_new"
        assert new_post_chat["related_posts"][0]["has_paid_order"] is True

        sold_chat = client.get("/api/channels/xianyu/posts/post_sold_new/conversations").json()["data"]
        ord_view = sold_chat["conversations"][0]["order"]
        assert ord_view["fulfillment_id"] == "pf_ux_1"
        assert ord_view["pdd_order_sn"] == "261129-436092322141111"
        assert ord_view["poll_count"] == 3
        assert ord_view["last_checked_at"]
        assert ord_view["next_poll_at"]

        all_chats = client.get("/api/channels/xianyu/conversations?limit=20").json()["data"]["conversations"]
        assert len(all_chats) == 1 and all_chats[0]["order"]["last_checked_at"]

        ref_offline = client.post("/api/channels/xianyu/conversations/69856763234@goofish/order/refresh")
        assert ref_offline.status_code == 409

        hub._ensure_loop()
        rt_ux = _AccountRuntime(
            account_key="xianyu::alice",
            profile_dir=str(tmp_path / "profiles" / "xianyu" / "alice"),
            owner="alice",
            channel="xianyu",
            on_conversations=lambda *_: None,
            on_state_change=lambda *_: None,
            state="online",
            credentials={"cookies": {"_m_h5_tk": "t"}, "desktop_ua": "UA"},
        )
        with hub._guard:
            hub._accounts["xianyu::alice"] = rt_ux

        ref_res = client.post("/api/channels/xianyu/conversations/69856763234@goofish/order/refresh")
        assert ref_res.status_code == 200
        assert headinfo_calls == [("post_sold_new", "69856763234@goofish")]

        drafted = client.post("/api/items/draft", json={"platform": "pdd", "product_id": "ux_keep_1", "auto_generate_copy": False}).json()["data"]
        assert client.get("/api/items?status=active&q=重新选用").json()["data"]["total"] == 1
        assert client.delete(f"/api/items/{drafted['listing_id']}").status_code == 200
        assert client.get("/api/items?status=active&q=重新选用").json()["data"]["total"] == 0

        pool_after = client.get("/api/candidates/evaluations").json()["data"]["items"]
        assert any(it["product_id"] == "ux_keep_1" for it in pool_after)
        redrafted = client.post("/api/items/draft", json={"platform": "pdd", "product_id": "ux_keep_1", "auto_generate_copy": False}).json()["data"]
        assert redrafted["status"] == "draft"

        html = client.get("/").text
        app_js = (REPO_ROOT / "xianyu_workbench" / "static" / "app.js").read_text(encoding="utf-8")
        assert "曾移出" not in html
        for tok in ("dismissListing", "全部对话", "refreshConvOrder", "switchChatPost", "formatDateTimeSec", "看新帖↗", "confirmOrderPlaced", "submitOrderTracking"):
            assert tok in html
        for js_tok in ("dismissListing", "refreshConvOrder", "switchChatPost", "filteredShopChats", "fulfillBusyId", "formatDateTimeSec", "confirmOrderPlaced", "submitOrderTracking", "orderNoteInputs", "trackingNoInputs", "editOrderNote"):
            assert js_tok in app_js

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()

    hub.shutdown()


def test_paid_order_fixed_notice_and_offline_recovery(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    ok_txt, clean_notice = validate_reply_text(PAID_NOTICE_TEXT)
    assert ok_txt is True and clean_notice == PAID_NOTICE_TEXT

    head_by_cid: Dict[str, Dict[str, Any]] = {
        "u1@goofish": {
            "verified": True, "has_order": True, "order_id": "ord_u1",
            "trade_state": "paid_to_ship", "status_name": "买家已付款", "tips": "等待卖家发货",
            "is_paid": True, "is_shipped": False, "is_refunding": False, "is_closed": False,
        },
        "u_recover@goofish": {
            "verified": True, "has_order": True, "order_id": "ord_rec_1",
            "trade_state": "paid_to_ship", "status_name": "买家已付款", "tips": "等待卖家发货",
            "is_paid": True, "is_shipped": False, "is_refunding": False, "is_closed": False,
        },
        "u_refund_off@goofish": {
            "verified": True, "has_order": True, "order_id": "ord_ref_off",
            "trade_state": "refunding", "status_name": "买家申请退款", "tips": "退款中",
            "is_paid": True, "is_shipped": False, "is_refunding": True, "is_closed": False,
        },
        "u_human_pre@goofish": {
            "verified": True, "has_order": True, "order_id": "ord_hum_pre",
            "trade_state": "paid_to_ship", "status_name": "买家已付款", "tips": "等待卖家发货",
            "is_paid": True, "is_shipped": False, "is_refunding": False, "is_closed": False,
        },
        "u_human_post@goofish": {
            "verified": True, "has_order": True, "order_id": "ord_hum_post",
            "trade_state": "paid_to_ship", "status_name": "买家已付款", "tips": "等待卖家发货",
            "is_paid": True, "is_shipped": False, "is_refunding": False, "is_closed": False,
        },
        "u_human_legacy@goofish": {
            "verified": True, "has_order": True, "order_id": "ord_hum_leg",
            "trade_state": "paid_to_ship", "status_name": "买家已付款", "tips": "等待卖家发货",
            "is_paid": True, "is_shipped": False, "is_refunding": False, "is_closed": False,
        },
    }

    sent_records: List[tuple] = []
    ai_calls: List[str] = []

    def fake_headinfo(item_id, cid, *, cookies=None, desktop_ua=""):
        ti = head_by_cid.get(str(cid)) or {"verified": True, "has_order": False, "trade_state": "no_order", "is_paid": False}
        return {"ok": True, "trade_info": dict(ti)}

    hub = XianyuIMHub(headinfo_fn=fake_headinfo)
    hub._ensure_loop()
    rt = _AccountRuntime(
        account_key="xianyu::alice",
        profile_dir=str(tmp_path / "profiles" / "xianyu" / "alice"),
        owner="alice",
        channel="xianyu",
        on_conversations=lambda *_: None,
        on_state_change=lambda *_: None,
        state="online",
        credentials={"cookies": {"_m_h5_tk": "tok"}, "desktop_ua": "UA"},
    )
    with hub._guard:
        hub._accounts["xianyu::alice"] = rt

    async def fake_async_send(_rt, *, cid, peer_user_id, text, delay_range=None):
        sent_records.append((cid, text))
        return {"ok": True, "delivery_status": "sent", "message_id": f"m_{len(sent_records)}"}

    hub._async_send_message = fake_async_send
    env = _build_env(
        tmp_path,
        single_verifier=lambda *a, **kw: {"ok": True, "live_price": 8.9},
        hub=hub,
        reply_ai_fn=lambda p: ai_calls.append(p) or {"status": "✅ 成功", "content": json.dumps({"reply": "在的", "reason": "ok"})},
    )
    db, repo, im_svc, order_svc = env["db"], env["repo"], env["im"], env["orders"]
    repo.create_user("alice", hash_password("pass123"))
    repo.upsert_channel_account("alice", "xianyu", {"bound": True, "online": True, "im_state": "online"})
    db.get_collection("products").insert_one({"platform": "pdd", "product_id": "p_cola", "activity_price": 8.9, "updated_at": now})
    lst = repo.upsert_listing(
        "alice", "pdd", "p_cola",
        set_fields={"status": "ready", "title": "可乐5瓶", "description": "好价", "price": 8.9, "upstream_price": 8.9, "images": [], "auto_reply_enabled": True},
        set_on_insert={"listing_id": "xyl_cola"},
    )
    for pid in ("item_u1", "item_rec", "item_ref", "item_hp", "item_hpost", "item_hleg"):
        repo.upsert_post("alice", "xianyu", pid, set_fields={"listing_id": lst["listing_id"], "status": "sold", "title": "可乐5瓶", "price": "8.90"})

    now_ms = int(time.time() * 1000)

    # 1. 正常付款（即使帖子已售且买家发过图片）-> 零延迟触发一次固定确认话术，不改变人工介入标记
    im_svc._on_conversations_sync("xianyu::alice", [{
        "cid": "u1@goofish", "external_item_id": "item_u1", "peer_user_id": "u1", "peer_nick": "买家1",
        "messages": [
            {"message_id": "u1_img", "sender": "peer", "msg_type": "image", "text": "[图片]", "created_at_ms": now_ms - 4000},
            {"message_id": "u1_card", "sender": "system", "msg_type": "card", "text": "[我已付款，等待你发货]", "created_at_ms": now_ms - 2000},
        ],
    }])
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not any(c == "u1@goofish" for c, _ in sent_records):
        time.sleep(0.01)
    assert [t for c, t in sent_records if c == "u1@goofish"] == [PAID_NOTICE_TEXT]
    u1_order = repo.get_order("alice", "xianyu", "u1@goofish")
    u1_conv = repo.get_conversation("alice", "xianyu", "u1@goofish")
    assert u1_order is not None and u1_order.get("paid_notice_sent") is True
    assert u1_conv is not None and u1_conv.get("human_intervened") is False

    # 后续买家追问“发货了吗”，绝不重复发送确认话术
    im_svc._on_conversations_sync("xianyu::alice", [{
        "cid": "u1@goofish", "external_item_id": "item_u1", "peer_user_id": "u1", "peer_nick": "买家1",
        "messages": [{"message_id": "u1_ask", "sender": "peer", "msg_type": "text", "text": "发货了吗？", "created_at_ms": now_ms}],
    }])
    time.sleep(0.15)
    assert [t for c, t in sent_records if c == "u1@goofish"] == [PAID_NOTICE_TEXT]
    assert ai_calls == []

    # 2. 掉线重连 / 重启恢复（is_initial_sync=True）：
    #    - u_recover：此前已付款但漏发确认信息 -> 重连核对 live headinfo 仍未退款 -> 补发一次
    #    - u_refund_off：此前已付款、掉线期间买家已申请退款 -> 重连核对 live headinfo 发现退款中 -> Fail-Closed 绝不发送
    #    - u_human_pre：付款前有人工聊过，但付款卡片之后无人工回复 -> 仍补发一次确认
    #    - u_human_post：付款卡片之后真人已经回复过 -> 不再重复打扰
    #    - u_human_legacy：无付款卡片且人工已深度介入的历史订单（如旧手工单）-> 安全跳过
    repo.upsert_conversation_messages("alice", "xianyu", external_item_id="item_rec", cid="u_recover@goofish", peer_user_id="rec", peer_nick="重连买家", incoming_messages=[
        {"message_id": "r1", "sender": "system", "msg_type": "card", "text": "[我已付款，等待你发货]", "created_at_ms": now_ms - 5000},
        {"message_id": "r2", "sender": "peer", "msg_type": "text", "text": "怎么还没物流啊", "created_at_ms": now_ms - 1000},
    ])
    repo.orders_col.insert_one({
        "owner": "alice", "channel": "xianyu", "cid": "u_recover@goofish", "external_item_id": "item_rec",
        "order_id": "ord_rec_1", "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False,
        "is_refunding": False, "is_closed": False, "paid_event_emitted": True, "paid_notice_sent": False, "created_at": now,
    })

    repo.upsert_conversation_messages("alice", "xianyu", external_item_id="item_ref", cid="u_refund_off@goofish", peer_user_id="ref", peer_nick="退单买家", incoming_messages=[
        {"message_id": "rf1", "sender": "system", "msg_type": "card", "text": "[我已付款，等待你发货]", "created_at_ms": now_ms - 5000},
    ])
    repo.orders_col.insert_one({
        "owner": "alice", "channel": "xianyu", "cid": "u_refund_off@goofish", "external_item_id": "item_ref",
        "order_id": "ord_ref_off", "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False,
        "is_refunding": False, "is_closed": False, "paid_event_emitted": True, "paid_notice_sent": False, "created_at": now,
    })

    repo.upsert_conversation_messages("alice", "xianyu", external_item_id="item_hp", cid="u_human_pre@goofish", peer_user_id="hp", peer_nick="售前人工", incoming_messages=[
        {"message_id": "hp1", "sender": "peer", "msg_type": "text", "text": "能便宜吗", "created_at_ms": now_ms - 9000},
        {"message_id": "hp2", "sender": "me", "msg_type": "text", "text": "底价了亲", "created_at_ms": now_ms - 8000},
        {"message_id": "hp3", "sender": "system", "msg_type": "card", "text": "[我已付款，等待你发货]", "created_at_ms": now_ms - 3000},
    ])
    repo.orders_col.insert_one({
        "owner": "alice", "channel": "xianyu", "cid": "u_human_pre@goofish", "external_item_id": "item_hp",
        "order_id": "ord_hum_pre", "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False,
        "is_refunding": False, "is_closed": False, "paid_event_emitted": True, "paid_notice_sent": False, "created_at": now,
    })

    repo.upsert_conversation_messages("alice", "xianyu", external_item_id="item_hpost", cid="u_human_post@goofish", peer_user_id="hpo", peer_nick="售后已回", incoming_messages=[
        {"message_id": "ho1", "sender": "system", "msg_type": "card", "text": "[我已付款，等待你发货]", "created_at_ms": now_ms - 6000},
        {"message_id": "ho2", "sender": "me", "msg_type": "text", "text": "刚帮你下好单了", "created_at_ms": now_ms - 4000},
    ])
    repo.orders_col.insert_one({
        "owner": "alice", "channel": "xianyu", "cid": "u_human_post@goofish", "external_item_id": "item_hpost",
        "order_id": "ord_hum_post", "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False,
        "is_refunding": False, "is_closed": False, "paid_event_emitted": True, "paid_notice_sent": False, "created_at": now,
    })

    repo.upsert_conversation_messages("alice", "xianyu", external_item_id="item_hleg", cid="u_human_legacy@goofish", peer_user_id="hlg", peer_nick="老手工单", incoming_messages=[
        {"message_id": "hl1", "sender": "me", "msg_type": "text", "text": "我帮你下单了等我发截图", "created_at_ms": now_ms - 9000},
        {"message_id": "hl2", "sender": "peer", "msg_type": "text", "text": "好的谢谢", "created_at_ms": now_ms - 7000},
    ])
    repo.orders_col.insert_one({
        "owner": "alice", "channel": "xianyu", "cid": "u_human_legacy@goofish", "external_item_id": "item_hleg",
        "order_id": "ord_hum_leg", "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False,
        "is_refunding": False, "is_closed": False, "paid_event_emitted": True, "paid_notice_sent": False, "created_at": now,
    })

    # 模拟短连接掉线后再上线恢复，触发一次 is_initial_sync=True 恢复扫描
    im_svc._on_im_state_change("xianyu::alice", {"im_state": "recovering", "im_message": "重连中"})
    im_svc._on_im_state_change("xianyu::alice", {"im_state": "online", "im_message": "实时消息监控中"})
    im_svc._on_conversations_sync("xianyu::alice", [{
        "cid": "u_recover@goofish", "external_item_id": "item_rec", "peer_user_id": "rec", "peer_nick": "重连买家", "messages": [],
    }])

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        cids_sent = {c for c, _ in sent_records}
        if {"u_recover@goofish", "u_human_pre@goofish"} <= cids_sent:
            break
        time.sleep(0.01)

    assert [t for c, t in sent_records if c == "u_recover@goofish"] == [PAID_NOTICE_TEXT]
    assert [t for c, t in sent_records if c == "u_human_pre@goofish"] == [PAID_NOTICE_TEXT]
    assert not any(c == "u_refund_off@goofish" for c, _ in sent_records)
    assert not any(c == "u_human_post@goofish" for c, _ in sent_records)
    assert not any(c == "u_human_legacy@goofish" for c, _ in sent_records)
    assert repo.get_order("alice", "xianyu", "u_refund_off@goofish")["is_refunding"] is True

    # 再次重连同步也不重复发送（严格幂等）
    im_svc._on_im_state_change("xianyu::alice", {"im_state": "recovering", "im_message": "重连中"})
    im_svc._on_im_state_change("xianyu::alice", {"im_state": "online", "im_message": "实时消息监控中"})
    im_svc._on_conversations_sync("xianyu::alice", [{
        "cid": "u_recover@goofish", "external_item_id": "item_rec", "peer_user_id": "rec", "peer_nick": "重连买家", "messages": [],
    }])
    time.sleep(0.15)
    assert [t for c, t in sent_records if c == "u_recover@goofish"] == [PAID_NOTICE_TEXT]
    assert [t for c, t in sent_records if c == "u_human_pre@goofish"] == [PAID_NOTICE_TEXT]

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()

    hub.shutdown()


def test_selection_commission_display_and_sort_by_commission_desc(tmp_path):
    from bson.decimal128 import Decimal128

    now = datetime.datetime.now(datetime.timezone.utc)
    env = _build_env(tmp_path)
    db, repo, app = env["db"], env["repo"], env["app"]
    repo.create_user("alice", hash_password("pass123"), bound_shop_uid="u_shop_1")

    # 1) 比价精选候选：涵盖 Decimal128 佣金、按比例反算、零佣金、缺失佣金及 candidate_product 兜底
    db.get_collection("products").insert_one({
        "platform": "jd", "product_id": "c_high", "name": "高佣商品",
        "activity_price": 50.0, "commission_amount": Decimal128("12.80"), "commission_rate": 25.6, "updated_at": now,
    })
    db.get_collection("products").insert_one({
        "platform": "pdd", "product_id": "c_mid_rate_only", "name": "仅比例商品",
        "activity_price": 40.0, "commission_rate": 15.0, "updated_at": now,
    })
    db.get_collection("products").insert_one({
        "platform": "taobao", "product_id": "c_zero", "name": "零佣商品",
        "activity_price": 19.9, "commission_amount": 0.0, "commission_rate": 0.0, "updated_at": now,
    })
    # c_missing 商品文档无佣金且 candidate_product 无佣金；c_snap_fallback 商品文档无佣金但 candidate_product 有快照佣金
    db.get_collection("products").insert_one({
        "platform": "pdd", "product_id": "c_missing", "name": "缺佣商品",
        "activity_price": 35.0, "updated_at": now,
    })
    db.get_collection("products").insert_one({
        "platform": "pdd", "product_id": "c_snap_fallback", "name": "快照兜底佣金商品",
        "activity_price": 35.0, "updated_at": now,
    })
    for pid, ratio, want, eval_at, eval_p, cand in [
        ("c_zero", 3.10, 99, "2026-11-30T01:00:00Z", 19.9, {}),
        ("c_missing", 2.80, 80, "2026-11-30T02:00:00Z", 35.0, {}),
        ("c_snap_fallback", 1.90, 20, "2026-11-30T02:30:00Z", 35.0, {"commission_amount": 3.5, "commission_rate": 10.0}),
        ("c_mid_rate_only", 1.50, 15, "2026-11-30T03:00:00Z", 40.0, {}),
        ("c_high", 1.20, 10, "2026-11-30T04:00:00Z", 50.0, {}),
    ]:
        plat = "jd" if pid == "c_high" else ("taobao" if pid == "c_zero" else "pdd")
        db.get_collection("xianyu_deal_evaluations").insert_one({
            "platform": plat,
            "product_id": pid,
            "source_type": "official",
            "is_my_product_better": True,
            "final_winner": "my_product",
            "cost_performance_ratio": ratio,
            "activity_price": eval_p,
            "evaluated_at": eval_at,
            "candidate_product": cand,
            "best_xianyu_product": {"item_id": f"xy_{pid}", "comparable_price": 60.0, "want_cnt": want},
        })

    # 2) 收藏夹候选
    db.get_collection("favorites").insert_one({
        "uid": "u_shop_1", "platform": "taobao", "product_id": "c_zero",
        "collected_price": 19.9, "created_at": now,
    })
    db.get_collection("favorites").insert_one({
        "uid": "u_shop_1", "platform": "pdd", "product_id": "c_mid_rate_only",
        "collected_price": 40.0, "created_at": now - datetime.timedelta(minutes=5),
    })
    db.get_collection("favorites").insert_one({
        "uid": "u_shop_1", "platform": "jd", "product_id": "c_high",
        "collected_price": 50.0, "created_at": now - datetime.timedelta(minutes=10),
    })

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200

        # 比价精选按佣金从高到低排序：12.80 > 6.00 (40*15%) > 3.50 (fallback) > 0.0 > None
        res_eval_comm = client.get("/api/candidates/evaluations?sort_by=commission").json()["data"]
        assert res_eval_comm["sort_by"] == "commission"
        assert [x["product_id"] for x in res_eval_comm["items"]] == [
            "c_high", "c_mid_rate_only", "c_snap_fallback", "c_zero", "c_missing",
        ]
        assert res_eval_comm["items"][0]["commission_amount"] == 12.8
        assert res_eval_comm["items"][0]["commission_rate"] == 25.6
        assert res_eval_comm["items"][1]["commission_amount"] == 6.0
        assert res_eval_comm["items"][1]["commission_rate"] == 15.0
        assert res_eval_comm["items"][2]["commission_amount"] == 3.5
        assert res_eval_comm["items"][3]["commission_amount"] == 0.0
        assert res_eval_comm["items"][4]["commission_amount"] is None

        # 原有按想要数 / 按性价比排序不受影响且仍携带佣金字段
        res_eval_want = client.get("/api/candidates/evaluations?sort_by=want").json()["data"]
        assert res_eval_want["items"][0]["product_id"] == "c_zero"
        assert res_eval_want["items"][0]["commission_amount"] == 0.0
        res_eval_ratio = client.get("/api/candidates/evaluations?sort_by=ratio").json()["data"]
        assert res_eval_ratio["items"][0]["product_id"] == "c_zero"

        # 收藏夹展示佣金 + 支持按佣金从高到低排序（默认 recent 按时间）
        res_fav_recent = client.get("/api/candidates/favorites").json()["data"]
        assert [x["product_id"] for x in res_fav_recent["items"]] == ["c_zero", "c_mid_rate_only", "c_high"]
        res_fav_comm = client.get("/api/candidates/favorites?sort_by=commission").json()["data"]
        assert res_fav_comm["sort_by"] == "commission"
        assert [x["product_id"] for x in res_fav_comm["items"]] == ["c_high", "c_mid_rate_only", "c_zero"]
        assert res_fav_comm["items"][0]["commission_amount"] == 12.8
        assert res_fav_comm["items"][2]["commission_amount"] == 0.0

        # 录用至我的商品库后，详情与列表均带佣金且支持按佣金排序
        d1 = client.post("/api/items/draft", json={"platform": "taobao", "product_id": "c_zero", "auto_generate_copy": False}).json()["data"]
        d2 = client.post("/api/items/draft", json={"platform": "jd", "product_id": "c_high", "auto_generate_copy": False}).json()["data"]
        d3 = client.post("/api/items/draft", json={"platform": "pdd", "product_id": "c_mid_rate_only", "auto_generate_copy": False}).json()["data"]
        assert d2["commission_amount"] == 12.8
        assert d2["commission_rate"] == 25.6

        detail_d2 = client.get(f"/api/items/{d2['listing_id']}").json()["data"]
        assert detail_d2["commission_amount"] == 12.8

        res_items_comm = client.get("/api/items?status=active&sort_by=commission").json()["data"]
        assert res_items_comm["sort_by"] == "commission"
        assert [x["product_id"] for x in res_items_comm["items"]] == ["c_high", "c_mid_rate_only", "c_zero"]
        assert d1["listing_id"] != d2["listing_id"] != d3["listing_id"]

        # 静态 JS/HTML 均包含佣金展示与排序逻辑
        js_text = client.get("/static/app.js").text
        for tok in ("setEvalSortBy", "setFavSortBy", "setListingSortBy", "hasCommission", "formatMoney"):
            assert tok in js_text

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()


def test_selection_commission_rate_sort_and_numeric_filters(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)
    env = _build_env(tmp_path)
    db, repo, app = env["db"], env["repo"], env["app"]
    repo.create_user("alice", hash_password("pass123"), bound_shop_uid="u_shop_rate")

    # 造一组覆盖高佣低比例、低佣高比例、性价比 0.65 / 0.35 / 1.40 的商品
    db.get_collection("products").insert_one({
        "platform": "jd", "product_id": "p_high_amt_low_rate", "name": "大件高佣低比例",
        "activity_price": 200.0, "commission_amount": 16.0, "commission_rate": 8.0, "updated_at": now,
    })
    db.get_collection("products").insert_one({
        "platform": "pdd", "product_id": "p_mid_amt_high_rate", "name": "小件高比例",
        "activity_price": 20.0, "commission_amount": 6.0, "commission_rate": 30.0, "updated_at": now,
    })
    db.get_collection("products").insert_one({
        "platform": "taobao", "product_id": "p_ratio_065", "name": "0.65性价比高佣品",
        "activity_price": 40.0, "commission_amount": 8.0, "commission_rate": 20.0, "updated_at": now,
    })
    db.get_collection("products").insert_one({
        "platform": "jd", "product_id": "p_ratio_035", "name": "0.35低性价比品",
        "activity_price": 30.0, "commission_amount": 4.5, "commission_rate": 15.0, "updated_at": now,
    })

    for pid, plat, winner, is_better, ratio, want, eval_at, eval_p in [
        ("p_high_amt_low_rate", "jd", "my_product", True, 1.40, 20, "2026-11-30T01:00:00Z", 200.0),
        ("p_mid_amt_high_rate", "pdd", "tie", False, 1.00, 30, "2026-11-30T02:00:00Z", 20.0),
        ("p_ratio_065", "taobao", "xianyu_product", False, 0.65, 50, "2026-11-30T03:00:00Z", 40.0),
        ("p_ratio_035", "jd", "xianyu_product", False, 0.35, 80, "2026-11-30T04:00:00Z", 30.0),
    ]:
        db.get_collection("xianyu_deal_evaluations").insert_one({
            "platform": plat,
            "product_id": pid,
            "source_type": "official",
            "is_my_product_better": is_better,
            "final_winner": winner,
            "cost_performance_ratio": ratio,
            "activity_price": eval_p,
            "evaluated_at": eval_at,
            "best_xianyu_product": {"item_id": f"xy_{pid}", "comparable_price": 45.0, "want_cnt": want},
        })

    for idx, (plat, pid, price) in enumerate([
        ("jd", "p_high_amt_low_rate", 200.0),
        ("pdd", "p_mid_amt_high_rate", 20.0),
        ("taobao", "p_ratio_065", 40.0),
    ]):
        db.get_collection("favorites").insert_one({
            "uid": "u_shop_rate",
            "platform": plat,
            "product_id": pid,
            "collected_price": price,
            "created_at": now - datetime.timedelta(minutes=idx),
        })

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200

        # 1. 比价精选：按佣金比例降序（30% > 20% > 15% > 8%）
        res_rate = client.get("/api/candidates/evaluations?sort_by=commission_rate&include_all_winners=true").json()["data"]
        assert res_rate["sort_by"] == "commission_rate"
        assert [x["product_id"] for x in res_rate["items"]] == [
            "p_mid_amt_high_rate", "p_ratio_065", "p_ratio_035", "p_high_amt_low_rate",
        ]

        # 2. 比价精选：最低性价比=0.5 即使未显式传 include_all_winners 也自动包含 >= 0.5 的参考款并过滤掉 0.35
        res_ratio_05 = client.get("/api/candidates/evaluations?min_ratio=0.5&sort_by=commission_rate").json()["data"]
        assert [x["product_id"] for x in res_ratio_05["items"]] == [
            "p_mid_amt_high_rate", "p_ratio_065", "p_high_amt_low_rate",
        ]

        # 3. 比价精选：组合筛选 最低佣金>=7 + 最低比例>=10% + 最低性价比>=0.5 + 价格<=100 -> 仅剩 p_ratio_065 (¥40, 佣金¥8, 20%, 0.65x)
        res_combo = client.get(
            "/api/candidates/evaluations?min_commission=7&min_commission_rate=10&min_ratio=0.5&max_price=100"
        ).json()["data"]
        assert [x["product_id"] for x in res_combo["items"]] == ["p_ratio_065"]

        # 4. 收藏夹：按佣金比例排序 + 最低佣金/价格筛选
        res_fav_rate = client.get("/api/candidates/favorites?sort_by=commission_rate").json()["data"]
        assert [x["product_id"] for x in res_fav_rate["items"]] == [
            "p_mid_amt_high_rate", "p_ratio_065", "p_high_amt_low_rate",
        ]
        res_fav_filtered = client.get(
            "/api/candidates/favorites?min_commission=7&min_price=30&max_price=100"
        ).json()["data"]
        assert [x["product_id"] for x in res_fav_filtered["items"]] == ["p_ratio_065"]

        # 5. 我的商品库：按佣金比例排序 + 带后置过滤时的准确分页 total/has_more
        client.post("/api/items/draft", json={"platform": "jd", "product_id": "p_high_amt_low_rate", "auto_generate_copy": False})
        client.post("/api/items/draft", json={"platform": "pdd", "product_id": "p_mid_amt_high_rate", "auto_generate_copy": False})
        client.post("/api/items/draft", json={"platform": "taobao", "product_id": "p_ratio_065", "auto_generate_copy": False})

        res_items_rate = client.get("/api/items?status=active&sort_by=commission_rate").json()["data"]
        assert [x["product_id"] for x in res_items_rate["items"]] == [
            "p_mid_amt_high_rate", "p_ratio_065", "p_high_amt_low_rate",
        ]
        res_items_filtered_p1 = client.get(
            "/api/items?status=active&sort_by=updated&min_commission=7&page=1&page_size=1"
        ).json()["data"]
        assert res_items_filtered_p1["total"] == 2
        assert res_items_filtered_p1["has_more"] is True
        assert len(res_items_filtered_p1["items"]) == 1

        # 6. 前端模板与 JS 默认放开全部可比（不再锁 >=1），并包含比例排序与所有筛选输入框
        html = client.get("/").text
        js_text = client.get("/static/app.js").text
        for tok in ("commission_rate", "minCommission", "minCommissionRate", "minRatio", "minPrice", "maxPrice", "resetEvalFilters"):
            assert tok in html
            assert tok in js_text
        assert "poolIncludeAll = ref(true)" in js_text

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()


def test_default_batch_upstream_verifier_uses_product_ref_and_recovers_deal_cache(monkeypatch):
    """回归测试：batch_refresh 默认批量扫价必须传 ProductRef（否则 JD/TB/PDD 报 'str' object has no attribute 'key'），并能随官方价回落恢复线报有效价。"""
    from xianyu_workbench.bridge import ensure_mobile_web_on_path
    from xianyu_workbench.upstream_guard import UpstreamGuard, default_batch_upstream_verifier

    ensure_mobile_web_on_path()
    from adapters.base import ProductRef

    now = datetime.datetime.now(datetime.timezone.utc)
    seen_calls = []
    live_prices = {"jd": 29.09, "pdd": 18.9}

    class _StrictRefAdapter:
        BATCH_MAX = 20

        def __init__(self, platform: str):
            self.platform = platform

        def batch_get_goods_details(self, refs) -> Dict[str, Dict[str, Any]]:
            seen_calls.append((self.platform, list(refs)))
            outcomes: Dict[str, Dict[str, Any]] = {}
            for raw_ref in refs:
                # 与线上 JdAdapter/TbAdapter/PddAdapter 一致：必须传入 ProductRef，传 str 会触发 AttributeError
                key = raw_ref.key
                _ = (raw_ref.goods_id, raw_ref.goods_sign)
                assert isinstance(raw_ref, ProductRef)
                outcomes[key] = {
                    "status": "success",
                    "data": {
                        "goods_id": raw_ref.goods_id,
                        "goods_sign": raw_ref.goods_sign,
                        "price": live_prices[self.platform],
                    },
                }
            return outcomes

    import adapters as mobile_adapters

    monkeypatch.setattr(mobile_adapters, "get_adapter", lambda plat: _StrictRefAdapter(plat))

    batch_out = default_batch_upstream_verifier([
        ("jd", "6ad088c7Fc93feb22_0083320320210d8a", "eu8jj1faWhFN1Y0LmaDhN1YPN9w1K8_385Vjhm2y2N01EtEx6"),
        ("pdd", "835982902492", "pdd_sign_ok"),
    ])
    assert batch_out[("jd", "6ad088c7Fc93feb22_0083320320210d8a")]["ok"] is True
    assert batch_out[("jd", "6ad088c7Fc93feb22_0083320320210d8a")]["live_price"] == 29.09
    assert batch_out[("pdd", "835982902492")]["ok"] is True
    assert batch_out[("pdd", "835982902492")]["live_price"] == 18.9
    assert len(seen_calls) == 2

    # 全链路验证 UpstreamGuard(默认 default_batch_upstream_verifier) 对外链线报涨价拦截 -> 券回归后 batch_refresh 恢复
    db = _MemoryDB()
    repo = WorkbenchRepository(db)
    repo.products_col.insert_one({
        "platform": "jd",
        "product_id": "6ad088c7Fc93feb22_0083320320210d8a",
        "goods_sign": "eu8jj1faWhFN1Y0LmaDhN1YPN9w1K8_385Vjhm2y2N01EtEx6",
        "name": "巧姨挂绳乳胶手套 3双 M码",
        "price": 29.09,
        "activity_price": 23.09,
        "updated_at": now,
        "deal_info": {"is_deal_tip": True, "deal_price": 19.09, "official_price": 23.09},
    })
    repo.products_col.insert_one({
        "platform": "pdd",
        "product_id": "835982902492",
        "goods_sign": "pdd_sign_ok",
        "name": "生抽酱油",
        "price": 38.9,
        "activity_price": 18.9,
        "updated_at": now,
        "deal_info": {"is_deal_tip": True, "deal_price": 15.9, "official_price": 18.9},
    })
    l_jd = {
        "listing_id": "xyl_glove",
        "owner": "alice",
        "platform": "jd",
        "product_id": "6ad088c7Fc93feb22_0083320320210d8a",
        "status": "ready",
        "title": "巧姨乳胶手套",
        "price": 19.09,
        "updated_at": now,
    }
    l_pdd = {
        "listing_id": "xyl_soy",
        "owner": "alice",
        "platform": "pdd",
        "product_id": "835982902492",
        "status": "ready",
        "title": "生抽",
        "price": 18.9,
        "updated_at": now,
    }
    repo.listings_col.insert_one(dict(l_jd))
    repo.listings_col.insert_one(dict(l_pdd))

    guard = UpstreamGuard(repo)
    # 1) 京东 6 元券掉券 -> official_live=29.09 > 23.09 -> 拒绝 19.09，按 29.09 拦截
    h1 = guard.batch_refresh("alice", [l_jd, l_pdd])
    assert h1["xyl_glove"]["live_price"] == 29.09
    assert h1["xyl_glove"]["price_inverted_alert"] is True
    assert h1["xyl_soy"]["live_price"] == 15.9
    assert h1["xyl_soy"]["upstream_alert"] is False

    # 2) 若后续京东 6 元券恢复 (23.09) -> batch_refresh 能立刻刷回 effective_live_price=19.09
    live_prices["jd"] = 23.09
    reloaded = repo.list_all_active_listings("alice")
    h2 = guard.batch_refresh("alice", reloaded)
    assert h2["xyl_glove"]["live_price"] == 19.09
    assert h2["xyl_glove"]["upstream_alert"] is False
    saved_glove = repo.get_listing_by_id("alice", "xyl_glove")
    assert saved_glove["upstream_cache"]["official_live_price"] == 23.09
    assert saved_glove["upstream_cache"]["effective_live_price"] == 19.09


def test_publish_item_on_page_switches_category_on_hidden_required_attribute(monkeypatch):
    """回归测试：吊带背心/组合型花茶等隐性必填类目属性缺失触发 FAIL_BIZ_CATEGORY_ATTRIBUTE_REQUIRED 时，自动切换「其他闲置」并重试发布。"""
    import types
    import xianyu_workbench.client.seller as xy_seller

    class _FakeLocator:
        def __init__(self, on_click=None):
            self._on_click = on_click
            self.first = self

        def count(self):
            return 1

        def click(self):
            if callable(self._on_click):
                self._on_click()

        def fill(self, _value):
            return None

        def set_input_files(self, _files):
            return None

    class _FakePublishPage:
        def __init__(self, initial_cat: str, fail_every_time: bool = False):
            self.url = "https://www.goofish.com/publish"
            self.category = initial_cat
            self.fail_every_time = fail_every_time
            self.clicks = 0
            self.listeners = {}
            self.tips = ""

        def on(self, event, cb):
            self.listeners.setdefault(event, []).append(cb)

        def remove_listener(self, event, cb):
            if event in self.listeners and cb in self.listeners[event]:
                self.listeners[event].remove(cb)

        def goto(self, url, **_kw):
            self.url = url

        def wait_for_timeout(self, _ms):
            return None

        def _emit_response(self, api_url: str, payload: Dict[str, Any]):
            resp = types.SimpleNamespace(url=api_url, json=lambda p=payload: p)
            for cb in list(self.listeners.get("response", [])):
                cb(resp)

        def locator(self, selector: str):
            if selector == '[contenteditable="true"]':
                def _on_editor_click():
                    self._emit_response(
                        "https://h5api.m.goofish.com/h5/mtop.taobao.idle.kgraph.property.recommend/2.0/",
                        {
                            "data": {
                                "cardList": [
                                    {
                                        "cardType": "20401",
                                        "cardData": {
                                            "propertyId": "-10000",
                                            "propertyName": "分类",
                                            "valuesList": [{"catName": self.category, "isClicked": "1"}],
                                        },
                                    }
                                ]
                            }
                        },
                    )
                return _FakeLocator(on_click=_on_editor_click)
            if 'button:has-text("发布")' in selector:
                def _on_publish_click():
                    self.clicks += 1
                    if self.category in ("其他闲置", "其他服务") and not self.fail_every_time:
                        self.tips = ""
                        self._emit_response(
                            "https://h5api.m.goofish.com/h5/mtop.idle.pc.idleitem.publish/1.0/",
                            {"ret": ["SUCCESS::调用成功"], "data": {"itemId": "110999888777"}},
                        )
                    else:
                        self.tips = "当前商品信息填写有误，具体原因暂请到APP发布查看"
                        self._emit_response(
                            "https://h5api.m.goofish.com/h5/mtop.idle.pc.idleitem.publish/1.0/",
                            {
                                "ret": ["FAIL_BIZ_CATEGORY_ATTRIBUTE_REQUIRED::当前商品信息填写有误，具体原因暂请到APP发布查看"],
                                "data": {},
                            },
                        )
                return _FakeLocator(on_click=_on_publish_click)
            return _FakeLocator()

        def evaluate(self, _script, *_args):
            return {"tip": self.tips, "cat": self.category}

    monkeypatch.setattr(xy_seller, "_verify_account_online", lambda *a, **k: "4229872747")
    monkeypatch.setattr(xy_seller, "_wait_for_images_uploaded", lambda *a, **k: None)
    monkeypatch.setattr(xy_seller, "_disable_coin_deduction_if_present", lambda *a, **k: {"found": False, "unchecked": False, "failed": False})
    monkeypatch.setattr(xy_seller, "_collect_page_error_tips", lambda p: p.tips)
    monkeypatch.setattr(xy_seller, "_capture_publish_failure_screenshot", lambda *a, **k: "")

    switch_calls = []

    def _fake_switch(page, recommend_resps):
        switch_calls.append(page.category)
        page.category = "其他闲置"
        recommend_resps.append({
            "data": {
                "cardList": [
                    {
                        "cardType": "20401",
                        "cardData": {
                            "propertyId": "-10000",
                            "propertyName": "分类",
                            "valuesList": [{"catName": "其他闲置", "isClicked": "1"}],
                        },
                    }
                ]
            }
        })
        return True

    monkeypatch.setattr(xy_seller, "_switch_category_to_other_idle", _fake_switch)

    # 1. 初次按「吊带背心」提交被服务端隐性必填属性拦截 -> 自动切换「其他闲置」并重试上架成功
    page_ok = _FakePublishPage(initial_cat="吊带背心")
    res_ok = xy_seller._publish_item_on_page(
        None,
        page_ok,
        {"display_name": "清和愿ovo"},
        clean_title="氧心自带胸垫V领保暖背心2件 贴身塑形",
        clean_desc="亲肤保暖",
        local_files=["/tmp/fake.jpg"],
        price=43.9,
        user_data_dir="W:/temp/test_xy",
    )
    assert res_ok["ok"] is True
    assert res_ok["item_id"] == "110999888777"
    assert page_ok.clicks == 2
    assert switch_calls == ["吊带背心"]

    # 2. 若本身已是「其他闲置」仍失败 -> 不死循环重试，直接如实返回 PUBLISH_FAILED
    switch_calls.clear()
    page_already_other = _FakePublishPage(initial_cat="其他闲置", fail_every_time=True)
    res_fail = xy_seller._publish_item_on_page(
        None,
        page_already_other,
        {"display_name": "清和愿ovo"},
        clean_title="测试异常商品",
        clean_desc="描述",
        local_files=["/tmp/fake.jpg"],
        price=10.0,
        user_data_dir="W:/temp/test_xy",
    )
    assert res_fail["ok"] is False
    assert res_fail["error_code"] == "PUBLISH_FAILED"
    assert page_already_other.clicks == 1
    assert switch_calls == []

    # 3. 测试真实 _switch_category_to_other_idle 防误判：若分类仍停留在「吊带背心」而非「其他闲置」，必须返回 False
    monkeypatch.undo()
    class _StuckSwitchPage:
        def locator(self, _sel):
            return _FakeLocator()
        def wait_for_timeout(self, _ms):
            return None
        def evaluate(self, _script, *_args):
            return {"tip": "", "cat": "吊带背心"}
        class keyboard:
            @staticmethod
            def press(_k):
                return None

    recs_stuck: List[Dict[str, Any]] = []
    assert xy_seller._switch_category_to_other_idle(_StuckSwitchPage(), recs_stuck) is False


def test_unified_order_lifecycle_forced_reminder_and_ship_confirm(tmp_path):
    """验证全平台极简两步订单流（记采购单号+备注 -> 提交物流单号自动闲鱼发货）、严格以闲鱼实际发货为准、及 15 分钟兜底巡检。"""
    from xianyu_workbench.client.im_ws import parse_trade_headinfo
    from xianyu_workbench.pdd_buyer.fulfillment import PddFulfillmentService

    # 1. parse_trade_headinfo 必须把「宝贝已发出，买家还没确认收货」正确识别为已发货且已付款
    parsed_shipped = parse_trade_headinfo({
        "commonData": {"orderId": "5127956677235113223", "utArgs": {"orderStatusName": "宝贝已发出，买家还没确认收货"}},
        "middle": {"data": {"tips": "物流运输中"}},
        "right": {"data": {"btnList": []}},
    })
    assert parsed_shipped["is_shipped"] is True
    assert parsed_shipped["is_paid"] is True
    assert parsed_shipped["trade_state"] == "shipped"

    parsed_wait = parse_trade_headinfo({
        "commonData": {"orderId": "3317041813005206686", "utArgs": {"orderStatusName": "等待卖家发货"}},
        "middle": {"data": {"tips": "买家拍下了宝贝，并且已经付款"}},
        "right": {"data": {"btnList": [{"name": "去发货", "tradeAction": "DELIVER"}]}},
    })
    assert parsed_wait["is_shipped"] is False
    assert parsed_wait["is_paid"] is True
    assert parsed_wait["trade_state"] == "paid_to_ship"

    # 2. 端到端全平台（JD/淘宝/PDD）统一两步闭环 + 严格以闲鱼真实发货反馈为准
    env = _build_env(tmp_path)
    repo, im_svc, order_svc, app = env["repo"], env["im"], env["orders"], env["app"]
    hub = im_svc.hub
    hub._ship_verify_retry_delay_sec = 0.01
    repo.create_user("alice", hash_password("pass123"))
    now = datetime.datetime.now(datetime.timezone.utc)

    # 配置真实闲鱼 MTOP 发货与回查桩，按 cid 控制不同线上反馈场景
    consign_calls: List[tuple] = []
    live_xianyu_state: Dict[str, str] = {
        "cid_jd_paid@goofish": "paid_to_ship",
        "cid_pdd_paid@goofish": "paid_to_ship",
        "cid_tb_shipped@goofish": "shipped",
        "cid_unpaid@goofish": "unpaid",
    }
    order_id_by_cid = {
        "cid_jd_paid@goofish": "ord_jd_1",
        "cid_pdd_paid@goofish": "ord_pdd_paid_1",
        "cid_tb_shipped@goofish": "ord_tb_1",
        "cid_unpaid@goofish": "ord_unpaid_1",
    }
    unconfirmed_cids = {"cid_jd_paid@goofish"}  # 模拟 JD 首次提交后闲鱼接口尚未变为已发货（SHIP_UNCONFIRMED）

    def fake_headinfo(_item_id, cid, *, cookies=None, desktop_ua=""):
        st = live_xianyu_state.get(cid, "paid_to_ship")
        oid = order_id_by_cid.get(cid, "ord_unknown")
        if st == "shipped":
            raw = {
                "commonData": {"orderId": oid, "utArgs": {"orderStatusName": "宝贝已发出，买家还没确认收货"}},
                "middle": {"data": {"tips": "物流运输中"}},
                "right": {"data": {"btnList": []}},
            }
        elif st == "refunding":
            raw = {
                "commonData": {"orderId": oid, "utArgs": {"orderStatusName": "退款中"}},
                "middle": {"data": {"tips": "买家申请退款"}},
                "right": {"data": {"btnList": []}},
            }
        elif st == "unpaid":
            raw = {
                "commonData": {"orderId": oid, "utArgs": {"orderStatusName": "等待买家付款"}},
                "middle": {"data": {"tips": "等待买家付款"}},
                "right": {"data": {"btnList": []}},
            }
        else:
            raw = {
                "commonData": {"orderId": oid, "utArgs": {"orderStatusName": "等待卖家发货"}},
                "middle": {"data": {"tips": "买家拍下了宝贝，并且已经付款"}},
                "right": {"data": {"btnList": [{"name": "去发货", "tradeAction": "DELIVER"}]}},
            }
        parsed = parse_trade_headinfo(raw)
        parsed["checked_at"] = now.isoformat().replace("+00:00", "Z")
        return {"ok": True, "trade_info": parsed, "updated_cookies": cookies or {}}

    def fake_render(order_id, *, cookies=None, desktop_ua=""):
        return {"ok": True, "address_id": "24891041378", "updated_cookies": cookies or {}}

    def fake_guess(mail_no, *, cookies=None, desktop_ua=""):
        if "BAD" in mail_no:
            return {"ok": False, "error_code": "GUESS_MAILNO_FAILED", "message": "无法识别的物流单号"}
        return {"ok": True, "cp_code": "ZTO", "brand_code": "ZTO", "cp_name": "中通快递", "updated_cookies": cookies or {}}

    def fake_offline(order_id, *, mail_no, cp_code, brand_code, address_id, cookies=None, desktop_ua=""):
        consign_calls.append((order_id, mail_no, cp_code, brand_code, address_id))
        target_cid = next((c for c, oid in order_id_by_cid.items() if oid == order_id), "")
        if target_cid and target_cid not in unconfirmed_cids:
            live_xianyu_state[target_cid] = "shipped"
        return {"ok": True, "order_id": order_id, "updated_cookies": cookies or {}}

    hub._headinfo_fn = fake_headinfo
    hub._consign_render_fn = fake_render
    hub._guess_mailno_fn = fake_guess
    hub._consign_offline_fn = fake_offline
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

    repo.upsert_listing("alice", "jd", "hotpot_jd", set_fields={"title": "小龙坎火锅底料", "price": 25.9, "status": "ready", "auto_republish_enabled": False}, set_on_insert={"listing_id": "xyl_hotpot"})
    repo.upsert_listing("alice", "taobao", "tea_tb", set_fields={"title": "茉莉花茶", "price": 39.0, "status": "ready", "auto_republish_enabled": False}, set_on_insert={"listing_id": "xyl_tea"})
    repo.upsert_listing("alice", "pdd", "cola_pdd", set_fields={"title": "可口可乐5瓶", "price": 8.9, "status": "ready", "auto_republish_enabled": False}, set_on_insert={"listing_id": "xyl_cola_pdd"})
    repo.upsert_post("alice", "xianyu", "item_hotpot", set_fields={"listing_id": "xyl_hotpot", "status": "online", "title": "小龙坎火锅底料", "price": "25.90"})
    repo.upsert_post("alice", "xianyu", "item_tea", set_fields={"listing_id": "xyl_tea", "status": "online", "title": "茉莉花茶", "price": "39.00"})
    repo.upsert_post("alice", "xianyu", "item_cola_pdd", set_fields={"listing_id": "xyl_cola_pdd", "status": "online", "title": "可口可乐5瓶", "price": "8.90"})
    for cid, ext_id, nick in (
        ("cid_jd_paid@goofish", "item_hotpot", "买家JD"),
        ("cid_tb_shipped@goofish", "item_tea", "买家TB"),
        ("cid_pdd_paid@goofish", "item_cola_pdd", "买家PDD"),
        ("cid_unpaid@goofish", "item_hotpot", "买家未付"),
        ("cid_done@goofish", "item_hotpot", "买家完成"),
        ("cid_closed@goofish", "item_tea", "买家关闭"),
    ):
        repo.upsert_conversation_messages("alice", "xianyu", external_item_id=ext_id, cid=cid, peer_user_id=cid.split("@")[0], peer_nick=nick, incoming_messages=[])

    order_svc.record_verified_trade_info("alice", "xianyu", "item_hotpot", "cid_jd_paid@goofish", {
        "verified": True, "has_order": True, "order_id": "ord_jd_1",
        "trade_state": "paid_to_ship", "status_name": "买家拍下了宝贝，并且已经付款",
        "is_paid": True, "is_shipped": False, "is_refunding": False, "is_closed": False,
    })
    order_svc.record_verified_trade_info("alice", "xianyu", "item_tea", "cid_tb_shipped@goofish", {
        "verified": True, "has_order": True, "order_id": "ord_tb_1",
        "trade_state": "shipped", "status_name": "宝贝已发出，买家还没确认收货",
        "is_paid": True, "is_shipped": True, "is_refunding": False, "is_closed": False,
    })
    order_svc.record_verified_trade_info("alice", "xianyu", "item_cola_pdd", "cid_pdd_paid@goofish", {
        "verified": True, "has_order": True, "order_id": "ord_pdd_paid_1",
        "trade_state": "paid_to_ship", "status_name": "买家拍下了宝贝，并且已经付款",
        "is_paid": True, "is_shipped": False, "is_refunding": False, "is_closed": False,
    })
    order_svc.record_verified_trade_info("alice", "xianyu", "item_hotpot", "cid_unpaid@goofish", {
        "verified": True, "has_order": True, "order_id": "ord_unpaid_1",
        "trade_state": "unpaid", "status_name": "等待买家付款",
        "is_paid": False, "is_shipped": False, "is_refunding": False, "is_closed": False,
    })
    order_svc.record_verified_trade_info("alice", "xianyu", "item_hotpot", "cid_done@goofish", {
        "verified": True, "has_order": True, "order_id": "ord_done_1",
        "trade_state": "completed", "status_name": "买家已确认收货，交易成功",
        "is_paid": True, "is_shipped": True, "is_refunding": False, "is_closed": False,
    })
    order_svc.record_verified_trade_info("alice", "xianyu", "item_tea", "cid_closed@goofish", {
        "verified": True, "has_order": True, "order_id": "ord_closed_1",
        "trade_state": "closed", "status_name": "交易关闭",
        "is_paid": False, "is_shipped": False, "is_refunding": False, "is_closed": True,
    })

    # 若闲鱼实时仍显示未发货，即使旧库遗留 fulfillment_state='shipped' 也绝不误判为已发货！
    legacy_unshipped_ser = PddFulfillmentService._serialize({
        "fulfillment_id": "pf_fake_ship", "external_item_id": "item_pdd", "cid": "cid_pdd@goofish",
        "platform": "pdd", "order_id": "ord_pdd_1", "has_order": True,
        "trade_state": "paid_to_ship", "is_paid": True, "is_shipped": False, "is_refunding": False, "is_closed": False,
        "fulfillment_state": "shipped", "shipped_at": now, "seller_shipped": True,
        "seller_ordered": True, "upstream_order_no": "261129-000111",
    })
    assert legacy_unshipped_ser["is_shipped"] is False
    assert legacy_unshipped_ser["order_stage"] == "ordered_waiting_ship"
    assert legacy_unshipped_ser["needs_reminder"] is True

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        # 绝不再自动启动 PDD 后台轮询线程
        assert not any(t.name == "pdd-fulfillment-monitor" and t.is_alive() for t in threading.enumerate())

        ov1 = client.get("/api/workbench/overview").json()["data"]
        assert ov1["counts"]["active_orders"] == 4
        # TB 闲鱼侧已实际发货 -> 直接为 shipped，不再强提醒；JD + PDD 未发货 -> 2 个强提醒
        assert ov1["counts"]["order_reminders"] == 2
        assert ov1["counts"]["to_order_orders"] == 2
        assert ov1["counts"]["waiting_ship_orders"] == 0
        by_cid = {x["cid"]: x for x in ov1["active_orders"]}
        assert by_cid["cid_jd_paid@goofish"]["order_stage"] == "to_order"
        assert by_cid["cid_jd_paid@goofish"]["needs_reminder"] is True
        assert by_cid["cid_tb_shipped@goofish"]["order_stage"] == "shipped"
        assert by_cid["cid_tb_shipped@goofish"]["needs_reminder"] is False
        assert by_cid["cid_unpaid@goofish"]["order_stage"] == "unpaid"
        assert by_cid["cid_unpaid@goofish"]["needs_reminder"] is False

        # 阶段 1：空单号点「我已下单」必须被拒绝（400）
        assert client.post("/api/channels/xianyu/orders/cid_jd_paid@goofish/order-confirm", json={"ordered": True, "upstream_order_no": "   "}).status_code == 400

        # 阶段 1 -> 阶段 2：全平台统一录入采购单号 + 选填备注，不触发任何 PDD 自动拉单
        r_ord = client.post(
            "/api/channels/xianyu/orders/cid_jd_paid@goofish/order-confirm",
            json={"ordered": True, "upstream_order_no": "JD20261130001", "order_note": "要麻辣味两袋"},
        )
        assert r_ord.status_code == 200
        ord_data = r_ord.json()["data"]["order"]
        assert ord_data["seller_ordered"] is True
        assert ord_data["upstream_order_no"] == "JD20261130001"
        assert ord_data["order_note"] == "要麻辣味两袋"
        assert ord_data["order_stage"] == "ordered_waiting_ship"
        assert ord_data["needs_reminder"] is True

        # 修改备注接口
        r_note = client.post("/api/channels/xianyu/orders/cid_jd_paid@goofish/note", json={"order_note": "要微辣两袋+急发"})
        assert r_note.status_code == 200
        assert r_note.json()["data"]["order"]["order_note"] == "要微辣两袋+急发"

        # PDD 订单同款操作：与 JD 完全一致，无 pdd_tracking_started
        r_pdd_ord = client.post(
            "/api/channels/xianyu/orders/cid_pdd_paid@goofish/order-confirm",
            json={"ordered": True, "upstream_order_no": "261130-112233445566778", "order_note": "百亿补贴小号下单"},
        )
        assert r_pdd_ord.status_code == 200
        pdd_d = r_pdd_ord.json()["data"]
        assert "pdd_tracking_started" not in pdd_d
        assert pdd_d["order"]["upstream_order_no"] == "261130-112233445566778"
        assert pdd_d["order"]["order_note"] == "百亿补贴小号下单"
        assert pdd_d["order"]["order_stage"] == "ordered_waiting_ship"

        # 阶段 2 校验：空物流号 -> 400；无效物流号 -> 409 且绝不误标已发货
        assert client.post("/api/channels/xianyu/orders/cid_jd_paid@goofish/ship", json={"tracking_no": "   "}).status_code == 400
        r_bad_track = client.post("/api/channels/xianyu/orders/cid_jd_paid@goofish/ship", json={"tracking_no": "BAD123456"})
        assert r_bad_track.status_code == 409
        jd_after_bad = order_svc.get_order("alice", "xianyu", "cid_jd_paid@goofish")
        assert jd_after_bad["is_shipped"] is False and jd_after_bad.get("tracking_no") == ""

        # ★ 核心红线场景：提交合规物流号给闲鱼，但闲鱼实时状态仍显示「等待卖家发货」(SHIP_UNCONFIRMED)
        # 必须返回 409 告警，保留所填单号但绝不消除强提醒，绝不伪造已发货！
        r_unconf = client.post("/api/channels/xianyu/orders/cid_jd_paid@goofish/ship", json={"tracking_no": " ZTO 7890001 "})
        assert r_unconf.status_code == 409
        jd_unconf = PddFulfillmentService._serialize(order_svc.get_order("alice", "xianyu", "cid_jd_paid@goofish"))
        assert jd_unconf["is_shipped"] is False
        assert jd_unconf["tracking_no"] == "ZTO7890001"
        assert jd_unconf["last_error_code"] == "SHIP_UNCONFIRMED"
        assert jd_unconf["order_stage"] == "ordered_waiting_ship"
        assert jd_unconf["needs_reminder"] is True

        # 当闲鱼真实变为已发货并点击「刷新状态」后，才自动跃迁为已发货并清空 SHIP_UNCONFIRMED 告警！
        unconfirmed_cids.discard("cid_jd_paid@goofish")
        live_xianyu_state["cid_jd_paid@goofish"] = "shipped"
        r_ref_jd = client.post("/api/channels/xianyu/conversations/cid_jd_paid@goofish/order/refresh")
        assert r_ref_jd.status_code == 200
        jd_confirmed_ord = r_ref_jd.json()["data"]["conversation"]["order"]
        assert jd_confirmed_ord["is_shipped"] is True
        assert jd_confirmed_ord["order_stage"] == "shipped"
        assert jd_confirmed_ord["last_error_code"] == ""

        # 已真正发货的订单不可撤回未下单 (409)
        assert client.post("/api/channels/xianyu/orders/cid_jd_paid@goofish/order-confirm", json={"ordered": False}).status_code == 409

        # 正常一键成功场景（PDD 订单）：提交物流号 -> 自动调用闲鱼 offline consign -> 闲鱼回查确认为已发货 -> 200 + 解除强提醒
        r_pdd_ship = client.post("/api/channels/xianyu/orders/cid_pdd_paid@goofish/ship", json={"tracking_no": " 79160090578824 "})
        assert r_pdd_ship.status_code == 200
        pdd_ship_data = r_pdd_ship.json()["data"]
        assert pdd_ship_data["confirmed_shipped"] is True
        assert pdd_ship_data["already_shipped"] is False
        pdd_ord_shipped = pdd_ship_data["order"]
        assert pdd_ord_shipped["tracking_no"] == "79160090578824"
        assert pdd_ord_shipped["courier_name"] == "中通快递"
        assert pdd_ord_shipped["is_shipped"] is True
        assert pdd_ord_shipped["order_stage"] == "shipped"
        assert pdd_ord_shipped["needs_reminder"] is False
        assert ("ord_pdd_paid_1", "79160090578824", "ZTO", "ZTO", "24891041378") in consign_calls

        # 闲鱼此前已发货（TB 订单）：补填物流号登记，识别 XIANYU_ALREADY_SHIPPED 并保存运单号
        consign_before_tb = len(consign_calls)
        r_tb_rec = client.post("/api/channels/xianyu/orders/cid_tb_shipped@goofish/ship", json={"tracking_no": "SF1234567890"})
        assert r_tb_rec.status_code == 200
        assert r_tb_rec.json()["data"]["already_shipped"] is True
        assert r_tb_rec.json()["data"]["order"]["tracking_no"] == "SF1234567890"
        assert len(consign_calls) == consign_before_tb

        # 验证阶段 2 -> 阶段 1 撤回修改单号时完整保留 order_note
        repo.orders_col.update_one(
            {"owner": "alice", "channel": "xianyu", "cid": "cid_pdd_paid@goofish"},
            {"$set": {"is_shipped": False, "trade_state": "paid_to_ship"}},
        )
        r_unord = client.post("/api/channels/xianyu/orders/cid_pdd_paid@goofish/order-confirm", json={"ordered": False})
        assert r_unord.status_code == 200
        assert r_unord.json()["data"]["order"]["order_stage"] == "to_order"
        assert r_unord.json()["data"]["order"]["upstream_order_no"] == ""
        assert r_unord.json()["data"]["order"]["order_note"] == "百亿补贴小号下单"

        # 检验全周期历史与店铺帖子视图暴露统一采购单号、备注、物流号
        hist = client.get("/api/items/xyl_hotpot/history").json()["data"]
        jd_hist_row = next(o for o in hist["orders"] if o["cid"] == "cid_jd_paid@goofish")
        assert jd_hist_row["upstream_order_no"] == "JD20261130001"
        assert jd_hist_row["order_note"] == "要微辣两袋+急发"
        assert jd_hist_row["tracking_no"] == "ZTO7890001"
        assert jd_hist_row["courier_name"] == "中通快递"

        posts_sold = client.get("/api/channels/xianyu/posts?status=all").json()["data"]["items"]
        jd_post_row = next(p for p in posts_sold if p["external_item_id"] == "item_hotpot")
        assert jd_post_row["latest_upstream_order_no"] == "JD20261130001"
        assert jd_post_row["latest_order_note"] == "要微辣两袋+急发"
        assert jd_post_row["latest_tracking_no"] == "ZTO7890001"

        # 退款强提醒并拦截提交发货
        consign_before_ref = len(consign_calls)
        order_svc.record_verified_trade_info("alice", "xianyu", "item_hotpot", "cid_jd_paid@goofish", {
            "verified": True, "has_order": True, "order_id": "ord_jd_1",
            "trade_state": "refunding", "status_name": "退款中",
            "is_paid": True, "is_shipped": True, "is_refunding": True, "is_closed": False,
        })
        assert client.post("/api/channels/xianyu/orders/cid_jd_paid@goofish/ship", json={"tracking_no": "ZTO999"}).status_code == 409
        assert len(consign_calls) == consign_before_ref
        ov3 = client.get("/api/workbench/overview").json()["data"]
        by_cid3 = {x["cid"]: x for x in ov3["active_orders"]}
        assert by_cid3["cid_jd_paid@goofish"]["needs_reminder"] is True
        assert by_cid3["cid_jd_paid@goofish"]["order_stage"] == "refunding"

        # 3. 15 分钟兜底巡检能刷新活跃未完结的 paid_to_ship / shipped 订单（需在 lifespan 停机前触发）
        refreshed_calls: List[str] = []
        orig_fetch = im_svc.fetch_trade_headinfo

        def _spy_fetch(owner_arg, channel_arg, ext_id_arg, cid_arg):
            refreshed_calls.append(cid_arg)
            return orig_fetch(owner_arg, channel_arg, ext_id_arg, cid_arg)

        im_svc.fetch_trade_headinfo = _spy_fetch  # type: ignore[method-assign]
        repo.orders_col.update_one(
            {"owner": "alice", "channel": "xianyu", "cid": "cid_tb_shipped@goofish"},
            {"$set": {"checked_at": now - datetime.timedelta(minutes=20)}},
        )
        order_svc.run_maintenance_tick("alice", "xianyu")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and "cid_tb_shipped@goofish" not in refreshed_calls:
            time.sleep(0.01)
        assert "cid_tb_shipped@goofish" in refreshed_calls

    order_svc.shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()
    hub.shutdown()


def test_qr_login_async_image_readiness_versioning_and_frontend_contract(tmp_path):
    """
    真实异步扫码生命周期与前端防裂图契约验证：
    1. 模拟真实 starting(has_qr=False) -> /qr 返回 404 -> waiting_scan(has_qr=True, qr_version) -> /qr 返回 200 PNG -> expired 清零；
    2. 校验 _XianyuQrLoginWorker._set_state 维护 qr_version（同图不变、新图变更、clear_qr/cancel 清零）；
    3. 静态校验 app.js 不再在 /login/start 后无条件抢跑赋值 qrModal.qrSrc，且导出 onQrImgError 与终止态集合。
    """
    from xianyu_workbench.channels.xianyu import _XianyuQrLoginWorker

    worker = _XianyuQrLoginWorker(
        session_id="qr_ver_test",
        owner="alice",
        profile_dir=tmp_path / "alice",
    )
    assert worker.snapshot().has_qr is False
    assert worker.snapshot().qr_version == ""

    img_v1 = b"\x89PNG\r\n\x1a\nQR_V1"
    img_v2 = b"\x89PNG\r\n\x1a\nQR_V2"
    worker._set_state("waiting_scan", "请扫码", qr_bytes=img_v1)
    s1 = worker.snapshot()
    assert s1.has_qr is True
    assert len(s1.qr_version) == 12

    worker._set_state("waiting_scan", "请扫码", qr_bytes=img_v1)
    assert worker.snapshot().qr_version == s1.qr_version

    worker._set_state("waiting_scan", "二维码已刷新", qr_bytes=img_v2)
    s2 = worker.snapshot()
    assert s2.qr_version and s2.qr_version != s1.qr_version

    worker._set_state("expired", "已过期", clear_qr=True)
    s3 = worker.snapshot()
    assert s3.has_qr is False
    assert s3.qr_version == ""
    assert worker.qr_bytes() is None

    worker2 = _XianyuQrLoginWorker(
        session_id="qr_ver_cancel",
        owner="alice",
        profile_dir=tmp_path / "alice2",
    )
    worker2._set_state("waiting_scan", "请扫码", qr_bytes=img_v1)
    assert worker2.snapshot().qr_version != ""
    worker2.cancel()
    assert worker2.snapshot().state == "cancelled"
    assert worker2.snapshot().has_qr is False
    assert worker2.snapshot().qr_version == ""

    class _AsyncRealisticChannel(_FakeChannelAdapter):
        def __init__(self, profiles_root):
            super().__init__(profiles_root)
            self.cur_state = "starting"
            self.cur_version = ""
            self.cur_has_qr = False

        def start_qr_login(self, username: str) -> QrLoginSnapshot:
            self.profile_dir_for(username)
            sid = "qr_async_real"
            self._poll_idx[sid] = 0
            self.cur_state = "starting"
            self.cur_version = ""
            self.cur_has_qr = False
            return QrLoginSnapshot(
                session_id=sid,
                channel=self.channel_code,
                state="starting",
                message="正在打开闲鱼登录页...",
                has_qr=False,
                qr_version="",
                expires_in_sec=150,
            )

        def get_qr_login_status(self, username: str, session_id: str) -> Optional[QrLoginSnapshot]:
            if session_id not in self._poll_idx:
                return None
            return QrLoginSnapshot(
                session_id=session_id,
                channel=self.channel_code,
                state=self.cur_state,
                message="二维码已超时" if self.cur_state == "expired" else ("请扫码" if self.cur_has_qr else "正在加载"),
                has_qr=self.cur_has_qr,
                qr_version=self.cur_version,
                expires_in_sec=0 if self.cur_state == "expired" else 120,
            )

        def get_qr_image_bytes(self, username: str, session_id: str) -> Optional[bytes]:
            if session_id not in self._poll_idx or not self.cur_has_qr:
                return None
            return b"\x89PNG\r\n\x1a\nFAKE_QR"

    adapter = _AsyncRealisticChannel(tmp_path / "data" / "channel_profiles")
    env = _build_env(tmp_path, adapters=[adapter])
    cmd_create_user(env["repo"], username="alice", password="pass123")
    app = env["app"]
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200
        start_res = client.post("/api/channels/xianyu/login/start").json()["data"]
        sid = start_res["session_id"]
        assert start_res["state"] == "starting"
        assert start_res["has_qr"] is False
        assert start_res["qr_version"] == ""
        assert client.get(f"/api/channels/xianyu/login/qr/{sid}").status_code == 404

        st1 = client.get(f"/api/channels/xianyu/login/status/{sid}").json()["data"]
        assert st1["state"] == "starting" and st1["has_qr"] is False
        assert client.get(f"/api/channels/xianyu/login/qr/{sid}").status_code == 404

        adapter.cur_state = "waiting_scan"
        adapter.cur_has_qr = True
        adapter.cur_version = "ver_a1"
        st2 = client.get(f"/api/channels/xianyu/login/status/{sid}").json()["data"]
        assert st2["state"] == "waiting_scan" and st2["has_qr"] is True and st2["qr_version"] == "ver_a1"
        img_resp = client.get(f"/api/channels/xianyu/login/qr/{sid}")
        assert img_resp.status_code == 200 and img_resp.headers["content-type"].startswith("image/png")

        adapter.cur_version = "ver_b2"
        st3 = client.get(f"/api/channels/xianyu/login/status/{sid}").json()["data"]
        assert st3["qr_version"] == "ver_b2"

        adapter.cur_state = "expired"
        adapter.cur_has_qr = False
        adapter.cur_version = ""
        st4 = client.get(f"/api/channels/xianyu/login/status/{sid}").json()["data"]
        assert st4["state"] == "expired" and st4["has_qr"] is False and st4["qr_version"] == ""
        assert client.get(f"/api/channels/xianyu/login/qr/{sid}").status_code == 404

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()
    env["svc"].shutdown()

    static_dir = Path(__file__).resolve().parents[1] / "static"
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    assert "applyQrSnapshot" in app_js
    assert "onQrImgError" in app_js
    assert "'error', 'cancelled'" in app_js
    assert "if (hasQr && !QR_TERMINAL_STATES.has(state)" in app_js
    assert "@error=\"onQrImgError\"" in index_html
    assert "重新获取二维码" in index_html


def test_qr_worker_keep_login_matching_and_stale_expired_rets_recovery(tmp_path):
    """
    验证扫码确认后两点核心修复：
    1. _click_keep_login_if_visible 面对 ['不保持', '保持'] 按钮时，绝不误点'不保持'，精准点击'保持'；
    2. _is_post_login_ready 不受登录前残留 expired_rets 阻塞，但若仍停留在'保持登录状态'确认页则返回 False 等待点击。
    """
    from xianyu_workbench.channels.xianyu import _XianyuQrLoginWorker

    class _FakeBtn:
        def __init__(self, text: str, visible: bool = True) -> None:
            self._text = text
            self._visible = visible
            self.clicks = 0

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return self._visible

        def inner_text(self) -> str:
            return self._text

        def click(self) -> None:
            self.clicks += 1

    class _FakeLocator:
        def __init__(self, btns: List[_FakeBtn]) -> None:
            self._btns = btns

        @property
        def first(self) -> "_FakeLocator":
            return self

        def count(self) -> int:
            return len(self._btns)

        def nth(self, idx: int) -> _FakeBtn:
            return self._btns[idx]

        def is_visible(self) -> bool:
            return bool(self._btns and self._btns[0].is_visible())

        def inner_text(self) -> str:
            return self._btns[0].inner_text() if self._btns else ""

        def click(self) -> None:
            if self._btns:
                self._btns[0].click()

    class _FakeLoginFrame:
        def __init__(self, btns: List[_FakeBtn]) -> None:
            self._btns = btns

        def locator(self, selector: str) -> _FakeLocator:
            if selector == "button":
                return _FakeLocator(self._btns)
            return _FakeLocator([])

    btn_no = _FakeBtn("不保持")
    btn_yes = _FakeBtn("保持")
    frame = _FakeLoginFrame([btn_no, btn_yes])

    worker = _XianyuQrLoginWorker(
        session_id="qr_keep_test",
        owner="alice",
        profile_dir=tmp_path / "alice",
    )
    assert worker._click_keep_login_if_visible(frame) is True
    assert btn_no.clicks == 0
    assert btn_yes.clicks == 1

    stale_tracker = {
        "user_id": "",
        "display_name": "",
        "expired_rets": ["mtop.idle.web.user.page.nav -> FAIL_SYS_USER_NOT_LOGIN"],
    }
    assert _XianyuQrLoginWorker._is_post_login_ready(
        {"unb": "4229872747", "cookie2": "ck2"},
        stale_tracker,
        login_frame=None,
        frame_text="",
    ) is True

    assert _XianyuQrLoginWorker._is_post_login_ready(
        {"unb": "4229872747", "cookie2": "ck2", "havana_lgc2_77": "sso_ok"},
        stale_tracker,
        login_frame=object(),
        frame_text="保持登录状态",
    ) is False

    assert _XianyuQrLoginWorker._is_post_login_ready(
        {"unb": "4229872747", "cookie2": "ck2", "havana_lgc2_77": "sso_ok"},
        stale_tracker,
        login_frame=object(),
        frame_text="",
    ) is True


def test_qr_extra_verification_detection_and_default_headless(monkeypatch):
    """
    验证扫码确认后二次安全验证识别（扫脸/滑块/短信/跳转URL）及默认有头弹窗策略：
    1. 未设环境变量且具备桌面显示时默认有头弹窗运行（False），无头服务器（无 DISPLAY）安全回退无头（True），XY_QR_LOGIN_HEADLESS=1/0 优先级最高；
    2. 正常登录页含'短信登录/获取验证码/手机扫码安全登录'且二维码可见时绝不误判；
    3. 出现扫脸/人脸识别、安全/滑块验证、二维码消失后短信二次校验、或验证页 URL 时准确识别。
    """
    import xianyu_workbench.channels.xianyu as xianyu_mod
    from xianyu_workbench.channels.xianyu import _XianyuQrLoginWorker, _qr_login_headless

    monkeypatch.delenv("XY_QR_LOGIN_HEADLESS", raising=False)
    monkeypatch.setattr(xianyu_mod, "_has_gui_display", lambda: True)
    assert _qr_login_headless() is False
    monkeypatch.setattr(xianyu_mod, "_has_gui_display", lambda: False)
    assert _qr_login_headless() is True
    monkeypatch.setenv("XY_QR_LOGIN_HEADLESS", "1")
    assert _qr_login_headless() is True
    monkeypatch.setenv("XY_QR_LOGIN_HEADLESS", "0")
    assert _qr_login_headless() is False

    normal_login_text = "短信登录 密码登录 获取验证码 手机扫码安全登录 闲鱼APP扫码"
    assert (
        _XianyuQrLoginWorker._detect_extra_verification_from_signals(
            ["https://www.goofish.com/personal", "https://passport.goofish.com/mini_login.htm"],
            [normal_login_text],
            qr_visible=True,
        )
        is None
    )

    face = _XianyuQrLoginWorker._detect_extra_verification_from_signals(
        ["https://passport.goofish.com/mini_login.htm"],
        ["账号存在风险，请完成扫脸验证（人脸识别）后继续"],
        qr_visible=False,
    )
    assert face is not None and face[0] == "FACE_VERIFY_REQUIRED" and "扫脸" in face[1]

    slider = _XianyuQrLoginWorker._detect_extra_verification_from_signals(
        ["https://passport.goofish.com/mini_login.htm"],
        ["请向右滑动滑块完成安全验证"],
        qr_visible=False,
    )
    assert slider is not None and slider[0] == "EXTRA_VERIFY_REQUIRED"

    sms = _XianyuQrLoginWorker._detect_extra_verification_from_signals(
        ["https://passport.goofish.com/mini_login.htm"],
        ["请输入短信验证码以完成校验"],
        qr_visible=False,
    )
    assert sms is not None and sms[0] == "SMS_VERIFY_REQUIRED"

    redirect_url = _XianyuQrLoginWorker._detect_extra_verification_from_signals(
        ["https://passport.goofish.com/iv/identity_verify.htm?biz=1"],
        [],
        qr_visible=False,
    )
    assert redirect_url is not None and redirect_url[0] == "EXTRA_VERIFY_REQUIRED"


def test_qr_headed_login_handles_multiple_verifications_without_aborting(tmp_path, monkeypatch):
    """
    验证有头弹窗登录在面对连续多次安全验证时绝不中断/关窗，且全部完成后正常落盘：
    1. 初始阶段展示二维码且 browser_visible=True；
    2. 第 1 次验证（baxia 滑块 iframe + MTOP RGV587_ERROR）触发时进入 verifying 状态，不退出、不关闭浏览器，并清除旧 risk_rets；
    3. 第 2 次验证（跳转 aq.taobao.com 短信校验，即便已有中间态 unb/cookie2）不被误判为已登录或踢回个人页；
    4. 通过前两次验证后回到个人页点击「保持」并在结算阶段遭遇第 3 次校验，仍退回 verifying 等人工处理，完成后 success 并替换 profile 目录；
    5. 验证手动关闭弹窗浏览器时返回 cancelled (WINDOW_CLOSED)，以及前端 UI 契约完整。
    """
    from contextlib import contextmanager
    import io
    from PIL import Image
    import xianyu_workbench.channels.xianyu as xianyu_mod
    from xianyu_workbench.channels.xianyu import _XianyuQrLoginWorker

    buf = io.BytesIO()
    Image.new("RGB", (120, 120), (10, 20, 30)).save(buf, format="PNG")
    fake_qr_png = buf.getvalue()

    class _FakeBtn:
        def __init__(self, text: str) -> None:
            self._text = text
            self.clicks = 0

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return True

        def inner_text(self) -> str:
            return self._text

        def click(self) -> None:
            self.clicks += 1

    class _FakeQrLoc:
        def __init__(self, visible: bool) -> None:
            self._visible = visible

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1 if self._visible else 0

        def is_visible(self) -> bool:
            return self._visible

        def bounding_box(self) -> Dict[str, int]:
            return {"width": 120, "height": 120} if self._visible else {"width": 0, "height": 0}

        def screenshot(self, type: str = "png") -> bytes:
            return fake_qr_png

    class _FakeFrame:
        def __init__(self, url: str, text: str, *, qr_visible: bool = False, keep_btn: Optional[_FakeBtn] = None) -> None:
            self.url = url
            self._text = text
            self._qr_visible = qr_visible
            self._keep_btn = keep_btn

        def evaluate(self, _expr: str) -> str:
            return self._text

        def locator(self, selector: str):
            if selector in ("#qrcode-img", "div.qrcode-img", "#qrcode-img canvas"):
                return _FakeQrLoc(self._qr_visible)
            if "keep-login-confirm-btn" in selector and self._keep_btn is not None:
                return self._keep_btn
            return _FakeQrLoc(False)

    scenario = {"step": 0, "gotos": [], "observed_states": []}
    keep_btn = _FakeBtn("保持")
    tracker: Dict[str, Any] = {
        "user_id": "",
        "display_name": "",
        "expired_rets": [],
        "risk_rets": [],
        "guest_login_blocked_rets": [],
        "failed_apis": [],
    }

    class _FakePage:
        def __init__(self) -> None:
            self.closed = False
            self.url = "https://www.goofish.com/personal"
            self.frames: List[Any] = []

        def is_closed(self) -> bool:
            return self.closed

        def bring_to_front(self) -> None:
            pass

        def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
            scenario["gotos"].append((scenario["step"], url))
            self.url = url

        def evaluate(self, _expr: str) -> str:
            if scenario["step"] == 2:
                return "请输入短信验证码以完成校验"
            return ""

        def wait_for_timeout(self, _ms: int) -> None:
            scenario["step"] += 1
            st = scenario["step"]
            if st == 1:
                # 第 0->1：显示二维码
                self.url = "https://www.goofish.com/personal"
                self.frames = [_FakeFrame("https://passport.goofish.com/mini_login.htm", "手机扫码安全登录", qr_visible=True)]
            elif st == 2:
                # 第 1 次验证：触发滑块 frame + RGV587_ERROR
                self.url = "https://www.goofish.com/personal"
                self.frames = [
                    _FakeFrame("https://passport.goofish.com/mini_login.htm", "请向右滑动滑块完成安全验证", qr_visible=False),
                    _FakeFrame("https://sec.taobao.com/baxia_slider", "拖动滑块"),
                ]
                tracker["risk_rets"].append("mtop.test -> RGV587_ERROR")
            elif st == 3:
                # 第 2 次验证：跳转 aq.taobao.com 短信校验，且已带中间态 unb+cookie2
                self.url = "https://aq.taobao.com/iv/identity_verify.htm"
                self.frames = []
            elif st == 4:
                # 回到个人页，出现「保持登录状态」按钮
                self.url = "https://www.goofish.com/personal"
                self.frames = [
                    _FakeFrame("https://passport.goofish.com/mini_login.htm", "保持登录状态", qr_visible=False, keep_btn=keep_btn)
                ]
            elif st == 5:
                # 点击保持后进入结算前：再次触发第 3 次滑块验证
                self.url = "https://www.goofish.com/personal"
                self.frames = [_FakeFrame("https://sec.taobao.com/punish", "滑动验证")]
                tracker["risk_rets"].append("mtop.nav -> RGV587_ERROR")
            elif st >= 6:
                # 全部验证通过，拿到长效凭证与昵称
                self.url = "https://www.goofish.com/personal"
                self.frames = []
                tracker["display_name"] = "测试闲鱼号"

    class _FakeContext:
        def __init__(self) -> None:
            self.page = _FakePage()
            self.pages = [self.page]
            self.closed = False

        def set_default_timeout(self, _ms: int) -> None:
            pass

        def set_default_navigation_timeout(self, _ms: int) -> None:
            pass

        def new_page(self):
            return self.page

        def cookies(self) -> List[Dict[str, str]]:
            st = scenario["step"]
            if st >= 6:
                return [
                    {"name": "unb", "value": "99887766"},
                    {"name": "cookie2", "value": "ck2_ok"},
                    {"name": "havana_lgc2_77", "value": "sso_ok"},
                ]
            if st >= 3:
                # 第 2 次验证期间仅出现中间态 unb + cookie2，绝不能误判登录成功或跳离 aq.taobao.com
                return [
                    {"name": "unb", "value": "99887766"},
                    {"name": "cookie2", "value": "ck2_mid"},
                ]
            return []

        def close(self) -> None:
            self.closed = True

    class _FakePlaywrightCM:
        def __init__(self, ctx: _FakeContext) -> None:
            self._ctx = ctx

        def __enter__(self):
            return object()

        def __exit__(self, *args):
            return False

    fake_ctx = _FakeContext()

    @contextmanager
    def _fake_lock(**_kwargs):
        yield

    monkeypatch.setattr(xianyu_mod, "_acquire_serial_browser_lock", _fake_lock)
    monkeypatch.setattr(xianyu_mod, "sync_playwright", lambda: _FakePlaywrightCM(fake_ctx))
    monkeypatch.setattr(
        xianyu_mod,
        "launch_persistent_context",
        lambda _p, user_data_dir, headless=False: fake_ctx,
    )
    monkeypatch.setattr(xianyu_mod, "_attach_auth_tracker", lambda _page: tracker)
    monkeypatch.setattr(xianyu_mod, "_detach_tracker_from_context", lambda *_args: None)

    profile_dir = tmp_path / "profiles" / "xianyu" / "alice"
    worker = _XianyuQrLoginWorker(
        session_id="qr_multi_verify",
        owner="alice",
        profile_dir=profile_dir,
        headless=False,
    )
    orig_set_state = worker._set_state

    def _recording_set_state(state, message, **kwargs):
        scenario["observed_states"].append((state, message))
        return orig_set_state(state, message, **kwargs)

    monkeypatch.setattr(worker, "_set_state", _recording_set_state)
    worker._run()

    snap = worker.snapshot()
    assert snap.browser_visible is True
    assert snap.state == "success"
    assert snap.account_id == "99887766"
    assert snap.nickname == "测试闲鱼号"
    assert keep_btn.clicks == 1
    assert profile_dir.is_dir()
    # 验证第 2 次验证停留在 aq.taobao.com 期间未被 page.goto 强制打断
    assert not any(step == 3 and "goofish.com/personal" in url for step, url in scenario["gotos"])
    assert any(st == "waiting_scan" for st, _ in scenario["observed_states"])
    assert sum(1 for st, _ in scenario["observed_states"] if st == "verifying") >= 2

    # 测试用户手动关闭弹出浏览器窗口时干净标记为 cancelled (WINDOW_CLOSED)
    fake_ctx2 = _FakeContext()
    fake_ctx2.page.closed = True
    monkeypatch.setattr(xianyu_mod, "sync_playwright", lambda: _FakePlaywrightCM(fake_ctx2))
    monkeypatch.setattr(
        xianyu_mod,
        "launch_persistent_context",
        lambda _p, user_data_dir, headless=False: fake_ctx2,
    )
    worker_closed = _XianyuQrLoginWorker(
        session_id="qr_win_closed",
        owner="alice",
        profile_dir=tmp_path / "profiles" / "xianyu" / "alice_closed",
        headless=False,
    )
    worker_closed._run()
    closed_snap = worker_closed.snapshot()
    assert closed_snap.state == "cancelled"
    assert closed_snap.error_code == "WINDOW_CLOSED"

    static_dir = Path(__file__).resolve().parents[1] / "static"
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    assert "browserVisible" in app_js
    assert "qrModal.state === 'verifying'" in index_html
    assert "闲鱼浏览器登录" in index_html


def test_publish_image_download_resilience_and_ephemeral_media_filter(tmp_path, monkeypatch):
    """
    验证上架图片双层容错与短效图床过滤：
    1. _prepare_local_image_files 遇到 404/超时/HTML错误页时跳过失效远程图，使用剩余有效图连续命名继续上架；
    2. 输入超过 9 张图且首图失效时，仍能顺延补足最多 9 张有效本地图；
    3. 所有远程图均失效时明确抛出含'所有商品图片均下载失败'的 ValueError；
    4. _collect_product_media 与新建草稿自动排除 *.telesco.pe 短效图床，同时保留官方图与持久爆料图。
    """
    import pytest
    import requests
    import xianyu_workbench.client.seller as seller_mod
    from xianyu_workbench.service import _collect_product_media

    jpeg_bytes = base64.b64decode(_make_jpeg_base64().split(",", 1)[1])
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    class _FakeResp:
        def __init__(self, status_code: int, content: bytes = b"", headers: Optional[Dict[str, str]] = None, url: str = ""):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}
            self.url = url

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                err = requests.HTTPError(f"{self.status_code} Client Error for url: {self.url}")
                err.response = self
                raise err

    def _fake_get(url: str, headers=None, timeout=None):
        if "telesco.pe" in url or "missing.jpg" in url:
            return _FakeResp(404, b"Not Found", {"Content-Type": "text/plain"}, url=url)
        if "timeout.jpg" in url:
            raise requests.Timeout(f"timed out: {url}")
        if "html_err.jpg" in url:
            return _FakeResp(200, b"<html><body>Error 404</body></html>", {"Content-Type": "text/html"}, url=url)
        if url.endswith(".png") or "png" in url:
            return _FakeResp(200, png_bytes, {"Content-Type": "image/png"}, url=url)
        return _FakeResp(200, jpeg_bytes, {"Content-Type": "application/octet-stream"}, url=url)

    monkeypatch.setattr(seller_mod.requests, "get", _fake_get)

    # 1. 混合失效图与有效图 -> 自动跳过失效图并按顺序产出 xianyu_img_1.jpg, xianyu_img_2.png
    dir1 = tmp_path / "pub1"
    dir1.mkdir(parents=True, exist_ok=True)
    files1 = _prepare_local_image_files(
        [
            "https://cdn4.telesco.pe/file/expired.jpg",
            "https://img.example.test/timeout.jpg",
            "https://img.example.test/html_err.jpg",
            "https://img14.360buyimg.com/pop/ok1.jpg",
            "https://img14.360buyimg.com/pop/ok2_png_no_ext",
        ],
        str(dir1),
    )
    assert len(files1) == 2
    assert Path(files1[0]).name == "xianyu_img_1.jpg" and Path(files1[0]).read_bytes() == jpeg_bytes
    assert Path(files1[1]).name == "xianyu_img_2.png" and Path(files1[1]).read_bytes() == png_bytes

    # 2. >9 张输入且前几张失效 -> 仍可顺延补足 9 张有效图
    dir2 = tmp_path / "pub2"
    dir2.mkdir(parents=True, exist_ok=True)
    many_urls = ["https://cdn1.telesco.pe/file/bad1.jpg", "https://img.example.test/missing.jpg"] + [
        f"https://img14.360buyimg.com/pop/item_{i}.jpg" for i in range(1, 11)
    ]
    files2 = _prepare_local_image_files(many_urls, str(dir2))
    assert len(files2) == 9
    assert [Path(p).name for p in files2] == [f"xianyu_img_{i}.jpg" for i in range(1, 10)]

    # 3. 全部远程图均失效 -> Fail-Closed 报错
    dir3 = tmp_path / "pub3"
    dir3.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError, match="所有商品图片均下载失败"):
        _prepare_local_image_files(
            ["https://cdn4.telesco.pe/file/only_bad.jpg", "https://img.example.test/html_err.jpg"],
            str(dir3),
        )

    # 4. _collect_product_media 与新建草稿自动排除 *.telesco.pe 短效图床，保留官方图和持久爆料图
    prod_doc = {
        "platform": "jd",
        "product_id": "jd_telesco_test",
        "name": "测试蛋白粉",
        "price": 129.0,
        "image_url": "https://img14.360buyimg.com/pop/main.jpg",
        "carousel_images": [
            "https://img14.360buyimg.com/pop/main.jpg",
            "https://img14.360buyimg.com/pop/sub1.jpg",
        ],
        "deal_info": {
            "user_share_images": [
                "https://cdn4.telesco.pe/file/volatile1.jpg",
                "https://cdn1.telesco.pe/file/volatile2.jpg",
                "https://l.guangdiu.com/durable_deal.jpg",
                "/api/deals/image/dsi_1234567890abcdef1234",
            ],
        },
        "eval_verdict": "buy_now",
        "live_price": 111.0,
    }
    off, deal = _collect_product_media(prod_doc, fallback_image="https://cdn4.telesco.pe/file/fb_bad.jpg")
    assert off == [
        "https://img14.360buyimg.com/pop/main.jpg",
        "https://img14.360buyimg.com/pop/sub1.jpg",
    ]
    assert deal == [
        "https://l.guangdiu.com/durable_deal.jpg",
        "/api/deals/image/dsi_1234567890abcdef1234",
    ]

    env = _build_env(tmp_path)
    repo, svc, db = env["repo"], env["svc"], env["db"]
    repo.create_user("alice", hash_password("pass123"))
    db.get_collection("products").insert_one(prod_doc)
    draft = svc.create_or_open_draft(
        "alice",
        platform="jd",
        product_id="jd_telesco_test",
        auto_generate_copy=False,
    )
    urls = [im["url"] for im in draft["images"]]
    assert all("telesco.pe" not in u for u in urls)
    assert urls == [
        "https://img14.360buyimg.com/pop/main.jpg",
        "https://img14.360buyimg.com/pop/sub1.jpg",
        "https://l.guangdiu.com/durable_deal.jpg",
        "/api/deals/image/dsi_1234567890abcdef1234",
    ]

    svc.shutdown()
    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()


def test_evaluation_pool_filters_price_risen_and_stale_deals(tmp_path):
    """验证比价选品池基于 SSOT 严格校验比价时记录价与当前上游价：涨价、线报失效/官价上涨、下架与缺失默认淘汰，降价与有效双源不遮蔽保留。"""
    now = datetime.datetime.now(datetime.timezone.utc)
    env = _build_env(tmp_path)
    db, repo, app = env["db"], env["repo"], env["app"]
    repo.create_user("alice", hash_password("pass123"))

    # 1. 价格未变（官价） -> 保留
    db.get_collection("products").insert_one({
        "platform": "jd", "product_id": "ev_same", "name": "原价稳健品",
        "activity_price": 39.9, "updated_at": now,
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "jd", "product_id": "ev_same", "source_type": "official",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 1.60,
        "activity_price": 39.9, "evaluated_price": 39.9, "evaluated_price_source": "official",
        "evaluated_official_price": 39.9, "evaluated_at": "2026-12-01T01:00:00Z",
        "best_xianyu_product": {"item_id": "xy_same", "comparable_price": 65.0, "want_cnt": 50},
    })

    # 2. 官方价上涨（新结构化字段 + 旧版仅 activity_price 历史记录） -> 默认踢出
    db.get_collection("products").insert_one({
        "platform": "jd", "product_id": "ev_risen_new", "name": "新版涨价品",
        "activity_price": 238.0, "updated_at": now,
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "jd", "product_id": "ev_risen_new", "source_type": "official",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 1.80,
        "activity_price": 154.0, "evaluated_price": 154.0, "evaluated_price_source": "official",
        "evaluated_official_price": 154.0, "evaluated_at": "2026-12-01T01:00:00Z",
        "best_xianyu_product": {"item_id": "xy_r1", "comparable_price": 199.0, "want_cnt": 90},
    })
    db.get_collection("products").insert_one({
        "platform": "jd", "product_id": "ev_risen_legacy", "name": "历史字段涨价品",
        "activity_price": 59.9, "updated_at": now,
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "jd", "product_id": "ev_risen_legacy", "source_type": "official",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 1.54,
        "activity_price": 25.9, "evaluated_at": "2026-11-29T05:00:00Z",
        "best_xianyu_product": {"item_id": "xy_r2", "comparable_price": 45.0, "want_cnt": 80},
    })

    # 3. 线报已过期/官价暗涨回落到更高官价 -> 默认踢出
    db.get_collection("products").insert_one({
        "platform": "taobao", "product_id": "ev_deal_expired", "name": "过期线报品",
        "activity_price": 44.9, "updated_at": now,
        "deal_info": {"is_deal_tip": True, "deal_price": 35.0, "official_price": 37.7},
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "taobao", "product_id": "ev_deal_expired", "source_type": "deal_tip",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 1.70,
        "activity_price": 35.0, "evaluated_price": 35.0, "evaluated_price_source": "deal_tip",
        "evaluated_official_price": 37.7, "evaluated_at": "2026-12-01T01:00:00Z",
        "best_xianyu_product": {"item_id": "xy_de", "comparable_price": 55.0, "want_cnt": 70},
    })

    # 4. 线报底价相同但上游官价相对比价记录官价上涨（无 deal_info.official_price 时依赖 evaluated_official_price 兜底拦截）
    db.get_collection("products").insert_one({
        "platform": "pdd", "product_id": "ev_deal_off_risen", "name": "官价暗涨线报品",
        "activity_price": 149.0, "updated_at": now,
        "deal_info": {"is_deal_tip": True, "deal_price": 49.0},
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "pdd", "product_id": "ev_deal_off_risen", "source_type": "deal_tip",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 1.65,
        "activity_price": 49.0, "evaluated_price": 49.0, "evaluated_price_source": "deal_tip",
        "evaluated_official_price": 99.0, "evaluated_at": "2026-12-01T01:00:00Z",
        "best_xianyu_product": {"item_id": "xy_dor", "comparable_price": 80.0, "want_cnt": 65},
    })

    # 5. 已下架 / 上游商品文档缺失 -> 默认踢出
    db.get_collection("products").insert_one({
        "platform": "jd", "product_id": "ev_off", "name": "已下架品",
        "activity_price": 29.9, "is_off_promotion": True, "updated_at": now,
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "jd", "product_id": "ev_off", "source_type": "official",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 1.90,
        "activity_price": 29.9, "evaluated_price": 29.9, "evaluated_price_source": "official",
        "evaluated_at": "2026-12-01T01:00:00Z",
        "best_xianyu_product": {"item_id": "xy_off", "comparable_price": 60.0, "want_cnt": 95},
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "pdd", "product_id": "ev_missing", "source_type": "official",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 2.10,
        "activity_price": 19.9, "evaluated_price": 19.9, "evaluated_price_source": "official",
        "evaluated_at": "2026-12-01T01:00:00Z",
        "best_xianyu_product": {"item_id": "xy_miss", "comparable_price": 45.0, "want_cnt": 100},
    })

    # 6. 价格下降（比价时 60.0，现在有更便宜有效线报 48.0） -> 保留并展示最新现价 48.0
    db.get_collection("products").insert_one({
        "platform": "pdd", "product_id": "ev_dropped", "name": "降价更香品",
        "activity_price": 60.0, "updated_at": now,
        "deal_info": {"is_deal_tip": True, "deal_price": 48.0, "official_price": 60.0},
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "pdd", "product_id": "ev_dropped", "source_type": "official",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 1.40,
        "activity_price": 60.0, "evaluated_price": 60.0, "evaluated_price_source": "official",
        "evaluated_official_price": 60.0, "evaluated_at": "2026-12-01T01:00:00Z",
        "best_xianyu_product": {"item_id": "xy_drop", "comparable_price": 85.0, "want_cnt": 40},
    })

    # 7. 同商品既有已失效的高分 deal_tip 评估，又有仍有效的 official 评估 -> 失效线报不得遮蔽有效官价评估
    db.get_collection("products").insert_one({
        "platform": "jd", "product_id": "ev_dual", "name": "双源不遮蔽品",
        "activity_price": 55.0, "updated_at": now,
        "deal_info": {"is_deal_tip": False, "deal_price": 29.9, "official_price": 55.0},
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "jd", "product_id": "ev_dual", "source_type": "deal_tip",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 2.50,
        "activity_price": 29.9, "evaluated_price": 29.9, "evaluated_price_source": "deal_tip",
        "evaluated_official_price": 55.0, "evaluated_at": "2026-11-30T10:00:00Z",
        "best_xianyu_product": {"item_id": "xy_dual1", "comparable_price": 80.0, "want_cnt": 99},
    })
    db.get_collection("xianyu_deal_evaluations").insert_one({
        "platform": "jd", "product_id": "ev_dual", "source_type": "official",
        "is_my_product_better": True, "final_winner": "my_product", "cost_performance_ratio": 1.25,
        "activity_price": 55.0, "evaluated_price": 55.0, "evaluated_price_source": "official",
        "evaluated_official_price": 55.0, "evaluated_at": "2026-11-30T11:00:00Z",
        "best_xianyu_product": {"item_id": "xy_dual2", "comparable_price": 80.0, "want_cnt": 30},
    })

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "pass123"}).status_code == 200

        res = client.get("/api/candidates/evaluations?source_type=all&sort_by=want").json()["data"]
        items_by_pid = {it["product_id"]: it for it in res["items"]}
        assert set(items_by_pid.keys()) == {"ev_same", "ev_dropped", "ev_dual"}

        assert items_by_pid["ev_same"]["price"] == 39.9
        assert items_by_pid["ev_same"]["evaluated_price"] == 39.9
        assert items_by_pid["ev_same"]["evaluated_price_source"] == "official"
        assert items_by_pid["ev_same"]["evaluated_official_price"] == 39.9
        assert items_by_pid["ev_same"]["price_status"] == "valid"

        assert items_by_pid["ev_dropped"]["price"] == 48.0
        assert items_by_pid["ev_dropped"]["evaluated_price"] == 60.0
        assert items_by_pid["ev_dropped"]["price_status"] == "valid"

        assert items_by_pid["ev_dual"]["source_type"] == "official"
        assert items_by_pid["ev_dual"]["evaluated_price"] == 55.0
        assert items_by_pid["ev_dual"]["price_status"] == "valid"

        # include_off=true 显式查看被剔除项时可透视明确失效原因
        all_res = client.get("/api/candidates/evaluations?source_type=all&sort_by=want&include_off=true").json()["data"]
        all_by_pid = {it["product_id"]: it for it in all_res["items"]}
        assert all_by_pid["ev_risen_new"]["price_status"] == "price_risen"
        assert all_by_pid["ev_risen_legacy"]["price_status"] == "price_risen"
        assert all_by_pid["ev_deal_expired"]["price_status"] == "price_risen"
        assert all_by_pid["ev_deal_off_risen"]["price_status"] == "official_price_risen"
        assert all_by_pid["ev_off"]["price_status"] == "off_promotion"
        assert all_by_pid["ev_missing"]["price_status"] == "product_missing"

        html = client.get("/").text
        assert "evaluated_price_source" in html

    env["orders"].shutdown()
    env["auto_reply"].shutdown()
    env["im"].shutdown()
    env["shelf"].shutdown()
