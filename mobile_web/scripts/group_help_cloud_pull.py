#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从线上「多人团」大厅拉取真人用户提交的拼多多拼团口令。

只读取 `/api/group_help/list` 的公开数据，不改动任何服务端状态：
  - 仅保留 `is_local_user=true` 的真人用户记录；
  - 仅保留 `entry_type=token` 且带 `share_code` / `⇥...⇤` 的拼团口令；
  - 过滤已失效、已满员、已下架、解析失败以及临近过期的团；
  - 按「快满员优先」排序并去重，输出可直接交给微信小程序发布脚本的 JSON。

用法示例：
    python group_help_cloud_pull.py --limit 50
    python group_help_cloud_pull.py --limit 50 --output runtime/queue.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

import requests

DEFAULT_API_BASE = "https://www.shop.easyeverything.cn"
DEFAULT_PAGE_SIZE = 50
MAX_API_OFFSET = 2000
LOCAL_SOURCES = {"user_text", "user_upload"}
TOKEN_RE = re.compile(r"⇥([^⇤]{4,64})⇤")
URL_RE = re.compile(r"https?://[^\s，。；、）)]+")
_STATIC_ERR = ""

_MOBILE_WEB_DIR = Path(__file__).resolve().parent.parent
if str(_MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(_MOBILE_WEB_DIR))
from infrastructure.runtime_io import atomic_write_json

DEFAULT_OUTPUT = _MOBILE_WEB_DIR / "runtime" / "group_help_wechat" / "queue.json"


class CloudPullError(RuntimeError):
    """云端列表拉取失败。"""


def _now() -> float:
    return time.time()


def _request_json(
    api_base: str,
    path: str,
    params: Dict[str, Any],
    timeout: int = 20,
    *,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    url = api_base.rstrip("/") + path
    last_err = ""
    own_sess = session is None
    sess = session or requests.Session()
    if own_sess:
        sess.trust_env = False
    try:
        for attempt in range(3):
            try:
                resp = sess.get(
                    url,
                    params=params,
                    timeout=timeout,
                    headers={"User-Agent": "Mozilla/5.0 (group-help-wechat-publisher/1.0)"},
                )
                if resp.status_code == 429:
                    time.sleep(2 + attempt * 2)
                    last_err = "HTTP 429 限流"
                    continue
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, dict):
                    raise CloudPullError("接口返回不是 JSON 对象")
                return data
            except Exception as exc:  # noqa: BLE001 - 需要把网络异常统一转成可读错误
                last_err = str(exc)
                if attempt < 2:
                    time.sleep(1.5 + attempt * 2)
    finally:
        if own_sess:
            try:
                sess.close()
            except Exception:
                pass
    raise CloudPullError(f"拉取云端列表失败：{last_err}")


def normalize_share_text(raw: Any) -> str:
    """保留原始口令文本，只清理首尾空白和多余换行。"""
    if not isinstance(raw, str):
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:2000]


def extract_token(text: str) -> str:
    m = TOKEN_RE.search(text or "")
    return m.group(1).strip() if m else ""


def extract_link(text: str) -> str:
    m = URL_RE.search(text or "")
    if not m:
        return ""
    return m.group(0).rstrip(".,!?)];'\"，。；、）")


def _remaining_seconds(item: Dict[str, Any], now: float) -> float:
    try:
        rem = float(item.get("remaining_seconds") or 0)
    except (TypeError, ValueError):
        rem = 0
    if rem <= 0:
        try:
            expires_at = float(item.get("expires_at") or 0)
        except (TypeError, ValueError):
            expires_at = 0
        if expires_at > 0:
            rem = expires_at - now
    return rem


SKIP_REASONS: Dict[str, str] = {
    "external": "外部采集源/非真人",
    "not_token": "链接或海报型，没有口令码",
    "not_parsed": "云端解析失败",
    "inactive": "拼团已结束/已下架",
    "takedown": "用户主动下架",
    "full": "已满员",
    "near_expire": "临近过期",
    "no_code": "缺少口令码",
    "bad_item": "记录结构异常",
}


def is_local_record(item: Dict[str, Any]) -> bool:
    """是否为本机真人提交的记录（真人判定唯一入口）。"""
    if not isinstance(item, dict):
        return False
    return item.get("is_local_user") is True and str(item.get("source") or "") in LOCAL_SOURCES


def _has_share_token(item: Dict[str, Any]) -> bool:
    return bool(
        str(item.get("share_code") or "").strip()
        or extract_token(normalize_share_text(item.get("share_text")))
    )


