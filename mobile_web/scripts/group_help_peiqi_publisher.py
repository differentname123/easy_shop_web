#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
佩奇拼团 (`https://zz.peiqixianbao.cn`) 免浏览器 HTTP 发布插件。
- 单条直发模式：指定 `--image` 和 `--link` 立即直发一条，返回清晰成功/失败 JSON；
- 独立批量同步模式（默认，供调度器无焦点并行调用）：从云端 `/api/group_help/list` 拉取在架本平台团，
  读取本地 `records/*.json` 中的官方商品主图 (`hd_thumb_url`) 或云端原版海报与拼团直跳链接，
  直接补发并记录已发状态（不碰桌面焦点与剪贴板，不依赖本地合成海报）。

用法:
    python mobile_web/scripts/group_help_peiqi_publisher.py                      # 批量拉取+补发在线本平台团
    python mobile_web/scripts/group_help_peiqi_publisher.py --dry-run            # 仅预览可发清单，不实际发帖
    python mobile_web/scripts/group_help_peiqi_publisher.py --status             # 查看本地已发记录
    python mobile_web/scripts/group_help_peiqi_publisher.py --image a.png --link "https://..."
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple
import urllib.parse

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from PIL import Image
import requests

_MOBILE_WEB_DIR = Path(__file__).resolve().parents[1]
DEFAULT_BASE_URL = "https://zz.peiqixianbao.cn"
DEFAULT_API_BASE = "https://www.shop.easyeverything.cn"
DEFAULT_PDD_DATA_DIR = _MOBILE_WEB_DIR / "runtime" / "group_help_pdd"
DEFAULT_RUNTIME_DIR = _MOBILE_WEB_DIR / "runtime" / "group_help_peiqi"
DEFAULT_SESSION_FILE = DEFAULT_RUNTIME_DIR / "session.json"
DEFAULT_SESSIONS_FILE = DEFAULT_RUNTIME_DIR / "sessions.json"
DEFAULT_ACCOUNT_POOL_SIZE = 5
MAX_ACCOUNT_POOL_SIZE = 10
_ACCOUNT_ACTIVE_LIMIT = 5
_STALE_CHECK_WINDOW_SECONDS = 36 * 3600
VALID_GROUP_SIZES = (2, 3, 4, 5, 6, 8, 10)
VALID_CATEGORIES = ("milk", "paper", "snack", "fresh")
_CATEGORY_LABEL_MAP = {"牛奶乳品": "milk", "纸品洗护": "paper", "零食饮料": "snack", "生鲜果蔬": "fresh"}
_LOCAL_SOURCES = {"user_text", "user_upload", ""}
_TERMINAL_STATE_STATUSES = {"published", "duplicate", "invalid_link"}
_STATE_RETENTION_SECONDS = 7 * 86400
_GROUP_ID_RE = re.compile(r"^\d{15,24}$")
_SHORT_PDD_URL_RE = re.compile(r"https://(?:file-link|p)\.pinduoduo\.com/[A-Za-z0-9_-]{6,32}(?=$|[\s'\"<>）】])", flags=re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s'\"<>]+", flags=re.IGNORECASE)
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36"


def validate_pdd_link(code_or_url: str) -> bool:
    text = str(code_or_url or "").strip()
    if not text:
        return False
    if text.startswith(("#小程序://拼多多/", "mp://")):
        return True
    urls = _URL_RE.findall(text)
    if not urls:
        return False
    for raw in urls:
        try:
            host = (urllib.parse.urlsplit(raw).hostname or "").lower()
        except ValueError:
            return False
        if not host or not any(host == d or host.endswith(f".{d}") for d in ("yangkeduo.com", "pinduoduo.com")):
            return False
    return True


def extract_group_order_id(text: str) -> str:
    for raw in _URL_RE.findall(str(text or "")):
        try:
            gid = (urllib.parse.parse_qs(urllib.parse.urlsplit(raw).query).get("group_order_id") or [""])[0].strip()
            if _GROUP_ID_RE.fullmatch(gid):
                return gid
        except ValueError:
            pass
    return ""


def compress_image_to_data_url(image_source: Path | str | bytes, *, max_side: int = 1200, max_bytes: int = 420_000) -> str:
    if isinstance(image_source, (bytes, bytearray)):
        raw = bytes(image_source)
        if not raw:
            raise ValueError("图片内容为空")
        ctx = Image.open(io.BytesIO(raw))
    else:
        path = Path(image_source).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"海报文件不存在: {path}")
        ctx = Image.open(path)

    with ctx as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        if max(w, h) > max_side:
            scale = max_side / float(max(w, h))
            rgb = rgb.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
        for quality, subsampling in ((85, 0), (72, 2), (55, 2)):
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True, subsampling=subsampling)
            data = buf.getvalue()
            if len(data) <= max_bytes or quality == 55:
                return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
    raise RuntimeError("图片编码失败")


def _classify_api_error(http_status: int, payload: Dict[str, Any], message: str) -> str:
    msg = str(message or "")
    code = str(payload.get("code") or "").upper()
    if payload.get("duplicate") is True or code == "DUPLICATE" or "重复" in msg:
        return "duplicate"
    if http_status == 403 or any(k in msg for k in ("封禁", "封号", "拉黑", "禁用", "信用", "举报")):
        return "banned_or_restricted"
    if http_status == 429 or any(k in msg for k in ("上限", "最多", "每日", "频繁", "限流", "太快")):
        return "limit_reached"
    if any(k in msg for k in ("商品不对", "链接", "二维码", "无效")):
        return "invalid_link"
    if http_status == 401 or "登录" in msg or "会话" in msg:
        return "auth_error"
    return "api_error"


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


