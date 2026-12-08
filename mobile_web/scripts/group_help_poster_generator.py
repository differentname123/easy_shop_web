#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拼多多多人团本地海报补齐独立插件 (`group_help_poster_generator.py`)。
零耦合只读巡检已落盘的 `records/*.json`，自动补齐 `posters/<group_order_id>.*`：
已有跳过 -> `entry_type="poster"` 下载云端原图 -> 缺图且字段齐全用 `qrcode`+Chrome 1:1 合成 -> 缺信息直接放弃。

用法:
    python mobile_web/scripts/group_help_poster_generator.py
    python mobile_web/scripts/group_help_poster_generator.py --gid tok_jP1ayNcVGYN7f --force
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.parse

import requests

try:
    from patchright.sync_api import sync_playwright  # type: ignore[import-not-found]
except ImportError:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sync_playwright = None

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "runtime" / "group_help_pdd"
DEFAULT_API_BASE = "https://www.shop.easyeverything.cn"
_GROUP_ID_RE = re.compile(r"^\d{15,24}$")
_SHORT_PDD_URL_RE = re.compile(r"https://(?:file-link|p)\.pinduoduo\.com/[A-Za-z0-9_-]{6,32}(?=$|[\s'\"<>）】])", flags=re.IGNORECASE)
_POSTER_EXTS = (".png", ".jpg", ".jpeg", ".webp")
_BAD_NAMES = {"正在识别商品名称...", "商品信息识别未成功", "未知商品", "商品名称", "商品完整名称", "无", "null", "none"}
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36"


def safe_stem(gid: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(gid or "").strip())
    return clean or f"tok_{hashlib.sha1(str(gid).encode('utf-8')).hexdigest()[:10]}"


def find_existing_poster(posters_dir: Path | str, gid: str) -> Optional[Path]:
    root = Path(posters_dir)
    if not root.is_dir() or not str(gid or "").strip():
        return None
    stem = safe_stem(gid)
    for ext in _POSTER_EXTS:
        p = root / f"{stem}{ext}"
        if p.is_file() and p.stat().st_size > 100:
            return p
    return None


def _image_ext_mime(raw: bytes) -> Tuple[str, str]:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 12:
        return "", ""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return "", ""


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def make_qr_image_spec(payload: str, *, target_px: int = 520) -> Tuple[str, int]:
    """生成 1:1 整数像素倍率的纯黑白二维码，返回 `(data_uri, css_px)`（适配 2x 渲染）。"""
    text = str(payload or "").strip()
    if not text:
        raise ValueError("二维码内容不能为空")
    import qrcode  # type: ignore[import-not-found]

    probe = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=1, border=4)
    probe.add_data(text)
    probe.make(fit=True)
    n_mod = max(1, len(probe.get_matrix()))
    box_size = max(8, 2 * int(round((float(target_px) / float(n_mod)) / 2.0)))

    qr = qrcode.QRCode(version=probe.version, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=box_size, border=4)
    qr.add_data(text)
    qr.make(fit=False)
    buf = io.BytesIO()
    qr.make_image(fill_color="#000000", back_color="#FFFFFF").convert("RGB").save(buf, format="PNG")
    data_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    return data_uri, (n_mod * box_size) // 2


def make_qr_data_uri(payload: str) -> str:
    return make_qr_image_spec(payload)[0]


def _fetch_image(sess: requests.Session, url: str, *, min_bytes: int = 100) -> Tuple[bytes, str, str]:
    if not str(url or "").lower().startswith(("http://", "https://")):
        return b"", "", ""
    try:
        r = sess.get(url, headers={"User-Agent": _UA, "Referer": "https://mobile.yangkeduo.com/"}, timeout=10)
        if r.status_code != 200 or len(r.content or b"") < min_bytes:
            return b"", "", ""
        ext, mime = _image_ext_mime(r.content)
        return (bytes(r.content), ext, mime) if ext else (b"", "", "")
    except Exception:
        return b"", "", ""


def _pos_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip().lstrip("¥￥"))
        return round(num, 2) if num > 0 else None
    except (TypeError, ValueError):
        return None


