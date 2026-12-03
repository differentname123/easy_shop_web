# -*- coding: utf-8 -*-
"""
`promotion_workbench` SQLite（WAL）持久化状态机与审计账本。
=================================================================
5 张核心表：
1. `catalog_targets` : 推广候选标的目录
2. `opportunities`   : 公域帖子与评论区提问楼层机会（按 opp_id 幂等去重）
3. `drafts`          : 评论草稿与发送/验存全生命周期状态机
4. `account_health`  : 账号健康度、风险分与冷却/熔断状态
5. `observer_events` : 观测者告警、拦截与买家追问审计事件流
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, Generator, List, Optional, Sequence, Union
import uuid

DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "data" / "workbench.db"


def account_key_for_dir(user_data_dir: Union[str, Path], platform: str = "xhs") -> str:
    """将浏览器目录路径归一为稳定的账号标识键（`<platform>:<basename>:<sha1_8>`）。"""
    raw = str(user_data_dir or "").strip()
    if not raw:
        return f"{platform}:anonymous"
    resolved = os.path.normcase(os.path.abspath(str(Path(raw).expanduser())))
    digest = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:8]
    name = Path(resolved).name or "root"
    return f"{platform}:{name}:{digest}"


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


class WorkbenchRepo:
    """单文件 SQLite 状态机与审计仓储（线程安全短连接 + WAL 并发读）。"""

    def __init__(self, db_path: Union[str, Path] = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS catalog_targets (
                    target_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    title TEXT NOT NULL,
                    clean_title TEXT NOT NULL,
                    price REAL NOT NULL DEFAULT 0,
                    original_price REAL NOT NULL DEFAULT 0,
                    coupon_amount REAL NOT NULL DEFAULT 0,
                    card_highlight TEXT NOT NULL DEFAULT '',
                    price_logic TEXT NOT NULL DEFAULT '',
                    tutorial_text TEXT NOT NULL DEFAULT '',
                    search_keywords_json TEXT NOT NULL DEFAULT '[]',
                    decision_keywords_json TEXT NOT NULL DEFAULT '[]',
                    reliability_score REAL NOT NULL DEFAULT 0,
                    site_url TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS opportunities (
                    opp_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    opp_type TEXT NOT NULL,
                    note_id TEXT NOT NULL,
                    note_url TEXT NOT NULL,
                    xsec_token TEXT NOT NULL DEFAULT '',
                    target_comment_id TEXT NOT NULL DEFAULT '',
                    target_comment_text TEXT NOT NULL DEFAULT '',
                    target_comment_author TEXT NOT NULL DEFAULT '',
                    note_title TEXT NOT NULL DEFAULT '',
                    note_desc TEXT NOT NULL DEFAULT '',
                    note_author TEXT NOT NULL DEFAULT '',
                    note_tags_json TEXT NOT NULL DEFAULT '[]',
                    has_commercial_hint INTEGER NOT NULL DEFAULT 0,
                    matched_keyword TEXT NOT NULL DEFAULT '',
                    comments_snapshot_json TEXT NOT NULL DEFAULT '[]',
                    priority_score INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'new',
                    filter_reason TEXT NOT NULL DEFAULT '',
                    fetched_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_opp_status_prio
                    ON opportunities(status, priority_score DESC, fetched_at DESC);

                CREATE TABLE IF NOT EXISTS drafts (
                    draft_id TEXT PRIMARY KEY,
                    opp_id TEXT NOT NULL UNIQUE,
                    target_id TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL,
                    note_id TEXT NOT NULL,
                    note_url TEXT NOT NULL,
                    reply_to_comment_id TEXT NOT NULL DEFAULT '',
                    account_key TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    ai_reason TEXT NOT NULL DEFAULT '',
                    match_score INTEGER NOT NULL DEFAULT 0,
                    safety_passed INTEGER NOT NULL DEFAULT 0,
                    safety_violations_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'pending_review',
                    posted_comment_id TEXT NOT NULL DEFAULT '',
                    posted_at INTEGER NOT NULL DEFAULT 0,
                    verified_at INTEGER NOT NULL DEFAULT 0,
                    verify_verdict TEXT NOT NULL DEFAULT '',
                    verify_like_count INTEGER NOT NULL DEFAULT 0,
                    verify_replies_json TEXT NOT NULL DEFAULT '[]',
                    error_code TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drafts_status_time
                    ON drafts(status, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_drafts_account_posted
                    ON drafts(account_key, posted_at DESC);

                CREATE TABLE IF NOT EXISTS account_health (
                    account_key TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'general',
                    user_data_dir TEXT NOT NULL DEFAULT '',
                    health_state TEXT NOT NULL DEFAULT 'healthy',
                    risk_score INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    consecutive_shadowbans INTEGER NOT NULL DEFAULT 0,
                    consecutive_risk_hits INTEGER NOT NULL DEFAULT 0,
                    consecutive_empty_searches INTEGER NOT NULL DEFAULT 0,
                    last_post_at INTEGER NOT NULL DEFAULT 0,
                    last_verify_at INTEGER NOT NULL DEFAULT 0,
                    cooldown_until INTEGER NOT NULL DEFAULT 0,
                    recovery_at INTEGER NOT NULL DEFAULT 0,
                    trip_reason TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS observer_events (
                    event_id TEXT PRIMARY KEY,
                    ts INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    account_key TEXT NOT NULL DEFAULT '',
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'info',
                    note_id TEXT NOT NULL DEFAULT '',
                    draft_id TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_obs_events_ts
                    ON observer_events(ts DESC);
                """
            )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(account_health)").fetchall()}
            if "recovery_at" not in cols:
                conn.execute("ALTER TABLE account_health ADD COLUMN recovery_at INTEGER NOT NULL DEFAULT 0")

    # ------------------------------------------------------------------
    # 1. Catalog Targets
    # ------------------------------------------------------------------
    def upsert_catalog_targets(self, targets: Sequence[Dict[str, Any]]) -> int:
        if not targets:
            return 0
        now = int(time.time())
        with self._connect() as conn:
            for t in targets:
                conn.execute(
                    """
                    INSERT INTO catalog_targets (
                        target_id, source, platform, title, clean_title,
                        price, original_price, coupon_amount, card_highlight,
                        price_logic, tutorial_text, search_keywords_json,
                        decision_keywords_json, reliability_score, site_url, active, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_id) DO UPDATE SET
                        source=excluded.source,
                        platform=excluded.platform,
                        title=excluded.title,
                        clean_title=excluded.clean_title,
                        price=excluded.price,
                        original_price=excluded.original_price,
                        coupon_amount=excluded.coupon_amount,
                        card_highlight=excluded.card_highlight,
                        price_logic=excluded.price_logic,
                        tutorial_text=excluded.tutorial_text,
                        search_keywords_json=excluded.search_keywords_json,
                        decision_keywords_json=excluded.decision_keywords_json,
                        reliability_score=excluded.reliability_score,
                        site_url=excluded.site_url,
                        active=excluded.active,
                        updated_at=excluded.updated_at
                    """,
                    (
                        str(t["target_id"]),
                        str(t.get("source") or "mobile_web"),
                        str(t.get("platform") or ""),
                        str(t.get("title") or ""),
                        str(t.get("clean_title") or t.get("title") or ""),
                        float(t.get("price") or 0.0),
                        float(t.get("original_price") or 0.0),
                        float(t.get("coupon_amount") or 0.0),
                        str(t.get("card_highlight") or ""),
                        str(t.get("price_logic") or ""),
                        str(t.get("tutorial_text") or ""),
                        _dumps(t.get("search_keywords") or []),
                        _dumps(t.get("decision_keywords") or []),
                        float(t.get("reliability_score") or 0.0),
                        str(t.get("site_url") or ""),
                        1 if t.get("active", True) else 0,
                        now,
                    ),
                )
        return len(targets)

    def list_active_targets(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM catalog_targets
                WHERE active = 1
                ORDER BY reliability_score DESC, updated_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["search_keywords"] = _loads(d.pop("search_keywords_json", "[]"), [])
            d["decision_keywords"] = _loads(d.pop("decision_keywords_json", "[]"), [])
            d["active"] = bool(d.get("active", 1))
            out.append(d)
        return out

    # ------------------------------------------------------------------
    # 2. Opportunities
    # ------------------------------------------------------------------
    def upsert_opportunity(self, opp: Dict[str, Any]) -> bool:
        """幂等写入公域机会；若已存在则更新快照与 xsec_token 但保留已有处理状态。返回是否首次新增。"""
        now = int(time.time())
        opp_id = str(opp["opp_id"])
        with self._connect() as conn:
            existed = conn.execute("SELECT 1 FROM opportunities WHERE opp_id = ?", (opp_id,)).fetchone()
            conn.execute(
                """
                INSERT INTO opportunities (
                    opp_id, platform, opp_type, note_id, note_url, xsec_token,
                    target_comment_id, target_comment_text, target_comment_author,
                    note_title, note_desc, note_author, note_tags_json,
                    has_commercial_hint, matched_keyword, comments_snapshot_json,
                    priority_score, status, filter_reason, fetched_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', '', ?, ?)
                ON CONFLICT(opp_id) DO UPDATE SET
                    note_url=excluded.note_url,
                    xsec_token=CASE WHEN excluded.xsec_token != '' THEN excluded.xsec_token ELSE opportunities.xsec_token END,
                    comments_snapshot_json=excluded.comments_snapshot_json,
                    priority_score=MAX(opportunities.priority_score, excluded.priority_score),
                    updated_at=excluded.updated_at
                """,
                (
                    opp_id,
                    str(opp.get("platform") or "xhs"),
                    str(opp.get("opp_type") or "note"),
                    str(opp.get("note_id") or ""),
                    str(opp.get("note_url") or ""),
                    str(opp.get("xsec_token") or ""),
                    str(opp.get("target_comment_id") or ""),
                    str(opp.get("target_comment_text") or ""),
                    str(opp.get("target_comment_author") or ""),
                    str(opp.get("note_title") or ""),
                    str(opp.get("note_desc") or ""),
                    str(opp.get("note_author") or ""),
                    _dumps(opp.get("note_tags") or []),
                    1 if opp.get("has_commercial_hint") else 0,
                    str(opp.get("matched_keyword") or ""),
                    _dumps(opp.get("comments_snapshot") or []),
                    int(opp.get("priority_score") or 0),
                    now,
                    now,
                ),
            )
        return existed is None

    def _hydrate_opp(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["note_tags"] = _loads(d.pop("note_tags_json", "[]"), [])
        d["comments_snapshot"] = _loads(d.pop("comments_snapshot_json", "[]"), [])
        d["has_commercial_hint"] = bool(d.get("has_commercial_hint"))
        return d

    def list_pending_opportunities(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM opportunities
                WHERE status = 'new'
                ORDER BY priority_score DESC, fetched_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [self._hydrate_opp(r) for r in rows]

    def mark_opportunity_status(self, opp_id: str, status: str, reason: str = "") -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                "UPDATE opportunities SET status = ?, filter_reason = ?, updated_at = ? WHERE opp_id = ?",
                (status, str(reason or ""), now, opp_id),
            )

    # ------------------------------------------------------------------
    # 3. Drafts
    # ------------------------------------------------------------------
    def upsert_draft(self, draft: Dict[str, Any]) -> str:
        now = int(time.time())
        opp_id = str(draft["opp_id"])
        draft_id = str(draft.get("draft_id") or f"dr_{uuid.uuid4().hex[:12]}")
        with self._connect() as conn:
            existing = conn.execute("SELECT draft_id FROM drafts WHERE opp_id = ?", (opp_id,)).fetchone()
            if existing:
                draft_id = str(existing["draft_id"])
            conn.execute(
                """
                INSERT INTO drafts (
                    draft_id, opp_id, target_id, platform, note_id, note_url,
                    reply_to_comment_id, account_key, content, ai_reason, match_score,
                    safety_passed, safety_violations_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(opp_id) DO UPDATE SET
                    target_id=excluded.target_id,
                    note_url=excluded.note_url,
                    reply_to_comment_id=excluded.reply_to_comment_id,
                    content=excluded.content,
                    ai_reason=excluded.ai_reason,
                    match_score=excluded.match_score,
                    safety_passed=excluded.safety_passed,
                    safety_violations_json=excluded.safety_violations_json,
                    status=CASE
                        WHEN drafts.status IN ('posted_unverified', 'verified_alive', 'shadowbanned') THEN drafts.status
                        ELSE excluded.status
                    END,
                    updated_at=excluded.updated_at
                """,
                (
                    draft_id,
                    opp_id,
                    str(draft.get("target_id") or ""),
                    str(draft.get("platform") or "xhs"),
                    str(draft.get("note_id") or ""),
                    str(draft.get("note_url") or ""),
                    str(draft.get("reply_to_comment_id") or ""),
                    str(draft.get("account_key") or ""),
                    str(draft.get("content") or ""),
                    str(draft.get("ai_reason") or ""),
                    int(draft.get("match_score") or 0),
                    1 if draft.get("safety_passed") else 0,
                    _dumps(draft.get("safety_violations") or []),
                    str(draft.get("status") or "pending_review"),
                    now,
                    now,
                ),
            )
        return draft_id

    def _hydrate_draft(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["safety_passed"] = bool(d.get("safety_passed"))
        d["safety_violations"] = _loads(d.pop("safety_violations_json", "[]"), [])
        d["verify_replies"] = _loads(d.pop("verify_replies_json", "[]"), [])
        return d

    def list_drafts(self, status: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM drafts WHERE status = ? ORDER BY match_score DESC, updated_at DESC LIMIT ?",
                    (status, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM drafts ORDER BY updated_at DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
        return [self._hydrate_draft(r) for r in rows]

    def get_draft(self, draft_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM drafts WHERE draft_id = ?", (draft_id,)).fetchone()
        return self._hydrate_draft(row) if row else None

    def approve_drafts(self, draft_ids: Sequence[str]) -> int:
        if not draft_ids:
            return 0
        now = int(time.time())
        count = 0
        with self._connect() as conn:
            for did in draft_ids:
                cur = conn.execute(
                    """
                    UPDATE drafts SET status = 'approved', updated_at = ?
                    WHERE draft_id = ? AND safety_passed = 1 AND status IN ('pending_review', 'rejected', 'aborted_by_observer')
                    """,
                    (now, did),
                )
                count += cur.rowcount
        return count

    def reject_drafts(self, draft_ids: Sequence[str], reason: str = "") -> int:
        if not draft_ids:
            return 0
        now = int(time.time())
        count = 0
        with self._connect() as conn:
            for did in draft_ids:
                cur = conn.execute(
                    "UPDATE drafts SET status = 'rejected', error_message = ?, updated_at = ? WHERE draft_id = ?",
                    (str(reason or "人工拒绝"), now, did),
                )
                count += cur.rowcount
        return count

    def update_draft_post_result(
        self,
        draft_id: str,
        *,
        status: str,
        account_key: str,
        posted_comment_id: str = "",
        posted_at: int = 0,
        error_code: str = "",
        error_message: str = "",
    ) -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE drafts
                SET status = ?, account_key = ?, posted_comment_id = ?, posted_at = ?,
                    error_code = ?, error_message = ?, updated_at = ?
                WHERE draft_id = ?
                """,
                (
                    status,
                    account_key,
                    str(posted_comment_id or ""),
                    int(posted_at or (now if status == "posted_unverified" else 0)),
                    str(error_code or ""),
                    str(error_message or ""),
                    now,
                    draft_id,
                ),
            )

    def list_unverified_drafts(self, max_posted_before: Optional[int] = None, limit: int = 20) -> List[Dict[str, Any]]:
        cutoff = int(max_posted_before) if max_posted_before is not None else int(time.time())
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM drafts
                WHERE status = 'posted_unverified' AND posted_at <= ?
                ORDER BY posted_at ASC
                LIMIT ?
                """,
                (cutoff, max(1, int(limit))),
            ).fetchall()
        return [self._hydrate_draft(r) for r in rows]

    def update_draft_verify_result(
        self,
        draft_id: str,
        *,
        status: str,
        verify_verdict: str,
        like_count: int = 0,
        replies: Optional[List[Dict[str, Any]]] = None,
        error_code: str = "",
        error_message: str = "",
    ) -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE drafts
                SET status = ?, verify_verdict = ?, verified_at = ?,
                    verify_like_count = ?, verify_replies_json = ?,
                    error_code = ?, error_message = ?, updated_at = ?
                WHERE draft_id = ?
                """,
                (
                    status,
                    verify_verdict,
                    now,
                    int(like_count or 0),
                    _dumps(replies or []),
                    str(error_code or ""),
                    str(error_message or ""),
                    now,
                    draft_id,
                ),
            )

    def count_unverified_for_account(self, account_key: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM drafts WHERE account_key = ? AND status = 'posted_unverified'",
                (account_key,),
            ).fetchone()
        return int(row["cnt"] if row else 0)

    def count_posts_since(self, account_key: str, since_ts: int) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM drafts
                WHERE account_key = ? AND posted_at >= ?
                  AND status IN ('posted_unverified', 'verified_alive', 'shadowbanned')
                """,
                (account_key, int(since_ts)),
            ).fetchone()
        return int(row["cnt"] if row else 0)

    def get_verify_stats_since(self, account_key: str, since_ts: int) -> Dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT status, COUNT(*) AS cnt FROM drafts
                WHERE account_key = ? AND verified_at >= ?
                  AND status IN ('verified_alive', 'shadowbanned')
                GROUP BY status
                """,
                (account_key, int(since_ts)),
            ).fetchall()
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        alive = counts.get("verified_alive", 0)
        shadowbanned = counts.get("shadowbanned", 0)
        total = alive + shadowbanned
        return {
            "alive": alive,
            "shadowbanned": shadowbanned,
            "total": total,
            "survival_rate": (alive / total) if total > 0 else None,
        }

    # ------------------------------------------------------------------
    # 4. Account Health & Observer Events
    # ------------------------------------------------------------------
    def get_or_create_account_health(
        self,
        account_key: str,
        platform: str = "xhs",
        role: str = "general",
        user_data_dir: str = "",
    ) -> Dict[str, Any]:
        now = int(time.time())
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM account_health WHERE account_key = ?", (account_key,)).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO account_health (
                        account_key, platform, role, user_data_dir, health_state, updated_at
                    ) VALUES (?, ?, ?, ?, 'healthy', ?)
                    """,
                    (account_key, platform, role, str(user_data_dir or ""), now),
                )
                row = conn.execute("SELECT * FROM account_health WHERE account_key = ?", (account_key,)).fetchone()
        return dict(row)  # type: ignore[arg-type]

    def update_account_health(self, account_key: str, **fields: Any) -> Dict[str, Any]:
        if not fields:
            return self.get_or_create_account_health(account_key)
        allowed = {
            "role",
            "user_data_dir",
            "health_state",
            "risk_score",
            "consecutive_failures",
            "consecutive_shadowbans",
            "consecutive_risk_hits",
            "consecutive_empty_searches",
            "last_post_at",
            "last_verify_at",
            "cooldown_until",
            "recovery_at",
            "trip_reason",
        }
        clean = {k: v for k, v in fields.items() if k in allowed}
        clean["updated_at"] = int(time.time())
        cols = ", ".join(f"{k} = ?" for k in clean.keys())
        vals = list(clean.values()) + [account_key]
        with self._connect() as conn:
            conn.execute(f"UPDATE account_health SET {cols} WHERE account_key = ?", vals)
            row = conn.execute("SELECT * FROM account_health WHERE account_key = ?", (account_key,)).fetchone()
        return dict(row)  # type: ignore[arg-type]

    def list_account_health(self, platform: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if platform:
                rows = conn.execute(
                    "SELECT * FROM account_health WHERE platform = ? ORDER BY updated_at DESC",
                    (platform,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM account_health ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    def append_observer_event(
        self,
        *,
        platform: str,
        account_key: str,
        event_type: str,
        severity: str,
        message: str,
        note_id: str = "",
        draft_id: str = "",
        detail: Optional[Dict[str, Any]] = None,
        ts: Optional[int] = None,
    ) -> str:
        eid = f"ev_{uuid.uuid4().hex[:12]}"
        event_ts = int(ts if ts is not None else time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO observer_events (
                    event_id, ts, platform, account_key, event_type, severity,
                    note_id, draft_id, message, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    event_ts,
                    platform,
                    account_key,
                    event_type,
                    severity,
                    str(note_id or ""),
                    str(draft_id or ""),
                    message,
                    _dumps(detail or {}),
                ),
            )
        return eid

    def list_observer_events(
        self,
        *,
        limit: int = 20,
        severity_in: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if severity_in:
                placeholders = ",".join("?" for _ in severity_in)
                rows = conn.execute(
                    f"SELECT * FROM observer_events WHERE severity IN ({placeholders}) ORDER BY ts DESC LIMIT ?",
                    (*severity_in, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM observer_events ORDER BY ts DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["detail"] = _loads(d.pop("detail_json", "{}"), {})
            out.append(d)
        return out
