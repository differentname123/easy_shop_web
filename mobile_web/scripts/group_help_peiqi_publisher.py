#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
佩奇拼团新大厅 (`https://zz.peiqixianbao.cn/#/duoduo-pdd`) 极简单向发布脚本。
================================================================================
职责边界（高内聚、低耦合）：
- 只做单向发布与明确状态回传，不做采集、不维护远程满员/下架状态、不传图片与短链；
- 平时无新团时 0 启动浏览器；有带完整口令的新在拼团时，用临时内存无头浏览器静默发帖，
  运行结束立即销毁浏览器缓存（磁盘不堆积浏览器目录），仅保留几百字节单账号会话状态文件。

用法:
    python mobile_web/scripts/group_help_peiqi_publisher.py                 # 批量发布在线本平台团
    python mobile_web/scripts/group_help_peiqi_publisher.py --dry-run       # 仅预览可发清单，不启动浏览器
    python mobile_web/scripts/group_help_peiqi_publisher.py --status        # 查看本地已发记录
    python mobile_web/scripts/group_help_peiqi_publisher.py --text "口令文案"  # 单条直发测试
================================================================================
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

if os.name == "nt":
    import msvcrt
else:
    import fcntl

import requests

_MOBILE_WEB_DIR = Path(__file__).resolve().parents[1]
if str(_MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(_MOBILE_WEB_DIR))
from infrastructure.runtime_io import atomic_write_json as _atomic_write_json

DEFAULT_PAGE_URL = "https://zz.peiqixianbao.cn/#/duoduo-pdd"
DEFAULT_API_BASE = "https://www.shop.easyeverything.cn"
DEFAULT_PDD_DATA_DIR = _MOBILE_WEB_DIR / "runtime" / "group_help_pdd"
DEFAULT_RUNTIME_DIR = _MOBILE_WEB_DIR / "runtime" / "group_help_peiqi"
DEFAULT_CHANNEL = "chrome"

_LOCAL_SOURCES = {"user_text", "user_upload", ""}
_TERMINAL_STATE_STATUSES = {"published", "duplicate", "invalid_command"}
_STATE_RETENTION_SECONDS = 7 * 86400
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36"

# 与佩奇新大厅表单 parsePddCommand 校验规则完全对齐
_CMD_RE = re.compile(r"((?:\d{1,3}|[a-z])[:：]\s*[/／]\s*⇥[^⇤\s]{5,}⇤)", flags=re.IGNORECASE)
_PRICE_RE = re.compile(r"(\d+(?:\.\d{1,2})?)\s*元\s*拼团", flags=re.IGNORECASE)
_REMAIN_RE = re.compile(r"(?:仅剩|还剩|还差)\s*(\d+)\s*个?\s*名额", flags=re.IGNORECASE)
_BUY_RE = re.compile(r"拼团购买", flags=re.IGNORECASE)
_TITLE_END_RE = re.compile(r"(?:，|。|\n|\r|仅剩|还剩)", flags=re.IGNORECASE)


def parse_peiqi_command_text(raw_text: str) -> Dict[str, Any]:
    """按佩奇新大厅前端规则校验拼多多完整分享文案，返回是否可直接粘贴发布。"""
    text = str(raw_text or "").replace("\u200b", "").replace("\ufeff", "").strip()
    m_cmd = _CMD_RE.search(text)
    m_price = _PRICE_RE.search(text)
    m_rem = _REMAIN_RE.search(text)
    title = ""
    m_buy = _BUY_RE.search(text)
    if m_buy:
        after = text[m_buy.end() :].strip()
        m_end = _TITLE_END_RE.search(after)
        title = (after[: m_end.start()] if m_end else after).strip(",， \t")

    price = float(m_price.group(1)) if m_price else 0.0
    remaining = int(m_rem.group(1)) if m_rem else 0
    errors: List[str] = []
    if not m_cmd:
        errors.append("缺少拼多多口令")
    if price <= 0:
        errors.append("缺少拼团价格")
    if not title:
        errors.append("缺少商品标题")
    if remaining <= 0:
        errors.append("缺少剩余名额")

    return {
        "complete": not errors,
        "text": text[:2000],
        "command": m_cmd.group(1) if m_cmd else "",
        "title": title,
        "price": price,
        "remaining": remaining,
        "error": "；".join(errors),
    }


