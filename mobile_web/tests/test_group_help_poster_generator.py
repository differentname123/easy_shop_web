# -*- coding: utf-8 -*-
"""拼多多多人团本地海报独立插件 (`scripts.group_help_poster_generator`) 单元测试。"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Sequence, Tuple

import cv2
import numpy as np
import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "group_help_poster_generator.py"
_SPEC = importlib.util.spec_from_file_location("group_help_poster_generator", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["group_help_poster_generator"] = mod
_SPEC.loader.exec_module(mod)


def _fake_jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0" + b"\x00" * 600


def _fake_png() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 600


def test_qr_data_uri_roundtrip_decode() -> None:
    url_std = "https://mobile.yangkeduo.com/pincard_ask.html?__rp_name=brand_amazing_price_group&group_order_id=3524290109593540042"
    url_short = "https://file-link.pinduoduo.com/pFOuTxKrCT"
    det = cv2.QRCodeDetector()
    for payload in (url_short, url_std):
        uri, css_px = mod.make_qr_image_spec(payload)
        assert css_px >= 240
        raw = base64.b64decode(uri.split(",", 1)[1])
        img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        assert img is not None
        assert img.shape[0] == img.shape[1] == css_px * 2
        decoded, _, _ = det.detectAndDecode(img)
        assert decoded == payload
        assert mod.make_qr_data_uri(payload) == uri

    with pytest.raises(ValueError):
        mod.make_qr_data_uri("")


def test_extract_spec_canonical_qr_url_and_html_layout() -> None:
    now_ts = 1_800_000_000.0
    rec_short = {
        "ok": True,
        "status": "active",
        "group_order_id": "3525684479019302652",
        "pdd_group_order_id": "3525684479019302652",
        "share_text": "U:/⇥EuMQEyNdwuEdq⇤ 拼团\nhttps://file-link.pinduoduo.com/pFOuTxKrCT",
        "h5_join_url": "https://mobile.yangkeduo.com/group7.html?group_order_id=3525684479019302652&refer_share_uin=EXTRA",
        "goods_name": "正宗贝贝南瓜",
        "group_price": 4.72,
        "hd_thumb_url": "https://img.pddpic.com/pumpkin.jpg",
        "remain_people": 2,
        "total_people": 3,
        "expire_time": int(now_ts) + 3600,
    }
    sp_short = mod.extract_spec(rec_short, now_ts=now_ts)
    assert sp_short is not None and sp_short["qr_url"] == "https://file-link.pinduoduo.com/pFOuTxKrCT"

    rec_group7 = dict(rec_short, share_text="1:/⇥jP1ayNcVGYN7f⇤ 拼团")
    sp_g7 = mod.extract_spec(rec_group7, now_ts=now_ts)
    assert sp_g7 is not None and sp_g7["qr_url"] == "https://mobile.yangkeduo.com/group7.html?group_order_id=3525684479019302652"

    html_doc = mod.build_poster_html(sp_short, "data:image/png;base64,AA==", "data:image/png;base64,BB==", qr_css_px=259, now_ts=now_ts)
    assert 'alt="参团二维码"' in html_doc
    assert "width:259px;height:259px" in html_doc


def test_extract_spec_fail_closed_and_subject_group() -> None:
    now_ts = 1_800_000_000.0
    base = {
        "ok": True,
        "status": "active",
        "group_order_id": "tok_OK1",
        "pdd_group_order_id": "3524290109593540042",
        "goods_name": "正常拼团商品",
        "group_price": 14.5,
        "hd_thumb_url": "https://img.pddpic.com/ok.jpg",
        "remain_people": 1,
        "expire_time": int(now_ts) + 3600,
    }
    assert mod.extract_spec(base, now_ts=now_ts) is not None
    assert mod.extract_spec(dict(base, ok=False), now_ts=now_ts) is None
    assert mod.extract_spec(dict(base, status="full"), now_ts=now_ts) is None
    assert mod.extract_spec(dict(base, status="expired"), now_ts=now_ts) is None
    assert mod.extract_spec(dict(base, expire_time=int(now_ts) - 10), now_ts=now_ts) is None
    assert mod.extract_spec(dict(base, remain_people=0), now_ts=now_ts) is None
    assert mod.extract_spec(dict(base, group_order_id="tok_X", pdd_group_order_id=""), now_ts=now_ts) is None
    assert mod.extract_spec(dict(base, goods_name="正在识别商品名称..."), now_ts=now_ts) is None
    assert mod.extract_spec(dict(base, group_price=None), now_ts=now_ts) is None
    assert mod.extract_spec(dict(base, hd_thumb_url=""), now_ts=now_ts) is None

    # 主题多商品团 (goodsInfo 为空，顶层有规范字段) + 数字主键兼容
    subj = mod.extract_spec({
        "ok": True,
        "status": "active",
        "group_order_id": "3524276069153012359",
        "goods_name": "汕和臻丸 潮汕牛肉丸",
        "group_price": 14.1,
        "hd_thumb_url": "https://img.pddpic.com/meatball.jpeg",
        "pdd_raw": {"goodsInfo": {}, "groupInfo": {"groupOrderId": "3524276069153012359"}},
    }, now_ts=now_ts)
    assert subj is not None and "group_order_id=3524276069153012359" in subj["qr_url"]


def test_generate_posters_download_synthesize_skip_abandon_and_prune(tmp_path: Path) -> None:
    data_dir = tmp_path / "rt"
    rec_dir = data_dir / "records"
    posters_dir = data_dir / "posters"
    rec_dir.mkdir(parents=True)

    (rec_dir / "3524000000000000001.json").write_text(json.dumps({
        "ok": True,
        "status": "active",
        "entry_type": "poster",
        "group_order_id": "3524000000000000001",
    }), encoding="utf-8")
    (rec_dir / "tok_SYN1.json").write_text(json.dumps({
        "ok": True,
        "status": "active",
        "entry_type": "token",
        "group_order_id": "tok_SYN1",
        "pdd_group_order_id": "3524290109593540042",
        "goods_name": "乐事薯片组合装",
        "group_price": 12.9,
        "hd_thumb_url": "https://img.pddpic.com/thumb.jpg",
        "remain_people": 1,
        "total_people": 3,
    }), encoding="utf-8")
    (rec_dir / "tok_BAD1.json").write_text(json.dumps({
        "ok": True,
        "status": "active",
        "group_order_id": "tok_BAD1",
        "pdd_group_order_id": "3524290109593540043",
        "goods_name": "缺主图商品",
        "group_price": 9.9,
        "hd_thumb_url": "",
    }), encoding="utf-8")

    class _FakeResp:
        def __init__(self, code: int, content: bytes) -> None:
            self.status_code = code
            self.content = content

    class _FakeSess:
        def get(self, url: str, **_kw: Any) -> _FakeResp:
            if "/poster/3524000000000000001" in url or "thumb.jpg" in url:
                return _FakeResp(200, _fake_jpeg())
            return _FakeResp(404, b"")

    render_calls: List[int] = []

    def _fake_render(jobs: Sequence[Tuple[Path, str]]) -> int:
        render_calls.append(len(jobs))
        for out_png, html_doc in jobs:
            assert 'alt="参团二维码"' in html_doc
            out_png.parent.mkdir(parents=True, exist_ok=True)
            out_png.write_bytes(_fake_png())
        return len(jobs)

    posters_dir.mkdir(parents=True, exist_ok=True)
    old_file = posters_dir / "old_group.png"
    old_file.write_bytes(_fake_png())
    import time as _time
    now_ts = _time.time()
    os.utime(old_file, (now_ts - 9 * 86400, now_ts - 9 * 86400))

    st1 = mod.generate_posters(data_dir=data_dir, retention_days=7, render_fn=_fake_render, session=_FakeSess(), now_ts=now_ts)  # type: ignore[arg-type]
    assert st1 == {"scanned": 3, "skipped": 0, "downloaded": 1, "generated": 1, "abandoned": 1}
    assert (posters_dir / "3524000000000000001.jpg").is_file()
    assert (posters_dir / "tok_SYN1.png").is_file()
    assert not (posters_dir / "tok_BAD1.png").exists()
    assert not old_file.exists()

    # 已有直接跳过且 0 次调用渲染；force=True 重新生成
    render_calls.clear()
    st2 = mod.generate_posters(data_dir=data_dir, render_fn=_fake_render, session=_FakeSess(), now_ts=now_ts)  # type: ignore[arg-type]
    assert st2["skipped"] == 2 and st2["abandoned"] == 1 and render_calls == []

    st3 = mod.generate_posters(data_dir=data_dir, force=True, render_fn=_fake_render, session=_FakeSess(), now_ts=now_ts)  # type: ignore[arg-type]
    assert st3["downloaded"] == 1 and st3["generated"] == 1 and render_calls == [1]

    # 没有验证过的数字团号时 Fail-Closed，绝不直接使用无团号的短链出图
    assert mod.extract_spec({
        "ok": True,
        "status": "active",
        "group_order_id": "tok_NOGID",
        "short_url": "https://file-link.pinduoduo.com/pFOuTxKrCT",
        "goods_name": "测试商品",
        "group_price": 9.9,
        "hd_thumb_url": "https://img.pddpic.com/a.jpg",
    }) is None
