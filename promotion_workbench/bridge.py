# -*- coding: utf-8 -*-
"""
`promotion_workbench` 外部依赖隔离桥接层。
============================================
1. 独立接入 `mobile_web` 只读 MongoDB 商品库与 `model_api` AI 网关；
2. 不依赖或导入 `xianyu_workbench`，未来迁移到独立仓库时只需替换本文件。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, Optional, Tuple
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parents[1]
MOBILE_WEB_DIR = REPO_ROOT / "mobile_web"
DEFAULT_SITE_URL = "https://www.shop.easyeverything.cn"


def ensure_mobile_web_on_path() -> None:
    """将 `mobile_web` 与仓库根目录置于 `sys.path` 前列以便导入其基础设施模块。"""
    mw = str(MOBILE_WEB_DIR)
    rr = str(REPO_ROOT)
    for p in (rr, mw):
        if p in sys.path:
            sys.path.remove(p)
        if Path(p).is_dir():
            sys.path.insert(0, p)


def open_mobile_web_mongo() -> Tuple[Any, Callable[[], None]]:
    """只读打开 `mobile_web` 的 MongoDB 数据库连接，返回 `(db, close_fn)`。"""
    ensure_mobile_web_on_path()
    from infrastructure.mongo import gen_db_object  # type: ignore[import-not-found]

    mongo_base = gen_db_object()
    return mongo_base.db, mongo_base.close


def build_site_detail_url(
    platform: str,
    product_id: str,
    goods_sign: str = "",
    base_url: str = DEFAULT_SITE_URL,
) -> str:
    """复用主站 `encode_item_code` 生成官网商品详情链接（若不可用则返回空串）。"""
    try:
        ensure_mobile_web_on_path()
        from public_boundary import encode_item_code  # type: ignore[import-not-found]

        target = str(product_id or goods_sign or "").strip()
        if not platform or not target:
            return ""
        code = str(encode_item_code(platform, target) or "").strip()
        if not code:
            return ""
        base = str(base_url or DEFAULT_SITE_URL).strip().rstrip("/")
        return f"{base}/detail?item={urllib.parse.quote(code, safe='')}"
    except Exception:
        return ""


def call_llm(
    prompt: str,
    *,
    preset_model_group: str = "medium",
    timeout: float = 90.0,
    max_retries_per_model: int = 2,
) -> Dict[str, Any]:
    """统一调用仓库现有云端多模型调度客户端 `model_api.generate_content`。"""
    ensure_mobile_web_on_path()
    from infrastructure.ai_api.model_api import generate_content  # type: ignore[import-not-found]

    return generate_content(
        prompt=prompt,
        preset_model_group=preset_model_group,
        timeout=timeout,
        stop_on_timeout=False,
        max_retries_per_model=max_retries_per_model,
    )


def parse_llm_json_safe(raw_text: str) -> Any:
    """解析大模型 JSON 输出，优先使用主站容错解析器。"""
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("AI 返回内容为空")
    try:
        ensure_mobile_web_on_path()
        from infrastructure.ai_api.json_parser import parse_llm_json  # type: ignore[import-not-found]

        return parse_llm_json(text)
    except ImportError:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
        try:
            return json.loads(cleaned)
        except Exception as exc:
            m = re.search(r"\{[\s\S]*\}", cleaned)
            if m:
                return json.loads(m.group(0))
            raise ValueError(f"无法解析 AI JSON 输出: {cleaned[:120]!r}") from exc
