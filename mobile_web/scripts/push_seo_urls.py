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
DEFAULT_CONFIG_FILE = MOBILE_WEB_DIR / "config.local.json"
DEFAULT_SEO_PUSH_SCHEDULE = "*-*-* 03:15:00"


def _parse_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (str, int)):
        low = str(value).strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
    return default


def resolve_config_file(config_file: Optional[Union[Path, str]] = None) -> Path:
    """解析私有配置路径：显式参数 > WEB_CONFIG_FILE > mobile_web/config.local.json。"""
    raw = config_file if config_file not in (None, "") else os.environ.get("WEB_CONFIG_FILE")
    if raw:
        p = Path(str(raw)).expanduser()
        return (p if p.is_absolute() else MOBILE_WEB_DIR / p).resolve()
    return DEFAULT_CONFIG_FILE.resolve()


def load_seo_push_config(config_file: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    """从 config.local.json 的 seo_push 段读取推送配置（单真源，绝不把凭证暴露到命令行）。"""
    explicit = config_file not in (None, "")
    path = resolve_config_file(config_file)
    if not path.is_file():
        if explicit:
            raise FileNotFoundError(f"指定的配置文件不存在: {path}")
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as exc:
        if explicit:
            raise ValueError(f"配置文件不是有效 JSON: {path}") from exc
        return {}
    if not isinstance(data, dict):
        return {}
    raw_block = data.get("seo_push")
    if not isinstance(raw_block, dict):
        return {}

    raw_limit = raw_block.get("baidu_limit", 10)
    try:
        baidu_limit = max(1, int(raw_limit))
    except (TypeError, ValueError):
        baidu_limit = 10

    return {
        "enabled": _parse_bool(raw_block.get("enabled"), default=True),
        "baidu_token": str(raw_block.get("baidu_token") or "").strip(),
        "baidu_limit": baidu_limit,
        "indexnow_key": str(raw_block.get("indexnow_key") or "").strip(),
        "shenma_push_url": str(raw_block.get("shenma_push_url") or "").strip(),
        "schedule": str(raw_block.get("schedule") or DEFAULT_SEO_PUSH_SCHEDULE).strip() or DEFAULT_SEO_PUSH_SCHEDULE,
    }


def _redact_secrets(text: str, secrets: Sequence[str]) -> str:
    redacted = str(text or "")
    for secret in secrets:
        s = str(secret or "").strip()
        if len(s) >= 4 and s in redacted:
            redacted = redacted.replace(s, "***")
    return redacted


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


def _parse_json_dict(raw_text: str) -> Dict[str, Any]:
    try:
        parsed = json.loads(raw_text or "")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def push_indexnow(
    urls: List[str],
    key: str,
    *,
    dry_run: bool = False,
    endpoint: str = "https://api.indexnow.org/indexnow",
) -> Dict[str, Any]:
    """向 IndexNow 推送（同步通知必应、Yandex、Naver 等）。"""
    if not key and not dry_run:
        return {
            "engine": "indexnow",
            "skipped": True,
            "reason": "未配置 seo_push.indexnow_key",
            "summary": "已跳过：未配置 IndexNow 密钥",
        }
    payload = {
        "host": SITE_HOST,
        "key": key or "<INDEXNOW_KEY>",
        "keyLocation": f"{SITE_ORIGIN}/{key or '<INDEXNOW_KEY>'}.txt",
        "urlList": urls,
    }
    if dry_run:
        return {
            "engine": "indexnow",
            "dry_run": True,
            "count": len(urls),
            "endpoint": endpoint,
            "summary": f"预演：将向 IndexNow 推送 {len(urls)} 条 URL",
            "payload": payload,
        }
    res = _http_post(endpoint, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
    res["body"] = _redact_secrets(res.get("body", ""), (key,))
    status = int(res.get("status") or 0)
    if res.get("ok"):
        summary = (
            f"已受理：IndexNow 已接收 {len(urls)} 条 URL（HTTP 202，首次校验密钥并同步通知 Bing/Yandex/Naver）"
            if status == 202
            else f"推送成功：IndexNow 已接收 {len(urls)} 条 URL（HTTP {status}）"
        )
    else:
        summary = f"推送失败：IndexNow 返回 HTTP {status}（{res.get('body') or '网络异常'}）"
    return {"engine": "indexnow", "count": len(urls), "summary": summary, **res}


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
        return {
            "engine": "baidu",
            "skipped": True,
            "reason": "未配置 seo_push.baidu_token",
            "summary": "已跳过：未配置百度推送 Token",
        }
    endpoint = f"http://data.zz.baidu.com/urls?site={urllib.parse.quote(SITE_ORIGIN, safe=':/')}&token={urllib.parse.quote(token or '<TOKEN>', safe='')}"
    if dry_run:
        return {
            "engine": "baidu",
            "dry_run": True,
            "count": len(batch),
            "endpoint": endpoint,
            "summary": f"预演：将向百度推送本批 {len(batch)} 条 URL",
            "urls": batch,
        }
    res = _http_post(endpoint, ("\n".join(batch)).encode("utf-8"), "text/plain; charset=utf-8")
    res["body"] = _redact_secrets(res.get("body", ""), (token,))
    status = int(res.get("status") or 0)
    parsed = _parse_json_dict(res.get("body", ""))
    msg_lower = str(parsed.get("message") or res.get("body") or "").lower()
    is_over_quota = (not res.get("ok")) and status == 400 and ("over quota" in msg_lower)
    if res.get("ok"):
        succ = parsed.get("success", len(batch))
        rem = parsed.get("remain")
        rem_text = f"，今日剩余配额 {rem} 条" if rem is not None else ""
        summary = f"推送成功：百度已接收 {succ} 条 URL{rem_text}"
    elif is_over_quota:
        summary = "今日额度已用完（非故障）：百度返回 over quota，明日配额刷新后自动继续轮推"
    else:
        summary = f"推送失败：百度返回 HTTP {status}（{parsed.get('message') or res.get('body') or '网络异常'}）"
    out: Dict[str, Any] = {"engine": "baidu", "count": len(batch), "summary": summary, **res}
    if is_over_quota:
        out["quota_exhausted"] = True
    return out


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
            "reason": "未配置 seo_push.shenma_push_url（请在 config.local.json 中填写神马/夸克站长后台完整推送地址）",
            "summary": "已跳过：未配置神马/夸克推送 URL",
        }
    if dry_run:
        return {
            "engine": "shenma",
            "dry_run": True,
            "count": len(urls),
            "endpoint": endpoint or "<SHENMA_PUSH_URL>",
            "summary": f"预演：将向神马/夸克推送 {len(urls)} 条 URL",
            "urls": urls,
        }
    if not (endpoint.startswith("https://") or endpoint.startswith("http://")):
        return {
            "engine": "shenma",
            "ok": False,
            "error": "shenma_push_url 必须以 http(s):// 开头",
            "summary": "配置错误：shenma_push_url 必须以 http(s):// 开头",
        }
    res = _http_post(endpoint, ("\n".join(urls)).encode("utf-8"), "text/plain; charset=utf-8")
    res["body"] = _redact_secrets(res.get("body", ""), (endpoint,))
    status = int(res.get("status") or 0)
    summary = (
        f"推送成功：神马/夸克返回 HTTP {status}"
        if res.get("ok")
        else f"推送失败：神马/夸克返回 HTTP {status}（{res.get('body') or '网络异常'}）"
    )
    return {"engine": "shenma", "count": len(urls), "summary": summary, **res}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="向搜索引擎主动推送好价商品 sitemap URL（默认读取 config.local.json 中的 seo_push 配置）")
    parser.add_argument("--config", default="", help="可选：私有配置文件路径（默认读取 mobile_web/config.local.json）")
    parser.add_argument("--sitemap", default="", help="可选：自定义本地 sitemap.xml 路径或 URL；留空直接读取全站动态清单")
    parser.add_argument("--engine", choices=("all", "indexnow", "baidu", "shenma"), default="all", help="推送目标引擎")
    parser.add_argument("--baidu-limit", type=int, default=None, help="百度单次推送上限（默认读配置 seo_push.baidu_limit 或 10）")
    parser.add_argument("--baidu-offset", default="0", help="百度推送起始偏移（支持整数或 auto 自动按天轮推）")
    parser.add_argument("--indexnow-key", default=None, help="可选覆盖：IndexNow 密钥（推荐写在 config.local.json）")
    parser.add_argument("--baidu-token", default=None, help="可选覆盖：百度推送 Token（推荐写在 config.local.json）")
    parser.add_argument("--shenma-url", default=None, help="可选覆盖：神马/夸克推送 URL（推荐写在 config.local.json）")
    parser.add_argument("--dry-run", action="store_true", help="仅预演解析与载荷，不发出网络请求")
    args = parser.parse_args(argv)

    cfg = load_seo_push_config(args.config or None)
    has_cli_override = any(v is not None for v in (args.indexnow_key, args.baidu_token, args.shenma_url))

    if not args.dry_run and not has_cli_override and cfg and not cfg.get("enabled", True):
        print(json.dumps({
            "total_sitemap_urls": 0,
            "skipped": True,
            "reason": "config.local.json 中 seo_push.enabled=false，已跳过本次推送",
            "results": [],
        }, ensure_ascii=False, indent=2))
        return 0

    indexnow_key = (
        str(args.indexnow_key).strip()
        if args.indexnow_key is not None
        else (cfg.get("indexnow_key") or os.environ.get("INDEXNOW_KEY", "").strip())
    )
    baidu_token = (
        str(args.baidu_token).strip()
        if args.baidu_token is not None
        else (cfg.get("baidu_token") or os.environ.get("BAIDU_PUSH_TOKEN", "").strip())
    )
    shenma_url = (
        str(args.shenma_url).strip()
        if args.shenma_url is not None
        else (cfg.get("shenma_push_url") or os.environ.get("SHENMA_PUSH_URL", "").strip())
    )
    baidu_limit = args.baidu_limit if args.baidu_limit is not None else int(cfg.get("baidu_limit", 10))

    # dry-run 下若凭证来自私有配置文件，打印载荷时打码防止终端泄露真实密钥
    dry_indexnow_key = "<CONFIGURED>" if (args.dry_run and args.indexnow_key is None and indexnow_key) else indexnow_key
    dry_baidu_token = "<CONFIGURED>" if (args.dry_run and args.baidu_token is None and baidu_token) else baidu_token
    dry_shenma_url = "<CONFIGURED>" if (args.dry_run and args.shenma_url is None and shenma_url) else shenma_url

    urls = load_urls_from_sitemap(args.sitemap)
    results: List[Dict[str, Any]] = []
    if args.engine in ("all", "indexnow"):
        results.append(push_indexnow(urls, dry_indexnow_key if args.dry_run else indexnow_key, dry_run=args.dry_run))
    if args.engine in ("all", "baidu"):
        results.append(push_baidu(urls, dry_baidu_token if args.dry_run else baidu_token, dry_run=args.dry_run, limit=baidu_limit, offset=args.baidu_offset))
    if args.engine in ("all", "shenma"):
        results.append(push_shenma(urls, dry_shenma_url if args.dry_run else shenma_url, dry_run=args.dry_run))

    print(json.dumps({"total_sitemap_urls": len(urls), "results": results}, ensure_ascii=False, indent=2))
    failed = any(
        not r.get("dry_run")
        and not r.get("skipped")
        and not r.get("ok")
        and not r.get("quota_exhausted")
        for r in results
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
