# -*- coding: utf-8 -*-
"""读取 sitemap.xml 并主动推送 URL 至 Bing IndexNow、百度普通收录 API 与神马站长平台。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

SITE_HOST = "www.shop.easyeverything.cn"
SITE_ORIGIN = f"https://{SITE_HOST}"
PUBLIC_SITEMAP = Path("/var/www/easyshop_public/seo/sitemap.xml")
REPO_DEFAULT_SITEMAP = Path(__file__).resolve().parent.parent / "static" / "seo" / "sitemap.xml"


def _resolve_default_sitemap() -> Path:
    return PUBLIC_SITEMAP if PUBLIC_SITEMAP.is_file() else REPO_DEFAULT_SITEMAP


DEFAULT_SITEMAP = _resolve_default_sitemap()


def load_urls_from_sitemap(sitemap_path: Path) -> List[str]:
    """从标准 sitemap.xml 提取去重后的合法 URL 列表。"""
    if not sitemap_path.is_file():
        raise FileNotFoundError(f"sitemap 不存在: {sitemap_path}")
    tree = ET.parse(sitemap_path)
    root = tree.getroot()
    urls: List[str] = []
    seen = set()
    for elem in root.iter():
        if elem.tag.endswith("loc") and elem.text:
            url = elem.text.strip()
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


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


def push_baidu(
    urls: List[str],
    token: str,
    *,
    dry_run: bool = False,
    limit: int = 10,
) -> Dict[str, Any]:
    """向百度搜索资源平台普通收录接口推送（新站每日配额常为 10 条）。"""
    batch = urls[: max(1, int(limit))]
    if not token and not dry_run:
        return {"engine": "baidu", "skipped": True, "reason": "缺少 BAIDU_PUSH_TOKEN"}
    endpoint = f"http://data.zz.baidu.com/urls?site={urllib.parse.quote(SITE_ORIGIN, safe='')}&token={urllib.parse.quote(token or '<TOKEN>', safe='')}"
    if dry_run:
        return {"engine": "baidu", "dry_run": True, "count": len(batch), "urls": batch}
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
    parser.add_argument("--sitemap", type=Path, default=DEFAULT_SITEMAP, help="sitemap.xml 路径")
    parser.add_argument("--engine", choices=("all", "indexnow", "baidu", "shenma"), default="all", help="推送目标引擎")
    parser.add_argument("--baidu-limit", type=int, default=10, help="百度单次推送上限（默认 10）")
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
        results.append(push_baidu(urls, args.baidu_token, dry_run=args.dry_run, limit=args.baidu_limit))
    if args.engine in ("all", "shenma"):
        results.append(push_shenma(urls, args.shenma_url, dry_run=args.dry_run))

    print(json.dumps({"total_sitemap_urls": len(urls), "results": results}, ensure_ascii=False, indent=2))
    failed = any(not r.get("dry_run") and not r.get("skipped") and not r.get("ok") for r in results)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