def skip_reason(item: Dict[str, Any], now: float, min_remaining: int = 120) -> str:
    """返回该记录不可发布的原因；可发布时返回空字符串。

    这里是「能不能发」的唯一判定入口，`is_actionable_token`、统计漏斗和
    逐条明细都复用同一个函数，避免三处判定标准漂移。
    """
    if not isinstance(item, dict):
        return "bad_item"
    if not is_local_record(item):
        return "external"
    has_token = _has_share_token(item)
    if str(item.get("entry_type") or "") != "token" and not has_token:
        return "not_token"
    if str(item.get("parse_status") or "") != "parsed":
        return "not_parsed"
    group_status = str(item.get("group_status") or "")
    if group_status == "full":
        return "full"
    if group_status != "active":
        return "inactive"
    if item.get("user_takedown") is True:
        return "takedown"
    try:
        remain_people = int(item.get("remain_people") or 0)
    except (TypeError, ValueError):
        return "bad_item"
    if remain_people < 1:
        return "full"
    if _remaining_seconds(item, now) <= min_remaining:
        return "near_expire"
    if not has_token:
        return "no_code"
    return ""


def is_actionable_token(item: Dict[str, Any], now: float, min_remaining: int = 120) -> bool:
    """判断一条云端记录是否是可以拿去微信小程序发布的真人口令。"""
    return not skip_reason(item, now, min_remaining)


def to_queue_item(item: Dict[str, Any]) -> Dict[str, Any]:
    share_text = normalize_share_text(item.get("share_text"))
    share_code = str(item.get("share_code") or "").strip() or extract_token(share_text)
    product_link = str(item.get("product_link") or "").strip()
    if not product_link:
        product_link = extract_link(share_text)
    if not product_link:
        # 链接型团才有的兜底字段；纯口令团通常为空。
        product_link = str(item.get("h5_join_url") or "").strip()
    return {
        "group_order_id": str(item.get("group_order_id") or "").strip(),
        "share_code": share_code,
        "share_text": share_text,
        "goods_name": str(item.get("goods_name") or "").strip(),
        "group_price": item.get("group_price"),
        "total_people": item.get("total_people") or 0,
        "remain_people": item.get("remain_people") or 0,
        "expires_at": item.get("expires_at"),
        "remaining_seconds": int(_remaining_seconds(item, _now())),
        "product_link": product_link,
        "source": str(item.get("source") or ""),
        "created_at": item.get("created_at"),
    }