def _int_or_none(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _extract_canonical_qr_url(rec: Dict[str, Any], pdd_gid: str) -> str:
    """在已有 15-24 位数字团号实证的前提下，优先选用官方短链并剥离冗余追踪参数以降低二维码密度。"""
    for raw in (rec.get("short_url"), rec.get("share_text")):
        m = _SHORT_PDD_URL_RE.search(str(raw or "").strip())
        if m:
            url = m.group(0)
            scheme, rest = url.split("://", 1)
            host, _, path = rest.partition("/")
            return f"{scheme.lower()}://{host.lower()}/{path}"

    h5 = str(rec.get("h5_join_url") or "").strip()
    if h5:
        try:
            sp = urllib.parse.urlsplit(h5)
            host = (sp.hostname or "").lower()
            if host in ("mobile.yangkeduo.com", "yangkeduo.com") or host.endswith((".yangkeduo.com", ".pinduoduo.com")):
                if (sp.path or "").lower().endswith("/group7.html"):
                    return f"https://mobile.yangkeduo.com/group7.html?group_order_id={pdd_gid}"
        except ValueError:
            pass
    return f"https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id={pdd_gid}"


def extract_spec(rec: Optional[Dict[str, Any]], *, now_ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Fail-Closed 提取海报字段；非活跃、过期或缺少团单号/商品名/价格/主图返回 None。"""
    if not isinstance(rec, dict) or rec.get("ok") is not True or rec.get("status") != "active":
        return None
    now = float(now_ts if now_ts is not None else time.time())
    pdd_raw = rec.get("pdd_raw") if isinstance(rec.get("pdd_raw"), dict) else {}
    goods_info = pdd_raw.get("goodsInfo") if isinstance(pdd_raw.get("goodsInfo"), dict) else {}
    group_info = pdd_raw.get("groupInfo") if isinstance(pdd_raw.get("groupInfo"), dict) else {}

    expire_time = _int_or_none(rec.get("expire_time")) or _int_or_none(group_info.get("expireTime")) or 0
    if expire_time > 0 and expire_time <= now:
        return None
    remain = _int_or_none(rec.get("remain_people"))
    if remain is None:
        remain = _int_or_none(group_info.get("groupRemainCount"))
    if remain == 0:
        return None
    remain_people = remain if (remain is not None and remain >= 1) else 1

    db_gid = str(rec.get("group_order_id") or "").strip()
    pdd_gid = next(
        (str(c).strip() for c in (rec.get("pdd_group_order_id"), group_info.get("groupOrderId"), db_gid) if _GROUP_ID_RE.fullmatch(str(c or "").strip())),
        "",
    )
    if not pdd_gid:
        return None
    qr_url = _extract_canonical_qr_url(rec, pdd_gid)

    goods_name = re.sub(r"\s+", " ", str(rec.get("goods_name") or goods_info.get("goodsName") or "")).strip()
    if len(goods_name) < 2 or goods_name.lower() in _BAD_NAMES:
        return None
    group_price = _pos_float(rec.get("group_price")) or _pos_float(goods_info.get("activityPrice"))
    hd_thumb = str(rec.get("hd_thumb_url") or goods_info.get("hdThumbUrl") or goods_info.get("thumbUrl") or "").strip()
    if group_price is None or not hd_thumb.lower().startswith(("http://", "https://")):
        return None

    origin_price = _pos_float(rec.get("origin_price")) or _pos_float(goods_info.get("originPrice"))
    if origin_price is not None and origin_price <= group_price:
        origin_price = None
    total_people = _int_or_none(rec.get("total_people")) or _int_or_none(group_info.get("customerNum")) or max(2, remain_people + 1)

    return {
        "group_order_id": db_gid or pdd_gid,
        "qr_url": qr_url,
        "goods_name": goods_name,
        "group_price": group_price,
        "origin_price": origin_price,
        "hd_thumb_url": hd_thumb,
        "remain_people": remain_people,
        "total_people": max(2, total_people),
        "sales_tip": str(rec.get("sales_tip") or goods_info.get("salesTip") or "").strip(),
        "tags": [str(t).strip() for t in (rec.get("tags") or []) if str(t).strip()][:3],
        "expire_time": expire_time,
    }


def _fmt_price(val: float) -> str:
    return str(int(val)) if float(val).is_integer() else f"{float(val):.2f}".rstrip("0").rstrip(".")


def build_poster_html(
    spec: Dict[str, Any],
    qr_data_uri: str,
    thumb_data_uri: str,
    *,
    qr_css_px: int = 260,
    now_ts: Optional[float] = None,
) -> str:
    now = int(now_ts if now_ts is not None else time.time())
    exp = int(spec.get("expire_time") or 0)
    if exp <= 0:
        time_txt = "先到先得"
    elif exp <= now:
        time_txt = "即将结束"
    elif (exp - now) >= 3600:
        time_txt = f"剩余 {(exp - now) // 3600}小时"
    else:
        time_txt = f"剩余 {max(1, (exp - now) // 60)}分钟"

    slots = min(max(int(spec["total_people"]), 2), 5)
    empty_slots = min(int(spec["remain_people"]), slots - 1)
    avatars = "".join(['<div class="av">拼<span class="own">拼主</span></div>'] + ['<div class="av-e">?</div>'] * empty_slots)
    tags_html = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in spec.get("tags") or [])
    sales_html = f'<div class="sales">{html.escape(spec["sales_tip"])}</div>' if spec.get("sales_tip") else ""
    orig_html = f'<span class="orig">¥{html.escape(_fmt_price(spec["origin_price"]))}</span>' if spec.get("origin_price") else ""
    qr_size = max(200, int(qr_css_px or 260))

    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"/><style>
*{{box-sizing:border-box;margin:0;padding:0}}html,body{{width:613px;background:transparent;font-family:"Microsoft YaHei","PingFang SC",sans-serif}}
#poster{{width:613px;padding:22px 24px 24px;background:linear-gradient(180deg,#FF3B30 0%,#FF6B4A 16%,#FFF1EC 38%,#FFF4EF 100%)}}
.hdr{{display:flex;align-items:center;justify-content:center;gap:12px;margin-bottom:16px}}
.hdr-m{{font-size:38px;font-weight:900;color:#FFF7CC;letter-spacing:2px;text-shadow:0 3px 0 #C81D16,0 6px 14px rgba(145,16,10,.35);line-height:1.05}}
.hdr-p{{background:linear-gradient(180deg,#FFE885,#FFC94A);color:#9A2208;font-size:19px;font-weight:800;padding:6px 16px;border-radius:999px;box-shadow:0 3px 8px rgba(145,16,10,.25)}}
.card{{background:#FFF;border-radius:22px;padding:16px 20px 20px;box-shadow:0 10px 28px rgba(212,56,13,.12)}}
.trust{{display:flex;justify-content:center;margin-bottom:12px}}.trust span{{background:#FFF6E0;color:#9B5A08;font-size:15px;font-weight:700;padding:4px 16px;border-radius:999px;border:1px solid #F6E2B3}}
.photo{{position:relative;width:100%;height:420px;border-radius:14px;overflow:hidden;background:#F8F8F8}}.photo img{{width:100%;height:100%;object-fit:cover;display:block}}
.sales{{position:absolute;left:14px;bottom:14px;background:rgba(24,24,24,.68);color:#FFF;font-size:15px;font-weight:600;padding:5px 14px;border-radius:999px}}
.bar{{margin:14px -20px 0;padding:12px 22px;background:linear-gradient(90deg,#F61A58,#EC1A49);display:flex;align-items:center;justify-content:space-between;gap:14px;color:#FFF}}
.pt{{display:flex;align-items:baseline;flex-wrap:wrap;gap:6px}}
.plbl{{font-size:22px;font-weight:800}}.py{{font-size:26px;font-weight:800;margin-left:2px}}.pn{{font-size:48px;font-weight:900;line-height:1}}
.ps{{display:flex;align-items:center;gap:10px;flex-shrink:0}}.orig{{font-size:18px;color:rgba(255,255,255,.88);text-decoration:line-through}}
.tsize{{background:rgba(255,255,255,.22);border:1px solid rgba(255,255,255,.48);font-size:15px;font-weight:800;padding:4px 12px;border-radius:999px}}
.title{{margin-top:16px;font-size:23px;font-weight:800;color:#1A1A1A;line-height:1.42;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.tbadge{{display:inline-block;background:#E02E24;color:#FFF;font-size:15px;font-weight:800;padding:2px 8px;border-radius:5px;vertical-align:2px;margin-right:6px}}
.tags{{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}}.tag{{background:#F1FAF4;color:#18864B;border:1px solid #CBEAD7;font-size:14.5px;font-weight:700;padding:3px 10px;border-radius:6px}}
.avs{{display:flex;align-items:center;justify-content:center;gap:18px;margin-top:18px}}
.av,.av-e{{position:relative;width:62px;height:62px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:800}}
.av{{border:2.5px solid #FFAA2B;background:#FFF7E6;font-size:23px;color:#D46B08}}
.own{{position:absolute;left:50%;bottom:-8px;transform:translateX(-50%);background:#FF8800;color:#FFF;font-size:12px;font-weight:800;padding:1px 8px;border-radius:999px;border:2px solid #FFF;white-space:nowrap}}
.av-e{{border:2.5px dashed #C7CCD4;background:#FAFBFD;color:#9AA2AE;font-size:26px}}
.st{{margin-top:18px;text-align:center;font-size:23px;font-weight:800;color:#222}}.st em{{font-style:normal;color:#E02E24}}.st span{{color:#555962;font-weight:700;margin-left:8px;font-size:20px}}
.btm{{margin-top:16px;background:#FFF;border-radius:18px;padding:18px 20px;box-shadow:0 8px 22px rgba(212,56,13,.10);display:flex;align-items:center;justify-content:space-between;gap:16px}}
.btm-l{{flex:1;min-width:0;display:flex;flex-direction:column;gap:8px}}
.pdd-row{{display:flex;align-items:center;gap:10px}}
.pdd{{background:#E02E24;color:#FFF;font-size:16px;font-weight:900;padding:5px 12px;border-radius:8px;white-space:nowrap}}
.pdd-tip{{font-size:15px;font-weight:800;color:#E02E24}}
.bm{{font-size:22px;font-weight:900;color:#111;line-height:1.3}}
.bs{{font-size:15px;color:#4E545F;line-height:1.5;font-weight:600}}
.bsub{{font-size:13.5px;color:#7D8491;font-weight:600}}
.qr-wrap{{background:#FFF;padding:4px;flex-shrink:0;display:flex;align-items:center;justify-content:center}}
.qr-wrap img{{width:{qr_size}px;height:{qr_size}px;display:block;image-rendering:pixelated}}
</style></head><body><div id="poster">
<div class="hdr"><span class="hdr-m">多人团</span><span class="hdr-p">一起拼 更便宜</span></div>
<div class="card"><div class="trust"><span>✓ 不成团自动退款</span></div>
<div class="photo"><img src="{thumb_data_uri}" alt="商品主图"/>{sales_html}</div>
<div class="bar"><div class="pt"><span class="plbl">⚡ 多人团价</span><span class="py">¥</span><span class="pn">{html.escape(_fmt_price(spec["group_price"]))}</span></div>
<div class="ps">{orig_html}<span class="tsize">{int(spec["total_people"])}人成团</span></div></div>
<div class="title"><span class="tbadge">多人团</span>{html.escape(spec["goods_name"])}</div>
<div class="tags">{tags_html}</div><div class="avs">{avatars}</div>
<div class="st">还差 <em>{int(spec["remain_people"])}人</em>，成团发货 <span>{html.escape(time_txt)}</span></div></div>
<div class="btm"><div class="btm-l"><div class="pdd-row"><span class="pdd">拼多多</span><span class="pdd-tip">官方参团码</span></div>
<div class="bm">App「扫一扫」直接参团</div>
<div class="bs">1. 保存或长按识别右侧二维码<br/>2. 打开拼多多直接低价进团</div>
<div class="bsub">微信 / 手机浏览器扫码同样直达</div></div>
<div class="qr-wrap"><img src="{qr_data_uri}" alt="参团二维码"/></div></div>
</div></body></html>"""


def render_posters(jobs: Sequence[Tuple[Path, str]], *, channel: str = "chrome") -> int:
    if not jobs or sync_playwright is None:
        return 0
    rendered = 0
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel=channel, headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 650, "height": 1400}, device_scale_factor=2)
            for out_png, html_doc in jobs:
                tmp_path: Optional[Path] = None
                try:
                    out_png.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_png.name}.", suffix=".png", dir=str(out_png.parent))
                    os.close(fd)
                    tmp_path = Path(tmp_name)
                    page.set_content(html_doc, wait_until="load")
                    page.locator("#poster").screenshot(path=str(tmp_path), type="png")
                    if tmp_path.stat().st_size > 500:
                        os.replace(tmp_path, out_png)
                        rendered += 1
                except Exception:
                    pass
                finally:
                    if tmp_path is not None and tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
        finally:
            try:
                browser.close()
            except Exception:
                pass
    return rendered