@contextmanager
def acquire_peiqi_lock(runtime_dir: Path | str) -> Generator[bool, None, None]:
    """佩奇发布单实例非阻塞文件锁，防止并发轮次或手动初始化同时写状态文件。"""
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


def _load_session_pool_file(
    sessions_file: Path,
    legacy_session_file: Optional[Path] = None,
) -> Tuple[List[Dict[str, str]], int]:
    accounts: List[Dict[str, str]] = []
    seen_tokens: set[str] = set()
    next_index = 0

    if sessions_file.is_file():
        try:
            raw = json.loads(sessions_file.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        if isinstance(raw, dict):
            try:
                next_index = max(0, int(raw.get("next_index") or 0))
            except (TypeError, ValueError):
                next_index = 0
            raw_accounts = raw.get("accounts")
            if isinstance(raw_accounts, list):
                for entry in raw_accounts:
                    if not isinstance(entry, dict):
                        continue
                    tok = str(entry.get("token") or "").strip()
                    if not tok or tok in seen_tokens:
                        continue
                    seen_tokens.add(tok)
                    accounts.append({"token": tok, "userNo": str(entry.get("userNo") or "").strip()})

    if not accounts and legacy_session_file and legacy_session_file.is_file():
        try:
            old = json.loads(legacy_session_file.read_text(encoding="utf-8"))
        except Exception:
            old = {}
        if isinstance(old, dict):
            tok = str(old.get("token") or "").strip()
            if tok:
                accounts.append({"token": tok, "userNo": str(old.get("userNo") or "").strip()})

    if accounts:
        next_index %= len(accounts)
    else:
        next_index = 0
    return accounts, next_index


def _save_session_pool_file(
    sessions_file: Path,
    accounts: List[Dict[str, str]],
    next_index: int,
    now_ts: Optional[float] = None,
) -> None:
    norm_idx = (int(next_index) % len(accounts)) if accounts else 0
    _atomic_write_json(
        sessions_file,
        {
            "updated_at": int(now_ts if now_ts is not None else time.time()),
            "next_index": norm_idx,
            "accounts": accounts,
        },
    )


def ensure_session_pool(
    sess: requests.Session,
    base_url: str,
    sessions_file: Path,
    *,
    pool_size: int = DEFAULT_ACCOUNT_POOL_SIZE,
    legacy_session_file: Optional[Path] = None,
    timeout: int = 15,
) -> Tuple[List[Dict[str, str]], int]:
    """加载或补齐固定规模的佩奇持久化多账号会话池，并自动迁移旧 session.json。"""
    target = max(1, min(int(pool_size), MAX_ACCOUNT_POOL_SIZE))
    base = base_url.rstrip("/")
    accounts, next_index = _load_session_pool_file(sessions_file, legacy_session_file=legacy_session_file)
    dirty = (not sessions_file.is_file()) and bool(accounts)
    seen_tokens = {a["token"] for a in accounts}

    for acc in accounts:
        if acc.get("userNo"):
            continue
        try:
            resp = sess.post(
                f"{base}/api/web/session",
                json={"token": acc["token"]},
                headers={"User-Agent": _UA},
                timeout=timeout,
            )
            resp.raise_for_status()
            body = _safe_json(resp)
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            user_no = str(data.get("userNo") or "").strip()
            if user_no:
                acc["userNo"] = user_no
                dirty = True
        except Exception:
            pass

    while len(accounts) < target:
        cookies = getattr(sess, "cookies", None)
        if cookies is not None and callable(getattr(cookies, "clear", None)):
            cookies.clear()
        try:
            resp = sess.post(
                f"{base}/api/web/session",
                json={"token": ""},
                headers={"User-Agent": _UA},
                timeout=timeout,
            )
            resp.raise_for_status()
            body = _safe_json(resp)
        except Exception:
            break
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        new_token = str(data.get("token") or "").strip()
        new_user_no = str(data.get("userNo") or "").strip()
        if not new_token or new_token in seen_tokens:
            break
        seen_tokens.add(new_token)
        accounts.append({"token": new_token, "userNo": new_user_no})
        dirty = True

    if dirty and accounts:
        _save_session_pool_file(sessions_file, accounts, next_index)

    norm_idx = (next_index % len(accounts)) if accounts else 0
    return accounts, norm_idx


def fetch_account_open_teams(
    sess: requests.Session,
    base_url: str,
    token: str,
    user_no: str,
    *,
    timeout: int = 15,
) -> Optional[List[Dict[str, Any]]]:
    """查询指定佩奇账号当前在架（status=open）的自建拼团列表；异常时返回 None。"""
    if not token:
        return None
    base = base_url.rstrip("/")
    headers = {"User-Agent": _UA, "x-web-token": token}
    try:
        resp = sess.get(
            f"{base}/api/mobile/mine",
            params={"kind": "pdd", "userId": user_no},
            headers=headers,
            timeout=timeout,
        )
        if not getattr(resp, "ok", False):
            return None
        body = _safe_json(resp)
        if body.get("success") is False or body.get("ok") is False:
            return None
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        published = data.get("published") if isinstance(data, dict) else None
        if not isinstance(published, list):
            return []
        return [
            item
            for item in published
            if isinstance(item, dict) and str(item.get("status") or "").strip().lower() == "open"
        ]
    except Exception:
        return None


def takedown_peiqi_team(
    sess: requests.Session,
    base_url: str,
    token: str,
    user_no: str,
    team_id: str,
    *,
    timeout: int = 15,
) -> bool:
    """调用佩奇官方下架接口下架指定队伍；已下架或已结束也视为幂等成功。"""
    if not token or not team_id:
        return False
    base = base_url.rstrip("/")
    headers = {"User-Agent": _UA, "x-web-token": token}
    try:
        resp = sess.post(
            f"{base}/api/mobile/teams/take-down",
            json={"teamId": team_id, "userId": user_no},
            headers=headers,
            timeout=timeout,
        )
        body = _safe_json(resp)
        if getattr(resp, "ok", False) and body.get("success") is not False and body.get("ok") is not False:
            return True
        msg = str(body.get("message") or body.get("error") or "")
        return bool(re.search(r"已(?:经)?下架|不存在或已结束", msg))
    except Exception:
        return False


def _reclaim_account_stale_teams(
    sess: requests.Session,
    base_url: str,
    acc: Dict[str, str],
    state: Dict[str, Dict[str, Any]],
    team_id_to_gid: Dict[str, str],
    online_gids: set[str],
    now_ts: float,
    *,
    slot_index: int = 0,
    timeout: int = 15,
) -> Tuple[Optional[int], int, bool]:
    """Fail-Closed 清理账号名下已满员/已下架的旧团（仅下架 state.json 明确记录且已离线的团）。"""
    token = str(acc.get("token") or "").strip()
    user_no = str(acc.get("userNo") or "").strip()
    open_teams = fetch_account_open_teams(sess, base_url, token, user_no, timeout=timeout)
    if open_teams is None:
        return None, 0, False

    open_count = len(open_teams)
    open_ids = {str(t.get("id") or "").strip() for t in open_teams if isinstance(t, dict) and t.get("id")}
    taken_down_count = 0
    state_dirty = False

    for team in open_teams:
        tid = str(team.get("id") or "").strip()
        if not tid or tid not in team_id_to_gid:
            continue
        gid = team_id_to_gid[tid]
        if gid in online_gids:
            continue
        if takedown_peiqi_team(sess, base_url, token, user_no, tid, timeout=timeout):
            state[gid]["taken_down"] = True
            state[gid]["taken_down_at"] = int(now_ts)
            open_count = max(0, open_count - 1)
            taken_down_count += 1
            state_dirty = True

    for gid, entry in state.items():
        if str(entry.get("status") or "") != "published" or entry.get("taken_down"):
            continue
        if gid in online_gids:
            continue
        tid = str(entry.get("team_id") or "").strip()
        if not tid or tid in open_ids:
            continue
        entry_user = str(entry.get("user_no") or "").strip()
        if entry_user == user_no or (slot_index == 0 and not entry_user):
            entry["taken_down"] = True
            entry["taken_down_at"] = int(now_ts)
            state_dirty = True

    return open_count, taken_down_count, state_dirty


def _load_or_init_session(
    sess: requests.Session,
    base_url: str,
    session_file: Optional[Path | str],
    timeout: int,
) -> Tuple[str, str]:
    cached_token = ""
    s_path = Path(session_file).expanduser().resolve() if session_file else None
    if s_path and s_path.is_file():
        try:
            old = json.loads(s_path.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                cached_token = str(old.get("token") or "").strip()
        except Exception:
            cached_token = ""

    resp = sess.post(
        f"{base_url.rstrip('/')}/api/web/session",
        json={"token": cached_token},
        headers={"User-Agent": _UA},
        timeout=timeout,
    )
    resp.raise_for_status()
    body = resp.json() if isinstance(resp.json(), dict) else {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    token = str(data.get("token") or cached_token).strip()
    user_no = str(data.get("userNo") or "").strip()
    if s_path and token:
        _atomic_write_json(s_path, {"token": token, "userNo": user_no})
    return token, user_no


def _safe_json(resp: requests.Response) -> Dict[str, Any]:
    try:
        obj = resp.json()
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def publish_to_peiqi(
    image_path: Path | str | bytes,
    join_url: str,
    *,
    product_name: str = "",
    price: Optional[float] = None,
    group_size: Optional[int] = None,
    member_count: Optional[int] = None,
    category: str = "",
    base_url: str = DEFAULT_BASE_URL,
    session_file: Optional[Path | str] = DEFAULT_SESSION_FILE,
    token: str = "",
    user_no: str = "",
    timeout: int = 15,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """向佩奇拼团 (`zz.peiqixianbao.cn`) 发送单条海报拼团并返回清晰分类状态。"""
    clean_link = str(join_url or "").strip()
    if not validate_pdd_link(clean_link):
        return {"ok": False, "status": "invalid_link", "http_status": 0, "error_code": "", "message": "链接必须是拼多多官方链接或小程序路径"}
    try:
        data_url = compress_image_to_data_url(image_path)
    except Exception as exc:
        return {"ok": False, "status": "invalid_image", "http_status": 0, "error_code": "", "message": str(exc)}

    own_sess = session is None
    sess = session or requests.Session()
    if own_sess:
        sess.trust_env = False
    base = base_url.rstrip("/")

    try:
        explicit_token = str(token or "").strip()
        if explicit_token:
            eff_token = explicit_token
            eff_user_no = str(user_no or "").strip()
        else:
            try:
                eff_token, eff_user_no = _load_or_init_session(sess, base, session_file, timeout)
            except requests.RequestException as exc:
                return {"ok": False, "status": "network_error", "http_status": 0, "error_code": "", "message": f"初始化会话网络异常: {exc}"}
            except Exception as exc:
                return {"ok": False, "status": "session_error", "http_status": 0, "error_code": "", "message": f"初始化会话失败: {exc}"}

        headers = {"User-Agent": _UA}
        if eff_token:
            headers["x-web-token"] = eff_token

        up_resp = sess.post(f"{base}/api/mobile/upload", json={"data": data_url}, headers=headers, timeout=timeout)
        up_json = _safe_json(up_resp)
        up_data = up_json.get("data") if isinstance(up_json.get("data"), dict) else {}
        image_url = str(up_data.get("url") or "").strip()
        image_key = str(up_data.get("key") or "").strip()
        if not up_resp.ok or up_json.get("success") is False or up_json.get("ok") is False or not image_url:
            return {
                "ok": False,
                "status": "upload_failed",
                "http_status": up_resp.status_code,
                "error_code": str(up_json.get("code") or ""),
                "message": str(up_json.get("message") or up_json.get("error") or f"图片上传失败 HTTP {up_resp.status_code}"),
                "user_no": eff_user_no,
                "raw": up_json,
            }

        ocr_fields: Dict[str, Any] = {}
        if not product_name or price is None or group_size is None or not category:
            try:
                ocr_resp = sess.post(f"{base}/api/group-buy/ocr", json={"dataUrl": data_url}, headers=headers, timeout=timeout)
                ocr_json = _safe_json(ocr_resp)
                raw_fields = ((ocr_json.get("data") or {}).get("fields")) if isinstance(ocr_json.get("data"), dict) else {}
                if isinstance(raw_fields, dict):
                    ocr_fields = raw_fields
            except Exception:
                pass

        eff_name = str(product_name or ocr_fields.get("productName") or "").strip()[:80]
        raw_price = price if price is not None else ocr_fields.get("price")
        try:
            eff_price = round(float(str(raw_price or 0).strip().lstrip("¥￥")), 2)
        except (TypeError, ValueError):
            eff_price = 0.0

        raw_size = group_size if group_size is not None else ocr_fields.get("groupSize")
        try:
            cand_size = int(raw_size) if raw_size is not None else 3
        except (TypeError, ValueError):
            cand_size = 3
        eff_size = cand_size if cand_size in VALID_GROUP_SIZES else min(VALID_GROUP_SIZES, key=lambda s: abs(s - cand_size))

        raw_mc = member_count if member_count is not None else ocr_fields.get("memberCount")
        if raw_mc is None and ocr_fields.get("missingCount") is not None:
            try:
                raw_mc = eff_size - int(ocr_fields["missingCount"])
            except (TypeError, ValueError):
                raw_mc = None
        try:
            eff_mc = max(1, min(eff_size - 1, int(raw_mc if raw_mc is not None else 1)))
        except (TypeError, ValueError):
            eff_mc = 1

        raw_cat = str(category or _CATEGORY_LABEL_MAP.get(str(ocr_fields.get("category") or ""), "") or ocr_fields.get("category") or "").strip()
        eff_cat = raw_cat if raw_cat in VALID_CATEGORIES else "milk"

        payload = {
            "kind": "pdd",
            "code": clean_link[:2000],
            "goodsId": "",
            "joinUrl": clean_link,
            "groupOrderId": extract_group_order_id(clean_link),
            "image": image_url,
            "imageKey": image_key,
            "productName": eff_name,
            "price": eff_price,
            "groupSize": eff_size,
            "memberCount": eff_mc,
            "category": eff_cat,
            "userId": eff_user_no,
        }
        cr_resp = sess.post(f"{base}/api/mobile/teams/create", json=payload, headers=headers, timeout=timeout)
        cr_json = _safe_json(cr_resp)
        if not cr_resp.ok or cr_json.get("success") is False or cr_json.get("ok") is False:
            err_msg = str(cr_json.get("message") or cr_json.get("error") or f"发布失败 HTTP {cr_resp.status_code}")
            return {
                "ok": False,
                "status": _classify_api_error(cr_resp.status_code, cr_json, err_msg),
                "http_status": cr_resp.status_code,
                "error_code": str(cr_json.get("code") or ""),
                "message": err_msg,
                "user_no": eff_user_no,
                "raw": cr_json,
            }

        cr_data = cr_json.get("data") if isinstance(cr_json.get("data"), dict) else {}
        team_obj = cr_data.get("team") if isinstance(cr_data.get("team"), dict) else cr_data
        return {
            "ok": True,
            "status": "published",
            "http_status": cr_resp.status_code,
            "team_id": str(team_obj.get("id") or cr_data.get("id") or ""),
            "user_no": eff_user_no,
            "image_url": image_url,
            "message": "发布成功",
            "raw": cr_json,
        }
    except requests.RequestException as exc:
        return {"ok": False, "status": "network_error", "http_status": 0, "error_code": "", "message": f"网络请求异常: {exc}"}
    finally:
        if own_sess:
            try:
                sess.close()
            except Exception:
                pass


def _safe_stem(gid: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(gid or "").strip())
    return clean or f"tok_{hashlib.sha1(str(gid).encode('utf-8')).hexdigest()[:10]}"


def _infer_category(goods_name: str) -> str:
    name = str(goods_name or "").strip()
    if not name:
        return ""
    rules = (
        ("paper", ("抽纸", "卫生纸", "卷纸", "厕纸", "湿巾", "厨房纸", "棉柔巾", "洗衣", "洗发", "沐浴", "洁面", "洁颜", "牙膏", "洗洁精", "卫生巾", "棉条", "安睡裤", "护理垫", "纸巾", "洗护")),
        ("milk", ("牛奶", "纯奶", "鲜奶", "酸奶", "酸酸乳", "早餐奶", "奶粉", "豆奶", "椰奶", "乳品", "酪蛋白", "拿铁", "奶酪", "芝士")),
        ("fresh", ("水果", "生鲜", "南瓜", "脐橙", "橙子", "苹果", "蓝莓", "玉米", "板栗", "鸡蛋", "牛肉", "猪肉", "鸡肉", "羊肉", "大虾", "鱼", "海鲜", "蔬菜", "豆腐", "土豆", "红薯", "车厘子", "草莓", "芒果", "香蕉", "梨", "桃", "葡萄")),
    )
    for cat, keywords in rules:
        if any(k in name for k in keywords):
            return cat
    return "snack"


def _extract_image_url(item: Dict[str, Any], rec: Dict[str, Any], api_base: str) -> str:
    pdd_raw = rec.get("pdd_raw") if isinstance(rec.get("pdd_raw"), dict) else {}
    goods_info = pdd_raw.get("goodsInfo") if isinstance(pdd_raw.get("goodsInfo"), dict) else {}
    for raw in (rec.get("hd_thumb_url"), goods_info.get("hdThumbUrl"), goods_info.get("thumbUrl")):
        url = str(raw or "").strip()
        if url.lower().startswith(("http://", "https://")):
            return url

    if item.get("has_poster") is True or item.get("entry_type") == "poster" or item.get("poster_url"):
        poster_url = str(item.get("poster_url") or "").strip()
        if poster_url.lower().startswith(("http://", "https://")):
            return poster_url
        if poster_url.startswith("/"):
            return f"{api_base.rstrip('/')}{poster_url}"
        gid = str(item.get("group_order_id") or "").strip()
        if gid:
            return f"{api_base.rstrip('/')}/api/group_help/poster/{urllib.parse.quote(gid)}"
    return ""


def _download_image_bytes(sess: requests.Session, url: str, *, timeout: int = 15) -> bytes:
    target = str(url or "").strip()
    if not target.lower().startswith(("http://", "https://")):
        return b""
    headers = {"User-Agent": _UA}
    try:
        host = (urllib.parse.urlsplit(target).hostname or "").lower()
    except ValueError:
        host = ""
    if any(k in host for k in ("yangkeduo", "pinduoduo", "pddpic")):
        headers["Referer"] = "https://mobile.yangkeduo.com/"
    try:
        resp = sess.get(target, headers=headers, timeout=timeout)
        if resp.status_code == 200 and len(resp.content or b"") >= 100:
            return bytes(resp.content)
    except Exception:
        pass
    return b""


def _load_local_record(records_dir: Path, gid: str) -> Dict[str, Any]:
    path = records_dir / f"{_safe_stem(gid)}.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _extract_join_link(item: Dict[str, Any], rec: Dict[str, Any]) -> str:
    """按 短链 -> 完整 h5_join_url -> 数字团号 canonical URL 优先级提取拼多多直跳链接。"""
    pdd_gid = next(
        (
            str(c).strip()
            for c in (rec.get("pdd_group_order_id"), item.get("pdd_group_order_id"), item.get("group_order_id"))
            if _GROUP_ID_RE.fullmatch(str(c or "").strip())
        ),
        "",
    )
    if pdd_gid:
        for raw in (item.get("short_url"), rec.get("short_url"), rec.get("share_text"), item.get("share_text")):
            m = _SHORT_PDD_URL_RE.search(str(raw or "").strip())
            if m:
                url = m.group(0)
                scheme, rest = url.split("://", 1)
                host, _, path = rest.partition("/")
                return f"{scheme.lower()}://{host.lower()}/{path}"
    for h5_raw in (rec.get("h5_join_url"), item.get("h5_join_url")):
        h5 = str(h5_raw or "").strip()
        if h5.startswith(("http://", "https://")) and "group_order_id=" in h5 and validate_pdd_link(h5):
            return h5
    if pdd_gid:
        return f"https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id={pdd_gid}"
    return ""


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


def fetch_online_local_groups(
    api_base: str,
    sess: requests.Session,
    *,
    timeout: int = 15,
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """从 `/api/group_help/list` 拉取所有仍在拼的本平台用户团。"""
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


def _record_terminal_state(
    state: Dict[str, Dict[str, Any]],
    job: Dict[str, Any],
    res: Dict[str, Any],
    st: str,
    now: float,
    *,
    user_no: str = "",
) -> None:
    if res.get("ok") is True or st == "duplicate":
        entry: Dict[str, Any] = {
            "status": "published" if res.get("ok") else "duplicate",
            "team_id": str(res.get("team_id") or ""),
            "goods_name": job["goods_name"][:40],
            "at": int(now),
        }
        eff_user = str(user_no or res.get("user_no") or "").strip()
        if eff_user:
            entry["user_no"] = eff_user
        state[job["gid"]] = entry
    elif st == "invalid_link":
        state[job["gid"]] = {"status": "invalid_link", "goods_name": job["goods_name"][:40], "at": int(now)}


def run_batch_publish(
    *,
    api_base: str = DEFAULT_API_BASE,
    pdd_data_dir: Path | str = DEFAULT_PDD_DATA_DIR,
    runtime_dir: Path | str = DEFAULT_RUNTIME_DIR,
    base_url: str = DEFAULT_BASE_URL,
    dry_run: bool = False,
    limit: int = 10,
    account_pool_size: int = DEFAULT_ACCOUNT_POOL_SIZE,
    session: Optional[requests.Session] = None,
    publish_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    image_fetcher: Optional[Callable[[str], bytes]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """独立批量补发在线本平台团到佩奇拼团（5账号轮询容错 + 官方接口自动下架已满旧团）。"""
    now = float(now_ts if now_ts is not None else time.time())
    pdd_root = Path(pdd_data_dir).expanduser().resolve()
    records_dir = pdd_root / "records"
    rt_root = Path(runtime_dir).expanduser().resolve()
    state_file = rt_root / "state.json"
    sess_file = rt_root / "session.json"
    sessions_file = rt_root / "sessions.json"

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
        "taken_down": 0,
        "account_pool_size": 0,
        "used_accounts": [],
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
        ready_jobs: List[Dict[str, Any]] = []

        for item in online_items:
            gid = str(item["group_order_id"]).strip()
            prev = state.get(gid)
            if prev and prev.get("status") in _TERMINAL_STATE_STATUSES:
                summary["skipped_done"] += 1
                continue

            rec = _load_local_record(records_dir, gid)
            if rec and rec.get("ok") is True:
                if str(rec.get("status") or "") in ("full", "expired"):
                    summary["skipped_unready"] += 1
                    continue
                exp = int(rec.get("expire_time") or 0)
                if exp > 0 and (exp - now) <= 120:
                    summary["skipped_unready"] += 1
                    continue

            image_url = _extract_image_url(item, rec, api_base)
            join_link = _extract_join_link(item, rec)
            if not image_url or not join_link:
                summary["skipped_unready"] += 1
                continue

            goods_name = str(rec.get("goods_name") or item.get("goods_name") or "").strip()
            price_val = rec.get("group_price") if rec.get("group_price") is not None else item.get("group_price")
            try:
                price_num: Optional[float] = float(price_val) if price_val is not None else None
            except (TypeError, ValueError):
                price_num = None
            raw_tot = rec.get("total_people") or item.get("total_people") or 3
            raw_rem = rec.get("remain_people") if rec.get("remain_people") is not None else item.get("remain_people", 1)
            try:
                tot_int = max(2, int(raw_tot))
                rem_int = max(1, int(raw_rem))
            except (TypeError, ValueError):
                tot_int, rem_int = 3, 1
            mc_int = max(1, min(tot_int - 1, tot_int - rem_int))

            ready_jobs.append({
                "gid": gid,
                "image_url": image_url,
                "join_link": join_link,
                "goods_name": goods_name,
                "price": price_num,
                "group_size": tot_int,
                "member_count": mc_int,
                "category": _infer_category(goods_name),
            })

        ready_jobs = ready_jobs[: max(1, int(limit))]
        summary["actionable"] = len(ready_jobs)
        if dry_run:
            summary["items"] = [
                {"gid": j["gid"], "goods_name": j["goods_name"], "join_link": j["join_link"], "image_url": j["image_url"]}
                for j in ready_jobs
            ]
            return summary

        online_gids = {str(it["group_order_id"]).strip() for it in online_items}
        team_id_to_gid: Dict[str, str] = {}
        has_stale_local = False
        for gid, entry in state.items():
            if str(entry.get("status") or "") != "published":
                continue
            tid = str(entry.get("team_id") or "").strip()
            if not tid:
                continue
            team_id_to_gid[tid] = gid
            if not entry.get("taken_down") and gid not in online_gids:
                if (now - float(entry.get("at") or 0)) <= _STALE_CHECK_WINDOW_SECONDS:
                    has_stale_local = True

        if not ready_jobs and not has_stale_local:
            return summary

        pub_callable = publish_fn or publish_to_peiqi
        fetcher = image_fetcher or (lambda url: _download_image_bytes(sess, url))
        state_dirty = False
        use_pool = (publish_fn is None) or sessions_file.is_file() or callable(getattr(sess, "post", None))

        if not use_pool:
            for job in ready_jobs:
                img_bytes = fetcher(job["image_url"])
                if not img_bytes:
                    summary["items"].append({"gid": job["gid"], "status": "image_download_failed", "team_id": "", "message": "商品主图下载失败"})
                    summary["failed"] += 1
                    continue
                res = pub_callable(
                    img_bytes,
                    job["join_link"],
                    product_name=job["goods_name"],
                    price=job["price"],
                    group_size=job["group_size"],
                    member_count=job["member_count"],
                    category=job["category"],
                    base_url=base_url,
                    session_file=sess_file,
                    session=sess,
                )
                st = str(res.get("status") or "")
                summary["items"].append({"gid": job["gid"], "status": st, "team_id": res.get("team_id", ""), "message": res.get("message", "")})
                if res.get("ok") is True or st in ("duplicate", "invalid_link"):
                    _record_terminal_state(state, job, res, st, now)
                    state_dirty = True
                    if res.get("ok"):
                        summary["published"] += 1
                    elif st == "duplicate":
                        summary["duplicate"] += 1
                    else:
                        summary["failed"] += 1
                elif st == "limit_reached":
                    summary["stopped_reason"] = str(res.get("message") or "触发佩奇发布上限")
                    summary["exit_code"] = 3
                    break
                elif st == "banned_or_restricted":
                    summary["ok"] = False
                    summary["stopped_reason"] = str(res.get("message") or "佩奇账号被限制或封禁")
                    summary["exit_code"] = 1
                    break
                else:
                    summary["failed"] += 1

            if state_dirty:
                _save_batch_state(state_file, state, now)
            return summary

        if callable(getattr(sess, "post", None)):
            accounts, next_index = ensure_session_pool(
                sess,
                base_url,
                sessions_file,
                pool_size=account_pool_size,
                legacy_session_file=sess_file,
            )
        else:
            accounts, next_index = _load_session_pool_file(sessions_file, legacy_session_file=sess_file)

        if not accounts:
            summary["ok"] = False
            summary["exit_code"] = 1
            summary["stopped_reason"] = "初始化佩奇账号池失败"
            return summary

        summary["account_pool_size"] = len(accounts)
        inspected_open_counts: Dict[int, Optional[int]] = {}
        saturated: set[int] = set()
        restricted: set[int] = set()
        pool_dirty = False
        can_inspect_mine = (publish_fn is None) and callable(getattr(sess, "get", None))

        if has_stale_local and can_inspect_mine:
            user_to_idx = {str(a.get("userNo") or "").strip(): i for i, a in enumerate(accounts) if a.get("userNo")}
            stale_indices: set[int] = set()
            for gid, entry in state.items():
                if str(entry.get("status") or "") != "published" or entry.get("taken_down") or gid in online_gids:
                    continue
                if not entry.get("team_id") or (now - float(entry.get("at") or 0)) > _STALE_CHECK_WINDOW_SECONDS:
                    continue
                entry_user = str(entry.get("user_no") or "").strip()
                if not entry_user:
                    stale_indices.add(0)
                elif entry_user in user_to_idx:
                    stale_indices.add(user_to_idx[entry_user])

            for idx in sorted(stale_indices):
                open_cnt, td_cnt, dirty = _reclaim_account_stale_teams(
                    sess, base_url, accounts[idx], state, team_id_to_gid, online_gids, now, slot_index=idx,
                )
                inspected_open_counts[idx] = open_cnt
                summary["taken_down"] += td_cnt
                if dirty:
                    state_dirty = True
                if open_cnt is not None and open_cnt >= _ACCOUNT_ACTIVE_LIMIT:
                    saturated.add(idx)

        if not ready_jobs:
            if state_dirty:
                _save_batch_state(state_file, state, now)
            return summary

        for job in ready_jobs:
            img_bytes = fetcher(job["image_url"])
            if not img_bytes:
                summary["items"].append({"gid": job["gid"], "status": "image_download_failed", "team_id": "", "message": "商品主图下载失败"})
                summary["failed"] += 1
                continue

            order = [(next_index + k) % len(accounts) for k in range(len(accounts))]
            handled = False
            last_limit_msg = ""
            last_ban_msg = ""

            for acc_idx in order:
                if acc_idx in saturated or acc_idx in restricted:
                    continue
                acc = accounts[acc_idx]
                acc_user = str(acc.get("userNo") or "").strip()

                if can_inspect_mine and acc_idx not in inspected_open_counts:
                    open_cnt, td_cnt, dirty = _reclaim_account_stale_teams(
                        sess, base_url, acc, state, team_id_to_gid, online_gids, now, slot_index=acc_idx,
                    )
                    inspected_open_counts[acc_idx] = open_cnt
                    summary["taken_down"] += td_cnt
                    if dirty:
                        state_dirty = True
                    if open_cnt is not None and open_cnt >= _ACCOUNT_ACTIVE_LIMIT:
                        saturated.add(acc_idx)
                        last_limit_msg = f"账号 {acc_user or acc_idx} 在架已满 {open_cnt} 个"
                        continue

                res = pub_callable(
                    img_bytes,
                    job["join_link"],
                    product_name=job["goods_name"],
                    price=job["price"],
                    group_size=job["group_size"],
                    member_count=job["member_count"],
                    category=job["category"],
                    base_url=base_url,
                    session_file=None,
                    token=acc["token"],
                    user_no=acc_user,
                    session=sess,
                )
                st = str(res.get("status") or "")
                eff_user = str(res.get("user_no") or acc_user).strip()
                if res.get("ok") is True:
                    summary["items"].append({
                        "gid": job["gid"],
                        "status": st,
                        "team_id": res.get("team_id", ""),
                        "user_no": eff_user,
                        "message": res.get("message", ""),
                    })
                    _record_terminal_state(state, job, res, st, now, user_no=eff_user)
                    state_dirty = True
                    summary["published"] += 1
                    if eff_user:
                        summary["used_accounts"].append(eff_user)
                    next_index = (acc_idx + 1) % len(accounts)
                    pool_dirty = True
                    cur_open = inspected_open_counts.get(acc_idx)
                    if isinstance(cur_open, int):
                        inspected_open_counts[acc_idx] = cur_open + 1
                        if cur_open + 1 >= _ACCOUNT_ACTIVE_LIMIT:
                            saturated.add(acc_idx)
                    handled = True
                    break
                if st in ("duplicate", "invalid_link"):
                    summary["items"].append({"gid": job["gid"], "status": st, "team_id": res.get("team_id", ""), "message": res.get("message", "")})
                    _record_terminal_state(state, job, res, st, now, user_no=eff_user)
                    state_dirty = True
                    if st == "duplicate":
                        summary["duplicate"] += 1
                    else:
                        summary["failed"] += 1
                    handled = True
                    break
                if st == "limit_reached":
                    saturated.add(acc_idx)
                    last_limit_msg = str(res.get("message") or last_limit_msg)
                    continue
                if st == "banned_or_restricted":
                    restricted.add(acc_idx)
                    last_ban_msg = str(res.get("message") or last_ban_msg)
                    continue

                summary["items"].append({"gid": job["gid"], "status": st, "team_id": res.get("team_id", ""), "user_no": eff_user, "message": res.get("message", "")})
                summary["failed"] += 1
                handled = True
                break

            if not handled:
                if len(restricted) == len(accounts):
                    summary["items"].append({"gid": job["gid"], "status": "banned_or_restricted", "team_id": "", "message": last_ban_msg or "佩奇账号池全部受限"})
                    summary["ok"] = False
                    summary["exit_code"] = 1
                    summary["stopped_reason"] = last_ban_msg or "佩奇账号池全部受限"
                else:
                    msg = f"账号池({len(accounts)}个)均已满额: {last_limit_msg}" if last_limit_msg else f"账号池({len(accounts)}个)均已达在架上限"
                    summary["items"].append({"gid": job["gid"], "status": "limit_reached", "team_id": "", "message": msg})
                    summary["exit_code"] = 3
                    summary["stopped_reason"] = msg
                break

        if state_dirty:
            _save_batch_state(state_file, state, now)
        if pool_dirty:
            _save_session_pool_file(sessions_file, accounts, next_index, now)
        return summary
    finally:
        if own_sess:
            try:
                sess.close()
            except Exception:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="向佩奇拼团 (zz.peiqixianbao.cn) 发布或批量自动同步拼多多拼团")
    parser.add_argument("--image", default="", help="单条模式：本地图片路径")
    parser.add_argument("--link", default="", help="单条模式：拼多多拼团链接或 #小程序:// 路径")
    parser.add_argument("--name", default="", help="可选商品名（留空由服务端 OCR 自动识别）")
    parser.add_argument("--price", type=float, default=None, help="可选拼团价")
    parser.add_argument("--group-size", type=int, default=None, help="可选几人团 (2/3/4/5/6/8/10)")
    parser.add_argument("--member-count", type=int, default=None, help="可选当前已参团人数（含团长）")
    parser.add_argument("--category", default="", help="可选分类 (milk/paper/snack/fresh)")
    parser.add_argument("--session-file", default=str(DEFAULT_SESSION_FILE), help="单条模式：匿名会话缓存文件")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="目标站点根地址")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="批量模式：云端商城服务地址")
    parser.add_argument("--data-dir", default=str(DEFAULT_PDD_DATA_DIR), help="批量模式：本地巡检记录目录（含 records/）")
    parser.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help="批量模式：佩奇发布状态目录")
    parser.add_argument("--limit", type=int, default=10, help="批量模式：单轮最多发布条数")
    parser.add_argument("--account-pool-size", type=int, default=DEFAULT_ACCOUNT_POOL_SIZE, help="批量模式：持久化随机账号池大小（默认 5）")
    parser.add_argument("--init-accounts", action="store_true", help="初始化并持久化指定数量的佩奇账号池")
    parser.add_argument("--dry-run", action="store_true", help="批量模式：仅预览可发清单，不实际发帖")
    parser.add_argument("--status", action="store_true", help="查看本地账号池与已发佩奇记录并退出")
    args = parser.parse_args(argv)

    if args.image or args.link:
        if not (args.image and args.link):
            parser.error("单条直发模式必须同时提供 --image 与 --link")
        res = publish_to_peiqi(
            args.image,
            args.link,
            product_name=args.name,
            price=args.price,
            group_size=args.group_size,
            member_count=args.member_count,
            category=args.category,
            base_url=args.base_url,
            session_file=args.session_file or None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    rt_root = Path(args.runtime_dir).expanduser().resolve()
    if args.status:
        st_items = _load_batch_state(rt_root / "state.json", time.time())
        accounts, next_index = _load_session_pool_file(rt_root / "sessions.json", legacy_session_file=rt_root / "session.json")
        masked_accounts = [
            {"userNo": a.get("userNo", ""), "token_prefix": (a.get("token") or "")[:10]}
            for a in accounts
        ]
        print(json.dumps({
            "account_pool_size": len(masked_accounts),
            "next_index": next_index,
            "accounts": masked_accounts,
            "count": len(st_items),
            "items": st_items,
        }, ensure_ascii=False, indent=2))
        return 0

    with acquire_peiqi_lock(rt_root) as locked:
        if not locked:
            print(f"[{time.strftime('%H:%M:%S')}] [佩奇自动发布] 已有另一个佩奇发布进程正在运行，跳过本轮。")
            return 4

        if args.init_accounts:
            sess = requests.Session()
            sess.trust_env = False
            try:
                accounts, next_index = ensure_session_pool(
                    sess,
                    args.base_url,
                    rt_root / "sessions.json",
                    pool_size=args.account_pool_size,
                    legacy_session_file=rt_root / "session.json",
                )
            finally:
                sess.close()
            masked = [
                {"userNo": a.get("userNo", ""), "token_prefix": (a.get("token") or "")[:10]}
                for a in accounts
            ]
            print(json.dumps({"count": len(masked), "next_index": next_index, "accounts": masked}, ensure_ascii=False, indent=2))
            return 0 if accounts else 1

        summary = run_batch_publish(
            api_base=args.api_base,
            pdd_data_dir=args.data_dir,
            runtime_dir=rt_root,
            base_url=args.base_url,
            dry_run=bool(args.dry_run),
            limit=args.limit,
            account_pool_size=args.account_pool_size,
        )
    tag = "[佩奇演练 dry-run]" if args.dry_run else "[佩奇自动发布]"
    stop_note = f" | 提前终止={summary['stopped_reason']}" if summary.get("stopped_reason") else ""
    pool_note = f" | 账号池 {summary['account_pool_size']} | 自动下架 {summary['taken_down']}" if not args.dry_run else ""
    print(
        f"[{time.strftime('%H:%M:%S')}] {tag} 在线本平台团 {summary['online_local']} | "
        f"已发跳过 {summary['skipped_done']} | 缺图/缺链等待 {summary['skipped_unready']} | "
        f"本次可发 {summary['actionable']} | 成功 {summary['published']} | 重复 {summary['duplicate']} | 失败 {summary['failed']}{pool_note}{stop_note}"
    )
    return int(summary.get("exit_code") or 0)


if __name__ == "__main__":
    raise SystemExit(main())