def pull_cloud_groups(
    api_base: str = DEFAULT_API_BASE,
    limit: int = 50,
    min_remaining: int = 120,
    sort: str = "urgent",
    max_scan_items: int = MAX_API_OFFSET,
    exclude_keys: Optional[Set[str]] = None,
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """分页扫描云端列表，返回 (可发布口令列表, 统计信息)。"""
    exclude_keys = exclude_keys or set()
    stats: Dict[str, Any] = {
        "scanned": 0,
        "total_reported": 0,
        "pages": 0,
        "local_user": 0,
        "local_token": 0,
        "skipped_done": 0,
        "skipped_duplicate": 0,
        "accepted": 0,
        "reasons": {key: 0 for key in SKIP_REASONS},
    }
    items: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    offset = 0
    total = 0

    sess = requests.Session()
    sess.trust_env = False
    try:
        while True:
            payload = _request_json(
                api_base,
                "/api/group_help/list",
                {"filter_mode": "active", "offset": offset, "limit": DEFAULT_PAGE_SIZE},
                session=sess,
            )
            data = payload.get("data") or {}
            page_items = data.get("items") or []
            total = int(data.get("total") or total or 0)
            stats["total_reported"] = total
            stats["pages"] += 1
            if not page_items:
                break

            now = _now()
            for raw in page_items:
                stats["scanned"] += 1
                if not isinstance(raw, dict):
                    stats["reasons"]["bad_item"] += 1
                    continue
                if not is_local_record(raw):
                    stats["reasons"]["external"] += 1
                    continue

                stats["local_user"] += 1
                if str(raw.get("entry_type") or "") == "token" or _has_share_token(raw):
                    stats["local_token"] += 1

                reason = skip_reason(raw, now, min_remaining=min_remaining)
                if reason:
                    stats["reasons"][reason] += 1
                    continue

                queue_item = to_queue_item(raw)
                key = queue_item["share_code"] or queue_item["group_order_id"]
                if not key or key in seen:
                    stats["skipped_duplicate"] += 1
                    continue
                if key in exclude_keys:
                    stats["skipped_done"] += 1
                    continue
                seen.add(key)
                items.append(queue_item)
                stats["accepted"] += 1
                if limit and len(items) >= limit:
                    break

            offset += len(page_items)
            if limit and len(items) >= limit:
                break
            # filter_mode=active 下服务端严格按 _source_rank 升序返回（本平台真人团全部排在外部采集团之前）；
            # 一旦页尾进入外部源区域即说明真人团已扫完，无需继续无效翻页拉取上千条外部团。
            if isinstance(page_items[-1], dict) and page_items[-1].get("is_local_user") is False:
                break
            if total and offset >= total:
                break
            if offset >= max_scan_items:
                break
            if data.get("has_more") is False:
                break
    finally:
        try:
            sess.close()
        except Exception:
            pass

    if sort == "urgent":
        items.sort(key=lambda x: (int(x.get("remain_people") or 99), int(x.get("remaining_seconds") or 0)))
    else:
        items.sort(key=lambda x: float(x.get("created_at") or 0), reverse=True)

    stats["accepted"] = len(items)
    stats["generated_at"] = int(_now())
    return items, stats


TOKEN_UNAVAILABLE_REASONS = ("not_parsed", "inactive", "takedown", "full", "near_expire", "no_code")


def describe_funnel(
    stats: Dict[str, Any],
    state_counts: Optional[Dict[str, int]] = None,
    queue_len: int = 0,
) -> List[str]:
    """三行汇总：云端有多少、其中多少能发、还需处理多少。

    数字全部来自同一次分页扫描，逐行都能对上。
    """
    reasons = stats.get("reasons") or {}
    scanned = int(stats.get("scanned") or 0)
    reported = int(stats.get("total_reported") or 0)
    if reported > scanned:
        head = f"云端 共 {reported} 条，本次扫描 {scanned} 条"
    else:
        head = f"云端 {scanned} 条"
    local = int(stats.get("local_user") or 0)
    token = int(stats.get("local_token") or 0)
    external = int(reasons.get("external", 0))
    token_bad = sum(int(reasons.get(key, 0)) for key in TOKEN_UNAVAILABLE_REASONS)
    token_ok = max(0, token - token_bad)
    done = int(stats.get("skipped_done") or 0)

    detail = "，".join(
        f"{SKIP_REASONS[key]} {reasons[key]}"
        for key in TOKEN_UNAVAILABLE_REASONS
        if int(reasons.get(key, 0)) > 0
    )
    extra = f"（状态文件：{_counts_text(state_counts)}）" if state_counts else ""
    return [
        f"{head}：真人 {local} 条，其中口令型 {token} 条"
        f"（其余 {external} 条为 acdog/miaozhuli 等外部采集源）",
        f"口令型 {token} 条：不可发 {token_bad} 条" + (f"（{detail}）" if detail else "")
        + f"，可发 {token_ok} 条",
        f"可发 {token_ok} 条：已处理 {done} 条，还需处理 {queue_len} 条{extra}",
    ]


def _counts_text(state_counts: Dict[str, int]) -> str:
    return "、".join(
        f"{key} {value}"
        for key, value in sorted(state_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )


def write_queue(path: Path, items: List[Dict[str, Any]], stats: Dict[str, Any], api_base: str) -> None:
    payload = {
        "generated_at": int(_now()),
        "api_base": api_base,
        "stats": {key: value for key, value in stats.items() if key != "decisions"},
        "items": items,
    }
    atomic_write_json(path, payload)


def load_done_keys(state_path: Path) -> Set[str]:
    if not state_path.exists():
        return set()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    done: Set[str] = set()
    for key, row in (data.get("items") or {}).items():
        if isinstance(row, dict) and str(row.get("status") or "") in {"success", "duplicate"}:
            done.add(str(key))
    return done


def _parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="拉取云端真人多人团口令（只读）")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="云端地址")
    parser.add_argument("--limit", type=int, default=50, help="最多收集多少条可发布口令，0 表示不限制")
    parser.add_argument("--min-remaining", type=int, default=120, help="剩余秒数低于该值时跳过，默认 120")
    parser.add_argument("--sort", choices=["urgent", "newest"], default="urgent", help="排序：urgent=快满员优先，newest=最新优先")
    parser.add_argument("--max-scan", type=int, default=MAX_API_OFFSET, help="最多扫描多少条云端记录")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="输出 JSON 路径")
    parser.add_argument("--exclude-state", type=Path, default=None, help="已处理状态文件，成功/重复的团会被跳过")
    parser.add_argument("--print", action="store_true", help="把结果同时打印到 stdout")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = _parse_args(argv)
    exclude = load_done_keys(args.exclude_state) if args.exclude_state else set()
    try:
        items, stats = pull_cloud_groups(
            api_base=args.api_base,
            limit=max(0, args.limit),
            min_remaining=max(0, args.min_remaining),
            sort=args.sort,
            max_scan_items=max(1, args.max_scan),
            exclude_keys=exclude,
        )
    except CloudPullError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    write_queue(args.output, items, stats, args.api_base)
    for line in describe_funnel(stats, None, len(items)):
        print(f"[OK] {line}")
    print(f"[OK] 队列已写入：{args.output}")
    if args.print:
        for idx, item in enumerate(items, 1):
            print(
                f"{idx:>3}. [{item['remain_people']}人] {item['goods_name'][:32]}  "
                f"¥{item['group_price']}  {item['share_code']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
