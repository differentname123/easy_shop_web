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
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.parse

from PIL import Image
import requests

_MOBILE_WEB_DIR = Path(__file__).resolve().parents[1]
DEFAULT_BASE_URL = "https://zz.peiqixianbao.cn"
DEFAULT_API_BASE = "https://www.shop.easyeverything.cn"
DEFAULT_PDD_DATA_DIR = _MOBILE_WEB_DIR / "runtime" / "group_help_pdd"
DEFAULT_RUNTIME_DIR = _MOBILE_WEB_DIR / "runtime" / "group_help_peiqi"
DEFAULT_SESSION_FILE = DEFAULT_RUNTIME_DIR / "session.json"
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
        try:
            token, user_no = _load_or_init_session(sess, base, session_file, timeout)
        except requests.RequestException as exc:
            return {"ok": False, "status": "network_error", "http_status": 0, "error_code": "", "message": f"初始化会话网络异常: {exc}"}
        except Exception as exc:
            return {"ok": False, "status": "session_error", "http_status": 0, "error_code": "", "message": f"初始化会话失败: {exc}"}

        headers = {"User-Agent": _UA}
        if token:
            headers["x-web-token"] = token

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
                "user_no": user_no,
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
            "userId": user_no,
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
                "user_no": user_no,
                "raw": cr_json,
            }

        cr_data = cr_json.get("data") if isinstance(cr_json.get("data"), dict) else {}
        team_obj = cr_data.get("team") if isinstance(cr_data.get("team"), dict) else cr_data
        return {
            "ok": True,
            "status": "published",
            "http_status": cr_resp.status_code,
            "team_id": str(team_obj.get("id") or cr_data.get("id") or ""),
            "user_no": user_no,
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


def run_batch_publish(
    *,
    api_base: str = DEFAULT_API_BASE,
    pdd_data_dir: Path | str = DEFAULT_PDD_DATA_DIR,
    runtime_dir: Path | str = DEFAULT_RUNTIME_DIR,
    base_url: str = DEFAULT_BASE_URL,
    dry_run: bool = False,
    limit: int = 10,
    session: Optional[requests.Session] = None,
    publish_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    image_fetcher: Optional[Callable[[str], bytes]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """独立批量补发在线本平台团到佩奇拼团（直接传官方商品主图或云端海报与直跳链接）。"""
    now = float(now_ts if now_ts is not None else time.time())
    pdd_root = Path(pdd_data_dir).expanduser().resolve()
    records_dir = pdd_root / "records"
    rt_root = Path(runtime_dir).expanduser().resolve()
    state_file = rt_root / "state.json"
    sess_file = rt_root / "session.json"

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
        if dry_run or not ready_jobs:
            summary["items"] = [
                {"gid": j["gid"], "goods_name": j["goods_name"], "join_link": j["join_link"], "image_url": j["image_url"]}
                for j in ready_jobs
            ]
            return summary

        pub_callable = publish_fn or publish_to_peiqi
        fetcher = image_fetcher or (lambda url: _download_image_bytes(sess, url))
        state_dirty = False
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
            if res.get("ok") is True or st == "duplicate":
                state[job["gid"]] = {
                    "status": "published" if res.get("ok") else "duplicate",
                    "team_id": str(res.get("team_id") or ""),
                    "goods_name": job["goods_name"][:40],
                    "at": int(now),
                }
                state_dirty = True
                if res.get("ok"):
                    summary["published"] += 1
                else:
                    summary["duplicate"] += 1
            elif st == "invalid_link":
                state[job["gid"]] = {"status": "invalid_link", "goods_name": job["goods_name"][:40], "at": int(now)}
                state_dirty = True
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
    parser.add_argument("--session-file", default=str(DEFAULT_SESSION_FILE), help="匿名会话缓存文件")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="目标站点根地址")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="批量模式：云端商城服务地址")
    parser.add_argument("--data-dir", default=str(DEFAULT_PDD_DATA_DIR), help="批量模式：本地巡检记录目录（含 records/）")
    parser.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help="批量模式：佩奇发布状态目录")
    parser.add_argument("--limit", type=int, default=10, help="批量模式：单轮最多发布条数")
    parser.add_argument("--dry-run", action="store_true", help="批量模式：仅预览可发清单，不实际发帖")
    parser.add_argument("--status", action="store_true", help="查看本地已发佩奇记录并退出")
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
        print(json.dumps({"count": len(st_items), "items": st_items}, ensure_ascii=False, indent=2))
        return 0

    summary = run_batch_publish(
        api_base=args.api_base,
        pdd_data_dir=args.data_dir,
        runtime_dir=rt_root,
        base_url=args.base_url,
        dry_run=bool(args.dry_run),
        limit=args.limit,
    )
    tag = "[佩奇演练 dry-run]" if args.dry_run else "[佩奇自动发布]"
    stop_note = f" | 提前终止={summary['stopped_reason']}" if summary.get("stopped_reason") else ""
    print(
        f"[{time.strftime('%H:%M:%S')}] {tag} 在线本平台团 {summary['online_local']} | "
        f"已发跳过 {summary['skipped_done']} | 缺图/缺链等待 {summary['skipped_unready']} | "
        f"本次可发 {summary['actionable']} | 成功 {summary['published']} | 重复 {summary['duplicate']} | 失败 {summary['failed']}{stop_note}"
    )
    return int(summary.get("exit_code") or 0)


if __name__ == "__main__":
    raise SystemExit(main())
