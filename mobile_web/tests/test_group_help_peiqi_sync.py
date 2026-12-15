# -*- coding: utf-8 -*-
"""佩奇拼团 (`zz.peiqixianbao.cn`) 接入 `services.group_help_sync.GroupHelpImporter` 单元测试。"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

_MOBILE_WEB_DIR = Path(__file__).resolve().parents[1]
if str(_MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(_MOBILE_WEB_DIR))

from models.group_help import GROUP_STATUS_ACTIVE, GROUP_STATUS_EXPIRED, is_local_group_source  # noqa: E402
from services.group_help_sync import (  # noqa: E402
    ACDOG_API_URL,
    MIAOZHULI_API_URL,
    PEIQI_API_URL,
    GroupHelpImporter,
)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class _FakeCol:
    def __init__(self, docs: Dict[str, Dict[str, Any]]) -> None:
        self._docs = docs

    def count_documents(self, _q: Dict[str, Any]) -> int:
        return sum(1 for d in self._docs.values() if d.get("group_status") == GROUP_STATUS_ACTIVE)


class _FakeRepo:
    def __init__(self) -> None:
        self.docs: Dict[str, Dict[str, Any]] = {}
        self.col = _FakeCol(self.docs)

    def get_by_group_order_id(self, gid: str) -> Optional[Dict[str, Any]]:
        return self.docs.get(str(gid))

    def expire_outdated_groups(self, *, now: Optional[float] = None) -> int:
        return 0

    def count_active_hall_groups(self, *, now: Optional[float] = None) -> int:
        return self.col.count_documents({})

    def upsert_parsed_group(self, doc_input: Dict[str, Any], **_kw: Any) -> Tuple[Dict[str, Any], bool, None]:
        gid = str(doc_input["group_order_id"])
        is_new = gid not in self.docs
        existing = self.docs.get(gid) or {}
        if existing and bool(existing.get("user_takedown")):
            return existing, False, None
        if existing and is_local_group_source(existing.get("source")):
            return existing, False, None
        stored = {**existing, **doc_input, "group_status": GROUP_STATUS_ACTIVE, "offline_reason": ""}
        self.docs[gid] = stored
        return stored, is_new, None

    def mark_missing_external_groups_offline(
        self, active_keys: Set[str], *, now: Optional[float] = None, sources: Tuple[str, ...] = ("acdog", "miaozhuli", "peiqi")
    ) -> int:
        cnt = 0
        for gid, doc in self.docs.items():
            if doc.get("source") in sources and doc.get("group_status") == GROUP_STATUS_ACTIVE and gid not in active_keys:
                doc["group_status"] = GROUP_STATUS_EXPIRED
                doc["offline_reason"] = "upstream_missing"
                cnt += 1
        return cnt


class _FakeResp:
    def __init__(self, code: int, *, headers: Dict[str, str] | None = None, payload: Any = None) -> None:
        self.status_code = code
        self.headers = headers or {}
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def _peiqi_team(now_ts: float, **overrides: Any) -> Dict[str, Any]:
    row = {
        "id": "pt-1",
        "ownerMasked": "W12***AAA",
        "createdAt": _iso(now_ts - 3600),
        "productName": "三太子非油炸早餐面60g鸡蛋方便面整箱",
        "price": 6.05,
        "groupSize": 3,
        "joined": 2,
        "remaining": 1,
        "status": "open",
        "isFull": False,
        "image": "/api/uploads/p1.jpg",
        "goodsImage": "/api/uploads/g1.jpg",
        "joinLink": "https://file-link.pinduoduo.com/eBOhXsQPVn",
        "hasCode": True,
        "reportCount": 0,
    }
    row.update(overrides)
    return row


def test_peiqi_importer_filters_noise_caches_307_and_isolates_fault_domains() -> None:
    now_ts = 1_800_000_000.0
    repo = _FakeRepo()
    repo.docs["3524999999999999991"] = {
        "group_order_id": "3524999999999999991",
        "source": "peiqi",
        "group_status": GROUP_STATUS_EXPIRED,
        "user_takedown": True,
    }

    redirect_hits: List[str] = []
    acdog_fail = {"flag": False}
    peiqi_teams = [
        _peiqi_team(now_ts, id="ok-1", joinLink="https://file-link.pinduoduo.com/eBOhXsQPVn"),
        # 同团号较旧重复发帖 -> 去重丢弃
        _peiqi_team(now_ts, id="dup-1", createdAt=_iso(now_ts - 7200), joinLink="https://file-link.pinduoduo.com/dupLink01"),
        # 用户已反馈下架过的团 -> 必须保持不恢复
        _peiqi_team(now_ts, id="takedown-1", joinLink="https://file-link.pinduoduo.com/takedown1"),
        # 盐冻大虾型：无 goodsImage 且无码
        _peiqi_team(now_ts, id="shrimp-bad", productName="盐冻大虾只只分离", goodsImage="", joinLink="", hasCode=False),
        # 小茗同学型：无码海报
        _peiqi_team(now_ts, id="xiaoming-bad", productName="多人团【统一】小茗同学迷你瓶青柠", joinLink="", hasCode=False),
        # 普通商品页（goods.html）-> 307 实证拦截
        _peiqi_team(now_ts, id="goods-bad", joinLink="https://mobile.yangkeduo.com/goods.html?ps=5Yg6T3XzQx"),
        # 超时僵尸团（>12h）
        _peiqi_team(now_ts, id="old-bad", createdAt=_iso(now_ts - 14 * 3600), joinLink="https://file-link.pinduoduo.com/oldOne123"),
        # OCR 乱抓标题 / 0 元 / 2 人小团
        _peiqi_team(now_ts, id="ocr-bad", productName="任买1件均可参与拼单"),
        _peiqi_team(now_ts, id="p0-bad", price=0),
        _peiqi_team(now_ts, id="sz2-bad", groupSize=2, remaining=1),
    ]

    def _http_get(url: str, **_kw: Any) -> _FakeResp:
        if url == ACDOG_API_URL:
            if acdog_fail["flag"]:
                raise RuntimeError("acdog down")
            return _FakeResp(200, payload={"items": []})
        if url == MIAOZHULI_API_URL:
            return _FakeResp(200, payload={"items": []})
        if url == PEIQI_API_URL:
            return _FakeResp(200, payload={"success": True, "data": {"teams": list(peiqi_teams)}})
        redirect_hits.append(url)
        if "eBOhXsQPVn" in url or "dupLink01" in url:
            return _FakeResp(307, headers={"Location": "https://mobile.yangkeduo.com/group7.html?group_order_id=3524361297409753928&refer_share_channel=group_short_link"})
        if "takedown1" in url:
            return _FakeResp(307, headers={"Location": "https://mobile.yangkeduo.com/group7.html?group_order_id=3524999999999999991"})
        if "goods.html?ps=" in url:
            return _FakeResp(307, headers={"Location": "https://mobile.yangkeduo.com/goods.html?goods_id=1015305155352"})
        raise AssertionError(url)

    imp = GroupHelpImporter(repo=repo, http_get=_http_get, peiqi_max_age_hours=12.0)  # type: ignore[arg-type]
    res1 = imp.run_once(now=now_ts)
    pq1 = res1["sources"]["peiqi"]
    assert pq1["upserted"] == 1
    assert pq1["skipped_user_takedown"] == 1
    assert res1["offline_synced"] == 0

    doc = repo.get_by_group_order_id("3524361297409753928")
    assert doc is not None
    assert doc["source"] == "peiqi"
    assert doc["entry_type"] == "link"
    assert doc["short_url"] == "https://file-link.pinduoduo.com/eBOhXsQPVn"
    assert is_local_group_source(doc["source"]) is False
    assert repo.get_by_group_order_id("3524999999999999991")["group_status"] == GROUP_STATUS_EXPIRED

    # 第 2 轮：acdog 报错但佩奇正常且短链命中缓存（不再重复发 307 请求）；佩奇移除 ok-1 后仍能独立将其同步下架
    redirect_hits.clear()
    acdog_fail["flag"] = True
    peiqi_teams[:] = [t for t in peiqi_teams if t["id"] == "ok-1"]
    res2 = imp.run_once(now=now_ts + 60)
    assert redirect_hits == []
    assert "error" in res2["sources"]["acdog"]
    assert res2["sources"]["peiqi"]["unchanged"] == 1

    peiqi_teams.clear()
    res3 = imp.run_once(now=now_ts + 120)
    assert res3["offline_synced"] == 1
    assert repo.get_by_group_order_id("3524361297409753928")["offline_reason"] == "upstream_missing"