def extract_publishable_share_text(item: Dict[str, Any], rec: Optional[Dict[str, Any]] = None) -> str:
    """从云端拼团项（或本地记录兜底）中提取可直接粘贴到佩奇新大厅的完整分享文案。"""
    candidates = [item.get("share_text")]
    if isinstance(rec, dict):
        candidates.append(rec.get("share_text"))
    for raw in candidates:
        parsed = parse_peiqi_command_text(str(raw or ""))
        if parsed["complete"]:
            return parsed["text"]
    return ""


def classify_publish_result(
    http_status: int,
    payload: Optional[Dict[str, Any]] = None,
    ui_message: str = "",
) -> Dict[str, Any]:
    """将佩奇新大厅发团接口响应统一归类为上游可消费的明确状态。"""
    body = payload if isinstance(payload, dict) else {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    team = data.get("team") if isinstance(data.get("team"), dict) else data
    msg = str(body.get("message") or body.get("error") or ui_message or "").strip()
    code = str(body.get("code") or "").strip().upper()

    if 200 <= int(http_status or 0) < 300 and body.get("success") is not False and body.get("ok") is not False:
        return {
            "ok": True,
            "status": "published",
            "http_status": int(http_status),
            "team_id": str(team.get("id") or ""),
            "message": msg or "发布成功",
        }

    if (
        body.get("duplicate") is True
        or code in ("DUPLICATE", "SAME_PRODUCT_ONLINE")
        or any(k in msg for k in ("重复", "刚发布过", "请勿重复"))
    ):
        return {
            "ok": False,
            "status": "duplicate",
            "http_status": int(http_status or 0),
            "team_id": "",
            "message": msg or "该拼团已发布过，跳过重复提交",
        }

    if int(http_status or 0) == 429 or any(
        k in msg for k in ("最多同时保留", "上限", "每日最多", "频繁", "限流", "太快", "先下架一个")
    ):
        return {
            "ok": False,
            "status": "limit_reached",
            "http_status": int(http_status or 0),
            "team_id": "",
            "message": msg or "已达到佩奇同时在架或频率上限",
        }

    if int(http_status or 0) == 401 or any(k in msg for k in ("微信授权", "请先登录", "登录", "会话")):
        return {
            "ok": False,
            "status": "auth_required",
            "http_status": int(http_status or 0),
            "team_id": "",
            "message": msg or "佩奇页面要求完成登录授权",
        }

    if int(http_status or 0) == 403 or any(k in msg for k in ("封禁", "封号", "拉黑", "禁用", "信用", "举报")):
        return {
            "ok": False,
            "status": "restricted",
            "http_status": int(http_status or 0),
            "team_id": "",
            "message": msg or "佩奇账号受限，暂停发布",
        }

    if any(k in msg for k in ("口令还不完整", "无效口令", "无效链接", "商品不对", "未识别到")):
        return {
            "ok": False,
            "status": "invalid_command",
            "http_status": int(http_status or 0),
            "team_id": "",
            "message": msg or "拼团口令不完整或无效",
        }

    return {
        "ok": False,
        "status": "failed",
        "http_status": int(http_status or 0),
        "team_id": "",
        "message": msg or f"发布失败 (HTTP {http_status})",
    }


@contextmanager
def acquire_peiqi_lock(runtime_dir: Path | str) -> Generator[bool, None, None]:
    """佩奇发布单实例非阻塞文件锁，防止并发轮次同时写状态文件。"""
    root = Path(runtime_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / "publisher.lock"
    lock_file = None
    locked = False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        lock_file = os.fdopen(fd, "r+b")
        if os.fstat(lock_file.fileno()).st_size == 0:
            lock_file.write(b"0")
            lock_file.flush()
        try:
            lock_file.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            locked = False
        yield locked
    finally:
        if locked and lock_file is not None:
            try:
                lock_file.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        if lock_file is not None:
            try:
                lock_file.close()
            except Exception:
                pass


def _load_batch_state(state_file: Path, now_ts: float) -> Dict[str, Dict[str, Any]]:
    if not state_file.is_file():
        return {}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        return {}
    items = raw.get("items") if isinstance(raw, dict) and isinstance(raw.get("items"), dict) else {}
    cutoff = now_ts - _STATE_RETENTION_SECONDS
    cleaned: Dict[str, Dict[str, Any]] = {}
    for gid, entry in items.items():
        if not isinstance(entry, dict):
            continue
        if float(entry.get("at") or now_ts) < cutoff:
            continue
        cleaned[str(gid)] = dict(entry)
    return cleaned


def _save_batch_state(state_file: Path, items: Dict[str, Dict[str, Any]], now_ts: float) -> None:
    _atomic_write_json(state_file, {"updated_at": int(now_ts), "count": len(items), "items": items})


def _load_local_record(records_dir: Path, gid: str) -> Dict[str, Any]:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(gid or "").strip())
    if not clean:
        return {}
    path = records_dir / f"{clean}.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def fetch_online_local_groups(
    api_base: str,
    sess: requests.Session,
    *,
    timeout: int = 15,
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """从云端 `/api/group_help/list` 拉取仍在拼的本平台用户团。"""
    now = float(now_ts if now_ts is not None else time.time())
    base = api_base.rstrip("/")
    page_size = 50
    offset = 0
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()

    for _ in range(10):
        resp = sess.get(
            f"{base}/api/group_help/list",
            params={"filter_mode": "active", "offset": offset, "limit": page_size},
            headers={"User-Agent": _UA},
            timeout=timeout,
        )
        resp.raise_for_status()
        body = resp.json() if isinstance(resp.json(), dict) else {}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        items = data.get("items") or []
        total = int(data.get("total") or 0)
        if not isinstance(items, list) or not items:
            break

        for item in items:
            if not isinstance(item, dict):
                continue
            gid = str(item.get("group_order_id") or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            src = str(item.get("source") or "").strip()
            is_local = item.get("is_local_user") is True or (item.get("is_local_user") is None and src in _LOCAL_SOURCES)
            if not is_local:
                continue
            if str(item.get("group_status") or "") != "active" or bool(item.get("user_takedown")):
                continue
            if int(item.get("remain_people") or 0) < 1:
                continue
            rem_sec = item.get("remaining_seconds")
            if rem_sec is not None and float(rem_sec) <= 120:
                continue
            exp_at = float(item.get("expires_at") or 0)
            if exp_at > 0 and (exp_at - now) <= 120:
                continue
            out.append(item)

        offset += len(items)
        last_item = items[-1]
        if isinstance(last_item, dict):
            last_src = str(last_item.get("source") or "").strip()
            if not (last_item.get("is_local_user") is True or (last_item.get("is_local_user") is None and last_src in _LOCAL_SOURCES)):
                break
        if total <= 0 or offset >= total:
            break
    return out


class PeiqiBrowserPublisher:
    """使用临时内存无头浏览器在佩奇新大厅直发口令（零磁盘浏览器目录堆积，仅保存轻量单会话文件）。"""

    def __init__(
        self,
        *,
        page_url: str = DEFAULT_PAGE_URL,
        storage_state_file: Optional[Path | str] = None,
        headless: bool = True,
        channel: str = DEFAULT_CHANNEL,
        timeout_ms: int = 20_000,
    ) -> None:
        self.page_url = str(page_url or DEFAULT_PAGE_URL).strip()
        self.storage_state_file = Path(storage_state_file).expanduser().resolve() if storage_state_file else None
        self.headless = bool(headless)
        self.channel = str(channel or DEFAULT_CHANNEL).strip()
        self.timeout_ms = max(5_000, int(timeout_ms))
        self._pw_cm: Any = None
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._ready = False

    def __enter__(self) -> "PeiqiBrowserPublisher":
        from playwright.sync_api import sync_playwright

        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.__enter__()
        launch_kwargs: Dict[str, Any] = {
            "headless": self.headless,
            "args": ["--no-proxy-server", "--disable-blink-features=AutomationControlled"],
        }
        if self.channel and self.channel.lower() != "chromium":
            launch_kwargs["channel"] = self.channel
        try:
            self._browser = self._pw.chromium.launch(**launch_kwargs)
        except Exception:
            if "channel" in launch_kwargs:
                launch_kwargs.pop("channel")
                self._browser = self._pw.chromium.launch(**launch_kwargs)
            else:
                raise

        ctx_kwargs: Dict[str, Any] = {"viewport": {"width": 430, "height": 844}, "user_agent": _UA}
        if self.storage_state_file and self.storage_state_file.is_file():
            try:
                json.loads(self.storage_state_file.read_text(encoding="utf-8"))
                ctx_kwargs["storage_state"] = str(self.storage_state_file)
            except Exception:
                pass
        self._context = self._browser.new_context(**ctx_kwargs)
        self._context.set_default_timeout(self.timeout_ms)
        self._page = self._context.new_page()
        return self

    def __exit__(self, *_exc: Any) -> None:
        try:
            if self._context is not None and self.storage_state_file is not None and self._ready:
                self.storage_state_file.parent.mkdir(parents=True, exist_ok=True)
                state_obj = self._context.storage_state()
                _atomic_write_json(self.storage_state_file, state_obj)
        except Exception:
            pass
        for obj in (self._context, self._browser):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        if self._pw_cm is not None:
            try:
                self._pw_cm.__exit__(None, None, None)
            except Exception:
                pass
        self._page = None
        self._context = None
        self._browser = None
        self._pw = None
        self._pw_cm = None

    def _ensure_page_ready(self) -> Optional[Dict[str, Any]]:
        assert self._page is not None
        if not self._ready:
            self._page.goto(self.page_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            self._page.locator('[data-action="pdd-open-publish"]').wait_for(state="visible", timeout=self.timeout_ms)
            self._ready = True
        else:
            # 清理上一条可能残留的弹窗
            for sel in (
                '[data-action="pdd-close-similar"]',
                '[data-action="pdd-close-publish"]',
                ".gb-dialog-confirm",
                ".gb-modal-x",
            ):
                loc = self._page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    try:
                        loc.first.click(timeout=2_000)
                    except Exception:
                        pass

        auth_loc = self._page.locator('[data-action="pdd-web-auth"]')
        if auth_loc.count() > 0 and auth_loc.first.is_visible():
            return classify_publish_result(401, None, "佩奇页面要求完成微信授权后才能发布")
        return None

    def publish_text(self, share_text: str) -> Dict[str, Any]:
        """在佩奇新大厅原样粘贴完整口令文案并提交，返回精确的发布状态结果。"""
        parsed = parse_peiqi_command_text(share_text)
        if not parsed["complete"]:
            return {
                "ok": False,
                "status": "invalid_command",
                "http_status": 0,
                "team_id": "",
                "message": f"分享文案不完整: {parsed['error']}",
            }

        assert self._page is not None
        page = self._page
        try:
            auth_err = self._ensure_page_ready()
            if auth_err is not None:
                return auth_err

            captured: List[Tuple[int, Dict[str, Any]]] = []

            def _on_response(resp: Any) -> None:
                try:
                    url = str(resp.url or "")
                    req_method = str(getattr(resp.request, "method", "") or "").upper()
                    if req_method == "POST" and "/api/mobile/teams/create" in url:
                        try:
                            data = resp.json()
                        except Exception:
                            data = {}
                        captured.append((int(resp.status), data if isinstance(data, dict) else {}))
                except Exception:
                    pass

            page.on("response", _on_response)
            try:
                open_btn = page.locator('[data-action="pdd-open-publish"]')
                code_input = page.locator("#pddCodeInput")
                entry_popup = page.locator("#entryPopupModal")
                open_btn.click()

                # 佩奇每日首次点击会被站点公告弹窗 (#entryPopupModal) 截获，等倒计时结束关闭后再点发布
                open_deadline = time.monotonic() + 3.0
                while time.monotonic() < open_deadline:
                    if code_input.count() > 0 and code_input.first.is_visible():
                        break
                    if entry_popup.count() > 0 and entry_popup.first.is_visible():
                        close_btn = page.locator("#entryPopupModal .entry-popup-x:not(.is-locked)")
                        close_btn.wait_for(state="visible", timeout=8_000)
                        close_btn.click()
                        open_btn.click()
                        break
                    page.wait_for_timeout(120)

                code_input.wait_for(state="visible", timeout=8_000)
                code_input.fill(parsed["text"])

                # 等待表单自动识别口令完成（260ms 防抖后渲染状态条）
                status_ok = page.locator("#pddCommandStatus .gb-command-state-ok")
                status_bad = page.locator("#pddCommandStatus .gb-command-state-bad")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if status_ok.count() > 0 and status_ok.first.is_visible():
                        break
                    if status_bad.count() > 0 and status_bad.first.is_visible():
                        hint = status_bad.first.inner_text().strip()
                        return classify_publish_result(400, None, hint or "口令还不完整")
                    page.wait_for_timeout(120)

                # 等待自动相似团检测（最多 1.5s）：若自动弹出相似框则直接点“不了，直接发布”
                ignore_btn = page.locator('[data-action="pdd-ignore-similar"]')
                sim_deadline = time.monotonic() + 1.5
                similar_popped = False
                while time.monotonic() < sim_deadline:
                    if ignore_btn.count() > 0 and ignore_btn.first.is_visible():
                        similar_popped = True
                        break
                    page.wait_for_timeout(120)

                if similar_popped:
                    ignore_btn.first.click()
                else:
                    pub_btn = page.locator('[data-action="pdd-publish"]')
                    pub_btn.wait_for(state="visible", timeout=5_000)
                    if pub_btn.is_disabled():
                        return classify_publish_result(400, None, "口令还不完整，确认发布按钮不可用")
                    pub_btn.click()

                # 等待真实创建请求返回；若点“确认发布”后才弹出相似框，再补点“不了，直接发布”
                wait_end = time.monotonic() + (self.timeout_ms / 1000.0)
                clicked_second_ignore = False
                while time.monotonic() < wait_end and not captured:
                    if not clicked_second_ignore and ignore_btn.count() > 0 and ignore_btn.first.is_visible():
                        ignore_btn.first.click()
                        clicked_second_ignore = True
                    page.wait_for_timeout(150)

                if captured:
                    status_code, payload = captured[-1]
                    return classify_publish_result(status_code, payload)

                # 未截获创建响应时，兜底读取界面弹窗或授权提示
                if page.locator('[data-action="pdd-web-auth"]').count() > 0:
                    return classify_publish_result(401, None, "佩奇页面要求完成微信授权")
                return {
                    "ok": False,
                    "status": "failed",
                    "http_status": 0,
                    "team_id": "",
                    "message": "提交超时，未收到佩奇服务端发布响应",
                }
            finally:
                try:
                    page.remove_listener("response", _on_response)
                except Exception:
                    pass
                for sel in (".gb-dialog-confirm", '[data-action="pdd-close-similar"]', '[data-action="pdd-close-publish"]'):
                    loc = page.locator(sel)
                    if loc.count() > 0 and loc.first.is_visible():
                        try:
                            loc.first.click(timeout=1_500)
                        except Exception:
                            pass
        except Exception as exc:
            return {
                "ok": False,
                "status": "failed",
                "http_status": 0,
                "team_id": "",
                "message": f"浏览器发布异常: {exc}",
            }


def publish_single_to_peiqi(
    share_text: str,
    *,
    page_url: str = DEFAULT_PAGE_URL,
    runtime_dir: Path | str = DEFAULT_RUNTIME_DIR,
    headless: bool = True,
    channel: str = DEFAULT_CHANNEL,
) -> Dict[str, Any]:
    """单条直发入口：用临时无头浏览器向佩奇新大厅发送一条完整口令文案。"""
    rt_root = Path(runtime_dir).expanduser().resolve()
    with PeiqiBrowserPublisher(
        page_url=page_url,
        storage_state_file=rt_root / "storage_state.json",
        headless=headless,
        channel=channel,
    ) as pub:
        return pub.publish_text(share_text)


def run_batch_publish(
    *,
    api_base: str = DEFAULT_API_BASE,
    pdd_data_dir: Path | str = DEFAULT_PDD_DATA_DIR,
    runtime_dir: Path | str = DEFAULT_RUNTIME_DIR,
    page_url: str = DEFAULT_PAGE_URL,
    dry_run: bool = False,
    limit: int = 10,
    headless: bool = True,
    channel: str = DEFAULT_CHANNEL,
    session: Optional[requests.Session] = None,
    publish_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """批量单向发布在线本平台团到佩奇新大厅，记录明确状态并回传上游。"""
    now = float(now_ts if now_ts is not None else time.time())
    records_dir = Path(pdd_data_dir).expanduser().resolve() / "records"
    rt_root = Path(runtime_dir).expanduser().resolve()
    state_file = rt_root / "state.json"

    own_sess = session is None
    sess = session or requests.Session()
    if own_sess:
        sess.trust_env = False

    summary: Dict[str, Any] = {
        "ok": True,
        "exit_code": 0,
        "online_local": 0,
        "skipped_done": 0,
        "skipped_unready": 0,
        "actionable": 0,
        "published": 0,
        "duplicate": 0,
        "failed": 0,
        "stopped_reason": "",
        "items": [],
    }
    try:
        try:
            online_items = fetch_online_local_groups(api_base, sess, now_ts=now)
        except Exception as exc:
            summary["ok"] = False
            summary["exit_code"] = 1
            summary["stopped_reason"] = f"拉取云端列表失败: {exc}"
            return summary

        summary["online_local"] = len(online_items)
        state = _load_batch_state(state_file, now)
        ready_jobs: List[Dict[str, str]] = []

        for item in online_items:
            gid = str(item["group_order_id"]).strip()
            prev = state.get(gid)
            if prev and prev.get("status") in _TERMINAL_STATE_STATUSES:
                summary["skipped_done"] += 1
                continue

            rec = _load_local_record(records_dir, gid)
            if rec and rec.get("ok") is True and str(rec.get("status") or "") in ("full", "expired"):
                summary["skipped_unready"] += 1
                continue

            share_text = extract_publishable_share_text(item, rec)
            if not share_text:
                summary["skipped_unready"] += 1
                continue

            goods_name = str(item.get("goods_name") or rec.get("goods_name") or "").strip()
            ready_jobs.append({"gid": gid, "goods_name": goods_name, "share_text": share_text})

        ready_jobs = ready_jobs[: max(1, int(limit))]
        summary["actionable"] = len(ready_jobs)
        if dry_run or not ready_jobs:
            if dry_run:
                summary["items"] = [
                    {"gid": j["gid"], "goods_name": j["goods_name"], "share_text": j["share_text"]}
                    for j in ready_jobs
                ]
            return summary

        state_dirty = False

        def _execute_jobs(sender: Callable[[str], Dict[str, Any]]) -> None:
            nonlocal state_dirty
            for job in ready_jobs:
                res = sender(job["share_text"])
                st = str(res.get("status") or "failed")
                msg = str(res.get("message") or "")
                tid = str(res.get("team_id") or "")
                summary["items"].append({"gid": job["gid"], "status": st, "team_id": tid, "message": msg})

                if res.get("ok") is True or st in _TERMINAL_STATE_STATUSES:
                    state[job["gid"]] = {
                        "status": "published" if res.get("ok") is True else st,
                        "team_id": tid,
                        "goods_name": job["goods_name"][:40],
                        "message": msg[:80],
                        "at": int(now),
                    }
                    state_dirty = True
                    if res.get("ok") is True:
                        summary["published"] += 1
                    elif st == "duplicate":
                        summary["duplicate"] += 1
                    else:
                        summary["failed"] += 1
                    continue

                if st == "limit_reached":
                    summary["stopped_reason"] = msg or "已达到佩奇同时在架上限"
                    summary["exit_code"] = 3
                    break
                if st in ("auth_required", "restricted"):
                    summary["ok"] = False
                    summary["stopped_reason"] = msg or "佩奇账号需要授权或受限"
                    summary["exit_code"] = 1
                    break
                summary["failed"] += 1

        if publish_fn is not None:
            _execute_jobs(publish_fn)
        else:
            with PeiqiBrowserPublisher(
                page_url=page_url,
                storage_state_file=rt_root / "storage_state.json",
                headless=headless,
                channel=channel,
            ) as browser_pub:
                _execute_jobs(browser_pub.publish_text)

        if state_dirty:
            _save_batch_state(state_file, state, now)
        return summary
    finally:
        if own_sess:
            try:
                sess.close()
            except Exception:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="向佩奇拼团新大厅单向发布拼多多完整口令")
    parser.add_argument("--text", default="", help="单条直发模式：拼多多完整分享文案")
    parser.add_argument("--page-url", default=DEFAULT_PAGE_URL, help="佩奇新大厅页面地址")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="批量模式：云端商城服务地址")
    parser.add_argument("--data-dir", default=str(DEFAULT_PDD_DATA_DIR), help="批量模式：本地巡检记录目录")
    parser.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help="佩奇发布运行态目录")
    parser.add_argument("--limit", type=int, default=10, help="批量模式：单轮最多发布条数")
    parser.add_argument("--channel", default=DEFAULT_CHANNEL, help="浏览器渠道（默认 chrome，可填 chromium）")
    parser.add_argument("--headed", action="store_true", help="有头调试模式（默认无头静默）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览可发清单，不启动浏览器")
    parser.add_argument("--status", action="store_true", help="查看本地已发记录并退出")
    args = parser.parse_args(argv)

    rt_root = Path(args.runtime_dir).expanduser().resolve()
    if args.text:
        res = publish_single_to_peiqi(
            args.text,
            page_url=args.page_url,
            runtime_dir=rt_root,
            headless=not bool(args.headed),
            channel=args.channel,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else (3 if res.get("status") == "limit_reached" else 1)

    if args.status:
        st_items = _load_batch_state(rt_root / "state.json", time.time())
        print(json.dumps({"count": len(st_items), "items": st_items}, ensure_ascii=False, indent=2))
        return 0

    with acquire_peiqi_lock(rt_root) as locked:
        if not locked:
            print(f"[{time.strftime('%H:%M:%S')}] [佩奇自动发布] 已有另一个佩奇发布进程正在运行，跳过本轮。")
            return 4

        summary = run_batch_publish(
            api_base=args.api_base,
            pdd_data_dir=args.data_dir,
            runtime_dir=rt_root,
            page_url=args.page_url,
            dry_run=bool(args.dry_run),
            limit=args.limit,
            headless=not bool(args.headed),
            channel=args.channel,
        )

    tag = "[佩奇演练 dry-run]" if args.dry_run else "[佩奇自动发布]"
    stop_note = f" | 提前终止={summary['stopped_reason']}" if summary.get("stopped_reason") else ""
    print(
        f"[{time.strftime('%H:%M:%S')}] {tag} 在线本平台团 {summary['online_local']} | "
        f"已发跳过 {summary['skipped_done']} | 缺完整口令跳过 {summary['skipped_unready']} | "
        f"本次可发 {summary['actionable']} | 成功 {summary['published']} | 重复 {summary['duplicate']} | "
        f"失败 {summary['failed']}{stop_note}"
    )
    return int(summary.get("exit_code") or 0)


if __name__ == "__main__":
    raise SystemExit(main())
