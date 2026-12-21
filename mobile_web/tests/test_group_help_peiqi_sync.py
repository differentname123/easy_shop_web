# -*- coding: utf-8 -*-
"""验证 `services.group_help_sync.GroupHelpImporter` 已彻底停用佩奇采集，仅保留闪助力与秒助力。"""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

_MOBILE_WEB_DIR = Path(__file__).resolve().parents[1]
if str(_MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(_MOBILE_WEB_DIR))

from models.group_help import GROUP_STATUS_ACTIVE, GROUP_STATUS_EXPIRED  # noqa: E402
from services.group_help_sync import (  # noqa: E402
    ACDOG_API_URL,
    MIAOZHULI_API_URL,
    GroupHelpImporter,
)


class _FakeCol:
    def __init__(self, docs: Dict[str, Dict[str, Any]]) -> None:
        self._docs = docs

    def count_documents(self, _q: Dict[str, Any]) -> int:
        return sum(1 for d in self._docs.values() if d.get("group_status") == GROUP_STATUS_ACTIVE)


class _FakeRepo:
    def __init__(self) -> None:
        self.docs: Dict[str, Dict[str, Any]] = {}
        self.col = _FakeCol(self.docs)
        self.offline_calls: List[Tuple[Set[str], Tuple[str, ...]]] = []

    def get_by_group_order_id(self, gid: str) -> Optional[Dict[str, Any]]:
        return self.docs.get(str(gid))

    def expire_outdated_groups(self, *, now: Optional[float] = None) -> int:
        return 0

    def count_active_hall_groups(self, *, now: Optional[float] = None) -> int:
        return self.col.count_documents({})

    def upsert_parsed_group(self, doc_input: Dict[str, Any], **_kw: Any) -> Tuple[Dict[str, Any], bool, None]:
        gid = str(doc_input["group_order_id"])
        is_new = gid not in self.docs
        self.docs[gid] = {**doc_input, "group_status": GROUP_STATUS_ACTIVE}
        return self.docs[gid], is_new, None

    def mark_missing_external_groups_offline(
        self,
        active_keys: Set[str],
        *,
        now: Optional[float] = None,
        sources: Tuple[str, ...] = ("acdog", "miaozhuli"),
    ) -> int:
        self.offline_calls.append((set(active_keys), tuple(sources)))
        cnt = 0
        for gid, doc in self.docs.items():
            if doc.get("source") in sources and doc.get("group_status") == GROUP_STATUS_ACTIVE and gid not in active_keys:
                doc["group_status"] = GROUP_STATUS_EXPIRED
                doc["offline_reason"] = "upstream_missing"
                cnt += 1
        return cnt


class _FakeResp:
    def __init__(self, code: int, payload: Any) -> None:
        self.status_code = code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def test_importer_stops_polling_peiqi_and_syncs_acdog_and_miaozhuli_only() -> None:
    now_ts = 1_800_000_000.0
    repo = _FakeRepo()
    seen_urls: List[str] = []

    def _http_get(url: str, **_kw: Any) -> _FakeResp:
        seen_urls.append(url)
        assert "peiqixianbao" not in url
        if url == ACDOG_API_URL:
            return _FakeResp(200, {"data": {"items": [], "hasMore": False}})
        if url == MIAOZHULI_API_URL:
            return _FakeResp(200, {"items": [], "has_more": False})
        raise AssertionError(url)

    imp = GroupHelpImporter(repo=repo, http_get=_http_get, pages=1)  # type: ignore[arg-type]
    res = imp.run_once(now=now_ts)

    assert set(res["sources"].keys()) == {"acdog", "miaozhuli"}
    assert "peiqi" not in res["sources"]
    assert all("peiqixianbao" not in u for u in seen_urls)
    assert repo.offline_calls == [(set(), ("acdog", "miaozhuli"))]
