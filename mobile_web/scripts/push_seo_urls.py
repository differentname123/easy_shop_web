# -*- coding: utf-8 -*-
"""读取动态 Sitemap URL 并主动推送至 Bing IndexNow、百度普通收录 API 与神马站长平台。"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

MOBILE_WEB_DIR = Path(__file__).resolve().parent.parent
if str(MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(MOBILE_WEB_DIR))

SITE_HOST = "www.shop.easyeverything.cn"
SITE_ORIGIN = f"https://{SITE_HOST}"


def load_default_sitemap_urls() -> List[str]:
    """单一真源：直接读取 services.seo_ssr 的全站规范 URL 列表。"""
    from services.seo_ssr import get_all_sitemap_urls

    return get_all_sitemap_urls()


def _parse_sitemap_xml_text(xml_text: str) -> List[str]:
    root = ET.fromstring(xml_text)
    urls: List[str] = []
    seen = set()
    for elem in root.iter():
        if elem.tag.endswith("loc") and elem.text:
            url = elem.text.strip()
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def load_urls_from_sitemap(sitemap_source: Optional[Union[Path, str]] = None) -> List[str]:
    """从默认 SSOT、本地 sitemap.xml 或远程 sitemap URL 提取去重后的合法 URL 列表。"""
    if sitemap_source is None or not str(sitemap_source).strip():
        return load_default_sitemap_urls()
    raw = str(sitemap_source).strip()
    if raw.startswith(("http://", "https://")):
        req = urllib.request.Request(raw, headers={"User-Agent": "EasyShop-SEO-Push/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _parse_sitemap_xml_text(resp.read().decode("utf-8", errors="replace"))
    sitemap_path = Path(raw)
    if not sitemap_path.is_file():
        raise FileNotFoundError(f"sitemap 不存在: {sitemap_path}")
    return _parse_sitemap_xml_text(sitemap_path.read_text(encoding="utf-8"))


def _http_post(url: str, body: bytes, content_type: str, timeout: int = 15) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": content_type,
            "User-Agent": "EasyShop-SEO-Push/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"ok": True, "status": resp.status, "body": resp.read().decode("utf-8", errors="replace")}
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return {"ok": False, "status": exc.code, "body": err_text}
    except Exception as exc:
        return {"ok": False, "status": 0, "body": str(exc)}


def push_indexnow(
    urls: List[str],
    key: str,
    *,
    dry_run: bool = False,
    endpoint: str = "https://api.indexnow.org/indexnow",
) -> Dict[str, Any]:
    """向 IndexNow 推送（同步通知必应、Yandex、Naver 等）。"""
    if not key and not dry_run:
        return {"engine": "indexnow", "skipped": True, "reason": "缺少 INDEXNOW_KEY"}
    payload = {
        "host": SITE_HOST,
        "key": key or "<INDEXNOW_KEY>",
        "keyLocation": f"{SITE_ORIGIN}/{key or '<INDEXNOW_KEY>'}.txt",
        "urlList": urls,
    }
    if dry_run:
        return {"engine": "indexnow", "dry_run": True, "count": len(urls), "endpoint": endpoint, "payload": payload}
    res = _http_post(endpoint, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
    return {"engine": "indexnow", "count": len(urls), **res}


def select_baidu_batch(
    urls: Sequence[str],
    *,
    limit: int = 10,
    offset: Union[int, str] = 0,
    now: Optional[datetime] = None,
) -> List[str]:
    """选取本次推送给百度的 URL 批次；offset='auto' 时按年内天数自动轮换并支持跨尾回绕。"""
    if not urls:
        return []
    batch_size = max(1, min(int(limit), len(urls)))
    raw_offset = str(offset).strip().lower()
    if raw_offset == "auto":
        current_dt = now or datetime.now()
        day_of_year = current_dt.timetuple().tm_yday
        start = (day_of_year * batch_size) % len(urls)
        picked: List[str] = []
        for idx in range(batch_size):
            picked.append(urls[(start + idx) % len(urls)])
        return picked
    start = max(0, int(raw_offset or 0))
    return list(urls[start : start + batch_size])


def push_baidu(
    urls: List[str],
    token: str,
    *,
    dry_run: bool = False,
    limit: int = 10,
    offset: Union[int, str] = 0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """向百度搜索资源平台普通收录接口推送（新站每日配额常为 10 条）。"""
    batch = select_baidu_batch(urls, limit=limit, offset=offset, now=now)
    if not token and not dry_run:
        return {"engine": "baidu", "skipped": True, "reason": "缺少 BAIDU_PUSH_TOKEN"}
    endpoint = f"http://data.zz.baidu.com/urls?site={urllib.parse.quote(SITE_ORIGIN, safe=':/')}&token={urllib.parse.quote(token or '<TOKEN>', safe='')}"
    if dry_run:
        return {"engine": "baidu", "dry_run": True, "count": len(batch), "endpoint": endpoint, "urls": batch}
    res = _http_post(endpoint, ("\n".join(batch)).encode("utf-8"), "text/plain; charset=utf-8")
    return {"engine": "baidu", "count": len(batch), **res}


def push_shenma(
    urls: List[str],
    push_url: str,
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """向神马/夸克站长平台数据推送接口提交 URL（直接粘贴后台完整推送地址）。"""
    endpoint = str(push_url or "").strip()
    if not endpoint and not dry_run:
        return {
            "engine": "shenma",
            "skipped": True,
            "reason": "请在神马/夸克站长后台复制完整数据推送 URL，并传入 --shenma-url 或 SHENMA_PUSH_URL",
        }
    if dry_run:
        return {
            "engine": "shenma",
            "dry_run": True,
            "count": len(urls),
            "endpoint": endpoint or "<SHENMA_PUSH_URL>",
            "urls": urls,
        }
    if not (endpoint.startswith("https://") or endpoint.startswith("http://")):
        return {"engine": "shenma", "ok": False, "error": "SHENMA_PUSH_URL 必须以 http(s):// 开头"}
    res = _http_post(endpoint, ("\n".join(urls)).encode("utf-8"), "text/plain; charset=utf-8")
    return {"engine": "shenma", "count": len(urls), **res}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="向搜索引擎主动推送好价商品 sitemap URL")
    parser.add_argument("--sitemap", default="", help="可选：自定义本地 sitemap.xml 路径或 URL；留空直接读取全站动态清单")
    parser.add_argument("--engine", choices=("all", "indexnow", "baidu", "shenma"), default="all", help="推送目标引擎")
    parser.add_argument("--baidu-limit", type=int, default=10, help="百度单次推送上限（默认 10）")
    parser.add_argument("--baidu-offset", default="0", help="百度推送起始偏移（支持整数或 auto 自动按天轮推）")
    parser.add_argument("--indexnow-key", default=os.environ.get("INDEXNOW_KEY", ""), help="IndexNow 32位密钥")
    parser.add_argument("--baidu-token", default=os.environ.get("BAIDU_PUSH_TOKEN", ""), help="百度推送 Token")
    parser.add_argument("--shenma-url", default=os.environ.get("SHENMA_PUSH_URL", ""), help="神马/夸克站长后台完整数据推送 URL")
    parser.add_argument("--dry-run", action="store_true", help="仅预演解析与载荷，不发出网络请求")
    args = parser.parse_args(argv)

    urls = load_urls_from_sitemap(args.sitemap)
    results: List[Dict[str, Any]] = []
    if args.engine in ("all", "indexnow"):
        results.append(push_indexnow(urls, args.indexnow_key, dry_run=args.dry_run))
    if args.engine in ("all", "baidu"):
        results.append(push_baidu(urls, args.baidu_token, dry_run=args.dry_run, limit=args.baidu_limit, offset=args.baidu_offset))
    if args.engine in ("all", "shenma"):
        results.append(push_shenma(urls, args.shenma_url, dry_run=args.dry_run))

    print(json.dumps({"total_sitemap_urls": len(urls), "results": results}, ensure_ascii=False, indent=2))
    failed = any(not r.get("dry_run") and not r.get("skipped") and not r.get("ok") for r in results)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