def generate_posters(
    *,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    posters_dir: Optional[Path | str] = None,
    api_base: str = DEFAULT_API_BASE,
    gids: Optional[Sequence[str]] = None,
    force: bool = False,
    dry_run: bool = False,
    retention_days: int = 7,
    channel: str = "chrome",
    render_fn: Optional[Callable[[Sequence[Tuple[Path, str]]], int]] = None,
    session: Optional[requests.Session] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, int]:
    base = Path(data_dir).expanduser().resolve()
    rec_dir = base / "records"
    out_dir = Path(posters_dir).expanduser().resolve() if posters_dir else (base / "posters")
    stats = {"scanned": 0, "skipped": 0, "downloaded": 0, "generated": 0, "abandoned": 0}
    if not rec_dir.is_dir():
        return stats

    wanted = [str(g).strip() for g in (gids or []) if str(g).strip()]
    files = [rec_dir / f"{safe_stem(g)}.json" for g in wanted] if wanted else sorted(rec_dir.glob("*.json"))

    own_sess = session is None
    sess = session or requests.Session()
    if own_sess:
        sess.trust_env = False

    jobs: List[Tuple[Path, str]] = []
    try:
        for path in files:
            if not path.is_file():
                continue
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            gid = str(rec.get("group_order_id") or "").strip()
            if not gid:
                continue
            stats["scanned"] += 1

            if not force and find_existing_poster(out_dir, gid) is not None:
                stats["skipped"] += 1
                continue

            if rec.get("entry_type") == "poster" and rec.get("status") == "active":
                if dry_run:
                    stats["downloaded"] += 1
                    continue
                dl_url = f"{api_base.rstrip('/')}/api/group_help/poster/{urllib.parse.quote(gid)}"
                raw, ext, _ = _fetch_image(sess, dl_url, min_bytes=500)
                if raw:
                    atomic_write_bytes(out_dir / f"{safe_stem(gid)}{ext}", raw)
                    stats["downloaded"] += 1
                    continue

            spec = extract_spec(rec, now_ts=now_ts)
            if spec is None:
                stats["abandoned"] += 1
                continue

            if dry_run:
                stats["generated"] += 1
                continue

            thumb_raw, _, thumb_mime = _fetch_image(sess, spec["hd_thumb_url"], min_bytes=100)
            if not thumb_raw:
                stats["abandoned"] += 1
                continue

            thumb_uri = f"data:{thumb_mime};base64,{base64.b64encode(thumb_raw).decode('ascii')}"
            qr_uri, qr_css_px = make_qr_image_spec(spec["qr_url"])
            jobs.append((out_dir / f"{safe_stem(gid)}.png", build_poster_html(spec, qr_uri, thumb_uri, qr_css_px=qr_css_px, now_ts=now_ts)))

        if jobs:
            renderer = render_fn or (lambda j: render_posters(j, channel=channel))
            renderer(jobs)
            for out_png, _ in jobs:
                if out_png.is_file() and out_png.stat().st_size > 100:
                    stats["generated"] += 1
                else:
                    stats["abandoned"] += 1
    finally:
        if own_sess:
            try:
                sess.close()
            except Exception:
                pass

    if retention_days > 0 and not dry_run and out_dir.is_dir():
        cutoff = float(now_ts if now_ts is not None else time.time()) - int(retention_days) * 86400.0
        for ext in _POSTER_EXTS:
            for item in out_dir.glob(f"*{ext}"):
                try:
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink()
                except OSError:
                    pass
    return stats


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="拼多多多人团本地海报补齐插件（读取 records/*.json 自动补图）")
    parser.add_argument("-o", "--data-dir", default=str(DEFAULT_DATA_DIR), help="巡检数据目录（含 records/）")
    parser.add_argument("--posters-dir", default="", help="可选覆盖海报输出目录（默认 <data-dir>/posters）")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="云端服务地址")
    parser.add_argument("--gid", nargs="*", default=[], help="仅生成指定的一个或多个 group_order_id")
    parser.add_argument("--force", action="store_true", help="强制覆盖本地已存在海报")
    parser.add_argument("--dry-run", action="store_true", help="演练模式：仅统计待补齐数量，不写文件也不启动浏览器")
    args = parser.parse_args(argv)

    out_dir = Path(args.posters_dir).expanduser().resolve() if args.posters_dir else (Path(args.data_dir).expanduser().resolve() / "posters")
    stats = generate_posters(
        data_dir=args.data_dir,
        posters_dir=out_dir,
        api_base=args.api_base,
        gids=args.gid,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    prefix = "[海报演练 dry-run]" if args.dry_run else "[海报生成]"
    print(f"{prefix} 扫描 {stats['scanned']} | 已有跳过 {stats['skipped']} | 下载原图 {stats['downloaded']} | 新合成 {stats['generated']} | 放弃 {stats['abandoned']} | 目录={out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
