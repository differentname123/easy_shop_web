# -*- coding: utf-8 -*-
"""拼多多多人团互助独立模块单元测试与端到端闭环验证（全内存离线测试，无外部依赖）。"""
import base64
import io
import json
import re
from copy import deepcopy
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from api import group_help as group_help_api
from main import create_app
from models.group_help import (
    GROUP_STATUS_ACTIVE,
    GROUP_STATUS_EXPIRED,
    GROUP_STATUS_FULL,
    PARSE_STATUS_PARSED,
    PARSE_STATUS_PENDING,
)
from repositories.group_help_repo import GroupHelpRepository
from services.group_help_service import (
    GroupHelpService,
    decode_qr_from_image_bytes,
)


class _MemoryCursor:
    def __init__(self, docs):
        self.docs = list(docs)
        self.offset = 0
        self.limit_n = None

    def sort(self, key_or_list, direction=None):
        if isinstance(key_or_list, str):
            specs = [(key_or_list, direction or 1)]
        else:
            specs = list(key_or_list)
        for key, dir_val in reversed(specs):
            self.docs.sort(
                key=lambda d, k=key: (0, 0) if d.get(k) is None else (1, d.get(k)),
                reverse=(dir_val < 0),
            )
        return self

    def skip(self, n):
        self.offset = int(n)
        return self

    def limit(self, n):
        self.limit_n = int(n)
        return self

    def __iter__(self):
        end = None if self.limit_n is None else (self.offset + self.limit_n)
        return iter(deepcopy(self.docs[self.offset : end]))


class _MemoryCollection:
    def __init__(self):
        self.docs = []
        self.indexes = []

    def create_index(self, keys, **kwargs):
        self.indexes.append((keys, kwargs))

    @staticmethod
    def _get_field(doc, key):
        cur = doc
        for part in key.split("."):
            if not isinstance(cur, dict):
                return None
            cur = cur.get(part)
        return cur

    @classmethod
    def _match(cls, doc, query):
        for k, v in query.items():
            if k == "$and":
                if not all(cls._match(doc, sub) for sub in v):
                    return False
                continue
            if k == "$or":
                if not any(cls._match(doc, sub) for sub in v):
                    return False
                continue
            val = cls._get_field(doc, k) if "." in k else doc.get(k)
            if isinstance(v, dict):
                if "$lt" in v and not (val is not None and val < v["$lt"]):
                    return False
                if "$lte" in v and not (val is not None and val <= v["$lte"]):
                    return False
                if "$gt" in v and not (val is not None and val > v["$gt"]):
                    return False
                if "$gte" in v and not (val is not None and val >= v["$gte"]):
                    return False
                if "$in" in v and val not in v["$in"]:
                    return False
                if "$nin" in v and val in v["$nin"]:
                    return False
                if "$ne" in v and val == v["$ne"]:
                    return False
                if "$not" in v:
                    sub_v = v["$not"]
                    if isinstance(sub_v, dict):
                        if "$gte" in sub_v and val is not None and val >= sub_v["$gte"]:
                            return False
                        if "$gt" in sub_v and val is not None and val > sub_v["$gt"]:
                            return False
                if "$regex" in v:
                    flags = re.IGNORECASE if "i" in v.get("$options", "") else 0
                    pat = re.compile(v["$regex"], flags)
                    if isinstance(val, list):
                        if not any(isinstance(item, str) and pat.search(item) for item in val):
                            return False
                    elif not (isinstance(val, str) and pat.search(val)):
                        return False
            else:
                if val != v:
                    return False
        return True

    @staticmethod
    def _apply_update(doc, update):
        if "$set" in update:
            for k, v in update["$set"].items():
                if "." in k:
                    parts = k.split(".")
                    cur = doc
                    for p in parts[:-1]:
                        if p not in cur or not isinstance(cur[p], dict):
                            cur[p] = {}
                        cur = cur[p]
                    cur[parts[-1]] = deepcopy(v)
                else:
                    doc[k] = deepcopy(v)
        if "$inc" in update:
            for k, v in update["$inc"].items():
                if "." in k:
                    parts = k.split(".")
                    cur = doc
                    for p in parts[:-1]:
                        if p not in cur or not isinstance(cur[p], dict):
                            cur[p] = {}
                        cur = cur[p]
                    cur[parts[-1]] = (cur.get(parts[-1]) or 0) + v
                else:
                    doc[k] = (doc.get(k) or 0) + v
        if "$addToSet" in update:
            for k, v in update["$addToSet"].items():
                cur_list = doc.get(k)
                if not isinstance(cur_list, list):
                    cur_list = []
                    doc[k] = cur_list
                if v not in cur_list:
                    cur_list.append(deepcopy(v))

    @staticmethod
    def _project_doc(doc, projection):
        res = deepcopy(doc)
        if projection is None:
            res.pop("_id", None)
            return res
        if all(v == 0 for v in projection.values()):
            for k in projection:
                res.pop(k, None)
            return res
        out = {}
        if projection.get("_id", 1) != 0 and "_id" in res:
            out["_id"] = res["_id"]
        for k, flag in projection.items():
            if k != "_id" and flag and k in res:
                out[k] = res[k]
        return out

    def find_one(self, query, projection=None):
        for d in self.docs:
            if self._match(d, query):
                return self._project_doc(d, projection)
        return None

    def insert_one(self, doc):
        self.docs.append(deepcopy(doc))

    def find(self, query, projection=None):
        matched = [self._project_doc(d, projection) for d in self.docs if self._match(d, query)]
        return _MemoryCursor(matched)

    def count_documents(self, query):
        return sum(1 for d in self.docs if self._match(d, query))

    @classmethod
    def _eval_expr(cls, doc, expr):
        if isinstance(expr, str) and expr.startswith("$"):
            return cls._get_field(doc, expr[1:])
        if isinstance(expr, dict):
            if "$ifNull" in expr:
                field_expr, fallback = expr["$ifNull"]
                val = cls._eval_expr(doc, field_expr)
                return cls._eval_expr(doc, fallback) if val is None else val
            if "$in" in expr:
                needle_expr, haystack_expr = expr["$in"]
                return cls._eval_expr(doc, needle_expr) in cls._eval_expr(doc, haystack_expr)
            if "$and" in expr:
                return all(bool(cls._eval_expr(doc, sub)) for sub in (expr["$and"] or []))
            if "$gt" in expr:
                lhs, rhs = expr["$gt"]
                lv = cls._eval_expr(doc, lhs)
                rv = cls._eval_expr(doc, rhs)
                return lv is not None and rv is not None and lv > rv
            if "$gte" in expr:
                lhs, rhs = expr["$gte"]
                lv = cls._eval_expr(doc, lhs)
                rv = cls._eval_expr(doc, rhs)
                return lv is not None and rv is not None and lv >= rv
            if "$cond" in expr:
                cond_expr, then_expr, else_expr = expr["$cond"]
                return cls._eval_expr(doc, then_expr) if cls._eval_expr(doc, cond_expr) else cls._eval_expr(doc, else_expr)
        return expr

    def aggregate(self, pipeline):
        docs = [deepcopy(d) for d in self.docs]
        for stage in pipeline:
            if "$match" in stage:
                docs = [d for d in docs if self._match(d, stage["$match"])]
            elif "$addFields" in stage:
                for d in docs:
                    for k, expr in stage["$addFields"].items():
                        d[k] = self._eval_expr(d, expr)
            elif "$sort" in stage:
                for key, dir_val in reversed(list(stage["$sort"].items())):
                    docs.sort(
                        key=lambda d, k=key: (0, 0) if d.get(k) is None else (1, d.get(k)),
                        reverse=(dir_val < 0),
                    )
            elif "$skip" in stage:
                docs = docs[int(stage["$skip"]) :]
            elif "$limit" in stage:
                docs = docs[: int(stage["$limit"])]
            elif "$project" in stage:
                docs = [self._project_doc(d, stage["$project"]) for d in docs]
            else:
                raise NotImplementedError(f"Unsupported aggregate stage: {list(stage.keys())}")
        return docs

    def find_one_and_update(self, query, update, projection=None, return_document=None):
        import copy
        from pymongo import ReturnDocument
        for d in self.docs:
            if self._match(d, query):
                before = copy.deepcopy(d) if return_document == ReturnDocument.BEFORE else None
                self._apply_update(d, update)
                return self._project_doc(before if before is not None else d, projection)
        return None

    def update_one(self, query, update):
        for d in self.docs:
            if self._match(d, query):
                self._apply_update(d, update)
                return SimpleNamespace(acknowledged=True, matched_count=1, modified_count=1)
        return SimpleNamespace(acknowledged=True, matched_count=0, modified_count=0)

    def update_many(self, query, update):
        count = 0
        for d in self.docs:
            if self._match(d, query):
                self._apply_update(d, update)
                count += 1
        return SimpleNamespace(modified_count=count)

    def delete_one(self, query):
        for i, d in enumerate(self.docs):
            if self._match(d, query):
                self.docs.pop(i)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)


class _MemoryDB:
    def __init__(self):
        self.collections = {}

    def get_collection(self, name):
        if name not in self.collections:
            self.collections[name] = _MemoryCollection()
        return self.collections[name]


def _make_poster_image_bytes(qr_text: str = "", poster_size=(750, 1200), position: str = "bottom_right") -> bytes:
    """生成模拟拼多多多人团分享海报图（支持二维码位于左上角、正中间或右下角等任意位置）。"""
    w, h = poster_size
    canvas = np.full((h, w, 3), 245, dtype=np.uint8)
    canvas[40:640, 40 : w - 40] = (220, 230, 240)

    if qr_text:
        encoder = cv2.QRCodeEncoder_create()
        qr_mat = encoder.encode(qr_text)
        qr_h, qr_w = qr_mat.shape[:2]
        scale = 6
        qr_resized = cv2.resize(qr_mat, (qr_w * scale, qr_h * scale), interpolation=cv2.INTER_NEAREST)
        qr_rgb = cv2.cvtColor(qr_resized, cv2.COLOR_GRAY2RGB)
        rh, rw = qr_rgb.shape[:2]
        if position == "top_left":
            y0, x0 = 60, 60
        elif position == "center":
            y0, x0 = (h - rh) // 2, (w - rw) // 2
        else:
            y0, x0 = h - rh - 80, w - rw - 60
        canvas[y0 : y0 + rh, x0 : x0 + rw] = qr_rgb

    pil_img = Image.fromarray(canvas)
    buf = io.BytesIO()
    pil_img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def test_qr_decoder_detects_qr_in_any_position_and_rejects_blank():
    short_url = "https://file-link.pinduoduo.com/ntkk9Kybjt"
    for pos in ("bottom_right", "top_left", "center"):
        img_bytes = _make_poster_image_bytes(short_url, position=pos)
        assert decode_qr_from_image_bytes(img_bytes) == short_url
    assert decode_qr_from_image_bytes(_make_poster_image_bytes("")) == ""


def test_group_help_full_closed_loop(tmp_path, monkeypatch):
    """验证：二维码上传 -> 307免登录核验入库(pending) -> 定时任务调用大模型解析 -> 搜索与详情 -> 用户共创维护状态 -> 24h过期下线。"""
    repo = GroupHelpRepository(db_instance=_MemoryDB())

    redirect_loc = (
        "https://mobile.yangkeduo.com/group7.html"
        "?group_order_id=3495229659187101111"
        "&refer_share_channel=group_short_link"
        "&refer_share_uin=X4SHUDVGMG7HGQBVER6XRAMGHI_GEXDA"
        "&refer_share_id=83399013-a694-4d61-b7f4-dee941136d45"
    )

    def fake_http_get(url, headers=None, allow_redirects=False, timeout=8):
        assert url == "https://file-link.pinduoduo.com/ntkk9Kybjt"
        assert allow_redirects is False
        return SimpleNamespace(
            status_code=307,
            headers={"Location": redirect_loc},
            text="",
        )

    ai_calls = []

    def fake_ai_generator(prompt, file_paths=None, **kwargs):
        ai_calls.append({"prompt": prompt, "file_paths": file_paths})
        return {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": True,
                    "goods_name": "维达超韧抽纸3层130抽24包整箱装家用实惠装",
                    "keywords": ["维达", "抽纸", "纸巾", "24包"],
                    "group_price": 26.9,
                    "original_price": 39.9,
                    "total_people": 3,
                    "remain_people": 2,
                    "remaining_seconds": 72000,
                },
                ensure_ascii=False,
            ),
        }

    service = GroupHelpService(
        repo=repo,
        poster_dir=tmp_path / "posters",
        http_get=fake_http_get,
        ai_generator=fake_ai_generator,
    )
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    import config
    import main as main_module
    from dataclasses import replace
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 1. 访问独立前端页面
        page_resp = client.get("/group_help")
        assert page_resp.status_code == 200
        assert "多人团互助" in page_resp.text

        # 2. 上传无二维码图片 -> 报错拦截
        no_qr_b64 = base64.b64encode(_make_poster_image_bytes("")).decode("ascii")
        bad_resp = client.post("/api/group_help/upload", json={"image_base64": no_qr_b64})
        assert bad_resp.status_code == 400
        assert "未在图片中识别到二维码" in bad_resp.json()["error_msg"]

        # 3. 上传非拼多多二维码图片 -> 报错拦截
        other_qr_b64 = base64.b64encode(_make_poster_image_bytes("https://example.com/test")).decode("ascii")
        other_resp = client.post("/api/group_help/upload", json={"image_base64": other_qr_b64})
        assert other_resp.status_code == 400
        assert "拼多多" in other_resp.json()["error_msg"]

        # 4. 上传真实的拼多多拼团二维码海报 -> 立即同步识别二维码并通过 307 提取 group_order_id 入库
        valid_b64 = base64.b64encode(
            _make_poster_image_bytes("https://file-link.pinduoduo.com/ntkk9Kybjt")
        ).decode("ascii")
        up_resp = client.post("/api/group_help/upload", json={"image_base64": f"data:image/jpeg;base64,{valid_b64}"})
        assert up_resp.status_code == 200
        up_data = up_resp.json()
        assert up_data["status"] == "success"
        assert up_data["is_new"] is True
        assert up_data["owner_token"]
        owner_token = up_data["owner_token"]
        assert up_data["data"]["group_order_id"] == "3495229659187101111"
        assert up_data["data"]["parse_status"] == PARSE_STATUS_PENDING
        assert "pinduoduo://com.xunmeng.pinduoduo/group7.html?group_order_id=3495229659187101111" in up_data["data"]["app_wake_url"]

        # 5. 大模型尚未执行前：前台列表不展示半成品，但返回 pending_count = 1
        list_before = client.get("/api/group_help/list").json()["data"]
        assert list_before["items"] == []
        assert list_before["pending_count"] == 1

        # 6. 触发后台定时任务：调用大模型识别图片并更新数据表为 parsed
        batch_stats = service.process_pending_batch(batch_size=2)
        assert batch_stats["parsed"] == 1
        assert len(ai_calls) == 1

        # 7. 大模型解析完成后：列表可正常展示并支持关键词搜索（绝不对外泄露 owner_token）
        list_after = client.get("/api/group_help/list").json()["data"]
        assert list_after["pending_count"] == 0
        assert len(list_after["items"]) == 1
        item = list_after["items"][0]
        assert "owner_token" not in item
        assert item["parse_status"] == PARSE_STATUS_PARSED
        assert item["group_status"] == GROUP_STATUS_ACTIVE
        assert item["goods_name"] == "维达超韧抽纸3层130抽24包整箱装家用实惠装"
        assert item["group_price"] == 26.9
        assert item["total_people"] == 3
        assert item["remain_people"] == 2

        # 搜索命中测试
        search_hit = client.get("/api/group_help/list", params={"keyword": "维达 抽纸"}).json()["data"]
        assert len(search_hit["items"]) == 1
        search_miss = client.get("/api/group_help/list", params={"keyword": "苹果手机"}).json()["data"]
        assert len(search_miss["items"]) == 0

        # 海报图片读取测试
        poster_resp = client.get("/api/group_help/poster/3495229659187101111")
        assert poster_resp.status_code == 200
        assert poster_resp.headers["content-type"] == "image/jpeg"

        # 8. 记录跳转点击
        click_resp = client.post("/api/group_help/click/3495229659187101111").json()
        assert click_resp["data"]["click_count"] == 1

        # 9. 用户共创状态维护测试
        # (a) 匿名用户反馈“我已参团”（当前还差 2 人，不触发下架） -> 免登录直接从 2 减为 1
        fb1 = client.post(
            "/api/group_help/feedback/3495229659187101111",
            json={"action": "joined_one"},
        ).json()
        assert fb1["data"]["remain_people"] == 1
        assert fb1["data"]["group_status"] == GROUP_STATUS_ACTIVE

        # 此时在“仅差1人 (almost)”筛选下可被搜出
        almost_list = client.get("/api/group_help/list", params={"filter_mode": "almost"}).json()["data"]
        assert len(almost_list["items"]) == 1

        # (b) 此时仅差 1 人，未带凭证的路人直接免登录提交下架 -> 后台自动分配初始账号并标记满员
        anon_takedown = client.post(
            "/api/group_help/feedback/3495229659187101111",
            json={"action": "joined_one"},
        )
        assert anon_takedown.status_code == 200
        assert anon_takedown.json().get("auth_token")
        assert anon_takedown.json()["data"]["remain_people"] == 0
        assert anon_takedown.json()["data"]["group_status"] == GROUP_STATUS_FULL

        active_after_full = client.get("/api/group_help/list", params={"filter_mode": "active"}).json()["data"]
        assert len(active_after_full["items"]) == 0

        # (c) 团长本人恢复上架：好心买家点“我已参团”(joined_one) 绝不记入恶标追责名单
        fb3 = client.post(
            "/api/group_help/feedback/3495229659187101111",
            json={"action": "set_remain", "remain_people": 3, "owner_token": owner_token},
        ).json()
        assert fb3["data"]["remain_people"] == 3
        assert fb3["data"]["group_status"] == GROUP_STATUS_ACTIVE
        assert fb3["penalized_saboteur"] is False

        # (c2) 非团长路人点“人已满”(mark_full) 恶意下架 -> 团长恢复上架时记该路人一次误标行为
        sab_full = client.post(
            "/api/group_help/feedback/3495229659187101111",
            json={"action": "mark_full"},
        )
        assert sab_full.status_code == 200
        assert sab_full.json()["data"]["group_status"] == GROUP_STATUS_FULL
        fb3_pen = client.post(
            "/api/group_help/feedback/3495229659187101111",
            json={"action": "set_remain", "remain_people": 3, "owner_token": owner_token},
        ).json()
        assert fb3_pen["data"]["group_status"] == GROUP_STATUS_ACTIVE
        assert fb3_pen["penalized_saboteur"] is True

        # 团长本人自己下架再恢复 -> 绝不误罚团长自己
        fb2 = client.post(
            "/api/group_help/feedback/3495229659187101111",
            json={"action": "mark_full", "owner_token": owner_token},
        ).json()
        assert fb2["data"]["group_status"] == GROUP_STATUS_FULL
        fb3_self = client.post(
            "/api/group_help/feedback/3495229659187101111",
            json={"action": "set_remain", "remain_people": 3, "owner_token": owner_token},
        ).json()
        assert fb3_self["penalized_saboteur"] is False

        # (d) 团长直接标记“已失效” -> 立即下线
        fb4 = client.post(
            "/api/group_help/feedback/3495229659187101111",
            json={"action": "mark_expired", "owner_token": owner_token},
        ).json()
        assert fb4["data"]["group_status"] == GROUP_STATUS_EXPIRED


def test_24h_auto_expiration():
    """验证超过 24 小时后自动下线机制。"""
    repo = GroupHelpRepository(db_instance=_MemoryDB())
    base_ts = 1_700_000_000.0

    repo.create_or_refresh_initial_group(
        {
            "group_order_id": "3495229659187109999",
            "short_url": "https://file-link.pinduoduo.com/abc",
            "redirect_url": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187109999",
            "created_at": base_ts,
        }
    )
    repo.mark_parse_succeeded(
        "3495229659187109999",
        {"goods_name": "农夫山泉饮用天然水550ml*24瓶", "group_price": 19.9, "total_people": 3, "remain_people": 2},
        now=base_ts + 5,
    )

    # 23 小时后仍在线
    res_23h = repo.search_groups(now=base_ts + 23 * 3600)
    assert len(res_23h["items"]) == 1

    # 有效期内若误标已满或误点已失效，均可恢复上架但绝不延长原定 expires_at
    orig_expires = repo.get_by_group_order_id("3495229659187109999")["expires_at"]
    repo.apply_user_feedback("3495229659187109999", action="mark_full", now=base_ts + 3600)
    restored = repo.apply_user_feedback(
        "3495229659187109999", action="set_remain", remain_people=2, now=base_ts + 3700
    )
    assert restored["group_status"] == GROUP_STATUS_ACTIVE
    assert restored["expires_at"] == orig_expires

    repo.apply_user_feedback("3495229659187109999", action="mark_expired", now=base_ts + 3800)
    assert repo.get_by_group_order_id("3495229659187109999")["group_status"] == GROUP_STATUS_EXPIRED
    restored_from_expired = repo.apply_user_feedback(
        "3495229659187109999", action="set_remain", remain_people=1, now=base_ts + 3900
    )
    assert restored_from_expired["group_status"] == GROUP_STATUS_ACTIVE
    assert restored_from_expired["remain_people"] == 1
    assert restored_from_expired["expires_at"] == orig_expires

    # 24 小时 + 1 秒后仅通过只读查询即不可见（且未在 GET 上触发写库），后台过期巡检后状态持久化为 expired
    expired_now = base_ts + 24 * 3600 + 1
    res_24h = repo.search_groups(now=expired_now)
    assert len(res_24h["items"]) == 0
    assert repo.get_by_group_order_id("3495229659187109999")["group_status"] == GROUP_STATUS_ACTIVE
    assert repo.expire_outdated_groups(now=expired_now) == 1
    doc = repo.get_by_group_order_id("3495229659187109999")
    assert doc["group_status"] == GROUP_STATUS_EXPIRED

    # 超过 24 小时已失效的拼团，严禁再通过 set_remain 重新上架或执行 mark_full 下架
    with pytest.raises(ValueError, match="无法重新上架或修改状态"):
        repo.apply_user_feedback(
            "3495229659187109999",
            action="set_remain",
            remain_people=2,
            now=expired_now + 10,
        )
    with pytest.raises(ValueError, match="无法重新上架或修改状态"):
        repo.apply_user_feedback(
            "3495229659187109999",
            action="mark_full",
            now=expired_now + 10,
        )


def test_search_sorts_by_click_count_ascending_first():
    """验证搜索与列表排序：仅放且托管足够的团置顶，其次仅差人少的团优先(remain_people升序)，同差人数下前往次数少(click_count升序)优先。"""
    repo = GroupHelpRepository(db_instance=_MemoryDB())
    base_ts = 1_700_000_000.0

    # 团 A：较早发布，0 人前往，但还差 2 人 (remain_people = 2, click_count = 0)
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": "3495229659187100001",
            "short_url": "https://file-link.pinduoduo.com/a",
            "redirect_url": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187100001",
            "created_at": base_ts + 10,
        }
    )
    repo.mark_parse_succeeded(
        "3495229659187100001",
        {"goods_name": "安耳悠隔音耳塞", "group_price": 23.2, "total_people": 3, "remain_people": 2},
        now=base_ts + 15,
    )

    # 团 B：仅差 1 人，已有 3 人点击前往 (remain_people = 1, click_count = 3)
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": "3495229659187100002",
            "short_url": "https://file-link.pinduoduo.com/b",
            "redirect_url": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187100002",
            "created_at": base_ts + 100,
        }
    )
    repo.mark_parse_succeeded(
        "3495229659187100002",
        {"goods_name": "安耳悠睡眠耳塞", "group_price": 23.2, "total_people": 3, "remain_people": 1},
        now=base_ts + 105,
    )
    for _ in range(3):
        repo.increment_click("3495229659187100002", now=base_ts + 110)

    # 团 C：仅差 1 人，仅有 1 人点击前往 (remain_people = 1, click_count = 1)
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": "3495229659187100003",
            "short_url": "https://file-link.pinduoduo.com/c",
            "redirect_url": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187100003",
            "created_at": base_ts + 50,
        }
    )
    repo.mark_parse_succeeded(
        "3495229659187100003",
        {"goods_name": "安耳悠降噪耳塞", "group_price": 23.2, "total_people": 3, "remain_people": 1},
        now=base_ts + 55,
    )
    repo.increment_click("3495229659187100003", now=base_ts + 60)

    # 团 D：空悬赏（reward_per_helper=2 但 escrow_cards=1 < 2），不应获得置顶加权；团 E：托管充足（1<=1），置顶
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": "3495229659187100004",
            "short_url": "https://file-link.pinduoduo.com/d",
            "redirect_url": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187100004",
            "created_at": base_ts + 120,
        }
    )
    repo.mark_parse_succeeded(
        "3495229659187100004",
        {"goods_name": "安耳悠防噪耳塞", "group_price": 23.2, "total_people": 3, "remain_people": 2},
        now=base_ts + 125,
    )
    repo.col.update_one(
        {"group_order_id": "3495229659187100004"},
        {"$set": {"reward_per_helper": 2, "escrow_cards": 1}},
    )
    repo.increment_click("3495229659187100004", now=base_ts + 126)

    repo.create_or_refresh_initial_group(
        {
            "group_order_id": "3495229659187100005",
            "short_url": "https://file-link.pinduoduo.com/e",
            "redirect_url": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187100005",
            "created_at": base_ts + 130,
        }
    )
    repo.mark_parse_succeeded(
        "3495229659187100005",
        {"goods_name": "安耳悠旗舰耳塞", "group_price": 23.2, "total_people": 3, "remain_people": 2},
        now=base_ts + 135,
    )
    repo.col.update_one(
        {"group_order_id": "3495229659187100005"},
        {"$set": {"reward_per_helper": 1, "escrow_cards": 1}},
    )

    res = repo.search_groups(keyword="耳塞", now=base_ts + 200)
    ordered_ids = [item["group_order_id"] for item in res["items"]]
    assert ordered_ids == [
        "3495229659187100005",  # 有真实托管卡置顶
        "3495229659187100003",  # 仅差1人 + 1人前往
        "3495229659187100002",  # 仅差1人 + 3人前往
        "3495229659187100001",  # 差2人 + 0人前往
        "3495229659187100004",  # 托管不足不置顶，差2人 + 1人前往
    ]


def test_incomplete_poster_rejected_and_remaining_time_formats(tmp_path):
    """
    验证：
    1. 用户仅截取局部二维码上传（无商品名称或无价格）时，即使二维码有效且 is_group_poster=True，也必须拦截为 failed，绝不上线大厅；
    2. 大模型返回不同格式的剩余时间（如 "05:30:00"、"剩余 12小时"、"18000"）均能被准确解析并作为存活倒计时，而非默认 24 小时。
    """
    from models.group_help import (
        PARSE_STATUS_FAILED,
        parse_remaining_seconds,
        validate_and_normalize_parsed_poster,
    )

    # 1. 多格式剩余时间解析验证
    assert parse_remaining_seconds(raw_time="23:00:00") == 23 * 3600
    assert parse_remaining_seconds(raw_time="05:30:00") == 5 * 3600 + 30 * 60
    assert parse_remaining_seconds(raw_time="剩余 12小时") == 12 * 3600
    assert parse_remaining_seconds(raw_time="45分钟") == 45 * 60
    assert parse_remaining_seconds(raw_time=None, raw_seconds="18000") == 18000
    assert parse_remaining_seconds(raw_time="00:00:00") == 0

    # 2. 缺关键字段校验拦截验证
    with pytest.raises(ValueError, match="商品名称"):
        validate_and_normalize_parsed_poster(
            {
                "is_group_poster": True,
                "goods_name": "",
                "group_price": None,
                "total_people": 0,
                "remain_people": 1,
            }
        )
    with pytest.raises(ValueError, match="拼团价格"):
        validate_and_normalize_parsed_poster(
            {
                "is_group_poster": True,
                "goods_name": "百事可乐500ml*20瓶",
                "group_price": None,
                "total_people": 3,
                "remain_people": 2,
            }
        )

    # 3. 服务层端到端拦截局部二维码图片 & 准确应用海报剩余时间
    import time as _time
    repo = GroupHelpRepository(db_instance=_MemoryDB())
    base_ts = _time.time()
    poster_dir = tmp_path / "posters"
    poster_dir.mkdir(parents=True, exist_ok=True)

    # 案例 A：局部二维码图（无商品名、无价格）
    gid_bad = "3495190924788381111"
    bad_img_path = poster_dir / f"{gid_bad}.jpg"
    bad_img_path.write_bytes(_make_poster_image_bytes("https://file-link.pinduoduo.com/bad"))
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": gid_bad,
            "short_url": "https://file-link.pinduoduo.com/bad",
            "redirect_url": f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid_bad}",
            "poster_path": str(bad_img_path),
            "created_at": base_ts,
        }
    )

    def fake_ai_partial_qr(prompt, file_paths=None, **kwargs):
        return {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": True,
                    "goods_name": "",
                    "keywords": [],
                    "group_price": None,
                    "original_price": None,
                    "total_people": 0,
                    "remain_people": 1,
                    "remaining_time": None,
                    "remaining_seconds": None,
                }
            ),
        }

    svc_bad = GroupHelpService(repo=repo, poster_dir=poster_dir, ai_generator=fake_ai_partial_qr)
    stats_bad = svc_bad.process_pending_batch(batch_size=2)
    assert stats_bad["parsed"] == 0
    assert stats_bad["failed"] == 1
    bad_doc = repo.get_by_group_order_id(gid_bad)
    assert bad_doc["parse_status"] == PARSE_STATUS_FAILED
    assert "商品名称" in bad_doc["parse_error"]
    assert len(repo.search_groups(now=base_ts + 10)["items"]) == 0

    # 案例 B：真实海报识别出剩余 5小时30分 ("05:30:00")，到期时间应为上传时间 + 19800s，而非 24h
    gid_good = "3495190924788382222"
    good_img_path = poster_dir / f"{gid_good}.jpg"
    good_img_path.write_bytes(_make_poster_image_bytes("https://file-link.pinduoduo.com/good"))
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": gid_good,
            "short_url": "https://file-link.pinduoduo.com/good",
            "redirect_url": f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid_good}",
            "poster_path": str(good_img_path),
            "created_at": base_ts,
        }
    )

    def fake_ai_5h30m(prompt, file_paths=None, **kwargs):
        return {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": True,
                    "goods_name": "百事可乐碳酸汽水500ml*20瓶整箱装",
                    "keywords": ["百事可乐", "汽水"],
                    "group_price": 32.9,
                    "original_price": 45.0,
                    "total_people": 3,
                    "remain_people": 2,
                    "remaining_time": "05:30:00",
                    "remaining_seconds": None,
                }
            ),
        }

    svc_good = GroupHelpService(repo=repo, poster_dir=poster_dir, ai_generator=fake_ai_5h30m)
    stats_good = svc_good.process_pending_batch(batch_size=2)
    assert stats_good["parsed"] == 1
    good_doc = repo.get_by_group_order_id(gid_good)
    assert good_doc["parse_status"] == PARSE_STATUS_PARSED
    assert good_doc["expires_at"] == base_ts + (5 * 3600 + 30 * 60)
    # 5小时后仍在架，6小时后自动下线（而非等到24小时）
    assert len(repo.search_groups(now=base_ts + 5 * 3600)["items"]) == 1
    assert len(repo.search_groups(now=base_ts + 6 * 3600)["items"]) == 0

    # 案例 C：夹带外部广告或违规敏感信息的图片（即便带有商品名称与价格，is_compliant=False 也必须一票否决；物理文件保留在服务器供复盘分析，但禁止对外访问）
    gid_risk = "3495190924788383333"
    risk_img_path = poster_dir / f"{gid_risk}.jpg"
    risk_img_path.write_bytes(_make_poster_image_bytes("https://file-link.pinduoduo.com/risk"))
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": gid_risk,
            "short_url": "https://file-link.pinduoduo.com/risk",
            "redirect_url": f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid_risk}",
            "poster_path": str(risk_img_path),
            "created_at": base_ts,
        }
    )

    def fake_ai_non_compliant(prompt, file_paths=None, **kwargs):
        return {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": True,
                    "is_compliant": False,
                    "reject_reason": "图片包含非官方涂改或夹带外部广告及敏感违规内容",
                    "goods_name": "某商品名称",
                    "keywords": ["商品"],
                    "group_price": 19.9,
                    "original_price": 39.9,
                    "total_people": 3,
                    "remain_people": 2,
                    "remaining_time": "20:00:00",
                    "remaining_seconds": 72000,
                }
            ),
        }

    svc_risk = GroupHelpService(repo=repo, poster_dir=poster_dir, ai_generator=fake_ai_non_compliant)
    # 审核前（pending 状态）也禁止外部直接访问海报图片
    assert svc_risk.get_poster_file_path(gid_risk) is None
    stats_risk = svc_risk.process_pending_batch(batch_size=2)
    assert stats_risk["parsed"] == 0
    assert stats_risk["failed"] == 1
    risk_doc = repo.get_by_group_order_id(gid_risk)
    assert risk_doc["parse_status"] == PARSE_STATUS_FAILED
    assert "外部广告" in risk_doc["parse_error"]
    # 物理图片保留在服务器本地供后续分析误判/漏判，但对外接口严格禁止访问
    assert risk_img_path.exists()
    assert svc_risk.get_poster_file_path(gid_risk) is None


def test_duplicate_active_group_matching_and_confirm_publish(tmp_path):
    """
    验证：
    1. 商品名称高度相似且拼团价完全一致的在拼商品智能匹配；
    2. 匹配命中时新上传的团处于 pending_confirm 状态（暂不上架大厅），详情接口返回 matched_group 供前端弹窗提示用户直接去拼或继续上传自己的团；
    3. 用户点击“继续上传我的团”(confirm_publish) 后立即转为 active 上架大厅。
    """
    import time as _time
    from models.group_help import (
        GROUP_STATUS_PENDING_CONFIRM,
        is_highly_similar_goods,
    )

    # 1. 标题相似度函数校验
    assert is_highly_similar_goods(
        "维达超韧抽纸3层130抽24包整箱装",
        "【百亿补贴】维达超韧抽纸3层130抽24包整箱装家用实惠装",
    )
    # 规格数字不同（24包 vs 18包）绝不误判为同款
    assert not is_highly_similar_goods(
        "维达超韧抽纸3层130抽24包整箱装",
        "维达超韧抽纸3层130抽18包整箱装",
    )
    # 同品牌不同款式（隔音耳塞 vs 睡眠耳塞）不误判为同款
    assert not is_highly_similar_goods("安耳悠隔音耳塞", "安耳悠睡眠耳塞")

    # 2. 端到端流程验证
    repo = GroupHelpRepository(db_instance=_MemoryDB())
    base_ts = _time.time()
    poster_dir = tmp_path / "posters"
    poster_dir.mkdir(parents=True, exist_ok=True)

    # 先已有一个在线可拼的团 A
    gid_a = "3495229659187108001"
    img_a = poster_dir / f"{gid_a}.jpg"
    img_a.write_bytes(_make_poster_image_bytes("https://file-link.pinduoduo.com/ga"))
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": gid_a,
            "short_url": "https://file-link.pinduoduo.com/ga",
            "redirect_url": f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid_a}",
            "poster_path": str(img_a),
            "created_at": base_ts,
        }
    )
    repo.mark_parse_succeeded(
        gid_a,
        {
            "goods_name": "维达超韧抽纸3层130抽24包整箱装",
            "keywords": ["维达", "抽纸"],
            "group_price": 26.9,
            "original_price": 39.9,
            "total_people": 3,
            "remain_people": 1,
            "remaining_seconds": 36000,
        },
        now=base_ts + 2,
    )

    # 新用户上传了同款同价的团 B
    gid_b = "3495229659187108002"
    img_b = poster_dir / f"{gid_b}.jpg"
    img_b.write_bytes(_make_poster_image_bytes("https://file-link.pinduoduo.com/gb"))
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": gid_b,
            "short_url": "https://file-link.pinduoduo.com/gb",
            "redirect_url": f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid_b}",
            "poster_path": str(img_b),
            "created_at": base_ts + 10,
        }
    )

    def fake_ai_same_product(prompt, file_paths=None, **kwargs):
        return {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": True,
                    "is_compliant": True,
                    "reject_reason": "",
                    "goods_name": "维达超韧抽纸3层130抽24包整箱装家用实惠装",
                    "keywords": ["维达", "抽纸", "24包"],
                    "group_price": 26.9,
                    "original_price": 39.9,
                    "total_people": 3,
                    "remain_people": 2,
                    "remaining_time": "18:00:00",
                    "remaining_seconds": 64800,
                }
            ),
        }

    svc = GroupHelpService(repo=repo, poster_dir=poster_dir, ai_generator=fake_ai_same_product)
    stats = svc.process_pending_batch(batch_size=2)
    assert stats["parsed"] == 1

    # 团 B 应处于 pending_confirm 状态，且绑定了团 A 的详情
    detail_b = svc.get_group_detail(gid_b)
    assert detail_b["parse_status"] == PARSE_STATUS_PARSED
    assert detail_b["group_status"] == GROUP_STATUS_PENDING_CONFIRM
    assert detail_b["matched_group_order_id"] == gid_a
    assert detail_b["matched_group"] is not None
    assert detail_b["matched_group"]["group_order_id"] == gid_a
    assert detail_b["matched_group"]["group_price"] == 26.9

    # 此时大厅列表中只有团 A，团 B 尚未上架
    hall_before = repo.search_groups(now=base_ts + 20)
    assert [it["group_order_id"] for it in hall_before["items"]] == [gid_a]

    # 用户选择“继续上传我的团” (confirm_publish)
    published_b = svc.submit_feedback_detailed(gid_b, action="confirm_publish")["data"]
    assert published_b["group_status"] == GROUP_STATUS_ACTIVE
    assert published_b["matched_group_order_id"] == ""
    assert published_b["matched_group"] is None

    # 确认发布后，团 A 和团 B 均在大厅展示
    hall_after = repo.search_groups(now=base_ts + 25)
    assert len(hall_after["items"]) == 2


def test_reupload_qr_only_for_existing_group_order_id_must_not_bypass_audit(tmp_path):
    """
    验证：当某个 group_order_id 已在库中处于 parsed 状态时，若用户截取该团的纯二维码局部图再次上传，
    系统绝不能直接复用旧的 parsed 状态放行，必须重置为 pending 重新送审并拦截为 failed。
    """
    from models.group_help import PARSE_STATUS_FAILED

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    poster_dir = tmp_path / "posters"
    poster_dir.mkdir(parents=True, exist_ok=True)
    gid = "3495190924788381111"
    short_url = "https://file-link.pinduoduo.com/eYg3ajkbMq"

    def fake_http_get(url, headers=None, allow_redirects=False, timeout=8):
        return SimpleNamespace(
            status_code=307,
            headers={"Location": f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid}"},
            text="",
        )

    # 第一次上传完整海报并审核通过
    svc_pass = GroupHelpService(
        repo=repo,
        poster_dir=poster_dir,
        http_get=fake_http_get,
        ai_generator=lambda prompt, file_paths=None, **kw: {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": True,
                    "is_compliant": True,
                    "reject_reason": None,
                    "goods_name": "【富之鲜】8斤新干蒜金乡紫白皮大蒜头",
                    "keywords": ["大蒜"],
                    "group_price": 24.99,
                    "original_price": 41.59,
                    "total_people": 3,
                    "remain_people": 2,
                    "remaining_time": "23:00:00",
                    "remaining_seconds": 82800,
                }
            ),
        },
    )
    up1 = svc_pass.submit_poster_image(_make_poster_image_bytes(short_url))
    assert up1["data"]["parse_status"] == PARSE_STATUS_PENDING
    svc_pass.process_pending_batch(batch_size=2)
    assert repo.get_by_group_order_id(gid)["parse_status"] == PARSE_STATUS_PARSED

    # 第二次：用户截取该同一个团单的纯二维码局部图上传
    svc_qr_only = GroupHelpService(
        repo=repo,
        poster_dir=poster_dir,
        http_get=fake_http_get,
        ai_generator=lambda prompt, file_paths=None, **kw: {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": False,
                    "is_compliant": True,
                    "reject_reason": "仅截取了局部二维码，缺失商品名称与价格",
                    "goods_name": "",
                    "keywords": [],
                    "group_price": None,
                    "original_price": None,
                    "total_people": 0,
                    "remain_people": 0,
                    "remaining_time": None,
                    "remaining_seconds": None,
                }
            ),
        },
    )
    up2 = svc_qr_only.submit_poster_image(
        _make_poster_image_bytes(short_url),
        owner_token=up1["owner_token"],
    )
    # 上传接口必须返回 pending，严禁直接返回 parsed
    assert up2["data"]["parse_status"] == PARSE_STATUS_PENDING
    svc_qr_only.process_pending_batch(batch_size=2)
    # 审核后必须变为 failed 并从大厅下线
    doc_after = repo.get_by_group_order_id(gid)
    assert doc_after["parse_status"] == PARSE_STATUS_FAILED
    assert len(repo.search_groups()["items"]) == 0
    assert svc_qr_only.get_poster_file_path(gid) is None


def test_anti_sabotage_owner_relist_penalizes_saboteur_but_keeps_non_takedown_actions(tmp_path, monkeypatch):
    """验证防恶意下架全链路：路人重传不泄 owner_token、团长恢复惩罚破坏者(2次封禁下架)、非下架动作保留及10分钟3次防扫荡。"""
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    poster_dir = tmp_path / "posters"
    poster_dir.mkdir(parents=True, exist_ok=True)

    url_map = {}

    def fake_http_get(url, headers=None, allow_redirects=False, timeout=8):
        return SimpleNamespace(status_code=307, headers={"Location": url_map[url]}, text="")

    ai_remain_map = {}

    def fake_ai_gen(prompt, file_paths=None, **kw):
        fp = str((file_paths or [""])[0])
        matched_gid = "000"
        for k in ai_remain_map:
            if k in fp:
                matched_gid = k
                break
        rem = ai_remain_map.get(matched_gid, 3)
        return {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": True,
                    "is_compliant": True,
                    "reject_reason": "",
                    "goods_name": f"测试防破坏商品_{matched_gid[-4:]}",
                    "keywords": ["测试"],
                    "group_price": float(int(matched_gid[-2:]) + 10.9),
                    "original_price": 59.9,
                    "total_people": rem + 1,
                    "remain_people": rem,
                    "remaining_time": "22:00:00",
                    "remaining_seconds": 79200,
                }
            ),
        }

    service = GroupHelpService(
        repo=repo,
        poster_dir=poster_dir,
        http_get=fake_http_get,
        ai_generator=fake_ai_gen,
    )
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    def publish_group(client, gid: str, remain: int, share_id: str = "share-v1", headers=None):
        short_url = f"https://file-link.pinduoduo.com/s{gid[-6:]}"
        url_map[short_url] = (
            f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid}&refer_share_id={share_id}"
        )
        ai_remain_map[gid] = remain
        b64 = base64.b64encode(_make_poster_image_bytes(short_url)).decode("ascii")
        resp = client.post(
            "/api/group_help/upload",
            headers=headers or {},
            json={"image_base64": b64},
        )
        assert resp.status_code == 200
        service.process_pending_batch(batch_size=5)
        return resp.json()

    app = create_app()
    with TestClient(app) as client:
        reg_sab = client.post(
            "/api/user/register_or_login",
            json={"phone": "13800138001", "password": "password123", "mode": "register"},
        ).json()["user"]
        sab_headers = {"Authorization": f"Bearer {reg_sab['auth_token']}"}

        reg_owner = client.post(
            "/api/user/register_or_login",
            json={"phone": "13800138002", "password": "password123", "mode": "register"},
        ).json()["user"]
        owner_jwt_headers = {"Authorization": f"Bearer {reg_owner['auth_token']}"}

        # 1. 匿名团长 A 发布差 3 人的团 G1；路人重传绝不泄露 owner_token；免登录用户下架会自动分配初始账号并受防误标处罚
        gid1 = "3495229659187200011"
        up1 = publish_group(client, gid1, remain=3)
        owner_tok_1 = up1["owner_token"]
        assert owner_tok_1
        assert up1.get("auth_token")
        assert publish_group(client, gid1, remain=3).get("owner_token", "") == ""
        r_guest_td = client.post(f"/api/group_help/feedback/{gid1}", json={"action": "mark_expired"})
        assert r_guest_td.status_code == 200 and r_guest_td.json().get("auth_token")
        guest_sab_uid = r_guest_td.json()["viewer_guard"]["uid"]
        r_relist_guest = client.post(
            f"/api/group_help/feedback/{gid1}",
            json={"action": "set_remain", "remain_people": 3, "owner_token": owner_tok_1},
        )
        assert r_relist_guest.status_code == 200 and r_relist_guest.json()["penalized_saboteur"] is True
        assert service.get_viewer_guard(guest_sab_uid)["strikes"] == 1

        # 2. 登录态团长自己下架再恢复自己的团 G_SELF -> 绝不惩罚团长自己
        gid_self = "3495229659187200012"
        publish_group(client, gid_self, remain=2, headers=owner_jwt_headers)
        assert client.post(
            f"/api/group_help/feedback/{gid_self}",
            headers=owner_jwt_headers,
            json={"action": "mark_full"},
        ).status_code == 200
        r_self_up = client.post(
            f"/api/group_help/feedback/{gid_self}",
            headers=owner_jwt_headers,
            json={"action": "set_remain", "remain_people": 2},
        )
        assert r_self_up.status_code == 200 and r_self_up.json()["penalized_saboteur"] is False
        assert service.get_viewer_guard(reg_owner["uid"])["strikes"] == 0

        # 3. 破坏者 saboteur 第 1 次恶意标失效；非团长防栽赃 403；团长 A 恢复后记 1 次违规（仍可操作）且幂等
        assert client.post(
            f"/api/group_help/feedback/{gid1}",
            headers=sab_headers,
            json={"action": "mark_expired"},
        ).json()["data"]["group_status"] == GROUP_STATUS_EXPIRED
        frame_attempt = client.post(
            f"/api/group_help/feedback/{gid1}",
            headers=owner_jwt_headers,
            json={"action": "set_remain", "remain_people": 2},
        )
        assert frame_attempt.status_code == 403 and frame_attempt.json()["error_code"] == "owner_only"
        assert service.get_viewer_guard(reg_sab["uid"])["strikes"] == 0

        owner_relist_1 = client.post(
            f"/api/group_help/feedback/{gid1}",
            json={"action": "set_remain", "remain_people": 2, "owner_token": owner_tok_1},
        )
        assert owner_relist_1.status_code == 200 and owner_relist_1.json()["penalized_saboteur"] is True
        guard_after_1 = service.get_viewer_guard(reg_sab["uid"])
        assert guard_after_1["strikes"] == 1 and guard_after_1["can_takedown"] is True

        client.post(f"/api/group_help/feedback/{gid1}", json={"action": "mark_full", "owner_token": owner_tok_1})
        relist_again = client.post(
            f"/api/group_help/feedback/{gid1}",
            json={"action": "set_remain", "remain_people": 2, "owner_token": owner_tok_1},
        )
        assert relist_again.json()["penalized_saboteur"] is False
        assert service.get_viewer_guard(reg_sab["uid"])["strikes"] == 1

        # 4. 第 2 次恶意下架团 G2 -> 累计满 2 次永久禁用下架权限
        gid2 = "3495229659187200024"
        up2 = publish_group(client, gid2, remain=2)
        assert client.post(
            f"/api/group_help/feedback/{gid2}", headers=sab_headers, json={"action": "mark_expired"}
        ).status_code == 200
        owner_relist_2 = client.post(
            f"/api/group_help/feedback/{gid2}",
            json={"action": "set_remain", "remain_people": 2, "owner_token": up2["owner_token"]},
        )
        assert owner_relist_2.status_code == 200 and owner_relist_2.json()["penalized_saboteur"] is True
        guard_after_2 = service.get_viewer_guard(reg_sab["uid"])
        assert guard_after_2["strikes"] == 2 and guard_after_2["can_takedown"] is False

        # 5. 外科手术式权限：禁用后不可下架他人(403)，但差 >=2 人可参团(-1)且可管理自己团
        assert client.post(
            f"/api/group_help/feedback/{gid1}", headers=sab_headers, json={"action": "mark_full"}
        ).json()["error_code"] == "takedown_banned"
        allowed_join = client.post(
            f"/api/group_help/feedback/{gid1}", headers=sab_headers, json={"action": "joined_one"}
        )
        assert allowed_join.status_code == 200 and allowed_join.json()["data"]["remain_people"] == 1
        assert client.post(
            f"/api/group_help/feedback/{gid1}", headers=sab_headers, json={"action": "joined_one"}
        ).status_code == 403

        gid_sab_own = "3495229659187200013"
        up_sab_own = publish_group(client, gid_sab_own, remain=1, headers=sab_headers)
        assert client.post(
            f"/api/group_help/feedback/{gid_sab_own}",
            headers=sab_headers,
            json={"action": "mark_full", "owner_token": up_sab_own["owner_token"]},
        ).status_code == 200

        # 6. 短时防扫荡频控：10 分钟内第 4 次下架他人团返回 429
        reg_burst = client.post(
            "/api/user/register_or_login",
            json={"phone": "13800138009", "password": "password123", "mode": "register"},
        ).json()["user"]
        burst_headers = {"Authorization": f"Bearer {reg_burst['auth_token']}"}
        for idx in range(3):
            gid_k = f"349522965918720003{idx}"
            publish_group(client, gid_k, remain=1, headers=owner_jwt_headers)
            assert client.post(
                f"/api/group_help/feedback/{gid_k}", headers=burst_headers, json={"action": "mark_full"}
            ).status_code == 200

        gid_4th = "3495229659187200039"
        publish_group(client, gid_4th, remain=1, headers=owner_jwt_headers)
        rate_limited = client.post(
            f"/api/group_help/feedback/{gid_4th}", headers=burst_headers, json={"action": "mark_full"}
        )
        assert rate_limited.status_code == 429
        assert rate_limited.json()["error_code"] == "takedown_rate_limited"


def test_parse_remaining_seconds_compound_chinese_duration():
    from models.group_help import parse_remaining_seconds

    assert parse_remaining_seconds("5小时30分") == 5 * 3600 + 30 * 60
    assert parse_remaining_seconds("剩余2小时15分10秒") == 2 * 3600 + 15 * 60 + 10
    assert parse_remaining_seconds("1h30m") == 5400
    assert parse_remaining_seconds("45分钟") == 2700


def test_group_help_upload_rejects_oversized_content_length_with_413():
    import main

    resp = TestClient(main.app).post(
        "/api/group_help/upload",
        content=b"tiny",
        headers={"Content-Length": str(16 * 1024 * 1024)},
    )
    assert resp.status_code == 413
    assert resp.json()["error_code"] == "payload_too_large"


def test_text_token_and_link_group_submission_and_validation(tmp_path, monkeypatch):
    """验证无图兼容全链路：⇥...⇤ 口令直发、官方短链解析直发、详情与海报404兜底、外站链接/违规引流拦截与10分钟限频。"""
    import config
    import main as main_module
    from dataclasses import replace

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    short_link = "https://file-link.pinduoduo.com/fakeLink1"
    numeric_gid = "3501999000111222333"

    class _FakeResp:
        def __init__(self, status_code=307, location=""):
            self.status_code = status_code
            self.headers = {"Location": location} if location else {}

    def _fake_http_get(url, allow_redirects=False, timeout=10, headers=None):
        if url == short_link:
            return _FakeResp(
                307,
                f"https://mobile.yangkeduo.com/group7.html?group_order_id={numeric_gid}&refer_share_id=link-test-1",
            )
        return _FakeResp(404)

    service = GroupHelpService(repo=repo, poster_dir=tmp_path, http_get=_fake_http_get)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 1. 提交无图拼团口令
        tok_resp = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "快来帮我拼团呀 ⇥AbCdEf9876⇤",
                "goods_name": "维达抽纸24包整箱装",
                "group_price": 29.9,
                "original_price": 39.9,
                "total_people": 3,
                "remain_people": 1,
                "publisher_nick": "测试团长",
            },
        )
        assert tok_resp.status_code == 200, tok_resp.text
        tok_json = tok_resp.json()
        assert tok_json["status"] == "success"
        assert tok_json["owner_token"]
        tok_data = tok_json["data"]
        assert tok_data["group_order_id"] == "tok_AbCdEf9876"
        assert tok_data["entry_type"] == "token"
        assert tok_data["has_poster"] is False
        assert tok_data["poster_url"] == ""
        assert tok_data["h5_join_url"] == ""
        assert tok_data["app_wake_url"] == ""
        assert tok_data["share_code"] == "AbCdEf9876"

        # 2. 列表、详情、点击统计正常工作，且支持口令/纯token/带⇥⇤符号直搜
        list_resp = client.get("/api/group_help/list", params={"keyword": "维达抽纸"})
        assert list_resp.status_code == 200
        assert any(it["group_order_id"] == "tok_AbCdEf9876" for it in list_resp.json()["data"]["items"])

        # 验证口令直搜（纯 token、带⇥⇤、整段口令文案）
        for q_token in ["AbCdEf9876", "⇥AbCdEf9876⇤", "快来帮我拼团呀 ⇥AbCdEf9876⇤"]:
            search_resp = client.get("/api/group_help/list", params={"keyword": q_token})
            assert search_resp.status_code == 200
            items = search_resp.json()["data"]["items"]
            assert any(it["group_order_id"] == "tok_AbCdEf9876" for it in items), f"未能通过 {q_token} 搜出口令团"

        detail_resp = client.get("/api/group_help/detail/tok_AbCdEf9876")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["data"]["share_text"] == "快来帮我拼团呀 ⇥AbCdEf9876⇤"

        click_resp = client.post("/api/group_help/click/tok_AbCdEf9876")
        assert click_resp.status_code == 200
        assert click_resp.json()["data"]["click_count"] == 1

        poster_resp = client.get("/api/group_help/poster/tok_AbCdEf9876")
        assert poster_resp.status_code == 404

        # 3. 拦截站外链接与违规引流广告，且禁止他人篡改已有口令
        evil_resp = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "点击 https://evil.example.com/phish ⇥ZzYyXx1234⇤",
                "goods_name": "测试商品",
                "group_price": 19.9,
            },
        )
        assert evil_resp.status_code == 400

        spam_resp = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "加微信abc12345领返现 ⇥ZzYyXx1234⇤",
                "goods_name": "测试商品",
                "group_price": 19.9,
            },
        )
        assert spam_resp.status_code == 400

        hijack_resp = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "我想改掉别人团名 ⇥AbCdEf9876⇤",
                "goods_name": "恶意篡改标题",
                "group_price": 1.0,
            },
        )
        assert hijack_resp.status_code == 400

        # 4. 提交拼多多官方短链（无海报图但能解析数字团单）
        link_resp = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": short_link,
                "goods_name": "蓝月亮洗衣液3kg",
                "group_price": 32.5,
                "remain_people": 1,
            },
        )
        assert link_resp.status_code == 200, link_resp.text
        link_data = link_resp.json()["data"]
        assert link_data["group_order_id"] == numeric_gid
        assert link_data["entry_type"] == "link"
        assert link_data["has_poster"] is False
        assert link_data["poster_url"] == ""
        assert f"group_order_id={numeric_gid}" in link_data["h5_join_url"]

        # 5. 验证同 IP/用户 10 分钟最多无图发布 5 条，第 6 条触发 429 限频
        for idx in range(3):
            r = client.post(
                "/api/group_help/submit_text",
                json={
                    "share_text": f"正常拼团 ⇥RateTok00{idx}⇤",
                    "goods_name": f"常规日用品商品{idx}",
                    "group_price": 10.0 + idx,
                    "remain_people": 1,
                },
            )
            assert r.status_code == 200
        limited_resp = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "超出限频 ⇥RateTok999⇤",
                "goods_name": "常规日用品商品超限",
                "group_price": 15.0,
                "remain_people": 1,
            },
        )
        assert limited_resp.status_code == 429
        assert limited_resp.json()["error_code"] == "submit_rate_limited"


def _load_mobile_script(module_name: str):
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parent.parent / "scripts" / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, str(script_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_group_help_importer_sanitizes_syncs_and_never_resurrects(tmp_path):
    """验证外部采集脚本：按唯一真源清洗外部数据、设置较短外部过期时间、同期同步上游满员且绝不复活本地已满团。"""
    mod = _load_mobile_script("group_help_importer")
    ACDOG_API_URL = mod.ACDOG_API_URL
    GroupHelpImporter = mod.GroupHelpImporter
    MIAOZHULI_API_URL = mod.MIAOZHULI_API_URL

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    base_now = 1795000000.0
    miao_state = {"full": 0, "status": "active"}

    class _FakeJsonResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def json(self):
            return self._payload

    def _fake_get(url, params=None, headers=None, timeout=12):
        page = (params or {}).get("page", 1)
        if page != 1:
            return _FakeJsonResp({"items": []})
        if url == ACDOG_API_URL:
            return _FakeJsonResp(
                {
                    "items": [
                        {
                            "id": "1",
                            "platform": "pdd",
                            "rawText": "复制这段口令打开拼多多 ⇥AcdogGood1⇤",
                            "coreCode": "AcdogGood1",
                            "price": 18.8,
                            "titleDisplay": "清风抽纸原木纯品20包",
                            "groupSize": 3,
                            "spotsLeft": 1,
                            "status": "active",
                            "publisherDisplayName": "闪助拼友",
                            "createdAt": int((base_now - 3600) * 1000),
                            "expiresAt": int((base_now + 20 * 3600) * 1000),
                            "markedFullCount": 0,
                            "markedInvalidCount": 0,
                        },
                        {
                            "id": "2",
                            "platform": "pdd",
                            "rawText": "加微信wx888领红包 ⇥SpamCode99⇤",
                            "coreCode": "SpamCode99",
                            "price": 9.9,
                            "titleDisplay": "违规广告商品",
                            "groupSize": 2,
                            "spotsLeft": 1,
                            "status": "active",
                            "createdAt": int(base_now * 1000),
                            "expiresAt": int((base_now + 12 * 3600) * 1000),
                        },
                    ]
                }
            )
        if url == MIAOZHULI_API_URL:
            return _FakeJsonResp(
                {
                    "items": [
                        {
                            "id": 101,
                            "nick": "秒助拼友",
                            "title": "舒洁湿厕纸80抽3包装",
                            "url": "",
                            "share_text": "拼单立减 ⇥MiaoGood01⇤",
                            "price": 24.5,
                            "team_size": 2,
                            "status": miao_state["status"],
                            "marks": {"full": miao_state["full"], "expire": 0, "same": 0},
                            "created_at": "2026-11-18 12:00:00",
                            "time_left": 18000,
                        }
                    ]
                }
            )
        raise AssertionError(f"Unexpected url: {url}")

    importer = GroupHelpImporter(
        repo=repo,
        http_get=_fake_get,
        external_ttl_seconds=6 * 3600,
        pages=2,
    )
    res1 = importer.run_once(now=base_now)
    assert res1["sources"]["acdog"]["upserted"] == 1
    assert res1["sources"]["acdog"]["skipped_invalid"] == 1
    assert res1["sources"]["miaozhuli"]["upserted"] == 1

    ac_doc = repo.get_by_group_order_id("tok_AcdogGood1")
    assert ac_doc is not None
    assert ac_doc["source"] == "acdog"
    assert ac_doc["expires_at"] <= base_now + 6 * 3600 + 1
    assert repo.get_by_group_order_id("tok_SpamCode99") is None

    # 本地用户将 acdog 团标记满员后，即便上游仍报 active 也绝不能复活
    repo.apply_user_feedback(
        group_order_id="tok_AcdogGood1",
        action="mark_full",
        now=base_now + 30,
        operator_uid="u_verifier",
    )
    # 同时秒助力的团在上游被人标满
    miao_state["full"] = 1
    miao_state["status"] = "full"

    res2 = importer.run_once(now=base_now + 60)
    assert res2["sources"]["miaozhuli"]["synced_inactive"] == 1
    assert repo.get_by_group_order_id("tok_AcdogGood1")["group_status"] == GROUP_STATUS_FULL
    assert repo.get_by_group_order_id("tok_MiaoGood01")["group_status"] == GROUP_STATUS_FULL


def test_group_help_importer_all_pages_offline_missing_and_respect_user_takedown(tmp_path):
    """验证新同步策略：默认10分钟轮询、全量翻页、两站皆无自动下架(大厅不展示)、用户反馈下架绝不恢复、无误杀保护。"""
    mod = _load_mobile_script("group_help_importer")
    ACDOG_API_URL = mod.ACDOG_API_URL
    MIAOZHULI_API_URL = mod.MIAOZHULI_API_URL
    GroupHelpImporter = mod.GroupHelpImporter
    assert mod._DEFAULT_SYNC_INTERVAL_SECONDS == 600

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    base_now = 1795000000.0

    class _FakeJsonResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def json(self):
            return self._payload

    # 动态模拟两站数据池
    acdog_items_p1 = [
        {
            "id": "ac1",
            "platform": "pdd",
            "rawText": "快来拼单 ⇥AcItemOne01⇤",
            "coreCode": "AcItemOne01",
            "price": 19.9,
            "titleDisplay": "抽纸24包",
            "groupSize": 3,
            "spotsLeft": 2,
            "status": "active",
            "createdAt": int((base_now - 1000) * 1000),
            "expiresAt": int((base_now + 18 * 3600) * 1000),
        }
    ]
    acdog_items_p2 = [
        {
            "id": "ac2",
            "platform": "pdd",
            "rawText": "好价拼单 ⇥AcItemTwo02⇤",
            "coreCode": "AcItemTwo02",
            "price": 29.9,
            "titleDisplay": "洗衣液6斤",
            "groupSize": 2,
            "spotsLeft": 1,
            "status": "active",
            "createdAt": int((base_now - 2000) * 1000),
            "expiresAt": int((base_now + 18 * 3600) * 1000),
        }
    ]
    miaozhuli_items = [
        {
            "id": 201,
            "nick": "秒助友",
            "title": "湿厕纸",
            "url": "",
            "share_text": "秒杀拼单 ⇥MiaoItemOne01⇤",
            "price": 9.9,
            "team_size": 2,
            "status": "active",
            "marks": {"full": 0, "expire": 0},
            "created_at": "2026-11-18 12:00:00",
            "time_left": 18000,
        }
    ]
    network_error_flag = {"error": False}

    def _mock_get(url, params=None, headers=None, timeout=12):
        if network_error_flag["error"]:
            raise RuntimeError("Upstream network timeout")
        page = (params or {}).get("page", 1)
        if url == ACDOG_API_URL:
            if page == 1:
                return _FakeJsonResp({"data": {"items": acdog_items_p1, "hasMore": bool(acdog_items_p2)}})
            elif page == 2 and acdog_items_p2:
                return _FakeJsonResp({"data": {"items": acdog_items_p2, "hasMore": False}})
            return _FakeJsonResp({"data": {"items": [], "hasMore": False}})
        if url == MIAOZHULI_API_URL:
            if page == 1:
                return _FakeJsonResp({"list": miaozhuli_items, "has_more": False})
            return _FakeJsonResp({"list": [], "has_more": False})
        raise AssertionError(f"Unknown url: {url}")

    # 1. 默认 pages=0 全量获取：两页 acdog 和一页 miaozhuli 均应入库
    importer = GroupHelpImporter(repo=repo, http_get=_mock_get, pages=0)
    assert importer.pages == 0
    res1 = importer.run_once(now=base_now)
    assert res1["sources"]["acdog"]["upserted"] == 2
    assert res1["sources"]["miaozhuli"]["upserted"] == 1
    assert res1["offline_synced"] == 0

    # 验证大厅在架搜索包含这 3 款团
    search1 = repo.search_groups(now=base_now)
    assert search1["total"] == 3

    # 2. 模拟网页用户反馈下架了 AcItemTwo02
    repo.apply_user_feedback(
        group_order_id="tok_AcItemTwo02",
        action="mark_full",
        now=base_now + 10,
        operator_uid="u_online_user",
    )
    doc_ac2 = repo.get_by_group_order_id("tok_AcItemTwo02")
    assert doc_ac2["group_status"] == "full"
    assert doc_ac2["user_takedown"] is True

    # 再次运行采集：就算 acdog 网站上依然有 AcItemTwo02 且报 active，也绝不能恢复上架！
    res2 = importer.run_once(now=base_now + 30)
    assert res2["sources"]["acdog"]["skipped_user_takedown"] == 1
    doc_ac2_after = repo.get_by_group_order_id("tok_AcItemTwo02")
    assert doc_ac2_after["group_status"] == "full"
    assert doc_ac2_after["user_takedown"] is True

    # 3. 模拟“这两个网站上都没有了”：
    # acdog 将 AcItemOne01 移除（两页皆空），miaozhuli 也不包含它；只有 MiaoItemOne01 还在
    acdog_items_p1.clear()
    acdog_items_p2.clear()

    res3 = importer.run_once(now=base_now + 60)
    # AcItemOne01 因两站皆无被自动下架！
    assert res3["offline_synced"] == 1
    doc_ac1 = repo.get_by_group_order_id("tok_AcItemOne01")
    assert doc_ac1["group_status"] == "expired"
    assert doc_ac1["offline_reason"] == "upstream_missing"
    assert doc_ac1["user_takedown"] is False

    # 网页大厅检查：大厅仅剩未下架的 MiaoItemOne01，两站皆无的 AcItemOne01 和用户下架的 AcItemTwo02 绝不显示
    search3 = repo.search_groups(now=base_now + 60)
    assert search3["total"] == 1
    assert search3["items"][0]["group_order_id"] == "tok_MiaoItemOne01"

    # 4. 模拟外部源网络异常：宁缺毋滥防误杀，不应因此误下架尚存的 MiaoItemOne01
    network_error_flag["error"] = True
    res4 = importer.run_once(now=base_now + 90)
    assert "error" in res4["sources"]["acdog"]
    assert "error" in res4["sources"]["miaozhuli"]
    assert res4["offline_synced"] == 0  # 遇异常绝不下架存量团
    doc_miao = repo.get_by_group_order_id("tok_MiaoItemOne01")
    assert doc_miao["group_status"] == "active"

    # 5. 模拟外部网站重新出现 AcItemOne01（且未过期、非用户反馈下架）：可重新恢复上架并清除 upstream_missing
    network_error_flag["error"] = False
    acdog_items_p1.append(
        {
            "id": "ac1",
            "platform": "pdd",
            "rawText": "快来拼单 ⇥AcItemOne01⇤",
            "coreCode": "AcItemOne01",
            "price": 19.9,
            "titleDisplay": "抽纸24包",
            "groupSize": 3,
            "spotsLeft": 2,
            "status": "active",
            "createdAt": int((base_now - 1000) * 1000),
            "expiresAt": int((base_now + 18 * 3600) * 1000),
        }
    )
    res5 = importer.run_once(now=base_now + 120)
    doc_ac1_relist = repo.get_by_group_order_id("tok_AcItemOne01")
    assert doc_ac1_relist["group_status"] == "active"
    assert doc_ac1_relist["offline_reason"] == ""
    # 但用户反馈下架的 AcItemTwo02 仍然保持 full，绝不恢复
    doc_ac2_still_full = repo.get_by_group_order_id("tok_AcItemTwo02")
    assert doc_ac2_still_full["group_status"] == "full"


def test_group_help_exporter_queues_completes_and_withdraws(tmp_path):
    """验证海报外发脚本：仅导出真实用户海报、生成队列与 task.json、done.flag 完工归档及站内满员自动撤回。"""
    from models.group_help import ENTRY_TYPE_POSTER, SOURCE_USER_UPLOAD
    exporter_mod = _load_mobile_script("group_help_exporter")
    GroupHelpExporter = exporter_mod.GroupHelpExporter

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    poster_dir = tmp_path / "posters"
    bridge_dir = tmp_path / "bridge"
    poster_dir.mkdir(parents=True, exist_ok=True)
    now = 1795000000.0

    def _seed_poster_group(gid: str, title: str):
        p_path = poster_dir / f"{gid}.jpg"
        p_path.write_bytes(_make_poster_image_bytes(f"https://file-link.pinduoduo.com/{gid[-6:]}"))
        repo.upsert_parsed_group(
            {
                "group_order_id": gid,
                "entry_type": ENTRY_TYPE_POSTER,
                "source": SOURCE_USER_UPLOAD,
                "goods_name": title,
                "group_price": 19.9,
                "total_people": 3,
                "remain_people": 1,
                "poster_path": str(p_path),
                "h5_join_url": f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid}",
                "created_at": now,
                "expires_at": now + 3600,
            },
            now=now,
            check_similar=False,
        )

    gid_1 = "3501888000111222331"
    gid_2 = "3501888000111222332"
    _seed_poster_group(gid_1, "用户真实上传海报商品A")

    # 外部采集无图口令绝不进入外发队列
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_ExtOnly001",
            "entry_type": "token",
            "source": "acdog",
            "share_text": "外部 ⇥ExtOnly001⇤",
            "share_code": "ExtOnly001",
            "goods_name": "外部采集商品B",
            "group_price": 9.9,
            "remain_people": 1,
            "created_at": now,
            "expires_at": now + 3600,
        },
        now=now,
        check_similar=False,
    )

    exporter = GroupHelpExporter(
        repo=repo,
        bridge_dir=bridge_dir,
        poster_dir=poster_dir,
        enable_remote_sync=False,
    )
    s1 = exporter.run_once(now=now + 5)
    assert s1["pending_total"] == 1
    assert s1["exported_new"] == 1
    assert (bridge_dir / "outbound_pending" / gid_1 / "poster.jpg").is_file()
    assert (bridge_dir / "outbound_pending" / gid_1 / "task.json").is_file()
    assert not (bridge_dir / "outbound_pending" / "tok_ExtOnly001").exists()

    # 外部脚本落盘 done.flag 后自动归档完成并清理临时目录，不再重复导出
    (bridge_dir / "outbound_pending" / gid_1 / "done.flag").write_text("ok", encoding="utf-8")
    _seed_poster_group(gid_2, "用户真实上传海报商品C")
    s2 = exporter.run_once(now=now + 10)
    assert s2["completed_via_flag"] == 1
    assert s2["exported_new"] == 1
    assert s2["pending_total"] == 1
    assert not (bridge_dir / "outbound_pending" / gid_1).exists()
    assert (bridge_dir / "outbound_pending" / gid_2 / "poster.jpg").is_file()

    # 站内该团被标记满员后，外发队列自动撤回并清理任务文件
    repo.apply_user_feedback(group_order_id=gid_2, action="mark_full", now=now + 15, operator_uid="u_owner")
    s3 = exporter.run_once(now=now + 20)
    assert s3["withdrawn"] == 1
    assert s3["pending_total"] == 0
    assert not (bridge_dir / "outbound_pending" / gid_2).exists()
    assert exporter.get_summary(now=now + 20)["counts"]["done"] == 1
    assert exporter.get_summary(now=now + 20)["counts"]["withdrawn"] == 1


def test_extract_smart_fields_from_pdd_share_text_ssot():
    from models.group_help import extract_smart_fields_from_pdd_share_text

    # 1. 经典拼多多客户端口令（带省略号与末尾规格后缀）
    sample_1 = "x:/⇥TIAx2omSkyLc9⇤ 复制并打开拼多多APP，59.9元拼团购买罗技GPW二代狗屁王无线游戏鼠标...，仅剩1个名额。游戏办公鼠标"
    res1 = extract_smart_fields_from_pdd_share_text(sample_1)
    assert res1["group_price"] == 59.9
    assert res1["remain_people"] == 1
    assert "罗技GPW" in res1["goods_name"]
    assert "（游戏办公鼠标）" in res1["goods_name"]

    # 2. 带【】标题但无省略号
    sample_2 = "39.9元拼团购买【官方正品】维达超韧抽纸24包，仅剩2个名额"
    res2 = extract_smart_fields_from_pdd_share_text(sample_2)
    assert res2["group_price"] == 39.9
    assert res2["remain_people"] == 2
    assert "维达超韧抽纸24包" in res2["goods_name"]

    # 3. 过滤违规引流营销后缀
    sample_3 = "19.9元拼团购买男士纯棉T恤...，仅剩1个名额。加微信进群领福利"
    res3 = extract_smart_fields_from_pdd_share_text(sample_3)
    assert res3["group_price"] == 19.9
    assert "加微信" not in res3["goods_name"]

    # 4. 尾部携带 3人团 / 口令码 / 官方链接时绝不拼接进商品名
    sample_4 = "【拼多多】29.9元拼团购买维达抽纸整箱24包，仅剩2个名额，3人团 ⇥AbCdEf12345⇤"
    res4 = extract_smart_fields_from_pdd_share_text(sample_4)
    assert res4["group_price"] == 29.9
    assert res4["remain_people"] == 2
    assert res4["total_people"] == 3
    assert res4["goods_name"] == "维达抽纸整箱24包"

    sample_5 = "29.9元拼团购买维达抽纸整箱24包，仅剩2个名额 https://mobile.yangkeduo.com/group7.html?group_order_id=123456789012345"
    res5 = extract_smart_fields_from_pdd_share_text(sample_5)
    assert res5["goods_name"] == "维达抽纸整箱24包"

    # 5. 非协议【...】促销角标绝不误抓为商品名称
    sample_6 = "【好物精选】⇥AbCdEf123456⇤"
    res6 = extract_smart_fields_from_pdd_share_text(sample_6)
    assert not res6.get("goods_name")
    sample_7 = "【还差1人】29.9元 ⇥AbCdEf123456⇤"
    res7 = extract_smart_fields_from_pdd_share_text(sample_7)
    assert not res7.get("goods_name")
    assert res7["group_price"] == 29.9


def test_group_help_exporter_miaozhuli_remote_sync_and_db_audit(tmp_path):
    GroupHelpExporter = _load_mobile_script("group_help_exporter").GroupHelpExporter
    from repositories.group_help_repo import GroupHelpRepository
    from models.group_help import EXPORT_STATUS_SUCCESS, EXPORT_STATUS_FAILED, EXPORT_TARGET_MIAOZHULI

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    bridge_dir = tmp_path / "bridge"
    poster_dir = tmp_path / "posters"
    now = 1795000000.0

    # 1. 种子插入一条用户真实提交的口令拼团
    gid_user = "tok_UserText888"
    repo.upsert_parsed_group(
        {
            "group_order_id": gid_user,
            "entry_type": "token",
            "source": "user_text",
            "goods_name": "用户发起的罗技鼠标",
            "group_price": 59.9,
            "total_people": 2,
            "remain_people": 1,
            "share_text": "快来帮我拼团 ⇥UserText888⇤ 罗技鼠标",
            "created_at": now,
            "expires_at": now + 3600,
        },
        now=now,
        check_similar=False,
    )

    class _FakeMiaozhuliPublisher:
        def __init__(self):
            self.calls = []

        def publish_deal(self, doc):
            self.calls.append(doc)
            gid = doc.get("group_order_id")
            if gid == gid_user:
                return True, "miao_remote_998877", ""
            return False, "", "口令已过期"

    fake_publisher = _FakeMiaozhuliPublisher()
    exporter = GroupHelpExporter(
        repo=repo,
        bridge_dir=bridge_dir,
        poster_dir=poster_dir,
        publisher=fake_publisher,
        enable_remote_sync=True,
    )

    # 2. 执行轮询，验证成功外发与数据库原子记录回写
    s1 = exporter.run_once(now=now + 5)
    assert s1["remote_miaozhuli"]["pending"] == 1
    assert s1["remote_miaozhuli"]["success"] == 1
    assert s1["remote_miaozhuli"]["failed"] == 0
    assert len(fake_publisher.calls) == 1

    doc_after = repo.get_by_group_order_id(gid_user)
    assert doc_after is not None
    targets = doc_after.get("exported_targets") or {}
    assert EXPORT_TARGET_MIAOZHULI in targets
    miao_rec = targets[EXPORT_TARGET_MIAOZHULI]
    assert miao_rec["status"] == EXPORT_STATUS_SUCCESS
    assert miao_rec["remote_id"] == "miao_remote_998877"
    assert miao_rec["exported_at"] == now + 5
    assert doc_after.get("last_exported_at") == now + 5

    # 3. 验证防重复外发的幂等性（下一轮不会再拉取成功外发过的记录）
    s2 = exporter.run_once(now=now + 10)
    assert s2["remote_miaozhuli"]["pending"] == 0
    assert len(fake_publisher.calls) == 1

    # 4. 验证外发失败时的审计记录与重试计数
    gid_fail = "tok_UserTextFail"
    repo.upsert_parsed_group(
        {
            "group_order_id": gid_fail,
            "entry_type": "token",
            "source": "user_text",
            "goods_name": "用户发起的失败商品",
            "group_price": 9.9,
            "total_people": 2,
            "remain_people": 1,
            "share_text": "快来帮我拼团 ⇥UserTextFail⇤",
            "created_at": now,
            "expires_at": now + 3600,
        },
        now=now,
        check_similar=False,
    )

    s3 = exporter.run_once(now=now + 15)
    assert s3["remote_miaozhuli"]["pending"] == 1
    assert s3["remote_miaozhuli"]["failed"] == 1

    doc_fail = repo.get_by_group_order_id(gid_fail)
    fail_rec = (doc_fail.get("exported_targets") or {}).get(EXPORT_TARGET_MIAOZHULI)
    assert fail_rec["status"] == EXPORT_STATUS_FAILED
    assert fail_rec["error_msg"] == "口令已过期"
    assert fail_rec["attempts"] == 1


def test_group_help_exporter_skips_redundant_disk_writes_when_idle(tmp_path):
    """空队列稳态轮询不应反复刷写 export_state.json 与 outbound_queue.json。"""
    exporter_mod = _load_mobile_script("group_help_exporter")
    GroupHelpExporter = exporter_mod.GroupHelpExporter

    assert exporter_mod.EXPORTER_CONFIG["interval_seconds"] >= 30
    repo = GroupHelpRepository(db_instance=_MemoryDB())
    bridge_dir = tmp_path / "bridge"
    poster_dir = tmp_path / "posters"
    exporter = GroupHelpExporter(
        repo=repo,
        bridge_dir=bridge_dir,
        poster_dir=poster_dir,
        enable_remote_sync=False,
    )

    exporter.run_once(now=1795000000.0)
    assert exporter.state_file.is_file()
    assert exporter.queue_file.is_file()
    first_state = exporter.state_file.read_text(encoding="utf-8")
    first_queue = exporter.queue_file.read_text(encoding="utf-8")

    exporter.run_once(now=1795000300.0)
    assert exporter.state_file.read_text(encoding="utf-8") == first_state
    assert exporter.queue_file.read_text(encoding="utf-8") == first_queue


def test_external_group_sync_consistent_with_sources_except_user_takedown():
    """验证铁律：除了用户手动下架或反馈下架的团，外部采集团始终与外部网站源状态保持一致。
    1. 外部源活跃在售的团（在拼多多24小时内），即使本地曾因旧TTL过期，重新轮询时也恢复为 active；
    2. 用户反馈下架（user_takedown=True）的团，哪怕外部网站报 active，也绝不恢复；
    3. 超过拼多多官方24小时物理周期的死团，绝不恢复。
    """
    from models.group_help import DEFAULT_GROUP_TTL_SECONDS
    from repositories.group_help_repo import GroupHelpRepository

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    base_now = 1795000000.0

    # 1. 种子数据：插入3条外部团记录
    # 团A：正常外部团，后来本地过期（模拟老TTL导致过早过期）
    gid_a = "tok_ExtSyncGroupA"
    repo.upsert_parsed_group(
        {
            "group_order_id": gid_a,
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "商品A",
            "group_price": 19.9,
            "total_people": 2,
            "remain_people": 1,
            "share_text": "拼团 ⇥ExtSyncGroupA⇤",
            "created_at": base_now - 10 * 3600,  # 10小时前发起（拼多多24h内尚有效）
            "expires_at": base_now - 4 * 3600,   # 本地已过期4小时
        },
        now=base_now - 10 * 3600,
        check_similar=False,
    )
    # 本地过期
    repo.col.find_one_and_update({"group_order_id": gid_a}, {"$set": {"group_status": "expired"}})

    # 团B：被站内用户/团友反馈下架（user_takedown=True）
    gid_b = "tok_ExtSyncGroupB"
    repo.upsert_parsed_group(
        {
            "group_order_id": gid_b,
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "商品B",
            "group_price": 29.9,
            "total_people": 3,
            "remain_people": 1,
            "share_text": "拼团 ⇥ExtSyncGroupB⇤",
            "created_at": base_now - 2 * 3600,
            "expires_at": base_now + 10 * 3600,
        },
        now=base_now - 2 * 3600,
        check_similar=False,
    )
    repo.apply_user_feedback(gid_b, action="mark_full", now=base_now - 3600, operator_uid="u_buyer")
    doc_b_before = repo.get_by_group_order_id(gid_b)
    assert doc_b_before["user_takedown"] is True
    assert doc_b_before["group_status"] == "full"

    # 团C：已超过拼多多官方24小时（例如发布于26小时前）
    gid_c = "tok_ExtSyncGroupC"
    repo.upsert_parsed_group(
        {
            "group_order_id": gid_c,
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "商品C",
            "group_price": 9.9,
            "total_people": 2,
            "remain_people": 1,
            "share_text": "拼团 ⇥ExtSyncGroupC⇤",
            "created_at": base_now - 26 * 3600,
            "expires_at": base_now - 2 * 3600,
        },
        now=base_now - 26 * 3600,
        check_similar=False,
    )

    # 2. 外部源再次抓取并推送：外部源称 A、B、C 都在售活跃
    # 模拟外部源推送团A（在24h内且外部仍active）
    doc_a_ret, is_new_a, _ = repo.upsert_parsed_group(
        {
            "group_order_id": gid_a,
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "商品A-更新",
            "group_price": 19.9,
            "total_people": 2,
            "remain_people": 1,
            "created_at": base_now - 10 * 3600,
            "expires_at": base_now + 14 * 3600,  # 距创建24小时到期
        },
        now=base_now,
        check_similar=False,
    )
    doc_a_after = repo.get_by_group_order_id(gid_a)
    assert doc_a_after["group_status"] == "active"
    assert doc_a_after["offline_reason"] == ""
    assert doc_a_after["expires_at"] == base_now + 14 * 3600

    # 模拟外部源推送团B（虽外部在售，但用户反馈已满，绝不复活）
    doc_b_ret, is_new_b, _ = repo.upsert_parsed_group(
        {
            "group_order_id": gid_b,
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "商品B",
            "group_price": 29.9,
            "total_people": 3,
            "remain_people": 1,
            "created_at": base_now - 2 * 3600,
            "expires_at": base_now + 10 * 3600,
        },
        now=base_now,
        check_similar=False,
    )
    doc_b_after = repo.get_by_group_order_id(gid_b)
    assert doc_b_after["group_status"] == "full"
    assert doc_b_after["user_takedown"] is True

    # 模拟外部源推送团C（已超拼多多24小时物理寿命，绝不复活）
    doc_c_ret, is_new_c, _ = repo.upsert_parsed_group(
        {
            "group_order_id": gid_c,
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "商品C",
            "group_price": 9.9,
            "total_people": 2,
            "remain_people": 1,
            "created_at": base_now - 26 * 3600,
            "expires_at": base_now + 3600,
        },
        now=base_now,
        check_similar=False,
    )
    doc_c_after = repo.get_by_group_order_id(gid_c)
    assert doc_c_after["group_status"] != "active"

    # 大厅搜索验证：仅团A上架在售
    hall = repo.search_groups(now=base_now)
    hall_gids = [it["group_order_id"] for it in hall["items"]]
    assert gid_a in hall_gids
    assert gid_b not in hall_gids
    assert gid_c not in hall_gids


def test_group_help_preserves_exported_targets_expires_pending_confirm_and_blocks_poster_hijack(tmp_path):
    from models.group_help import (
        GROUP_STATUS_PENDING_CONFIRM,
        GroupHelpPermissionError,
        PARSE_STATUS_PENDING,
        format_group_doc,
    )

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    now = 1_760_000_000.0

    # 1. 新建 parsed 拼团必须完整保留传入的 exported_targets（不再被三元运算优先级抹为空）
    inserted_doc, _, _ = repo.upsert_parsed_group(
        {
            "group_order_id": "3495229659187999001",
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "保留导出记录测试",
            "group_price": 19.9,
            "remain_people": 1,
            "exported_targets": {"miaozhuli": {"status": "success"}},
            "last_exported_at": now,
            "created_at": now,
            "expires_at": now + 3600,
        },
        now=now,
        check_similar=False,
    )
    assert inserted_doc["exported_targets"] == {"miaozhuli": {"status": "success"}}

    # 2. expire_outdated_groups 同时清理 active 与 pending_confirm 过期团，且 search_groups 保持纯只读
    repo.col.docs.append({
        "group_order_id": "3495229659187999002",
        "parse_status": PARSE_STATUS_PARSED,
        "group_status": GROUP_STATUS_PENDING_CONFIRM,
        "remain_people": 1,
        "created_at": now - 3600,
        "expires_at": now - 10,
    })
    assert [it["group_order_id"] for it in repo.search_groups(now=now)["items"]] == ["3495229659187999001"]
    all_items = {it["group_order_id"]: it for it in repo.search_groups(filter_mode="all", now=now)["items"]}
    assert format_group_doc(all_items["3495229659187999002"], now=now)["group_status"] == GROUP_STATUS_EXPIRED
    assert repo.get_by_group_order_id("3495229659187999002")["group_status"] == GROUP_STATUS_PENDING_CONFIRM
    assert repo.expire_outdated_groups(now=now) == 1
    assert repo.get_by_group_order_id("3495229659187999002")["group_status"] == GROUP_STATUS_EXPIRED

    # 3. 非团长路人重传不得覆盖在架海报与 parse_status，也不得复活已下架拼团
    gid = "3495229659187999003"
    short_url = "https://file-link.pinduoduo.com/s999003"
    svc = GroupHelpService(
        repo=repo,
        poster_dir=tmp_path / "posters_sec",
        http_get=lambda *a, **k: SimpleNamespace(
            status_code=307,
            headers={"Location": f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid}&refer_share_id=s3"},
            text="",
        ),
        ai_generator=lambda *a, **k: {
            "status": "✅ 成功",
            "content": json.dumps({
                "is_group_poster": True, "is_compliant": True, "goods_name": "受保护海报名",
                "keywords": ["受保护"], "group_price": 29.9, "total_people": 3, "remain_people": 2,
                "remaining_seconds": 3600,
            }),
        },
    )
    owner_up = svc.submit_poster_image(_make_poster_image_bytes(short_url), viewer_uid="u_owner_1")
    svc.process_pending_batch(batch_size=5)
    poster_file = svc.get_poster_file_path(gid)
    orig_bytes = b"OWNER_CANONICAL_POSTER_MARKER"
    poster_file.write_bytes(orig_bytes)

    hijack = svc.submit_poster_image(_make_poster_image_bytes(short_url), viewer_uid="u_stranger_2")
    assert hijack["is_new"] is False
    assert "owner_token" not in hijack
    assert repo.get_by_group_order_id(gid)["parse_status"] == PARSE_STATUS_PARSED
    assert poster_file.read_bytes() == orig_bytes

    svc.submit_feedback_detailed(gid, "mark_full", viewer_uid="u_owner_1", owner_token=owner_up["owner_token"])
    with pytest.raises(GroupHelpPermissionError) as exc_info:
        svc.submit_poster_image(_make_poster_image_bytes(short_url), viewer_uid="u_stranger_2")
    assert exc_info.value.status_code == 403 and exc_info.value.error_code == "owner_only"


def test_search_groups_always_prioritizes_local_user_groups_over_external():
    """验证本平台用户自主发布的多人团在所有筛选/搜索/分页场景下始终排在外部采集团之前。"""
    from models.group_help import (
        ENTRY_TYPE_POSTER,
        SOURCE_USER_TEXT,
        SOURCE_USER_UPLOAD,
    )

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    now = 1_795_500_000.0

    # 1. 外部采集团：最新发布、0点击、仅差1人（如果按旧排序会霸占最顶部）
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_ExtAcdog01",
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "清风抽纸原木24包",
            "group_price": 19.9,
            "remain_people": 1,
            "created_at": now - 10,
            "expires_at": now + 36000,
        },
        now=now,
        check_similar=False,
    )
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_ExtMiao01",
            "entry_type": "token",
            "source": "miaozhuli",
            "goods_name": "清风抽纸软抽20包",
            "group_price": 16.9,
            "remain_people": 1,
            "created_at": now - 5,
            "expires_at": now + 36000,
        },
        now=now,
        check_similar=False,
    )

    # 2. 本平台用户口令团：有 2 次点击，差 1 人
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_LocalTxt01",
            "entry_type": "token",
            "source": SOURCE_USER_TEXT,
            "goods_name": "清风抽纸手帕纸",
            "group_price": 12.9,
            "remain_people": 1,
            "created_at": now - 200,
            "expires_at": now + 36000,
        },
        now=now,
        check_similar=False,
    )
    for _ in range(2):
        repo.increment_click("tok_LocalTxt01", now=now)

    # 3. 本平台用户海报团：有 5 次点击，还差 3 人，发布较早 -> 仍必须压过所有外部团
    repo.upsert_parsed_group(
        {
            "group_order_id": "3495229659187888001",
            "entry_type": ENTRY_TYPE_POSTER,
            "source": SOURCE_USER_UPLOAD,
            "goods_name": "清风抽纸整箱装",
            "group_price": 29.9,
            "remain_people": 3,
            "created_at": now - 500,
            "expires_at": now + 36000,
        },
        now=now,
        check_similar=False,
    )
    for _ in range(5):
        repo.increment_click("3495229659187888001", now=now)

    # 4. 历史缺失 source 字段的存量用户团：有 4 次点击，差 2 人 -> 同样视为本平台用户团
    repo.col.docs.append(
        {
            "group_order_id": "3495229659187888002",
            "entry_type": ENTRY_TYPE_POSTER,
            "parse_status": PARSE_STATUS_PARSED,
            "group_status": GROUP_STATUS_ACTIVE,
            "goods_name": "清风抽纸历史存量团",
            "group_price": 24.9,
            "remain_people": 2,
            "click_count": 4,
            "created_at": now - 400,
            "expires_at": now + 36000,
        }
    )

    # 5. 已过期的一个本平台团与一个外部团（用于验证 filter_mode="all"）
    repo.col.docs.extend(
        [
            {
                "group_order_id": "tok_LocalExp01",
                "source": SOURCE_USER_TEXT,
                "parse_status": PARSE_STATUS_PARSED,
                "group_status": GROUP_STATUS_EXPIRED,
                "goods_name": "清风已过期本地团",
                "remain_people": 1,
                "click_count": 3,
                "created_at": now - 600,
                "expires_at": now - 10,
            },
            {
                "group_order_id": "tok_ExtExp01",
                "source": "acdog",
                "parse_status": PARSE_STATUS_PARSED,
                "group_status": GROUP_STATUS_EXPIRED,
                "goods_name": "清风已过期外部团",
                "remain_people": 1,
                "click_count": 0,
                "created_at": now - 100,
                "expires_at": now - 10,
            },
        ]
    )

    # (a) 默认大厅列表 (active)：3 个本平台团全在 2 个外部团前面，且本平台内部按 click_count ASC
    res_active = repo.search_groups(filter_mode="active", limit=20, now=now)
    assert [it["group_order_id"] for it in res_active["items"]] == [
        "tok_LocalTxt01",         # local, clicks=2
        "3495229659187888002",    # local (legacy missing source), clicks=4
        "3495229659187888001",    # local, clicks=5
        "tok_ExtMiao01",          # external, clicks=0, newer
        "tok_ExtAcdog01",         # external, clicks=0, older
    ]

    # (b) 多页分页连续性 (limit=2)：跨页顺序稳定且无遗漏重复
    p1 = repo.search_groups(filter_mode="active", offset=0, limit=2, now=now)
    p2 = repo.search_groups(filter_mode="active", offset=2, limit=2, now=now)
    p3 = repo.search_groups(filter_mode="active", offset=4, limit=2, now=now)
    assert p1["has_more"] is True and p2["has_more"] is True and p3["has_more"] is False
    paged_ids = [it["group_order_id"] for it in (p1["items"] + p2["items"] + p3["items"])]
    assert paged_ids == [it["group_order_id"] for it in res_active["items"]]

    # (c) 仅差 1 人 (almost)：本平台差 1 人团（2点击）排在外部差 1 人团（0点击）前面
    res_almost = repo.search_groups(filter_mode="almost", limit=20, now=now)
    assert [it["group_order_id"] for it in res_almost["items"]] == [
        "tok_LocalTxt01",
        "tok_ExtMiao01",
        "tok_ExtAcdog01",
    ]

    # (d) 关键词搜索：同样遵循本平台团优先
    res_kw = repo.search_groups(keyword="清风", filter_mode="active", limit=20, now=now)
    assert [it["group_order_id"] for it in res_kw["items"]] == [
        "tok_LocalTxt01",
        "3495229659187888002",
        "3495229659187888001",
        "tok_ExtMiao01",
        "tok_ExtAcdog01",
    ]

    # (e) 全部模式 (all)：active 状态在前（本地先于外部），expired 状态在后（本地先于外部）
    res_all = repo.search_groups(filter_mode="all", limit=20, now=now)
    assert [it["group_order_id"] for it in res_all["items"]] == [
        "tok_LocalTxt01",
        "3495229659187888002",
        "3495229659187888001",
        "tok_ExtMiao01",
        "tok_ExtAcdog01",
        "tok_LocalExp01",
        "tok_ExtExp01",
    ]


def test_local_user_groups_not_blocked_overwritten_or_duplicated_by_external_sources(tmp_path):
    """验证：外部团不拦截本平台同款匹配、不覆盖/不重复回流本平台用户团，本平台用户再提交外部团可升格为本平台优先团。"""
    from models.group_help import (
        GROUP_STATUS_PENDING_CONFIRM,
        SOURCE_USER_TEXT,
        SOURCE_USER_UPLOAD,
    )

    import time as _time
    GroupHelpImporter = _load_mobile_script("group_help_importer").GroupHelpImporter
    repo = GroupHelpRepository(db_instance=_MemoryDB())
    now = _time.time()

    # 1. 大厅已有一个外部 acdog 采集的农夫山泉团（还有另一个外部团）
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_ExtWater01",
            "entry_type": "token",
            "source": "acdog",
            "goods_name": "农夫山泉饮用天然水550ml*24瓶",
            "group_price": 19.9,
            "total_people": 3,
            "remain_people": 1,
            "share_text": "快来拼团 ⇥ExtWater01⇤",
            "share_code": "ExtWater01",
            "created_at": now - 60,
            "expires_at": now + 36000,
        },
        now=now,
        check_similar=False,
    )
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_ExtOther99",
            "entry_type": "token",
            "source": "miaozhuli",
            "goods_name": "维达抽纸18包",
            "group_price": 18.8,
            "total_people": 2,
            "remain_people": 1,
            "share_text": "快来拼团 ⇥ExtOther99⇤",
            "share_code": "ExtOther99",
            "created_at": now - 30,
            "expires_at": now + 36000,
        },
        now=now,
        check_similar=False,
    )

    svc = GroupHelpService(repo=repo, poster_dir=tmp_path / "posters")

    # 2. 本平台用户 A 发布同款同价农夫山泉 -> 绝不被外部 acdog 团截流为 pending_confirm，必须直接 active 上架并排第一
    res_u1 = svc.submit_text_group(
        share_text="快来帮我拼 ⇥LocalWater1⇤",
        goods_name="农夫山泉饮用天然水550ml*24瓶",
        group_price=19.9,
        total_people=3,
        remain_people=2,
        publisher_nick="本平台团长A",
        viewer_uid="u_local_a",
    )
    assert res_u1["data"]["group_status"] == GROUP_STATUS_ACTIVE
    assert res_u1["data"]["matched_group_order_id"] == ""
    assert res_u1["data"]["source"] == SOURCE_USER_TEXT

    # 3. 本平台用户 B 再发同款同价农夫山泉 -> 正确匹配到本平台用户 A 的团（而非外部 acdog 团）
    res_u2 = svc.submit_text_group(
        share_text="快来帮我拼 ⇥LocalWater2⇤",
        goods_name="农夫山泉饮用天然水550ml*24瓶",
        group_price=19.9,
        total_people=3,
        remain_people=2,
        viewer_uid="u_local_b",
    )
    assert res_u2["data"]["group_status"] == GROUP_STATUS_PENDING_CONFIRM
    assert res_u2["data"]["matched_group_order_id"] == "tok_LocalWater1"

    # 4. 本平台用户 C 上传带口令的海报团（数字 group_order_id + share_code="PosterCode99"）
    poster_gid = "3510310577796999001"
    repo.create_or_refresh_initial_group(
        {
            "group_order_id": poster_gid,
            "entry_type": "poster",
            "source": SOURCE_USER_UPLOAD,
            "share_text": "拼多多 ⇥PosterCode99⇤",
            "share_code": "PosterCode99",
            "poster_path": str(tmp_path / "posters" / f"{poster_gid}.jpg"),
            "owner_token": "tok_poster_own",
            "created_at": now,
        }
    )
    repo.mark_parse_succeeded(
        poster_gid,
        {
            "goods_name": "蓝月亮洗衣液3kg",
            "group_price": 29.9,
            "total_people": 3,
            "remain_people": 2,
            "remaining_seconds": 36000,
        },
        now=now + 1,
    )

    # 5. 外部秒助力回流同步：同时抓回了用户 A 的口令团和用户 C 海报附带的口令
    #    - 绝不可覆盖用户 A 的 remain_people=2 / total_people=3 / publisher_nick / source
    #    - 绝不可为用户 C 的 PosterCode99 生成重复的 tok_PosterCode99 外部记录
    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload
            self.status_code = 200

        def json(self):
            return self._payload

    def _fake_get(url, params=None, headers=None, timeout=12):
        if (params or {}).get("page", 1) != 1:
            return _FakeResp({"items": []})
        if "acdog" in url:
            return _FakeResp(
                {
                    "items": [
                        {
                            "id": "ext1",
                            "platform": "pdd",
                            "rawText": "快来拼团 ⇥ExtWater01⇤",
                            "coreCode": "ExtWater01",
                            "price": 19.9,
                            "titleDisplay": "农夫山泉饮用天然水550ml*24瓶",
                            "groupSize": 3,
                            "spotsLeft": 1,
                            "status": "active",
                            "createdAt": int((now - 60) * 1000),
                            "expiresAt": int((now + 36000) * 1000),
                        }
                    ]
                }
            )
        return _FakeResp(
            {
                "items": [
                    {
                        "id": 900,
                        "nick": "秒助原团",
                        "title": "维达抽纸18包",
                        "share_text": "快来拼团 ⇥ExtOther99⇤",
                        "price": 18.8,
                        "team_size": 2,
                        "status": "active",
                        "marks": {"full": 0, "expire": 0},
                        "time_left": 36000,
                    },
                    {
                        "id": 901,
                        "nick": "秒助匿名号",
                        "title": "农夫山泉（被回流修改）",
                        "share_text": "秒助力 ⇥LocalWater1⇤",
                        "price": 19.9,
                        "team_size": 2,
                        "status": "active",
                        "marks": {"full": 0, "expire": 0},
                        "time_left": 18000,
                    },
                    {
                        "id": 902,
                        "nick": "秒助回流",
                        "title": "蓝月亮洗衣液3kg",
                        "share_text": "秒助力 ⇥PosterCode99⇤",
                        "price": 29.9,
                        "team_size": 3,
                        "status": "active",
                        "marks": {"full": 0, "expire": 0},
                        "time_left": 18000,
                    },
                ]
            }
        )

    importer = GroupHelpImporter(repo=repo, http_get=_fake_get, pages=1)
    imp_res = importer.run_once(now=now + 60)
    assert imp_res["sources"]["acdog"]["upserted"] == 0
    assert imp_res["sources"]["acdog"]["unchanged"] == 1
    assert imp_res["sources"]["miaozhuli"]["upserted"] == 0
    assert imp_res["sources"]["miaozhuli"]["unchanged"] == 3
    assert imp_res["offline_synced"] == 0

    u1_after = repo.get_by_group_order_id("tok_LocalWater1")
    assert u1_after["source"] == SOURCE_USER_TEXT
    assert u1_after["remain_people"] == 2
    assert u1_after["total_people"] == 3
    assert u1_after["goods_name"] == "农夫山泉饮用天然水550ml*24瓶"
    assert u1_after["publisher_nick"] == "本平台团长A"
    assert repo.get_by_group_order_id("tok_PosterCode99") is None

    # 6. 本平台用户 D 通过口令发布一个此前由 acdog 采集的在架团 -> 自动升格为 user_text 并签发 owner_token
    res_upgrade = svc.submit_text_group(
        share_text="快来帮我拼 ⇥ExtWater01⇤",
        goods_name="农夫山泉饮用天然水550ml*24瓶",
        group_price=19.9,
        total_people=3,
        remain_people=1,
        viewer_uid="u_local_d",
    )
    assert res_upgrade["data"]["source"] == SOURCE_USER_TEXT
    assert res_upgrade.get("owner_token")

    # 升格后防劫持校验依然生效（路人再次提交同一口令必须报错）
    with pytest.raises(ValueError, match="已在大厅中存在"):
        svc.submit_text_group(
            share_text="恶意篡改 ⇥ExtWater01⇤",
            goods_name="篡改商品名",
            group_price=1.0,
            remain_people=1,
            viewer_uid="u_stranger",
        )

    # 7. 本平台用户 E 对一个此前由外部采集入库的数字团单补传真实海报 -> 升格为 user_upload 并签发 owner_token
    ext_num_gid = "3510310577796999002"
    ext_short_url = "https://file-link.pinduoduo.com/extnum2"
    repo.upsert_parsed_group(
        {
            "group_order_id": ext_num_gid,
            "entry_type": "link",
            "source": "acdog",
            "goods_name": "外部链接采集商品",
            "group_price": 39.9,
            "total_people": 3,
            "remain_people": 1,
            "created_at": now - 120,
            "expires_at": now + 36000,
        },
        now=now,
        check_similar=False,
    )
    poster_svc = GroupHelpService(
        repo=repo,
        poster_dir=tmp_path / "posters",
        http_get=lambda *a, **k: SimpleNamespace(
            status_code=307,
            headers={"Location": f"https://mobile.yangkeduo.com/group7.html?group_order_id={ext_num_gid}"},
            text="",
        ),
        ai_generator=lambda *a, **k: {
            "status": "✅ 成功",
            "content": json.dumps(
                {
                    "is_group_poster": True,
                    "is_compliant": True,
                    "goods_name": "用户补传海报名",
                    "keywords": ["补传"],
                    "group_price": 39.9,
                    "total_people": 3,
                    "remain_people": 2,
                    "remaining_seconds": 36000,
                }
            ),
        },
    )
    up_ext_poster = poster_svc.submit_poster_image(_make_poster_image_bytes(ext_short_url), viewer_uid="u_local_e")
    assert up_ext_poster.get("owner_token")
    assert up_ext_poster["data"]["source"] == SOURCE_USER_UPLOAD
    poster_svc.process_pending_batch(batch_size=2)
    assert repo.get_by_group_order_id(ext_num_gid)["source"] == SOURCE_USER_UPLOAD

    # 最终大厅排序：所有本平台团（含刚升格的 tok_ExtWater01 与 ext_num_gid）全排在仅剩的外部团 tok_ExtOther99 之前
    hall_ids = [it["group_order_id"] for it in repo.search_groups(limit=20)["items"]]
    assert hall_ids[-1] == "tok_ExtOther99"
    assert set(hall_ids[:-1]) == {"tok_LocalWater1", poster_gid, "tok_ExtWater01", ext_num_gid}


def test_submit_text_link_fixes_chinese_suffix_multihop_product_detection_and_logging(tmp_path, monkeypatch):
    """验证：
    1. 拼多多短链紧跟中文/标点时，不再把中文吞进 URL 导致误杀；
    2. `file-link.pinduoduo.com/9g:/⇥code⇤` 前缀形态可直接发口令，不浪费外网解析；
    3. 官网白名单内多跳重定向（<=3跳）与 URL 编码嵌套 group_order_id 可正确解析；站外跳转严格拦截；
    4. 普通商品页链接（直贴或短链重定向到 goods.html/goods2.html）精确返回 error_code=product_link_not_group；
    5. 400 拦截日志脱敏记录输入特征与细分错误码。
    """
    import logging
    import config
    import main as main_module
    from dataclasses import replace

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    gid_chinese = "3521999000111222331"
    gid_multihop = "3521999000111222332"
    gid_nested = "3521999000111222333"

    class _FakeResp:
        def __init__(self, status_code=307, location="", text=""):
            self.status_code = status_code
            self.headers = {"Location": location} if location else {}
            self.text = text

    fetched_urls = []

    def _fake_http_get(url, headers=None, allow_redirects=False, timeout=8):
        assert allow_redirects is False
        fetched_urls.append(url)
        if url == "https://file-link.pinduoduo.com/CleanShort":
            return _FakeResp(307, f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid_chinese}")
        if url == "https://file-link.pinduoduo.com/Hop1":
            return _FakeResp(302, "https://mobile.yangkeduo.com/redirect?step=2")
        if url == "https://mobile.yangkeduo.com/redirect?step=2":
            return _FakeResp(307, f"https://mobile.yangkeduo.com/group7.html?group_order_id={gid_multihop}")
        if url == "https://file-link.pinduoduo.com/HopEvil":
            return _FakeResp(302, "https://evil.example.com/steal")
        if url == "https://file-link.pinduoduo.com/ProdShort":
            return _FakeResp(307, "https://mobile.yangkeduo.com/goods2.html?goods_id=987654321")
        if url == "https://file-link.pinduoduo.com/EmptyShort":
            return _FakeResp(200, text="<html><body>普通活动页</body></html>")
        raise AssertionError(f"Unexpected URL fetched: {url}")

    service = GroupHelpService(repo=repo, poster_dir=tmp_path, http_get=_fake_http_get)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 1. 短链紧跟中文/标点不再吞中文
        r_cn = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "https://file-link.pinduoduo.com/CleanShort快来拼旺仔牛奶，差1人",
                "goods_name": "旺仔牛奶125ml*18盒",
                "group_price": 29.0,
            },
        )
        assert r_cn.status_code == 200, r_cn.text
        assert r_cn.json()["data"]["group_order_id"] == gid_chinese
        assert fetched_urls[-1] == "https://file-link.pinduoduo.com/CleanShort"

        # 2. `9g:/⇥code⇤` 前缀不发多余 HTTP 请求
        fetched_before = len(fetched_urls)
        r_prefix = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "https://file-link.pinduoduo.com/9g:/⇥PrefixTok88⇤ 复制并打开拼多多APP，19.9元拼团购买抽纸",
                "goods_name": "清风抽纸20包",
                "group_price": 19.9,
                "remain_people": 1,
            },
        )
        assert r_prefix.status_code == 200, r_prefix.text
        assert r_prefix.json()["data"]["group_order_id"] == "tok_PrefixTok88"
        assert len(fetched_urls) == fetched_before

        # 3. 多跳重定向 + 嵌套编码 group_order_id
        r_hop = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "https://file-link.pinduoduo.com/Hop1",
                "goods_name": "蓝月亮洗衣液",
                "group_price": 29.9,
                "remain_people": 1,
            },
        )
        assert r_hop.status_code == 200, r_hop.text
        assert r_hop.json()["data"]["group_order_id"] == gid_multihop

        nested_url = (
            "https://mobile.yangkeduo.com/login.html?refer_page_url="
            + f"https%3A%2F%2Fmobile.yangkeduo.com%2Fgroup7.html%3Fgroup_order_id%3D{gid_nested}"
        )
        r_nested = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": nested_url,
                "goods_name": "德佑湿厕纸8包",
                "group_price": 24.9,
                "remain_people": 1,
            },
        )
        assert r_nested.status_code == 200, r_nested.text
        assert r_nested.json()["data"]["group_order_id"] == gid_nested

        # 4. 重定向到外部域名必须拦截且绝不请求外部域名
        r_evil_hop = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": "https://file-link.pinduoduo.com/HopEvil",
                "goods_name": "测试拦截外链跳",
                "group_price": 9.9,
                "remain_people": 1,
            },
        )
        assert r_evil_hop.status_code == 400
        assert not any("evil.example.com" in u for u in fetched_urls)

        # 5. 直贴普通商品链接（零外网请求）与短链跳转到普通商品页均返回 product_link_not_group 并打印脱敏日志
        log_buf = io.StringIO()
        log_handler = logging.StreamHandler(log_buf)
        log_handler.setLevel(logging.WARNING)
        group_help_api.logger.addHandler(log_handler)
        try:
            fetched_before_prod = len(fetched_urls)
            r_prod_direct = client.post(
                "/api/group_help/submit_text",
                json={
                    "share_text": "https://mobile.yangkeduo.com/goods.html?goods_id=123456789&refer_share_uin=SECRET_UIN",
                    "goods_name": "旺仔牛奶18盒",
                    "group_price": 29.0,
                },
            )
            assert r_prod_direct.status_code == 400
            assert r_prod_direct.json()["error_code"] == "product_link_not_group"
            assert len(fetched_urls) == fetched_before_prod

            r_prod_short = client.post(
                "/api/group_help/submit_text",
                json={
                    "share_text": "https://file-link.pinduoduo.com/ProdShort",
                    "goods_name": "旺仔牛奶18盒",
                    "group_price": 29.0,
                    "remain_people": 1,
                },
            )
            assert r_prod_short.status_code == 400
            assert r_prod_short.json()["error_code"] == "product_link_not_group"

            r_empty = client.post(
                "/api/group_help/submit_text",
                json={
                    "share_text": "https://file-link.pinduoduo.com/EmptyShort",
                    "goods_name": "旺仔牛奶18盒",
                    "group_price": 29.0,
                    "remain_people": 1,
                },
            )
            assert r_empty.status_code == 400
            assert r_empty.json()["error_code"] == "unresolved_group_link"

            r_plain = client.post(
                "/api/group_help/submit_text",
                json={
                    "share_text": "我想拼旺仔牛奶125ml",
                    "goods_name": "旺仔牛奶18盒",
                    "group_price": 29.0,
                },
            )
            assert r_plain.status_code == 400
            assert r_plain.json()["error_code"] == "missing_token_or_link"
        finally:
            group_help_api.logger.removeHandler(log_handler)

        log_text = log_buf.getvalue()
        assert "【多人团发团拦截】" in log_text
        assert "product_link_not_group" in log_text
        assert "SECRET_UIN" not in log_text
        assert "ProdShort" not in log_text
        assert "/<short:" in log_text


def test_format_group_doc_marks_is_local_user_flag():
    from models.group_help import format_group_doc

    now_ts = 1770000000.0
    base = {
        "group_order_id": "3521243867391983831",
        "goods_name": "测试拼团商品",
        "remain_people": 1,
        "created_at": now_ts - 60,
        "expires_at": now_ts + 3600,
    }

    assert format_group_doc({**base, "source": "user_upload"}, now=now_ts)["is_local_user"] is True
    assert format_group_doc({**base, "source": "user_text"}, now=now_ts)["is_local_user"] is True
    assert format_group_doc({**base, "source": ""}, now=now_ts)["is_local_user"] is True
    assert format_group_doc({**base, "source": None}, now=now_ts)["is_local_user"] is True
    assert format_group_doc(dict(base), now=now_ts)["is_local_user"] is True
    assert format_group_doc({**base, "source": "acdog"}, now=now_ts)["is_local_user"] is False
    assert format_group_doc({**base, "source": "miaozhuli"}, now=now_ts)["is_local_user"] is False


def test_combined_token_plus_link_submit_and_cloud_pull_filter(tmp_path, monkeypatch):
    """验证口令+邀请链接混合提交会升级为数字团单并保留口令，链接解析失败优雅降级，且云端拉取脚本不误杀此类团。"""
    import config
    import main as main_module
    from dataclasses import replace

    repo = GroupHelpRepository(db_instance=_MemoryDB())
    good_short = "https://file-link.pinduoduo.com/hybridGood1"
    bad_short = "https://file-link.pinduoduo.com/hybridDead1"
    numeric_gid = "3529888777666555444"

    class _FakeResp:
        def __init__(self, status_code=307, location=""):
            self.status_code = status_code
            self.headers = {"Location": location} if location else {}

    def _fake_http_get(url, allow_redirects=False, timeout=10, headers=None):
        if url == good_short:
            return _FakeResp(
                307,
                f"https://mobile.yangkeduo.com/group7.html?group_order_id={numeric_gid}&refer_share_id=hyb1",
            )
        return _FakeResp(404)

    service = GroupHelpService(repo=repo, poster_dir=tmp_path, http_get=_fake_http_get)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 1. 口令 + 有效拼团短链：升级为 19 位数字 group_order_id 与 h5/app 直跳，同时保留 share_code 与 share_text
        r_ok = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": f"H:/⇥HybTokOk1⇤ 29.9元拼团购买洁柔抽纸24包\n{good_short}",
                "goods_name": "洁柔抽纸24包",
                "group_price": 29.9,
                "remain_people": 1,
            },
        )
        assert r_ok.status_code == 200, r_ok.text
        d_ok = r_ok.json()["data"]
        assert d_ok["group_order_id"] == numeric_gid
        assert d_ok["entry_type"] == "link"
        assert d_ok["share_code"] == "HybTokOk1"
        assert "⇥HybTokOk1⇤" in d_ok["share_text"]
        assert f"group_order_id={numeric_gid}" in d_ok["h5_join_url"]
        assert f"group_order_id={numeric_gid}" in d_ok["app_wake_url"]

        # 2. 口令 + 失效短链：不报错阻断，优雅降级为纯口令团 tok_...
        r_fallback = client.post(
            "/api/group_help/submit_text",
            json={
                "share_text": f"H:/⇥HybTokFb2⇤ 19.9元拼团购买维达抽纸20包\n{bad_short}",
                "goods_name": "维达抽纸20包",
                "group_price": 19.9,
                "remain_people": 1,
            },
        )
        assert r_fallback.status_code == 200, r_fallback.text
        d_fb = r_fallback.json()["data"]
        assert d_fb["group_order_id"] == "tok_HybTokFb2"
        assert d_fb["entry_type"] == "token"
        assert d_fb["share_code"] == "HybTokFb2"

    # 3. 验证 group_help_cloud_pull 不会因 entry_type="link" 误杀带 share_code 的混合团，同时仍过滤无口令的纯链接团
    import time

    pull_mod = _load_mobile_script("group_help_cloud_pull")
    now_ts = time.time()
    hybrid_item = {
        **d_ok,
        "remaining_seconds": 3600,
    }
    bare_link_item = {
        "group_order_id": "3529888777666555999",
        "entry_type": "link",
        "source": "user_text",
        "is_local_user": True,
        "parse_status": "parsed",
        "group_status": "active",
        "user_takedown": False,
        "remain_people": 1,
        "remaining_seconds": 3600,
        "share_code": "",
        "share_text": "https://file-link.pinduoduo.com/onlyLink1",
        "h5_join_url": "https://mobile.yangkeduo.com/group7.html?group_order_id=3529888777666555999",
    }
    assert pull_mod.skip_reason(hybrid_item, now_ts) == ""
    assert pull_mod.is_actionable_token(hybrid_item, now_ts) is True
    q_item = pull_mod.to_queue_item(hybrid_item)
    assert q_item["share_code"] == "HybTokOk1"
    assert q_item["product_link"] == good_short
    assert pull_mod.skip_reason(bare_link_item, now_ts) == "not_token"


def test_help_card_initial_0_cards_zero_card_guard_confirm_and_script_sync(tmp_path, monkeypatch):
    """验证新老用户初始 0 张卡、无新人首单资格对未放卡团拒领、实卡托管、红点核对确认/驳回及与后台脚本共维护。"""
    import time
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from models.group_help import HELPER_SOURCE_SCRIPT_SYNC, INITIAL_HELP_CARD_BALANCE, format_group_doc
    from services.user_service import UserService

    def _fake_get(url, headers=None, allow_redirects=False, timeout=8):
        return SimpleNamespace(
            status_code=307,
            headers={"Location": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187999999"},
            text="",
        )

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path, http_get=_fake_get)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    # 历史老用户首次访问保持 0 张初始必成卡（从未使用过必成卡时 has_used_help_card=False）
    service.user_repo.col.insert_one({"uid": "u_legacy_seed", "phone": "13900001099"})
    legacy_guard = service.get_viewer_guard("u_legacy_seed")
    assert legacy_guard["help_card_balance"] == INITIAL_HELP_CARD_BALANCE
    assert legacy_guard["has_used_help_card"] is False

    app = create_app()
    with TestClient(app) as client:
        owner = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900001001", "password": "password123", "mode": "register"},
        ).json()["user"]
        helper = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900001002", "password": "password123", "mode": "register"},
        ).json()["user"]
        helper2 = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900001003", "password": "password123", "mode": "register"},
        ).json()["user"]
        helper_used = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900001004", "password": "password123", "mode": "register"},
        ).json()["user"]
        service.user_repo.col.update_one({"uid": helper_used["uid"]}, {"$set": {"has_used_help_card": True}})

        owner_h = {"Authorization": f"Bearer {owner['auth_token']}"}
        helper_h = {"Authorization": f"Bearer {helper['auth_token']}"}
        helper2_h = {"Authorization": f"Bearer {helper2['auth_token']}"}
        helper_used_h = {"Authorization": f"Bearer {helper_used['auth_token']}"}

        # 新注册用户初始为 0 张必成卡（需先帮人拼 1 单激活）
        assert INITIAL_HELP_CARD_BALANCE == 0
        assert service.get_viewer_guard(owner["uid"])["help_card_balance"] == 0
        assert service.get_viewer_guard(helper["uid"])["help_card_balance"] == 0

        # 团长先免费发 1 个差 2 人的团：团长视角 help_reward_cards=0，已失首单资格的老用户对未放卡团拒绝领卡
        r_pub = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={
                "share_text": "H:/⇥CardFree01⇤ 19.9元拼团购买维达超韧抽纸24包，仅剩2个名额",
                "goods_name": "维达超韧抽纸24包",
                "group_price": 19.9,
                "remain_people": 2,
                "total_people": 3,
            },
        )
        assert r_pub.status_code == 200
        gid = r_pub.json()["data"]["group_order_id"]
        assert r_pub.json()["data"]["help_reward_cards"] == 0
        assert r_pub.json()["data"]["has_custom_reward"] is False
        assert client.post(f"/api/group_help/claims/{gid}", headers=helper_used_h, json={"pdd_nick": "未放卡禁领"}).status_code == 400

        # 团长（已用过必成卡的老用户）攒到 4 张卡后设置每人 1 张（差 2 人需锁 2 张，剩余 2 张）-> 大厅/详情显示 1 张真卡
        service.user_repo.col.update_one({"uid": owner["uid"]}, {"$set": {"has_used_help_card": True}})
        service.user_repo.grant_help_cards(owner["uid"], 4)
        r_set = client.post(f"/api/group_help/reward/{gid}", headers=owner_h, json={"reward_per_helper": 1})
        assert r_set.status_code == 200
        assert r_set.json()["data"]["help_reward_cards"] == 1
        assert r_set.json()["data"]["has_custom_reward"] is True
        assert r_set.json()["viewer_guard"]["help_card_balance"] == 2
        assert r_set.json()["viewer_guard"]["help_card_frozen"] == 2

        # 免登录申请领卡 -> 自动分配初始账号并登记成功；给自己团申请领卡 -> 400
        r_unauth = client.post(f"/api/group_help/claims/{gid}", json={"pdd_nick": "路人甲"})
        assert r_unauth.status_code == 200
        assert r_unauth.json().get("auth_token")
        guest_claim_id = r_unauth.json()["claim"]["claim_id"]
        # 清理该免登录路人申请以便下文精确验证 helper1/helper2 两条红点
        assert client.post(
            f"/api/group_help/claims/{guest_claim_id}/resolve",
            headers=owner_h,
            json={"decision": "reject"},
        ).status_code == 200
        r_self = client.post(f"/api/group_help/claims/{gid}", headers=owner_h, json={"pdd_nick": "我自己"})
        assert r_self.status_code == 400

        # 帮拼人 1 点击跳转并填拼多多昵称申请领卡（不立即减人数、不立即发卡）
        assert client.post(f"/api/group_help/click/{gid}", headers=helper_h).status_code == 200
        r_claim1 = client.post(
            f"/api/group_help/claims/{gid}",
            headers=helper_h,
            json={"pdd_nick": "阳光张姐"},
        )
        assert r_claim1.status_code == 200, r_claim1.text
        c1 = r_claim1.json()["claim"]
        assert c1["status"] == "pending"
        assert c1["reward_cards"] == 1
        assert r_claim1.json()["data"]["remain_people"] == 2
        assert r_claim1.json()["viewer_guard"]["pdd_nick"] == "阳光张姐"
        assert r_claim1.json()["viewer_guard"]["help_card_balance"] == 0

        # 重复提交同团被拦截
        r_dup = client.post(f"/api/group_help/claims/{gid}", headers=helper_h, json={"pdd_nick": "阳光张姐"})
        assert r_dup.status_code == 400 and r_dup.json()["error_code"] == "already_claimed"

        # 帮拼人 2 也申请，但团长核对发现没拼 -> 驳回
        r_claim2 = client.post(
            f"/api/group_help/claims/{gid}",
            headers=helper2_h,
            json={"pdd_nick": "乱点的李四"},
        )
        assert r_claim2.status_code == 200
        c2 = r_claim2.json()["claim"]

        # 团长查询 my_center：能看到红点数为 2 与待确认列表
        r_center = client.post("/api/group_help/my_center", headers=owner_h, json={"owner_tokens": {}})
        assert r_center.status_code == 200
        cd = r_center.json()["data"]
        assert cd["pending_total"] == 2
        assert cd["viewer_guard"]["pending_owner_claims_count"] == 2
        assert len(cd["pending_claims_by_group"][gid]) == 2

        # 非团长越权处理 -> 403
        r_hack = client.post(
            f"/api/group_help/claims/{c1['claim_id']}/resolve",
            headers=helper_h,
            json={"decision": "confirm"},
        )
        assert r_hack.status_code == 403

        # 团长驳回 c2：不发卡、不减人数
        r_rej = client.post(
            f"/api/group_help/claims/{c2['claim_id']}/resolve",
            headers=owner_h,
            json={"decision": "reject"},
        )
        assert r_rej.status_code == 200
        assert r_rej.json()["granted_cards"] == 0
        assert r_rej.json()["data"]["remain_people"] == 2
        assert service.get_viewer_guard(helper2["uid"])["help_card_balance"] == 0

        # 团长确认 c1：写入 confirmed_helpers + 人数减 1 + 帮拼人余额 0+1=1 + 冻结 2->1；二次重复确认报错防双发
        r_conf = client.post(
            f"/api/group_help/claims/{c1['claim_id']}/resolve",
            headers=owner_h,
            json={"decision": "confirm"},
        )
        assert r_conf.status_code == 200
        conf_data = r_conf.json()
        assert conf_data["granted_cards"] == 1
        assert conf_data["data"]["remain_people"] == 1
        assert [h["pdd_nick"] for h in conf_data["data"]["confirmed_helpers"]] == ["阳光张姐"]
        assert service.get_viewer_guard(helper["uid"])["help_card_balance"] == 1
        assert service.get_viewer_guard(owner["uid"])["help_card_frozen"] == 1

        r_conf_again = client.post(
            f"/api/group_help/claims/{c1['claim_id']}/resolve",
            headers=owner_h,
            json={"decision": "confirm"},
        )
        assert r_conf_again.status_code == 400
        assert service.get_viewer_guard(helper["uid"])["help_card_balance"] == 1

        # 独立后台脚本直接写入 confirmed_helpers (pdd_sync) 并去重，不冲突
        synced_doc = repo.record_confirmed_helper(
            gid,
            pdd_nick="脚本抓取拼友B",
            source=HELPER_SOURCE_SCRIPT_SYNC,
            decrement_remain=True,
            now=time.time(),
        )
        assert synced_doc is not None
        repo.record_confirmed_helper(
            gid,
            pdd_nick="脚本抓取拼友B",
            source=HELPER_SOURCE_SCRIPT_SYNC,
            decrement_remain=True,
            now=time.time(),
        )
        fmt_public = format_group_doc(repo.get_by_group_order_id(gid))
        assert fmt_public["group_status"] == GROUP_STATUS_FULL
        assert fmt_public["remain_people"] == 0
        assert fmt_public["confirmed_helpers"] == []
        assert fmt_public["confirmed_helper_count"] == 2
        fmt_owner = format_group_doc(repo.get_by_group_order_id(gid), viewer_uid=owner["uid"])
        assert [h["pdd_nick"] for h in fmt_owner["confirmed_helpers"]] == ["阳光张姐", "脚本抓取拼友B"]


def test_help_card_reward_tiers_sorting_and_escrow_refund_lifecycle(tmp_path, monkeypatch):
    """验证放卡档位(1/2/3张)、余额校验、向上追加补差、大厅排序、划转托管卡及满员/下架/过期自动退卡全链路。"""
    import time
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from services.user_service import UserService

    def _fake_get(url, headers=None, allow_redirects=False, timeout=8):
        return SimpleNamespace(
            status_code=307,
            headers={"Location": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187999999"},
            text="",
        )

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path, http_get=_fake_get)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        u_owner = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900002001", "password": "password123", "mode": "register"},
        ).json()["user"]
        u_helper = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900002002", "password": "password123", "mode": "register"},
        ).json()["user"]

        owner_h = {"Authorization": f"Bearer {u_owner['auth_token']}"}
        helper_h = {"Authorization": f"Bearer {u_helper['auth_token']}"}

        # 团长（已用过必成卡的老用户）共获赠 7 张必成卡，验证老用户按「差几人×档位」扣卡与升档补差
        service.user_repo.col.update_one({"uid": u_owner["uid"]}, {"$set": {"has_used_help_card": True}})
        service.user_repo.grant_help_cards(u_owner["uid"], 7)
        assert service.get_viewer_guard(u_owner["uid"])["help_card_balance"] == 7

        # 插入 1 个外部来源对照（应永远排在本地团后面）
        repo.upsert_parsed_group(
            {
                "group_order_id": "tok_ExtSort01",
                "source": "acdog",
                "goods_name": "外部团纸巾",
                "group_price": 9.9,
                "remain_people": 1,
                "share_text": "⇥ExtSort01⇤",
                "share_code": "ExtSort01",
            }
        )

        # 发布两个团：G_ZERO (0卡，差1人) 与 G_REWARD (差2人)
        g_free = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={
                "share_text": "H:/⇥SortFree01⇤ 15.9元拼团购买洁柔抽纸20包",
                "goods_name": "洁柔抽纸20包",
                "group_price": 15.9,
                "remain_people": 1,
            },
        ).json()["data"]["group_order_id"]

        g_reward = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={
                "share_text": "H:/⇥SortRew02⇤ 29.9元拼团购买蓝月亮洗衣液3kg，仅剩2个名额",
                "goods_name": "蓝月亮洗衣液3kg",
                "group_price": 29.9,
                "remain_people": 2,
                "total_people": 3,
            },
        ).json()["data"]["group_order_id"]

        # 为 g_reward 设置每人 1 张（需锁定 2*1=2 张）-> 余额 5，冻结 2
        r_t1 = client.post(
            f"/api/group_help/reward/{g_reward}",
            headers=owner_h,
            json={"reward_per_helper": 1},
        )
        assert r_t1.status_code == 200
        assert r_t1.json()["frozen_delta"] == 2
        assert r_t1.json()["viewer_guard"]["help_card_balance"] == 5
        assert r_t1.json()["viewer_guard"]["help_card_frozen"] == 2
        assert r_t1.json()["data"]["help_reward_cards"] == 1
        assert r_t1.json()["data"]["has_custom_reward"] is True

        # 向上追加到每人 3 张（需补差 2*3 - 2 = 4 张 <= 5）-> 余额 1，冻结 6
        r_t3 = client.post(
            f"/api/group_help/reward/{g_reward}",
            headers=owner_h,
            json={"reward_per_helper": 3},
        )
        assert r_t3.status_code == 200
        assert r_t3.json()["frozen_delta"] == 4
        assert r_t3.json()["viewer_guard"]["help_card_balance"] == 1
        assert r_t3.json()["viewer_guard"]["help_card_frozen"] == 6
        assert r_t3.json()["data"]["help_reward_cards"] == 3

        # 降档或同档必须被拦截
        assert client.post(f"/api/group_help/reward/{g_reward}", headers=owner_h, json={"reward_per_helper": 2}).status_code == 400
        assert client.post(f"/api/group_help/reward/{g_reward}", headers=owner_h, json={"reward_per_helper": 3}).status_code == 400

        # g_free 余额不够放每人 2 张（剩 1 张 < 2 张）被拒绝
        r_lack = client.post(
            f"/api/group_help/reward/{g_free}",
            headers=owner_h,
            json={"reward_per_helper": 2},
        )
        assert r_lack.status_code == 400 and r_lack.json()["error_code"] == "insufficient_help_cards"

        # 校验大厅排序：放3张卡的 g_reward 第1 > 0卡的 g_free 第2 > 外部团第3；且未放卡团对已用过必成卡的老用户不显示奖励
        service.user_repo.col.update_one({"uid": u_helper["uid"]}, {"$set": {"has_used_help_card": True}})
        r_list = client.get("/api/group_help/list", headers=helper_h).json()["data"]["items"]
        assert [it["group_order_id"] for it in r_list] == [g_reward, g_free, "tok_ExtSort01"]
        assert r_list[0]["help_reward_cards"] == 3
        assert r_list[1]["help_reward_cards"] == 0
        assert r_list[2]["help_reward_cards"] == 0

        # 帮拼人(0张)申请 g_reward，团长确认 -> 划转 3 张给帮拼人(0+3=3)，团长冻结从 6 变 3，团还差 1 人
        r_cl = client.post(f"/api/group_help/claims/{g_reward}", headers=helper_h, json={"pdd_nick": "帮拼小能手"})
        assert r_cl.status_code == 200
        cid = r_cl.json()["claim"]["claim_id"]
        r_ok = client.post(f"/api/group_help/claims/{cid}/resolve", headers=owner_h, json={"decision": "confirm"})
        assert r_ok.status_code == 200
        assert r_ok.json()["granted_cards"] == 3
        assert service.get_viewer_guard(u_helper["uid"])["help_card_balance"] == 3
        assert service.get_viewer_guard(u_owner["uid"])["help_card_frozen"] == 3
        assert r_ok.json()["data"]["remain_people"] == 1
        assert r_ok.json()["data"]["escrow_cards"] == 3

        # 团长主动下架 g_reward -> 剩余 3 张托管卡先保留 30 分钟补领期，到期后定时任务自动退回可用余额 (1 + 3 = 4)
        r_down = client.post(f"/api/group_help/feedback/{g_reward}", headers=owner_h, json={"action": "mark_full"})
        assert r_down.status_code == 200
        assert r_down.json()["refunded_cards"] == 0
        assert r_down.json()["pending_refund_cards"] == 3
        assert r_down.json()["data"]["escrow_cards"] == 3
        assert service.get_viewer_guard(u_owner["uid"])["help_card_balance"] == 1
        assert service.get_viewer_guard(u_owner["uid"])["help_card_frozen"] == 3

        # 30 分钟宽限期满后巡检自动退回 3 张托管卡
        repo.col.update_one({"group_order_id": g_reward}, {"$set": {"closed_at": time.time() - 1805}})
        service.process_pending_batch(batch_size=1)
        assert repo.get_by_group_order_id(g_reward)["escrow_cards"] == 0
        assert service.get_viewer_guard(u_owner["uid"])["help_card_balance"] == 4
        assert service.get_viewer_guard(u_owner["uid"])["help_card_frozen"] == 0

        # 再发一个团放每人 2 张卡（差1人，锁 2 张），随后模拟 24h 过期 -> 定时任务自动退回 2 张
        g_exp = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={
                "share_text": "H:/⇥ExpRew03⇤ 12.9元拼团购买清风纸巾10包",
                "goods_name": "清风纸巾10包",
                "group_price": 12.9,
                "remain_people": 1,
            },
        ).json()["data"]["group_order_id"]
        assert client.post(f"/api/group_help/reward/{g_exp}", headers=owner_h, json={"reward_per_helper": 2}).status_code == 200
        assert service.get_viewer_guard(u_owner["uid"])["help_card_balance"] == 2
        assert service.get_viewer_guard(u_owner["uid"])["help_card_frozen"] == 2

        repo.col.update_one({"group_order_id": g_exp}, {"$set": {"expires_at": time.time() - 10}})
        service.process_pending_batch(batch_size=1)
        assert service.get_viewer_guard(u_owner["uid"])["help_card_balance"] == 4
        assert service.get_viewer_guard(u_owner["uid"])["help_card_frozen"] == 0
        assert repo.get_by_group_order_id(g_exp)["group_status"] == GROUP_STATUS_EXPIRED


def test_help_card_anonymous_bind_repeat_help_and_post_takedown_confirm(tmp_path, monkeypatch):
    """验证匿名发团登录后认领放卡、实卡无7天/每日硬限制、及先下架退卡后再确认补扣。"""
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from services.user_service import UserService

    def _fake_get(url, headers=None, allow_redirects=False, timeout=8):
        return SimpleNamespace(
            status_code=307,
            headers={"Location": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187999999"},
            text="",
        )

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path, http_get=_fake_get)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        owner = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900003001", "password": "password123", "mode": "register"},
        ).json()["user"]
        assert str(owner.get("nickname") or "").startswith("好价买家_")
        helper = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900003999", "password": "password123", "mode": "register"},
        ).json()["user"]
        owner_h = {"Authorization": f"Bearer {owner['auth_token']}"}
        helper_h = {"Authorization": f"Bearer {helper['auth_token']}"}

        def _pub_group(tok_code: str, headers: dict = None, price: float = 19.9, name: str = "维达抽纸"):
            r = client.post(
                "/api/group_help/submit_text",
                headers=headers or {},
                json={
                    "share_text": f"H:/⇥{tok_code}⇤ {price}元拼团购买{name}",
                    "goods_name": name,
                    "group_price": price,
                    "remain_people": 1,
                },
            )
            assert r.status_code == 200, r.text
            return r.json()

        # 1. 严格跨号归属校验 + 历史无归属团认领：
        #    - 已有明确团长账号(owner_uid)的团，别的已登录账号即便拿着旧 owner_token 也被 403 拦截且 /my_center 绝不泄露；
        #    - 历史遗留未绑定 owner_uid 的团，才允许凭 owner_token 认领放卡。
        service.user_repo.grant_help_cards(owner["uid"], 4)
        service.user_repo.col.update_one({"uid": helper["uid"]}, {"$set": {"has_used_help_card": True}})
        pub_anon = _pub_group("AnonOwn201", headers=None, price=16.6, name="匿名发团香皂")
        anon_gid = pub_anon["data"]["group_order_id"]
        anon_tok = pub_anon["owner_token"]
        assert anon_tok
        assert client.get(f"/api/group_help/detail/{anon_gid}", headers=helper_h).json()["data"]["help_reward_cards"] == 0
        assert client.post(f"/api/group_help/claims/{anon_gid}", headers=helper_h, json={"pdd_nick": "拼友X"}).status_code == 400

        # pub_anon 已自动分配初始团长 owner_uid -> 别的登录账号 owner 拿着 anon_tok 不得篡权放卡或偷看 my_center
        r_hijack_rew = client.post(
            f"/api/group_help/reward/{anon_gid}",
            headers=owner_h,
            json={"reward_per_helper": 1, "owner_token": anon_tok},
        )
        assert r_hijack_rew.status_code == 403
        r_hijack_center = client.post(
            "/api/group_help/my_center",
            headers=owner_h,
            json={"owner_tokens": {anon_gid: anon_tok}},
        )
        assert r_hijack_center.status_code == 200
        assert all(g["group_order_id"] != anon_gid for g in r_hijack_center.json()["data"]["owner_groups"])
        assert anon_gid not in r_hijack_center.json()["data"]["pending_claims_by_group"]

        # 模拟历史无归属旧团(owner_uid="") -> 允许凭 owner_token 认领并放卡
        repo.col.update_one({"group_order_id": anon_gid}, {"$set": {"owner_uid": ""}})
        r_bind_rew = client.post(
            f"/api/group_help/reward/{anon_gid}",
            headers=owner_h,
            json={"reward_per_helper": 1, "owner_token": anon_tok},
        )
        assert r_bind_rew.status_code == 200
        assert r_bind_rew.json()["viewer_guard"]["help_card_balance"] == 3
        c_anon = client.post(f"/api/group_help/claims/{anon_gid}", headers=helper_h, json={"pdd_nick": "拼友X"}).json()["claim"]["claim_id"]

        r_anon_center = client.post("/api/group_help/my_center", json={"owner_tokens": {anon_gid: anon_tok}})
        assert r_anon_center.status_code == 200
        assert r_anon_center.json()["data"]["pending_total"] == 1

        r_anon_conf = client.post(
            f"/api/group_help/claims/{c_anon}/resolve",
            json={"decision": "confirm", "owner_token": anon_tok},
        )
        assert r_anon_conf.status_code == 200
        assert r_anon_conf.json()["granted_cards"] == 1
        assert [h["pdd_nick"] for h in r_anon_conf.json()["data"]["confirmed_helpers"]] == ["拼友X"]
        assert service.get_viewer_guard(helper["uid"])["help_card_balance"] == 1

        # 2. 同账号+同一拼多多昵称一周最多 4 次，第 5 次返回 429 并提示更换拼多多号+改昵称
        service.user_repo.grant_help_cards(owner["uid"], 5)  # 余额 3+5=8
        for i in range(3):
            gi = _pub_group(f"RealRep10{i}", headers=owner_h, price=11.0 + i, name=f"复购日用品{i}")["data"]["group_order_id"]
            assert client.post(f"/api/group_help/reward/{gi}", headers=owner_h, json={"reward_per_helper": 1}).status_code == 200
            ci = client.post(f"/api/group_help/claims/{gi}", headers=helper_h, json={"pdd_nick": "拼友X"}).json()["claim"]["claim_id"]
            assert client.post(f"/api/group_help/claims/{ci}/resolve", headers=owner_h, json={"decision": "confirm"}).status_code == 200
        assert service.get_viewer_guard(helper["uid"])["help_card_balance"] == 4

        gi_5th = _pub_group("RealRep104", headers=owner_h, price=15.0, name="复购日用品5号")["data"]["group_order_id"]
        assert client.post(f"/api/group_help/reward/{gi_5th}", headers=owner_h, json={"reward_per_helper": 1}).status_code == 200
        r_limit = client.post(f"/api/group_help/claims/{gi_5th}", headers=helper_h, json={"pdd_nick": "拼友X"})
        assert r_limit.status_code == 429
        assert r_limit.json()["error_code"] == "weekly_pdd_nick_limit"
        assert "4" in r_limit.json()["error_msg"] and "昵称" in r_limit.json()["error_msg"]

        r_switch_nick = client.post(f"/api/group_help/claims/{gi_5th}", headers=helper_h, json={"pdd_nick": "拼友X小号2"})
        assert r_switch_nick.status_code == 200
        ci_5th = r_switch_nick.json()["claim"]["claim_id"]
        assert client.post(f"/api/group_help/claims/{ci_5th}/resolve", headers=owner_h, json={"decision": "confirm"}).status_code == 200
        assert service.get_viewer_guard(helper["uid"])["help_card_balance"] == 5

        # 3. 团长放 2 张卡并收到申请后，团长先点「已满」-> 保留待核对所需的 2 张托管卡不误退；确认已拼后直接从保留托管卡结算
        g_post_td = _pub_group("PostTd202", headers=owner_h, price=33.3, name="先下架后确认商品")["data"]["group_order_id"]
        assert client.post(f"/api/group_help/reward/{g_post_td}", headers=owner_h, json={"reward_per_helper": 2}).status_code == 200
        bal_after_freeze = service.get_viewer_guard(owner["uid"])["help_card_balance"]
        assert bal_after_freeze == 2

        r_td_claim = client.post(f"/api/group_help/claims/{g_post_td}", headers=helper_h, json={"pdd_nick": "补扣拼友Y"})
        assert r_td_claim.status_code == 200
        cid_td = r_td_claim.json()["claim"]["claim_id"]

        r_td = client.post(f"/api/group_help/feedback/{g_post_td}", headers=owner_h, json={"action": "mark_full"})
        assert r_td.status_code == 200
        assert r_td.json()["data"]["escrow_cards"] == 2
        assert service.get_viewer_guard(owner["uid"])["help_card_balance"] == bal_after_freeze

        helper_bal_before = service.get_viewer_guard(helper["uid"])["help_card_balance"]
        r_post_conf = client.post(
            f"/api/group_help/claims/{cid_td}/resolve",
            headers=owner_h,
            json={"decision": "confirm"},
        )
        assert r_post_conf.status_code == 200
        assert r_post_conf.json()["granted_cards"] == 2
        assert service.get_viewer_guard(owner["uid"])["help_card_balance"] == bal_after_freeze
        assert service.get_viewer_guard(helper["uid"])["help_card_balance"] == helper_bal_before + 2


def test_help_card_round2_guards_resubmit_and_cancel_match(tmp_path, monkeypatch):
    """验证待核对拦截发新团、重交1次/2次申诉、周驳回3次上限、cancel_match删草稿、闭环退卡与pre_takedown_remain。"""
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from services.user_service import UserService

    def _fake_get(url, headers=None, allow_redirects=False, timeout=8):
        return SimpleNamespace(
            status_code=307,
            headers={"Location": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187999999"},
            text="",
        )

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path, http_get=_fake_get)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        owner = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900004001", "password": "password123", "mode": "register"},
        ).json()["user"]
        helper = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900004002", "password": "password123", "mode": "register"},
        ).json()["user"]
        owner_h = {"Authorization": f"Bearer {owner['auth_token']}"}
        helper_h = {"Authorization": f"Bearer {helper['auth_token']}"}

        # 1. 同一个人连发两款相近标题不触发自己撞自己，他人发同款则进 pending_confirm，选 cancel_match 删除草稿且同一口令可重发
        r_own1 = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={
                "share_text": "H:/⇥OwnSelf01⇤ 25.0元拼团购买清风纯品抽纸整箱",
                "goods_name": "清风纯品抽纸整箱",
                "group_price": 25.0,
                "remain_people": 2,
            },
        )
        assert r_own1.status_code == 200
        g_own1 = r_own1.json()["data"]["group_order_id"]
        assert r_own1.json()["data"]["is_owner"] is True

        r_own2 = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={
                "share_text": "H:/⇥OwnSelf02⇤ 25.0元拼团购买清风纯品抽纸整箱",
                "goods_name": "清风纯品抽纸整箱",
                "group_price": 25.0,
                "remain_people": 1,
            },
        )
        assert r_own2.status_code == 200
        assert r_own2.json()["data"]["group_status"] == "active"

        r_other_match = client.post(
            "/api/group_help/submit_text",
            headers=helper_h,
            json={
                "share_text": "H:/⇥MatchDraft1⇤ 25.0元拼团购买清风纯品抽纸整箱",
                "goods_name": "清风纯品抽纸整箱",
                "group_price": 25.0,
                "remain_people": 1,
            },
        )
        assert r_other_match.status_code == 200
        draft_gid = r_other_match.json()["data"]["group_order_id"]
        assert r_other_match.json()["data"]["group_status"] == "pending_confirm"

        r_cancel = client.post(
            f"/api/group_help/feedback/{draft_gid}",
            headers=helper_h,
            json={"action": "cancel_match"},
        )
        assert r_cancel.status_code == 200
        assert repo.get_by_group_order_id(draft_gid) is None

        r_repub = client.post(
            "/api/group_help/submit_text",
            headers=helper_h,
            json={
                "share_text": "H:/⇥MatchDraft1⇤ 25.0元拼团购买清风纯品抽纸整箱",
                "goods_name": "清风纯品抽纸整箱",
                "group_price": 25.0,
                "remain_people": 1,
            },
        )
        assert r_repub.status_code == 200
        assert r_repub.json()["data"]["group_status"] == "pending_confirm"

        # 详情页 & 列表返回 is_owner
        assert client.get(f"/api/group_help/detail/{g_own1}", headers=owner_h).json()["data"]["is_owner"] is True
        assert client.get(f"/api/group_help/detail/{g_own1}", headers=helper_h).json()["data"]["is_owner"] is False

        # 下架差2人团后，pre_takedown_remain 记住2并允许恢复
        r_mkfull = client.post(f"/api/group_help/feedback/{g_own1}", headers=owner_h, json={"action": "mark_full"})
        assert r_mkfull.status_code == 200
        assert r_mkfull.json()["data"]["pre_takedown_remain"] == 2

        # 2. 放卡并有待核对申请时：拦截发新团（submit_text + upload 均 403 owner_has_pending_claims）
        assert client.post(f"/api/group_help/feedback/{g_own1}", headers=owner_h, json={"action": "set_remain", "remain_people": 2}).status_code == 200
        # 团长攒到 5 张卡后给 g_own1 上 1 张卡/人（需2张）
        service.user_repo.grant_help_cards(owner["uid"], 5)
        assert client.post(f"/api/group_help/reward/{g_own1}", headers=owner_h, json={"reward_per_helper": 1}).status_code == 200

        r_cl = client.post(f"/api/group_help/claims/{g_own1}", headers=helper_h, json={"pdd_nick": "错昵称A"})
        assert r_cl.status_code == 200
        cid = r_cl.json()["claim"]["claim_id"]

        r_blk_txt = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={"share_text": "H:/⇥BlockNew01⇤ 12.9元拼团购买维达抽纸三层", "goods_name": "维达抽纸三层", "group_price": 12.9},
        )
        assert r_blk_txt.status_code == 403
        assert r_blk_txt.json()["error_code"] == "owner_has_pending_claims"

        poster_b64 = base64.b64encode(_make_poster_image_bytes("https://file-link.pinduoduo.com/BlkQrTest1")).decode()
        r_blk_up = client.post(
            "/api/group_help/upload",
            headers=owner_h,
            json={"image_base64": f"data:image/png;base64,{poster_b64}"},
        )
        assert r_blk_up.status_code == 403
        assert r_blk_up.json()["error_code"] == "owner_has_pending_claims"

        # 3. 1st 驳回可改昵称重交1次，2nd 驳回需联系客服 easyeverything98，且同一拼友周驳回>=3被风控 429
        assert client.post(f"/api/group_help/claims/{cid}/resolve", headers=owner_h, json={"decision": "reject"}).status_code == 200
        mc1 = client.post("/api/group_help/my_center", headers=helper_h, json={}).json()["data"]["my_submitted_claims"]
        assert mc1[0]["can_resubmit"] is True and mc1[0]["needs_support"] is False

        r_resub = client.post(f"/api/group_help/claims/{g_own1}", headers=helper_h, json={"pdd_nick": "对昵称A"})
        assert r_resub.status_code == 200
        assert r_resub.json()["claim"]["resubmit_count"] == 1

        # 第2次驳回
        assert client.post(f"/api/group_help/claims/{cid}/resolve", headers=owner_h, json={"decision": "reject"}).status_code == 200
        mc2 = client.post("/api/group_help/my_center", headers=helper_h, json={}).json()["data"]["my_submitted_claims"]
        assert mc2[0]["can_resubmit"] is False and mc2[0]["needs_support"] is True

        r_resub2 = client.post(f"/api/group_help/claims/{g_own1}", headers=helper_h, json={"pdd_nick": "再改昵称A"})
        assert r_resub2.status_code == 400
        assert r_resub2.json()["error_code"] == "claim_needs_support"
        assert "easyeverything98" in r_resub2.json()["error_msg"]

        # 核对完后团长可正常发新团
        assert client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={"share_text": "H:/⇥Unblock01⇤ 12.9元拼团购买维达抽纸三层", "goods_name": "维达抽纸三层", "group_price": 12.9, "remain_people": 1},
        ).status_code == 200

        # 4. 已下架团拒绝最后一笔 pending 申请时，保留的托管卡应退回给团长；且周内累计 3 次驳回拦住第4次提交
        g_own2_id = r_own2.json()["data"]["group_order_id"]
        assert client.post(f"/api/group_help/reward/{g_own2_id}", headers=owner_h, json={"reward_per_helper": 1}).status_code == 200
        c2 = client.post(f"/api/group_help/claims/{g_own2_id}", headers=helper_h, json={"pdd_nick": "测试号B"}).json()["claim"]["claim_id"]
        assert client.post(f"/api/group_help/feedback/{g_own2_id}", headers=owner_h, json={"action": "mark_full"}).status_code == 200
        import time as _t
        bal_before_rej = service.get_viewer_guard(owner["uid"])["help_card_balance"]
        assert client.post(f"/api/group_help/claims/{c2}/resolve", headers=owner_h, json={"decision": "reject"}).status_code == 200
        # 仍在 30 分钟满员补领期内（帮拼人仍有一次改名重交机会），托管卡先保留；超过 30 分钟后巡检自动退回
        assert service.get_viewer_guard(owner["uid"])["help_card_balance"] == bal_before_rej
        repo.col.update_one({"group_order_id": g_own2_id}, {"$set": {"closed_at": _t.time() - 1805}})
        service.process_pending_batch(batch_size=1)
        assert service.get_viewer_guard(owner["uid"])["help_card_balance"] == bal_before_rej + 1

        # 在第2、第3次驳回累积下，手动补齐到3次本周驳回记录测试周驳回上限 429
        # 目前 helper 已经有 cid(已驳回1次记录状态rejected) + c2(rejected) = 2条 rejected 记录，再造第3条
        r_g3 = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={"share_text": "H:/⇥RejThird1⇤ 15.0元拼团购买心相印抽纸", "goods_name": "心相印抽纸", "group_price": 15.0, "remain_people": 1},
        ).json()["data"]["group_order_id"]
        assert client.post(f"/api/group_help/reward/{r_g3}", headers=owner_h, json={"reward_per_helper": 1}).status_code == 200
        c3 = client.post(f"/api/group_help/claims/{r_g3}", headers=helper_h, json={"pdd_nick": "测试号C"}).json()["claim"]["claim_id"]
        assert client.post(f"/api/group_help/claims/{c3}/resolve", headers=owner_h, json={"decision": "reject"}).status_code == 200

        r_g4 = client.post(
            "/api/group_help/submit_text",
            headers=owner_h,
            json={"share_text": "H:/⇥RejFour01⇤ 16.0元拼团购买洁柔抽纸整箱", "goods_name": "洁柔抽纸整箱", "group_price": 16.0, "remain_people": 1},
        ).json()["data"]["group_order_id"]
        assert client.post(f"/api/group_help/reward/{r_g4}", headers=owner_h, json={"reward_per_helper": 1}).status_code == 200
        r_rej_cap = client.post(f"/api/group_help/claims/{r_g4}", headers=helper_h, json={"pdd_nick": "测试号D"})
        assert r_rej_cap.status_code == 429
        assert r_rej_cap.json()["error_code"] == "weekly_reject_limit"


def test_help_card_auto_settle_overdue_after_24h(tmp_path):
    """验证闭环超时24小时后，后台自动按申请顺序用剩余托管卡结算待核对申请（不超发、不足则收尾）。"""
    import time
    from repositories.user_repo import UserRepository
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    user_repo = UserRepository(db_instance=mem_db)
    user_svc = UserService(user_repo=user_repo)
    service = GroupHelpService(repo=repo, user_repo=user_repo, poster_dir=tmp_path)

    owner = user_svc.register_or_login("13900005001", "pass1234", mode="register")["user"]
    h1 = user_svc.register_or_login("13900005002", "pass1234", mode="register")["user"]
    h2 = user_svc.register_or_login("13900005003", "pass1234", mode="register")["user"]

    now = time.time()
    repo.col.insert_one(
        {
            "group_order_id": "tok_AutoSettle1",
            "goods_name": "超24h未核对商品",
            "group_price": 19.9,
            "remain_people": 0,
            "group_status": "full",
            "parse_status": "parsed",
            "owner_uid": owner["uid"],
            "escrow_cards": 1,
            "reward_per_helper": 1,
            "closed_at": now - 90000.0,
            "created_at": now - 100000.0,
            "expires_at": now - 90000.0,
            "confirmed_helpers": [],
        }
    )
    service.claim_repo.create_claim(
        {
            "group_order_id": "tok_AutoSettle1",
            "goods_name": "超24h未核对商品",
            "owner_uid": owner["uid"],
            "helper_uid": h1["uid"],
            "helper_pdd_nick": "先拼友",
            "reward_cards": 1,
        }
    )
    # 确保第2笔 created_at 晚一点
    c2_doc = service.claim_repo.create_claim(
        {
            "group_order_id": "tok_AutoSettle1",
            "goods_name": "超24h未核对商品",
            "owner_uid": owner["uid"],
            "helper_uid": h2["uid"],
            "helper_pdd_nick": "后拼友",
            "reward_cards": 1,
        }
    )
    service.claim_repo.col.update_one({"claim_id": c2_doc["claim_id"]}, {"$set": {"created_at": now + 10}})

    # 未超24小时的团不提前结算
    repo.col.insert_one(
        {
            "group_order_id": "tok_FreshClose2",
            "goods_name": "刚结束1小时商品",
            "group_price": 29.9,
            "remain_people": 0,
            "group_status": "full",
            "parse_status": "parsed",
            "owner_uid": owner["uid"],
            "escrow_cards": 1,
            "reward_per_helper": 1,
            "closed_at": now - 3600.0,
            "created_at": now - 5000.0,
            "expires_at": now + 50000.0,
            "confirmed_helpers": [],
        }
    )
    c_fresh = service.claim_repo.create_claim(
        {
            "group_order_id": "tok_FreshClose2",
            "goods_name": "刚结束1小时商品",
            "owner_uid": owner["uid"],
            "helper_uid": h2["uid"],
            "helper_pdd_nick": "新拼友",
            "reward_cards": 1,
        }
    )

    stats = service.auto_settle_overdue_claims()
    assert stats["settled"] == 1
    assert stats["closed"] == 1
    assert service.get_viewer_guard(h1["uid"])["help_card_balance"] == 1  # 初始0 + 自动补偿1
    assert service.get_viewer_guard(h2["uid"])["help_card_balance"] == 0  # 托管耗尽仅收尾不超发
    assert repo.get_by_group_order_id("tok_AutoSettle1")["escrow_cards"] == 0
    fresh_claim = service.claim_repo.col.find_one({"claim_id": c_fresh["claim_id"]})
    assert fresh_claim["status"] == "pending"


def test_submit_help_claim_blocks_same_nick_resubmit_and_closed_group_resubmit_routes_to_support(tmp_path):
    """验证重交保护：同昵称重交拦截、已结束团重交引导人工申诉、改新昵称重交不可绕过周4次上限。"""
    import time
    from repositories.user_repo import UserRepository
    from services.group_help_service import GroupHelpInputError, GroupHelpPermissionError
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    user_repo = UserRepository(db_instance=mem_db)
    user_svc = UserService(user_repo=user_repo)
    service = GroupHelpService(repo=repo, user_repo=user_repo, poster_dir=tmp_path)

    owner = user_svc.register_or_login("13900006001", "pass1234", mode="register")["user"]
    helper = user_svc.register_or_login("13900006002", "pass1234", mode="register")["user"]
    now = time.time()

    def _seed_group(gid: str, status: str = "active", rem: int = 2) -> None:
        repo.col.insert_one(
            {
                "group_order_id": gid,
                "goods_name": f"测试商品_{gid}",
                "group_price": 19.9,
                "remain_people": rem,
                "group_status": status,
                "parse_status": "parsed",
                "source": "user_text",
                "owner_uid": owner["uid"],
                "escrow_cards": 3,
                "reward_per_helper": 1,
                "created_at": now - 100,
                "expires_at": now + 36000,
                "confirmed_helpers": [],
            }
        )

    _seed_group("tok_ResubOpen1", "active", 2)
    c1 = service.submit_help_claim("tok_ResubOpen1", viewer_uid=helper["uid"], pdd_nick="老马甲")["claim"]
    service.resolve_help_claim(c1["claim_id"], "reject", viewer_uid=owner["uid"])

    # 1. 同昵称重交（含大小写空格归一）必须拦截
    with pytest.raises(GroupHelpInputError) as same_err:
        service.submit_help_claim("tok_ResubOpen1", viewer_uid=helper["uid"], pdd_nick=" 老马甲 ")
    assert same_err.value.error_code == "same_pdd_nick_resubmit"

    # 2. 先用「满额号」在本周占满 4 次，再用改昵称重交切到「满额号」也不许绕过周 4 次限额
    for idx in range(4):
        gid_n = f"tok_NickCap{idx}"
        _seed_group(gid_n, "active", 2)
        service.submit_help_claim(gid_n, viewer_uid=helper["uid"], pdd_nick="满额号")

    with pytest.raises(GroupHelpPermissionError) as cap_err:
        service.submit_help_claim("tok_ResubOpen1", viewer_uid=helper["uid"], pdd_nick="满额号")
    assert cap_err.value.error_code == "weekly_pdd_nick_limit"
    assert cap_err.value.status_code == 429

    # 3. 拼团已满员下架但在 30 分钟补领宽限期内：曾被驳回的重交机会应与首次提交一样统一放行
    repo.col.update_one(
        {"group_order_id": "tok_ResubOpen1"},
        {"$set": {"group_status": "full", "remain_people": 0, "closed_at": now}},
    )
    resub_full = service.submit_help_claim("tok_ResubOpen1", viewer_uid=helper["uid"], pdd_nick="换个新号")["claim"]
    assert resub_full["status"] == "pending"
    assert resub_full["resubmit_count"] == 1
    assert resub_full["helper_pdd_nick"] == "换个新号"

    # 4. 拼团已过期失效后，曾被驳回的重交机会直接分流客服申诉 claim_needs_support
    _seed_group("tok_ResubExpired1", "active", 2)
    c_exp = service.submit_help_claim("tok_ResubExpired1", viewer_uid=helper["uid"], pdd_nick="过期重交测试")["claim"]
    service.resolve_help_claim(c_exp["claim_id"], "reject", viewer_uid=owner["uid"])
    repo.col.update_one(
        {"group_order_id": "tok_ResubExpired1"},
        {"$set": {"group_status": "expired", "remain_people": 0}},
    )
    with pytest.raises(GroupHelpInputError) as closed_err:
        service.submit_help_claim("tok_ResubExpired1", viewer_uid=helper["uid"], pdd_nick="换个过期号")
    assert closed_err.value.error_code == "claim_needs_support"


def test_submit_help_claim_weekly_account_claim_limit_12(tmp_path):
    """验证站内账号宽松安全兜底上限：同一用户换多拼多多马甲每昵称 <=4，但单周总登记达12次后第13次返回429。"""
    import time
    from repositories.user_repo import UserRepository
    from services.group_help_service import GroupHelpPermissionError
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    user_repo = UserRepository(db_instance=mem_db)
    user_svc = UserService(user_repo=user_repo)
    service = GroupHelpService(repo=repo, user_repo=user_repo, poster_dir=tmp_path)

    owner = user_svc.register_or_login("13900007001", "pass1234", mode="register")["user"]
    helper = user_svc.register_or_login("13900007002", "pass1234", mode="register")["user"]
    now = time.time()

    nicks = ["马甲一", "马甲二", "马甲三", "马甲四"]
    for idx in range(13):
        gid = f"tok_AcctCap{idx:02d}"
        repo.col.insert_one(
            {
                "group_order_id": gid,
                "goods_name": f"商品{idx}",
                "group_price": 9.9,
                "remain_people": 2,
                "group_status": "active",
                "parse_status": "parsed",
                "source": "user_text",
                "owner_uid": owner["uid"],
                "escrow_cards": 2,
                "reward_per_helper": 1,
                "created_at": now - 60,
                "expires_at": now + 36000,
                "confirmed_helpers": [],
            }
        )
        nick = nicks[idx // 4]
        if idx < 12:
            res = service.submit_help_claim(gid, viewer_uid=helper["uid"], pdd_nick=nick)
            assert res["claim"]["status"] == "pending"
        else:
            with pytest.raises(GroupHelpPermissionError) as acct_err:
                service.submit_help_claim(gid, viewer_uid=helper["uid"], pdd_nick=nick)
            assert acct_err.value.error_code == "weekly_account_claim_limit"
            assert acct_err.value.status_code == 429
            # 被 429 拦截的失败提交绝不能覆盖用户已保存的拼多多昵称
            assert service.get_viewer_guard(helper["uid"])["pdd_nick"] == "马甲三"


def test_auto_verify_claims_from_pdd_members_fail_closed_and_idempotent(tmp_path):
    """验证旁路并行自动审卡：正向匹配发卡、忽略团长/少拉1人卡/发团前payTime、同名双槽位去重、绝不自动驳回且幂等。"""
    import time
    from repositories.group_help_repo import format_claim_doc
    from repositories.user_repo import UserRepository
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    user_repo = UserRepository(db_instance=mem_db)
    user_svc = UserService(user_repo=user_repo)
    service = GroupHelpService(repo=repo, user_repo=user_repo, poster_dir=tmp_path)

    owner = user_svc.register_or_login("13900008001", "pass1234", mode="register")["user"]
    h_real = user_svc.register_or_login("13900008002", "pass1234", mode="register")["user"]
    h_same_nick = user_svc.register_or_login("13900008003", "pass1234", mode="register")["user"]
    h_promo = user_svc.register_or_login("13900008004", "pass1234", mode="register")["user"]
    h_old = user_svc.register_or_login("13900008005", "pass1234", mode="register")["user"]
    h_unmatched = user_svc.register_or_login("13900008006", "pass1234", mode="register")["user"]

    # 模拟老账号无 help_card_balance 字段，检验自动发卡前置初始化保护
    user_repo.col.update_one({"uid": h_real["uid"]}, {"$set": {"help_card_balance": None}})
    user_repo.grant_help_cards(owner["uid"], 3)
    user_repo.debit_help_cards(owner["uid"], 3)

    now = time.time()
    repo.col.insert_one(
        {
            "group_order_id": "tok_AutoVerify1",
            "goods_name": "自动审核测试商品",
            "group_price": 29.9,
            "remain_people": 2,
            "group_status": "active",
            "parse_status": "parsed",
            "source": "user_text",
            "owner_uid": owner["uid"],
            "escrow_cards": 3,
            "reward_per_helper": 1,
            "created_at": now - 1000,
            "expires_at": now + 36000,
            "confirmed_helpers": [],
        }
    )

    c_real = service.claim_repo.create_claim(
        {"group_order_id": "tok_AutoVerify1", "goods_name": "自动审核测试商品", "owner_uid": owner["uid"], "helper_uid": h_real["uid"], "helper_pdd_nick": "微信用户", "reward_cards": 1}
    )
    c_dup_slot = service.claim_repo.create_claim(
        {"group_order_id": "tok_AutoVerify1", "goods_name": "自动审核测试商品", "owner_uid": owner["uid"], "helper_uid": h_same_nick["uid"], "helper_pdd_nick": "微信用户", "reward_cards": 1}
    )
    c_promo = service.claim_repo.create_claim(
        {"group_order_id": "tok_AutoVerify1", "goods_name": "自动审核测试商品", "owner_uid": owner["uid"], "helper_uid": h_promo["uid"], "helper_pdd_nick": "少拉1人卡", "reward_cards": 1}
    )
    c_old = service.claim_repo.create_claim(
        {"group_order_id": "tok_AutoVerify1", "goods_name": "自动审核测试商品", "owner_uid": owner["uid"], "helper_uid": h_old["uid"], "helper_pdd_nick": "发团前参团号", "reward_cards": 1}
    )
    c_unmatched = service.claim_repo.create_claim(
        {"group_order_id": "tok_AutoVerify1", "goods_name": "自动审核测试商品", "owner_uid": owner["uid"], "helper_uid": h_unmatched["uid"], "helper_pdd_nick": "未出单马甲", "reward_cards": 1}
    )

    group_info = {
        "groupOrderId": "3524276069153019999",
        "groupUserList": [
            {"nickName": "微信用户", "isOwner": True, "payTime": int(now - 900)},      # 团长同名占位，必须排除
            {"nickName": "少拉1人卡", "isOwner": False, "promote": True, "payTime": int(now - 100)},  # 促销占位，必须排除
            {"nickName": "发团前参团号", "isOwner": False, "payTime": int(now - 2000)},  # 早于发布前300秒，必须排除
            {"nickName": "微信用户", "isOwner": False, "payTime": int(now - 200)},     # 唯一真实帮拼槽位
        ],
    }

    rep1 = service.auto_verify_claims_from_pdd_members("tok_AutoVerify1", group_info, now=now)
    assert rep1["verified"] == 1
    assert rep1["rejected"] == 4
    assert rep1["skipped"] == 0

    d_real = service.claim_repo.get_by_claim_id(c_real["claim_id"])
    assert d_real["status"] == "confirmed"
    assert d_real["resolve_source"] == "pdd_auto_verify"
    assert format_claim_doc(d_real)["auto_verified"] is True
    assert service.get_viewer_guard(h_real["uid"])["help_card_balance"] == 1  # 补齐初始0 + 自动发卡1
    assert service.get_viewer_guard(owner["uid"])["help_card_frozen"] == 2  # 由团表 escrow_cards 实时聚合
    assert user_repo.get_user_by_uid(owner["uid"]).get("help_card_frozen") is None  # users 表不再维护冻结双账本

    # 有效名单内未命中唯一真实槽位的其余 4 条申请：一律立即自动驳回（绝不超发、无 45s 延迟）
    for cid in (c_dup_slot["claim_id"], c_promo["claim_id"], c_old["claim_id"], c_unmatched["claim_id"]):
        assert service.claim_repo.get_by_claim_id(cid)["status"] == "rejected"

    # 幂等重跑不可重复发卡，也不可消耗第2笔
    rep2 = service.auto_verify_claims_from_pdd_members("tok_AutoVerify1", group_info, now=now + 5)
    assert rep2["verified"] == 0
    assert service.get_viewer_guard(h_real["uid"])["help_card_balance"] == 1

    # 当第2位真实同名「微信用户」后来拼上并重新提交申请时，应通过 helper_uid 区分并顺利核过第2位
    service.claim_repo.resubmit_rejected_claim(c_dup_slot["claim_id"], new_pdd_nick="微信用户", now=now + 8)
    group_info["groupUserList"].append({"nickName": "微信用户", "isOwner": False, "payTime": int(now - 10)})
    rep3 = service.auto_verify_claims_from_pdd_members("tok_AutoVerify1", group_info, now=now + 10)
    assert rep3["verified"] == 1
    assert service.claim_repo.get_by_claim_id(c_dup_slot["claim_id"])["status"] == "confirmed"
    helpers_saved = repo.get_by_group_order_id("tok_AutoVerify1")["confirmed_helpers"]
    assert [h["uid"] for h in helpers_saved] == [h_real["uid"], h_same_nick["uid"]]


def test_score_pdd_nick_match_humanized_tiers_and_safety_boundaries():
    """验证人性化 4 级昵称匹配打分与防误杀边界：全半角/空格/Emoji/标点/脱敏手机号/轻度错别字与短词拒误杀。"""
    from models.group_help import score_pdd_nick_match

    # Tier 1: NFKC全半角、大小写、空白与纯符号/Emoji 精确匹配
    assert score_pdd_nick_match("Ａｕｒｏｒａ  曙光", "aurora 曙光") == 100
    assert score_pdd_nick_match("先吃饭吧！", "先吃饭吧!") == 100
    assert score_pdd_nick_match("💕", "💕") == 100
    assert score_pdd_nick_match("💕", "❤️") == 0

    # Tier 2: 核心骨架匹配（丢失Emoji、首尾修饰符、标点空格差异，需核心 >= 2）
    assert score_pdd_nick_match("在水中游", "🐟在水中游") == 90
    assert score_pdd_nick_match("兔子橙女士", "兔子橙女士🍊") == 90
    assert score_pdd_nick_match("朵拉和蘑古力的爱情故事", "·朵拉和蘑古力的爱情故事·") == 90
    assert score_pdd_nick_match("thx", "THX.") == 90
    assert score_pdd_nick_match("know know", "Know&know") == 90

    # Tier 3: 拼多多脱敏手机号专属分支（11位精确首尾核对，绝不因去星号落入模糊匹配）
    assert score_pdd_nick_match("18712344039", "187****4039") == 85
    assert score_pdd_nick_match("1874039", "187****4039") == 0
    assert score_pdd_nick_match("18712344038", "187****4039") == 0

    # Tier 4: 人性化笔误容错（>=3字容1字错/漏；>=6字容2字错；2字短名坚决拒模糊防撞名）
    assert score_pdd_nick_match("小木子", "小林子") == 70
    assert score_pdd_nick_match("手可摘星辰", "手可摘星陈") == 70
    assert score_pdd_nick_match("朵拉和蘑菇力的爱情故事", "·朵拉和蘑古力的爱情故事·") == 70
    assert score_pdd_nick_match("朵拉和蘑菇历的爱情故事", "·朵拉和蘑古力的爱情故事·") == 60
    assert score_pdd_nick_match("小王", "小李") == 0
    assert score_pdd_nick_match("张三", "李四五") == 0


def test_auto_verify_two_pass_exact_before_fuzzy_and_emoji_match(tmp_path):
    """验证自动审核两轮择优配对：精确/去Emoji先于模糊错字，且同一真实成员只发 1 次卡。"""
    import time
    from repositories.user_repo import UserRepository
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    user_repo = UserRepository(db_instance=mem_db)
    user_svc = UserService(user_repo=user_repo)
    service = GroupHelpService(repo=repo, user_repo=user_repo, poster_dir=tmp_path)

    owner = user_svc.register_or_login("13900009001", "pass1234", mode="register")["user"]
    h_fuzzy_first = user_svc.register_or_login("13900009002", "pass1234", mode="register")["user"]
    h_exact_later = user_svc.register_or_login("13900009003", "pass1234", mode="register")["user"]
    h_emoji = user_svc.register_or_login("13900009004", "pass1234", mode="register")["user"]
    h_phone = user_svc.register_or_login("13900009005", "pass1234", mode="register")["user"]
    user_repo.grant_help_cards(owner["uid"], 4)
    user_repo.debit_help_cards(owner["uid"], 4)

    now = time.time()
    repo.col.insert_one(
        {
            "group_order_id": "tok_TwoPass1",
            "goods_name": "两轮择优审核商品",
            "group_price": 19.9,
            "remain_people": 1,
            "group_status": "active",
            "parse_status": "parsed",
            "source": "user_text",
            "owner_uid": owner["uid"],
            "escrow_cards": 4,
            "reward_per_helper": 1,
            "created_at": now - 1000,
            "expires_at": now + 36000,
            "confirmed_helpers": [],
        }
    )

    # 先来一个仅1字之差的错别字申请人，后来一个完全匹配该成员的人 -> 必须把这1个槽位留给精确匹配！
    c_fuzzy = service.claim_repo.create_claim(
        {"group_order_id": "tok_TwoPass1", "goods_name": "两轮择优审核商品", "owner_uid": owner["uid"], "helper_uid": h_fuzzy_first["uid"], "helper_pdd_nick": "手可摘星辰", "reward_cards": 1}
    )
    c_exact = service.claim_repo.create_claim(
        {"group_order_id": "tok_TwoPass1", "goods_name": "两轮择优审核商品", "owner_uid": owner["uid"], "helper_uid": h_exact_later["uid"], "helper_pdd_nick": "手可摘星陈", "reward_cards": 1}
    )
    service.claim_repo.col.update_one({"claim_id": c_exact["claim_id"]}, {"$set": {"created_at": now - 100}})
    service.claim_repo.col.update_one({"claim_id": c_fuzzy["claim_id"]}, {"$set": {"created_at": now - 200}})

    # 再加 1 位漏写 Emoji 的与 1 位 11 位手机号（拼多多侧显示脱敏 `187****4039`）
    c_emoji = service.claim_repo.create_claim(
        {"group_order_id": "tok_TwoPass1", "goods_name": "两轮择优审核商品", "owner_uid": owner["uid"], "helper_uid": h_emoji["uid"], "helper_pdd_nick": "兔子橙女士", "reward_cards": 1}
    )
    c_phone = service.claim_repo.create_claim(
        {"group_order_id": "tok_TwoPass1", "goods_name": "两轮择优审核商品", "owner_uid": owner["uid"], "helper_uid": h_phone["uid"], "helper_pdd_nick": "18712344039", "reward_cards": 1}
    )

    group_info = {
        "groupOrderId": "3524276069153088888",
        "groupUserList": [
            {"nickName": "手可摘星陈", "isOwner": False, "payTime": int(now - 300)},
            {"nickName": "兔子橙女士🍊", "isOwner": False, "payTime": int(now - 250)},
            {"nickName": "187****4039", "isOwner": False, "payTime": int(now - 200)},
        ],
    }

    rep = service.auto_verify_claims_from_pdd_members("tok_TwoPass1", group_info, now=now)
    assert rep["verified"] == 3
    assert rep["rejected"] == 1
    assert rep["skipped"] == 0
    assert service.claim_repo.get_by_claim_id(c_exact["claim_id"])["status"] == "confirmed"
    assert service.claim_repo.get_by_claim_id(c_emoji["claim_id"])["status"] == "confirmed"
    assert service.claim_repo.get_by_claim_id(c_phone["claim_id"])["status"] == "confirmed"
    # 被精确抢占走槽位的错别字申请直接驳回，绝不重复消费同一真实拼多多成员
    assert service.claim_repo.get_by_claim_id(c_fuzzy["claim_id"])["status"] == "rejected"

    # 再次运行自动审核，已核对槽位扣完，不可再次通过 c_fuzzy
    rep_again = service.auto_verify_claims_from_pdd_members("tok_TwoPass1", group_info, now=now + 10)
    assert rep_again["verified"] == 0
    assert service.claim_repo.get_by_claim_id(c_fuzzy["claim_id"])["status"] == "rejected"

    # 如果单独有一个纯容错场景（无精确竞争者），轻度错别字「小木子」可自动通过「小林子」
    h_solo = user_svc.register_or_login("13900009006", "pass1234", mode="register")["user"]
    c_solo = service.claim_repo.create_claim(
        {"group_order_id": "tok_TwoPass1", "goods_name": "两轮择优审核商品", "owner_uid": owner["uid"], "helper_uid": h_solo["uid"], "helper_pdd_nick": "小木子", "reward_cards": 1}
    )
    group_info["groupUserList"].append({"nickName": "小林子", "isOwner": False, "payTime": int(now + 20)})
    rep_fuzzy = service.auto_verify_claims_from_pdd_members("tok_TwoPass1", group_info, now=now + 30)
    assert rep_fuzzy["verified"] == 1
    assert rep_fuzzy["details"][0]["match_tier"] == "fuzzy"
    assert service.claim_repo.get_by_claim_id(c_solo["claim_id"])["status"] == "confirmed"
    # 托管卡耗尽后：数据库保留原设档位 reward_per_helper=1（不再清零或写影子字段），展示态 active reward 归 0 且允许团长重新选 1 张档位
    assert repo.get_by_group_order_id("tok_TwoPass1")["escrow_cards"] == 0
    assert repo.get_by_group_order_id("tok_TwoPass1")["reward_per_helper"] == 1
    assert service.get_group_detail("tok_TwoPass1", viewer_uid=owner["uid"])["reward_per_helper"] == 0
    user_repo.grant_help_cards(owner["uid"], 1)
    reboost = service.set_group_reward("tok_TwoPass1", 1, viewer_uid=owner["uid"])
    assert reboost["data"]["reward_per_helper"] == 1
    assert reboost["data"]["escrow_cards"] == 1


def test_starter_bicheng_card_new_user_view_zero_escrow_confirm_and_auto_verify(tmp_path, monkeypatch):
    """验证未用过必成卡用户的极简冷启动闭环：用卡前可帮拼多单攒卡(真实未放卡团见1张/放卡团见原数/外部团见0)、0卡团长直通确认+8s自动审+24h结算、一旦自用必成卡立即收紧规则。"""
    import time
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from models.group_help import STARTER_HELP_CARD_BONUS
    from services.user_service import UserService

    def _fake_get(url, headers=None, allow_redirects=False, timeout=8):
        return SimpleNamespace(
            status_code=307,
            headers={"Location": "https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187999999"},
            text="",
        )

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path, http_get=_fake_get)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    assert STARTER_HELP_CARD_BONUS == 1
    app = create_app()
    with TestClient(app) as client:
        owner = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900010001", "password": "password123", "mode": "register"},
        ).json()["user"]
        u_new = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900010002", "password": "password123", "mode": "register"},
        ).json()["user"]
        u_24h = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900010004", "password": "password123", "mode": "register"},
        ).json()["user"]
        u_old = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900010005", "password": "password123", "mode": "register"},
        ).json()["user"]
        service.user_repo.col.update_one({"uid": u_old["uid"]}, {"$set": {"has_used_help_card": True}})

        owner_h = {"Authorization": f"Bearer {owner['auth_token']}"}
        new_h = {"Authorization": f"Bearer {u_new['auth_token']}"}
        old_h = {"Authorization": f"Bearer {u_old['auth_token']}"}

        # 新用户初始余额=0、尚未使用过必成卡
        g_new_guard = service.get_viewer_guard(u_new["uid"])
        assert g_new_guard["help_card_balance"] == 0
        assert g_new_guard["has_used_help_card"] is False

        # 团长 0 卡免费发布三个本地普通团，另种一个外部爬取团对照 + 一个真放卡团对比排序
        def _pub(tok: str, name: str, rem: int = 2, tot: int = 3, headers: dict = owner_h):
            return client.post(
                "/api/group_help/submit_text",
                headers=headers,
                json={
                    "share_text": f"H:/⇥{tok}⇤ 19.9元拼团购买{name}，仅剩{rem}个名额",
                    "goods_name": name,
                    "group_price": 19.9,
                    "remain_people": rem,
                    "total_people": tot,
                },
            ).json()["data"]["group_order_id"]

        g_plain1 = _pub("StPlain01", "维达抽取式面巾纸")
        g_plain2 = _pub("StPlain02", "洁柔整箱抽纸")
        g_plain3 = _pub("StPlain03", "心相印家庭装抽纸")

        owner_boosted = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900010006", "password": "password123", "mode": "register"},
        ).json()["user"]
        service.user_repo.grant_help_cards(owner_boosted["uid"], 4)
        ob_h = {"Authorization": f"Bearer {owner_boosted['auth_token']}"}
        g_real = _pub("StBoost01", "清风抽纸整箱", rem=2, tot=3, headers=ob_h)
        assert client.post(f"/api/group_help/reward/{g_real}", headers=ob_h, json={"reward_per_helper": 2}).status_code == 200

        repo.upsert_parsed_group(
            {
                "group_order_id": "tok_StExt01",
                "source": "acdog",
                "goods_name": "外部爬取对照纸巾",
                "group_price": 9.9,
                "remain_people": 1,
                "share_text": "⇥StExt01⇤",
                "share_code": "StExt01",
            }
        )

        # 1. 游客与未使用过卡的用户视角：放卡团显示原数 2 张、他人本地普通团统一显示 1 张、外部团/自己团为 0；已用过卡的用户对普通团见 0 且拒领
        for hdr in ({}, new_h):
            r_lst = client.get("/api/group_help/list", headers=hdr).json()["data"]["items"]
            by_id = {x["group_order_id"]: x for x in r_lst}
            assert [x["group_order_id"] for x in r_lst][0] == g_real
            assert by_id[g_real]["has_custom_reward"] is True
            assert by_id[g_real]["is_starter_reward"] is False
            assert by_id[g_real]["help_reward_cards"] == 2
            assert by_id[g_plain1]["is_starter_reward"] is True
            assert by_id[g_plain1]["help_reward_cards"] == 1
            assert by_id[g_plain1]["has_custom_reward"] is False
            assert by_id["tok_StExt01"]["is_starter_reward"] is False
            assert by_id["tok_StExt01"]["help_reward_cards"] == 0

        d_owner_self = client.get(f"/api/group_help/detail/{g_plain1}", headers=owner_h).json()["data"]
        assert d_owner_self["is_owner"] is True
        assert d_owner_self["is_starter_reward"] is False
        assert d_owner_self["help_reward_cards"] == 0

        d_old = client.get(f"/api/group_help/detail/{g_plain1}", headers=old_h).json()["data"]
        assert d_old["is_starter_reward"] is False
        assert d_old["help_reward_cards"] == 0
        assert client.post(f"/api/group_help/claims/{g_plain1}", headers=old_h, json={"pdd_nick": "老用户"}).status_code == 400
        assert client.post(f"/api/group_help/claims/tok_StExt01", headers=new_h, json={"pdd_nick": "新人拼外部"}).status_code == 400

        # 2. 用卡前允许帮拼多单攒卡（即使多人团需 2+ 张也能先多帮别人拼）：
        #    先并发登记 g_plain1(团长0卡人工确认) 与 g_plain2(8秒PDD自动审核)，两单均不扣 0 卡团长、均顺利到账 -> 余额累计 2 张
        r_st1 = client.post(f"/api/group_help/claims/{g_plain1}", headers=new_h, json={"pdd_nick": "新人帮拼A"})
        assert r_st1.status_code == 200, r_st1.text
        c_st1 = r_st1.json()["claim"]
        assert c_st1["is_starter_bonus"] is True
        assert c_st1["reward_cards"] == 1

        r_st2 = client.post(f"/api/group_help/claims/{g_plain2}", headers=new_h, json={"pdd_nick": "新人帮拼A"})
        assert r_st2.status_code == 200, r_st2.text
        assert r_st2.json()["claim"]["is_starter_bonus"] is True

        r_st_conf = client.post(f"/api/group_help/claims/{c_st1['claim_id']}/resolve", headers=owner_h, json={"decision": "confirm"})
        assert r_st_conf.status_code == 200, r_st_conf.text
        assert "不扣你的卡" in r_st_conf.json()["message"]
        assert r_st_conf.json()["granted_cards"] == 1
        assert service.get_viewer_guard(owner["uid"])["help_card_balance"] == 0
        assert service.get_viewer_guard(u_new["uid"])["help_card_balance"] == 1
        assert service.get_viewer_guard(u_new["uid"])["has_used_help_card"] is False

        now = time.time()
        rep_auto = service.auto_verify_claims_from_pdd_members(
            g_plain2,
            {
                "groupOrderId": "3495229659187999999",
                "groupUserList": [{"nickName": "新人帮拼A", "isOwner": False, "payTime": int(now + 10)}],
            },
            now=now + 20,
        )
        assert rep_auto["verified"] == 1
        assert service.get_viewer_guard(u_new["uid"])["help_card_balance"] == 2
        assert service.get_viewer_guard(u_new["uid"])["has_used_help_card"] is False
        assert service.get_viewer_guard(owner["uid"])["help_card_balance"] == 0

        # 3. u_new（从未用过必成卡的新人，当前已有 2 张卡）发 1 个差 3 人的多人团 -> 扣自有 2 张，系统补齐差额 1 张为普通卡（总托管 3 张），
        #    余额 2->0、冻结 3、escrow_cards=3、has_used_help_card 立刻变 True，
        #    此后普通未放卡团 g_plain3 显示 0 张且不可再领，但真放卡团 g_real 仍正常显示 2 张并可领卡
        g_new_own = _pub("StNewOwn1", "立白洗洁精2瓶", rem=3, tot=4, headers=new_h)
        r_boost_new = client.post(f"/api/group_help/reward/{g_new_own}", headers=new_h, json={"reward_per_helper": 1})
        assert r_boost_new.status_code == 200
        assert r_boost_new.json()["frozen_delta"] == 2
        assert r_boost_new.json()["bonus_cards"] == 1
        assert r_boost_new.json()["viewer_guard"]["help_card_balance"] == 0
        assert r_boost_new.json()["viewer_guard"]["help_card_frozen"] == 3
        assert r_boost_new.json()["viewer_guard"]["has_used_help_card"] is True
        assert r_boost_new.json()["data"]["escrow_cards"] == 3
        assert r_boost_new.json()["data"]["has_custom_reward"] is True

        assert client.get(f"/api/group_help/detail/{g_plain3}", headers=new_h).json()["data"]["help_reward_cards"] == 0
        assert client.post(f"/api/group_help/claims/{g_plain3}", headers=new_h, json={"pdd_nick": "新人帮拼A"}).status_code == 400
        assert client.get(f"/api/group_help/detail/{g_real}", headers=new_h).json()["data"]["help_reward_cards"] == 2
        assert client.post(f"/api/group_help/claims/{g_real}", headers=new_h, json={"pdd_nick": "新人帮拼A"}).status_code == 200

        # 4. 24h 超时自动结算也支持 0 托管卡普通团的新人首单补偿，不扣 0 卡团长
        repo.col.insert_one(
            {
                "group_order_id": "tok_St24h1",
                "goods_name": "新人24h超时补发商品",
                "group_price": 18.8,
                "remain_people": 0,
                "group_status": "full",
                "parse_status": "parsed",
                "source": "user_text",
                "owner_uid": owner["uid"],
                "escrow_cards": 0,
                "reward_per_helper": 0,
                "closed_at": now - 90000.0,
                "created_at": now - 100000.0,
                "expires_at": now - 90000.0,
                "confirmed_helpers": [],
            }
        )
        service.claim_repo.create_claim(
            {
                "group_order_id": "tok_St24h1",
                "goods_name": "新人24h超时补发商品",
                "owner_uid": owner["uid"],
                "helper_uid": u_24h["uid"],
                "helper_pdd_nick": "超时新人号",
                "reward_cards": 1,
                "is_starter_bonus": True,
            }
        )
        stats_24h = service.auto_settle_overdue_claims(now=now)
        assert stats_24h["settled"] == 1
        assert service.get_viewer_guard(u_24h["uid"])["help_card_balance"] == 1
        assert service.get_viewer_guard(u_24h["uid"])["has_used_help_card"] is False
        assert service.get_viewer_guard(owner["uid"])["help_card_balance"] == 0


def test_auto_reject_starter_claims_only_with_grace_closed_and_roster_guards(tmp_path):
    """验证自动驳回仅针对新手 0 托管单(is_starter_bonus=True)，且严格受有效名单、45s 宽限期与成团状态门禁约束；团长放卡单永不自动驳回。"""
    import time
    from models.group_help import (
        CLAIM_STATUS_CONFIRMED,
        CLAIM_STATUS_PENDING,
        CLAIM_STATUS_REJECTED,
        HELPER_SOURCE_PDD_AUTO_REJECT,
    )
    from repositories.group_help_auto_verify import auto_verify_group_claims_from_pdd_members
    from repositories.group_help_repo import format_claim_doc

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)

    owner = {"uid": "u_rej_owner"}
    u_new = {"uid": "u_rej_new"}
    u_old = {"uid": "u_rej_old"}
    for _u in (owner, u_new, u_old):
        service.user_repo.col.insert_one(
            {
                "uid": _u["uid"],
                "help_card_balance": 0,
                "help_card_frozen": 0,
                "has_used_help_card": False,
            }
        )
    service.user_repo.grant_help_cards(owner["uid"], 3)

    now = time.time()
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_RejStarter1",
            "goods_name": "新手测试商品A",
            "group_price": 9.9,
            "remain_people": 1,
            "total_people": 2,
            "source": "user_text",
            "owner_uid": owner["uid"],
            "escrow_cards": 0,
            "reward_per_helper": 0,
            "created_at": now - 10.0,
        }
    )
    st_claim = service.claim_repo.create_claim(
        {
            "group_order_id": "tok_RejStarter1",
            "goods_name": "新手测试商品A",
            "owner_uid": owner["uid"],
            "helper_uid": u_new["uid"],
            "helper_pdd_nick": "虚假未下单新手",
            "reward_cards": 1,
            "is_starter_bonus": True,
            "created_at": now,
        }
    )
    repo.col.update_one({"group_order_id": "tok_RejStarter1"}, {"$set": {"pending_claim_count": 1}})

    # 1. 空/残缺 groupUserList（无有效成员记录）必须 Fail-Closed，即使超 45s 或团关闭也绝不自动驳回
    for bad_info in (
        {},
        {"groupStatus": 1, "groupUserList": []},
        {"groupStatus": 1, "groupUserList": [{"nickName": "", "isOwner": True}]},
    ):
        r_bad = auto_verify_group_claims_from_pdd_members(
            repo.col,
            service.claim_repo.col,
            service.user_repo.col,
            group_order_id="tok_RejStarter1",
            group_info=bad_info,
            now_ts=now + 120.0,
        )
        assert r_bad["rejected"] == 0
        assert r_bad["verified"] == 0
        assert service.claim_repo.get_by_claim_id(st_claim["claim_id"])["status"] == CLAIM_STATUS_PENDING

    owner_only_active = {
        "groupStatus": 0,
        "groupUserList": [{"nickName": "团长本人", "isOwner": True, "payTime": int(now - 5)}],
    }

    # 2. 进行中团 + 有效仅团长名单：不再等待 45 秒宽限期，dry_run 立即预览驳回，live 立即原子驳回并解锁重交
    r_dry = auto_verify_group_claims_from_pdd_members(
        repo.col,
        service.claim_repo.col,
        service.user_repo.col,
        group_order_id="tok_RejStarter1",
        group_info=owner_only_active,
        now_ts=now + 8.0,
        dry_run=True,
    )
    assert r_dry["would_reject"] == 1
    assert r_dry["rejected"] == 0
    assert r_dry["details"][0]["action"] == "would_reject"
    assert r_dry["details"][0]["reject_reason"] == "unmatched_in_pdd_roster"
    assert service.claim_repo.get_by_claim_id(st_claim["claim_id"])["status"] == CLAIM_STATUS_PENDING

    r_live = auto_verify_group_claims_from_pdd_members(
        repo.col,
        service.claim_repo.col,
        service.user_repo.col,
        group_order_id="tok_RejStarter1",
        group_info=owner_only_active,
        now_ts=now + 8.0,
        dry_run=False,
    )
    assert r_live["rejected"] == 1
    assert r_live["details"][0]["action"] == "rejected"
    cl_after = service.claim_repo.get_by_claim_id(st_claim["claim_id"])
    assert cl_after["status"] == CLAIM_STATUS_REJECTED
    assert cl_after["resolve_by_uid"] == "pdd_inspector"
    assert cl_after["resolve_source"] == HELPER_SOURCE_PDD_AUTO_REJECT
    assert service.claim_repo.count_pending_by_group_ids(["tok_RejStarter1"]) == 0
    assert service.get_group_detail("tok_RejStarter1")["pending_claim_count"] == 0
    fmt1 = format_claim_doc(cl_after)
    assert fmt1["auto_rejected"] is True
    assert fmt1["can_resubmit"] is True

    # 4. 改昵称重交 1 次后，若团在 PDD 侧已关闭(groupStatus=1)且仍仅团长在列，立刻自动驳回并消耗掉重交机会
    cl_resub = service.claim_repo.resubmit_rejected_claim(
        st_claim["claim_id"],
        new_pdd_nick="二刷假昵称",
        now=now + 50.0,
    )
    assert cl_resub["status"] == CLAIM_STATUS_PENDING
    assert cl_resub["resubmit_count"] == 1

    r_closed = auto_verify_group_claims_from_pdd_members(
        repo.col,
        service.claim_repo.col,
        service.user_repo.col,
        group_order_id="tok_RejStarter1",
        group_info={
            "groupStatus": 1,
            "groupUserList": [{"nickName": "团长本人", "isOwner": True, "payTime": int(now - 5)}],
        },
        now_ts=now + 55.0,
    )
    assert r_closed["rejected"] == 1
    assert r_closed["details"][0]["reject_reason"] == "pdd_group_closed"
    cl_final = service.claim_repo.get_by_claim_id(st_claim["claim_id"])
    fmt2 = format_claim_doc(cl_final)
    assert fmt2["status"] == CLAIM_STATUS_REJECTED
    assert fmt2["auto_rejected"] is True
    assert fmt2["can_resubmit"] is False
    assert fmt2["needs_support"] is True

    # 5. 团长悬赏托管卡单(is_starter_bonus=False)：与平台新人卡完全一致，有效名单未查到同样立即自动驳回；且团本身活跃时托管卡保留在团内
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_KeepOwner1",
            "goods_name": "团长放卡对照商品",
            "group_price": 19.9,
            "remain_people": 1,
            "total_people": 2,
            "source": "user_text",
            "owner_uid": owner["uid"],
            "escrow_cards": 1,
            "reward_per_helper": 1,
            "created_at": now - 10.0,
        }
    )
    repo.col.update_one(
        {"group_order_id": "tok_KeepOwner1"},
        {"$set": {"escrow_cards": 1, "reward_per_helper": 1}},
    )
    own_claim = service.claim_repo.create_claim(
        {
            "group_order_id": "tok_KeepOwner1",
            "goods_name": "团长放卡对照商品",
            "owner_uid": owner["uid"],
            "helper_uid": u_old["uid"],
            "helper_pdd_nick": "拼友换马甲下单",
            "reward_cards": 1,
            "is_starter_bonus": False,
            "created_at": now,
        }
    )
    r_owner_guard = auto_verify_group_claims_from_pdd_members(
        repo.col,
        service.claim_repo.col,
        service.user_repo.col,
        group_order_id="tok_KeepOwner1",
        group_info={
            "groupStatus": 2,
            "groupUserList": [{"nickName": "团长本人", "isOwner": True, "payTime": int(now - 5)}],
        },
        now_ts=now + 5.0,
    )
    assert r_owner_guard["rejected"] == 1
    assert r_owner_guard["skipped"] == 0
    assert service.claim_repo.get_by_claim_id(own_claim["claim_id"])["status"] == CLAIM_STATUS_REJECTED
    assert repo.get_by_group_order_id("tok_KeepOwner1")["escrow_cards"] == 1

    # 6. 同团混合场景：首次 (~8s) 核对即刻实现真拼上新手自动通过、乱填昵称新手立即驳回（无 45s 延迟）
    u_real = {"uid": "u_rej_real"}
    u_fake = {"uid": "u_rej_fake"}
    for _u in (u_real, u_fake):
        service.user_repo.col.insert_one(
            {
                "uid": _u["uid"],
                "help_card_balance": 0,
                "help_card_frozen": 0,
                "has_used_help_card": False,
            }
        )
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_MixStarter1",
            "goods_name": "混合核对商品",
            "group_price": 12.9,
            "remain_people": 1,
            "total_people": 2,
            "source": "user_text",
            "owner_uid": owner["uid"],
            "escrow_cards": 0,
            "reward_per_helper": 0,
            "created_at": now - 10.0,
        }
    )
    c_real = service.claim_repo.create_claim(
        {
            "group_order_id": "tok_MixStarter1",
            "goods_name": "混合核对商品",
            "owner_uid": owner["uid"],
            "helper_uid": u_real["uid"],
            "helper_pdd_nick": "真下单拼友",
            "reward_cards": 1,
            "is_starter_bonus": True,
            "created_at": now,
        }
    )
    c_fake = service.claim_repo.create_claim(
        {
            "group_order_id": "tok_MixStarter1",
            "goods_name": "混合核对商品",
            "owner_uid": owner["uid"],
            "helper_uid": u_fake["uid"],
            "helper_pdd_nick": "钻空子假拼友",
            "reward_cards": 1,
            "is_starter_bonus": True,
            "created_at": now,
        }
    )
    r_mix = auto_verify_group_claims_from_pdd_members(
        repo.col,
        service.claim_repo.col,
        service.user_repo.col,
        group_order_id="tok_MixStarter1",
        group_info={
            "groupStatus": 0,
            "groupUserList": [
                {"nickName": "团长本人", "isOwner": True, "payTime": int(now - 5)},
                {"nickName": "真下单拼友", "isOwner": False, "payTime": int(now + 8)},
            ],
        },
        now_ts=now + 8.0,
    )
    assert r_mix["verified"] == 1
    assert r_mix["rejected"] == 1
    assert service.claim_repo.get_by_claim_id(c_real["claim_id"])["status"] == CLAIM_STATUS_CONFIRMED
    assert service.claim_repo.get_by_claim_id(c_fake["claim_id"])["status"] == CLAIM_STATUS_REJECTED
    assert service.get_viewer_guard(u_real["uid"])["help_card_balance"] == 1
    assert service.get_viewer_guard(u_fake["uid"])["help_card_balance"] == 0


def test_simple_pre_publish_filter_and_non_blocking_verify_audit_records(
    tmp_path, monkeypatch
):
    """验证极简核对放行+纯审计记录：只排除早于团发布-300s的成员；发布后参团者不论早于申请/点击多久均按先到先得正常通过并记入审计字段，不限每周不同昵称数；且保留首点/首申时间与精确槽位。"""
    import services.group_help_service as svc_mod
    from models.group_help import (
        CLAIM_STATUS_CONFIRMED,
        CLAIM_STATUS_PENDING,
        CLAIM_STATUS_REJECTED,
    )

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)

    base_ts = 1797000000.0
    now_box = [base_ts]
    monkeypatch.setattr(svc_mod.time, "time", lambda: now_box[0])

    owner_uid = "u_aud_owner"
    u_early = "u_aud_early"
    u_late = "u_aud_late"
    u_multi = "u_aud_multi"
    u_slot2 = "u_aud_slot2"
    for uid in (owner_uid, u_early, u_late, u_multi, u_slot2):
        service.user_repo.col.insert_one(
            {
                "uid": uid,
                "help_card_balance": 0,
                "help_card_frozen": 0,
                "has_used_help_card": False,
            }
        )
    service.user_repo.grant_help_cards(owner_uid, 12)

    def _mk_group(gid: str, *, created_at: float, escrow: int = 0) -> None:
        repo.upsert_parsed_group(
            {
                "group_order_id": gid,
                "goods_name": f"测试商品-{gid}",
                "group_price": 19.9,
                "remain_people": 2,
                "total_people": 3,
                "source": "user_text",
                "owner_uid": owner_uid,
                "created_at": created_at,
                "expires_at": created_at + 86400.0,
            }
        )
        if escrow > 0:
            repo.col.update_one(
                {"group_order_id": gid},
                {"$set": {"escrow_cards": escrow, "reward_per_helper": 1}},
            )

    # 1. 早于发团时间(>300s)的老成员仍然必须排除（新手单直接自动驳回）
    _mk_group("tok_AudPrePub", created_at=base_ts - 1000.0, escrow=0)
    res_pre = service.submit_help_claim("tok_AudPrePub", u_early, pdd_nick="发团前老路人")
    rep_pre = service.auto_verify_claims_from_pdd_members(
        "tok_AudPrePub",
        {
            "groupStatus": 0,
            "groupUserList": [
                {"nickName": "团长", "isOwner": True, "payTime": int(base_ts - 1000)},
                {"nickName": "发团前老路人", "isOwner": False, "payTime": int(base_ts - 1500)},
            ],
        },
        now=base_ts + 50.0,
    )
    assert rep_pre["verified"] == 0
    assert rep_pre["rejected"] == 1
    assert service.claim_repo.get_by_claim_id(res_pre["claim"]["claim_id"])["status"] == CLAIM_STATUS_REJECTED

    # 2. 发团之后才拼的成员（即使比用户点击/申请早 2 小时）：正常通过不拦，先申者先得；同时落盘完整的审计标记与时间差
    _mk_group("tok_AudPassAndLog", created_at=base_ts - 21600.0, escrow=1)
    service.record_jump_click("tok_AudPassAndLog", viewer_uid=u_early)
    now_box[0] = base_ts + 60.0
    service.record_jump_click("tok_AudPassAndLog", viewer_uid=u_early)  # 手滑重点不覆盖首点
    res_first = service.submit_help_claim("tok_AudPassAndLog", u_early, pdd_nick="早拼路人")
    now_box[0] = base_ts + 70.0
    res_second = service.submit_help_claim("tok_AudPassAndLog", u_late, pdd_nick="早拼路人")
    assert service.claim_repo.get_by_claim_id(res_first["claim"]["claim_id"])["server_clicked_at"] == base_ts

    pay_early_ts = int(base_ts - 7200)  # 发布后参团，但早于点击/申请 7200 秒
    rep_aud = service.auto_verify_claims_from_pdd_members(
        "tok_AudPassAndLog",
        {
            "groupStatus": 0,
            "groupUserList": [
                {"nickName": "团长", "isOwner": True, "payTime": int(base_ts - 21600)},
                {"nickName": "早拼路人", "isOwner": False, "payTime": pay_early_ts},
            ],
        },
        now=base_ts + 78.0,
    )
    assert rep_aud["verified"] == 1
    assert rep_aud["rejected"] == 1
    assert rep_aud["skipped"] == 0
    first_db = service.claim_repo.get_by_claim_id(res_first["claim"]["claim_id"])
    second_db = service.claim_repo.get_by_claim_id(res_second["claim"]["claim_id"])
    assert first_db["status"] == CLAIM_STATUS_CONFIRMED  # 先提交的拿到唯一槽位
    assert second_db["status"] == CLAIM_STATUS_REJECTED  # 后提交无槽位直接驳回不重发
    assert first_db["matched_pdd_nick"] == "早拼路人"
    assert first_db["matched_pay_time"] == pay_early_ts
    assert first_db["pay_delta_from_click_sec"] == -7200
    assert first_db["pay_delta_from_claim_sec"] == -7260
    assert set(first_db["audit_flags"]) >= {"pay_before_server_click", "pay_long_before_claim"}
    det0 = rep_aud["details"][0]
    assert det0["matched_pay_time"] == pay_early_ts
    assert set(det0["audit_flags"]) >= {"pay_before_server_click", "pay_long_before_claim"}

    # 3. 不限制每周换多少个不同昵称：第 4、5 个全新昵称一律不拦截，只静默记入 weekly_distinct_nicks_count 并打上 multi_distinct_nicks_week 审计标记
    now_box[0] = base_ts
    last_claim_res = None
    for idx, nick in enumerate(["家人号1", "家人号2", "家人号3", "家人号4", "家人号5"], 1):
        gid = f"tok_AudN{idx}"
        _mk_group(gid, created_at=base_ts - 200.0, escrow=1)
        last_claim_res = service.submit_help_claim(gid, u_multi, pdd_nick=nick)
        db_row = service.claim_repo.get_by_claim_id(last_claim_res["claim"]["claim_id"])
        assert db_row["status"] == CLAIM_STATUS_PENDING
        assert db_row["weekly_distinct_nicks_count"] == idx

    rep_n5 = service.auto_verify_claims_from_pdd_members(
        "tok_AudN5",
        {
            "groupStatus": 0,
            "groupUserList": [
                {"nickName": "团长N5", "isOwner": True, "payTime": int(base_ts - 180)},
                {"nickName": "家人号5", "isOwner": False, "payTime": int(base_ts + 5)},
            ],
        },
        now=base_ts + 10.0,
    )
    assert rep_n5["verified"] == 1
    assert rep_n5["details"][0]["weekly_distinct_nicks_count"] == 5
    assert "multi_distinct_nicks_week" in rep_n5["details"][0]["audit_flags"]
    assert "multi_distinct_nicks_week" in service.claim_repo.get_by_claim_id(last_claim_res["claim"]["claim_id"])["audit_flags"]

    # 4. 错字被驳回后重交保留 first_created_at，且 confirmed_helpers 精确记录 pay_time 防同昵称双人冲突
    _mk_group("tok_AudDup", created_at=base_ts - 500.0, escrow=2)
    c_dup1 = service.submit_help_claim("tok_AudDup", u_multi, pdd_nick="拼错了")
    service.resolve_help_claim(c_dup1["claim"]["claim_id"], decision="reject", viewer_uid=owner_uid)
    assert service.claim_repo.get_by_claim_id(c_dup1["claim"]["claim_id"])["status"] == CLAIM_STATUS_REJECTED
    now_box[0] = base_ts + 3600.0
    c_dup1_resub = service.submit_help_claim("tok_AudDup", u_multi, pdd_nick="同名好友")
    assert service.claim_repo.get_by_claim_id(c_dup1_resub["claim"]["claim_id"])["first_created_at"] == base_ts
    rep_d1 = service.auto_verify_claims_from_pdd_members(
        "tok_AudDup",
        {
            "groupStatus": 0,
            "groupUserList": [
                {"nickName": "团长Dup", "isOwner": True, "payTime": int(base_ts - 400)},
                {"nickName": "同名好友", "isOwner": False, "payTime": int(base_ts + 10)},
            ],
        },
        now=base_ts + 3610.0,
    )
    assert rep_d1["verified"] == 1
    assert repo.get_by_group_order_id("tok_AudDup")["confirmed_helpers"][0]["pay_time"] == int(base_ts + 10)

    service.submit_help_claim("tok_AudDup", u_slot2, pdd_nick="同名好友")
    rep_d2 = service.auto_verify_claims_from_pdd_members(
        "tok_AudDup",
        {
            "groupStatus": 0,
            "groupUserList": [
                {"nickName": "团长Dup", "isOwner": True, "payTime": int(base_ts - 400)},
                {"nickName": "同名好友", "isOwner": False, "payTime": int(base_ts + 10)},
                {"nickName": "同名好友", "isOwner": False, "payTime": int(base_ts + 50)},
            ],
        },
        now=base_ts + 3660.0,
    )
    assert rep_d2["verified"] == 1
    assert repo.get_by_group_order_id("tok_AudDup")["confirmed_helpers"][1]["pay_time"] == int(base_ts + 50)


def test_validate_pdd_nick_blocks_placeholders_tokens_and_partial_phone():
    """验证昵称防呆校验：拦下误贴拼团口令与网址，不再误杀普通/纯数字/脱敏手机号昵称。"""
    from models.group_help import GroupHelpInputError, validate_pdd_nick

    for bad_token in ("7:/⇥ABCD1234⇤", "拼团购买抽纸仅剩1人"):
        with pytest.raises(GroupHelpInputError) as exc:
            validate_pdd_nick(bad_token)
        assert exc.value.error_code == "pasted_token_as_nick"

    with pytest.raises(GroupHelpInputError):
        validate_pdd_nick("https://mobile.yangkeduo.com/group.html")

    for allowed_nick in ("已拼", "123", "4039", "187****4039", "小王同学"):
        assert validate_pdd_nick(f" {allowed_nick} ") == allowed_nick


def test_update_pending_claim_nick_route_and_auto_check_hint_flow(tmp_path, monkeypatch):
    """验证待审改名接口(上限2次/防同昵称/周4次限额)、unmatched标记not_found_in_pdd及改名后自动核对清除hint。"""
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    import services.group_help_service as svc_mod
    from models.group_help import CLAIM_STATUS_CONFIRMED, CLAIM_STATUS_PENDING
    from repositories.group_help_repo import format_claim_doc
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    base_ts = 1797200000.0
    now_box = [base_ts]
    monkeypatch.setattr(svc_mod.time, "time", lambda: now_box[0])

    app = create_app()
    with TestClient(app) as client:
        u_owner = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900007001", "password": "password123", "mode": "register"},
        ).json()["user"]
        u_helper = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900007002", "password": "password123", "mode": "register"},
        ).json()["user"]
        helper_h = {"Authorization": f"Bearer {u_helper['auth_token']}"}
        service.user_repo.grant_help_cards(u_owner["uid"], 5)

        def _seed_reward_group(gid: str) -> None:
            repo.upsert_parsed_group(
                {
                    "group_order_id": gid,
                    "goods_name": f"测试商品_{gid}",
                    "group_price": 12.9,
                    "remain_people": 2,
                    "total_people": 3,
                    "source": "user_text",
                    "owner_uid": u_owner["uid"],
                    "created_at": base_ts - 300.0,
                    "expires_at": base_ts + 86400.0,
                }
            )
            repo.col.update_one(
                {"group_order_id": gid},
                {"$set": {"escrow_cards": 1, "reward_per_helper": 1}},
            )

        # 占满「满额拼号」本周 4 次上限，后面用于验证改名也不可绕过
        for idx in range(4):
            gid_cap = f"tok_UpdCap{idx}"
            _seed_reward_group(gid_cap)
            service.submit_help_claim(gid_cap, viewer_uid=u_helper["uid"], pdd_nick="满额拼号")

        _seed_reward_group("tok_UpdHint1")
        c_res = service.submit_help_claim("tok_UpdHint1", viewer_uid=u_helper["uid"], pdd_nick="错别字昵称")
        cid = c_res["claim"]["claim_id"]

        # 1. 待审期间帮拼人可自助改名（不依赖任何冗余 auto_check_hint 字段）；同昵称修改拦截
        r_same = client.post(
            f"/api/group_help/claims/{cid}/update_nick",
            headers=helper_h,
            json={"pdd_nick": "错别字昵称"},
        )
        assert r_same.status_code == 400
        assert r_same.json()["error_code"] == "same_pdd_nick"

        # 3. 换绑满额昵称触发 429
        r_cap = client.post(
            f"/api/group_help/claims/{cid}/update_nick",
            headers=helper_h,
            json={"pdd_nick": "满额拼号"},
        )
        assert r_cap.status_code == 429
        assert r_cap.json()["error_code"] == "weekly_pdd_nick_limit"

        # 4. 第 1 次成功改名并同步用户默认昵称
        r_ok1 = client.post(
            f"/api/group_help/claims/{cid}/update_nick",
            headers=helper_h,
            json={"pdd_nick": "中间名字"},
        )
        assert r_ok1.status_code == 200
        c1_json = r_ok1.json()["claim"]
        assert c1_json["helper_pdd_nick"] == "中间名字"
        assert c1_json["nick_edit_count"] == 1
        assert c1_json["can_edit_nick"] is True
        assert "auto_check_hint" not in c1_json
        assert service.get_viewer_guard(u_helper["uid"])["pdd_nick"] == "中间名字"

        # 5. 第 2 次改名为真实下单名字，达上限 can_edit_nick=False
        r_ok2 = client.post(
            f"/api/group_help/claims/{cid}/update_nick",
            headers=helper_h,
            json={"pdd_nick": "正确名字"},
        )
        assert r_ok2.status_code == 200
        c2_json = r_ok2.json()["claim"]
        assert c2_json["nick_edit_count"] == 2
        assert c2_json["can_edit_nick"] is False

        # 6. 第 3 次改名转客服分流 claim_needs_support
        r_ok3 = client.post(
            f"/api/group_help/claims/{cid}/update_nick",
            headers=helper_h,
            json={"pdd_nick": "还要再改"},
        )
        assert r_ok3.status_code == 400
        assert r_ok3.json()["error_code"] == "claim_needs_support"

        # 7. 复查名单成功到账
        rep_ok = service.auto_verify_claims_from_pdd_members(
            "tok_UpdHint1",
            {
                "groupStatus": 0,
                "groupUserList": [
                    {"nickName": "团长", "isOwner": True, "payTime": int(base_ts - 250)},
                    {"nickName": "正确名字", "isOwner": False, "payTime": int(base_ts + 5)},
                ],
            },
            now=base_ts + 20.0,
        )
        assert rep_ok["verified"] == 1
        done_db = service.claim_repo.get_by_claim_id(cid)
        assert done_db["status"] == CLAIM_STATUS_CONFIRMED
        assert "auto_check_hint" not in format_claim_doc(done_db)


def test_full_group_claim_grace_window_and_clicked_support_routing(tmp_path, monkeypatch):
    """验证满员团在 24h 有效期内可提交与重交领卡；超过有效期拦截；零点击或余额归零按规则分流。"""
    import services.group_help_service as svc_mod
    from models.group_help import (
        CLAIM_STATUS_PENDING,
        GROUP_STATUS_FULL,
        GroupHelpInputError,
        format_group_doc,
    )
    from repositories.user_repo import UserRepository
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    user_repo = UserRepository(db_instance=mem_db)
    user_svc = UserService(user_repo=user_repo)
    service = GroupHelpService(repo=repo, user_repo=user_repo, poster_dir=tmp_path)

    base_ts = 1797300000.0
    now_box = [base_ts]
    monkeypatch.setattr(svc_mod.time, "time", lambda: now_box[0])

    owner = user_svc.register_or_login("13900007101", "pass1234", mode="register")["user"]
    h1 = user_svc.register_or_login("13900007102", "pass1234", mode="register")["user"]
    h2 = user_svc.register_or_login("13900007103", "pass1234", mode="register")["user"]
    h3 = user_svc.register_or_login("13900007104", "pass1234", mode="register")["user"]

    # 场景1：点击后拼团满员（仍在 24h 有效期内且有托管卡），允许提交领卡
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_GraceFull1",
            "goods_name": "宽限期洗洁精",
            "group_price": 14.9,
            "remain_people": 1,
            "total_people": 2,
            "source": "user_text",
            "owner_uid": owner["uid"],
            "created_at": base_ts - 300.0,
            "expires_at": base_ts + 86400.0,
        }
    )
    service.record_jump_click("tok_GraceFull1", viewer_uid=h1["uid"])
    now_box[0] = base_ts + 60.0
    closed_ts = now_box[0]
    repo.col.update_one(
        {"group_order_id": "tok_GraceFull1"},
        {
            "$set": {
                "group_status": GROUP_STATUS_FULL,
                "remain_people": 0,
                "closed_at": closed_ts,
                "escrow_cards": 1,
                "reward_per_helper": 1,
            }
        },
    )
    now_box[0] = closed_ts + 300.0
    grace_res = service.submit_help_claim("tok_GraceFull1", viewer_uid=h1["uid"], pdd_nick="宽限期买家")
    assert grace_res["claim"]["status"] == CLAIM_STATUS_PENDING

    # 场景2：满员 30 分钟内仍可补领；超过 30 分钟宽限期立刻关闭线上补领（分流客服或常规拦停）
    now_box[0] = closed_ts + 1790.0
    service.record_jump_click("tok_GraceFull1", viewer_uid=h2["uid"])
    doc_grace_29m = repo.get_by_group_order_id("tok_GraceFull1")
    fmt_29m = format_group_doc(doc_grace_29m, now=now_box[0], viewer_uid=h2["uid"])
    assert fmt_29m["full_claim_grace_active"] is True
    assert fmt_29m["grace_reward_cards"] == 1
    grace_29m_res = service.submit_help_claim("tok_GraceFull1", viewer_uid=h2["uid"], pdd_nick="宽限期末尾补领")
    assert grace_29m_res["claim"]["status"] == CLAIM_STATUS_PENDING

    now_box[0] = closed_ts + 1805.0
    doc_after_30m = repo.get_by_group_order_id("tok_GraceFull1")
    fmt_after_30m = format_group_doc(doc_after_30m, now=now_box[0], viewer_uid=h3["uid"])
    assert fmt_after_30m["full_claim_grace_active"] is False
    assert fmt_after_30m["grace_reward_cards"] == 0
    with pytest.raises(ValueError) as grace_exp_err:
        service.submit_help_claim("tok_GraceFull1", viewer_uid=h3["uid"], pdd_nick="超30分钟未点买家")
    assert "满员" in str(grace_exp_err.value)

    now_box[0] = base_ts + 86400.0 + 10.0
    with pytest.raises(ValueError) as exp_err:
        service.submit_help_claim("tok_GraceFull1", viewer_uid=h3["uid"], pdd_nick="彻底过期买家")
    assert "结束" in str(exp_err.value)

    # 重置当前时间回有效期内继续场景3
    now_box[0] = base_ts + 120.0

    # 场景3：真实生产流——老用户点击带卡团后，团被人标满：托管卡在 30 分钟补领期内留在团内暂不退回；
    # 游客先点后注册/重启丢内存场景（团有 click_count>0 且在 30 分钟宽限期内）放行 pending，且驳回后可重交；
    # 满员补领严格从真实 escrow_cards 实扣结算（彻底消灭 0 成本凭空印卡漏洞），30 分钟满后无人占用时自动退回团长。
    h_exp = user_svc.register_or_login("13900007105", "pass1234", mode="register")["user"]
    h_guest = user_svc.register_or_login("13900007106", "pass1234", mode="register")["user"]
    h_starter_guest = user_svc.register_or_login("13900007108", "pass1234", mode="register")["user"]
    for _u in (h_exp, h_guest):
        user_repo.col.update_one({"uid": _u["uid"]}, {"$set": {"has_used_help_card": True}})
    user_repo.grant_help_cards(owner["uid"], 3)
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_GraceReal1",
            "goods_name": "真实延迟退卡宽限期洗发水",
            "group_price": 25.9,
            "remain_people": 1,
            "total_people": 2,
            "source": "user_text",
            "owner_uid": owner["uid"],
            "created_at": base_ts,
            "expires_at": base_ts + 86400.0,
        }
    )
    service.set_group_reward("tok_GraceReal1", 1, viewer_uid=owner["uid"])
    now_box[0] = base_ts + 10.0
    service.record_jump_click("tok_GraceReal1", viewer_uid=h_exp["uid"])
    now_box[0] = base_ts + 30.0
    fb_full = service.submit_feedback_detailed("tok_GraceReal1", "mark_full", viewer_uid=h1["uid"])
    assert fb_full["refunded_cards"] == 0
    assert fb_full["pending_refund_cards"] == 1
    doc_after_full = repo.get_by_group_order_id("tok_GraceReal1")
    assert doc_after_full["escrow_cards"] == 1
    assert doc_after_full["reward_per_helper"] == 1
    assert "last_reward_per_helper" not in doc_after_full
    fmt_grace = format_group_doc(doc_after_full, now=now_box[0], viewer_uid=h_exp["uid"])
    assert fmt_grace["reward_per_helper"] == 0
    assert fmt_grace["full_claim_grace_active"] is True
    assert fmt_grace["grace_reward_cards"] == 1
    assert fmt_grace["help_reward_cards"] == 0

    now_box[0] = base_ts + 120.0
    owner_bal_before_claims = user_repo.get_user_by_uid(owner["uid"])["help_card_balance"]
    # 游客先点后注册（无内存 _jump_click_ts，只要团在 30 分钟宽限期内且 click_count>0 且有真实托管卡，放行 pending）
    guest_claim = service.submit_help_claim(
        "tok_GraceReal1",
        viewer_uid=h_guest["uid"],
        pdd_nick="游客先点后注",
        clicked_at=base_ts + 30.0 + 300.0,
    )
    assert guest_claim["claim"]["status"] == CLAIM_STATUS_PENDING
    assert guest_claim["claim"]["is_starter_bonus"] is False
    assert guest_claim["claim"]["reward_cards"] == 1
    assert repo.get_by_group_order_id("tok_GraceReal1")["escrow_cards"] == 1
    assert user_repo.get_user_by_uid(owner["uid"])["help_card_balance"] == owner_bal_before_claims

    # 30 分钟宽限期内被团长驳回后仍可改名重交，且托管卡仍稳稳留在团里
    service.resolve_help_claim(guest_claim["claim"]["claim_id"], "reject", viewer_uid=owner["uid"])
    assert repo.get_by_group_order_id("tok_GraceReal1")["escrow_cards"] == 1
    resub_full_claim = service.submit_help_claim(
        "tok_GraceReal1",
        viewer_uid=h_guest["uid"],
        pdd_nick="游客改名重交",
    )
    assert resub_full_claim["claim"]["status"] == CLAIM_STATUS_PENDING
    assert resub_full_claim["claim"]["resubmit_count"] == 1
    assert resub_full_claim["claim"]["reward_cards"] == 1
    assert repo.get_by_group_order_id("tok_GraceReal1")["escrow_cards"] == 1

    # 新手 0 托管团：复现「啊夭夭」场景——游客先点(click_count=1, 内存无 uid) -> 巡检标满 -> 30 分钟内回来注册，直接放行 pending
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_GraceStarter1",
            "goods_name": "大宝人参维生素E乳300ml",
            "group_price": 15.5,
            "remain_people": 1,
            "total_people": 3,
            "source": "user_text",
            "owner_uid": "",
            "created_at": base_ts - 60.0,
            "expires_at": base_ts + 86400.0,
        }
    )
    service.record_jump_click("tok_GraceStarter1", viewer_uid=None)
    repo.col.update_one(
        {"group_order_id": "tok_GraceStarter1"},
        {"$set": {"group_status": GROUP_STATUS_FULL, "remain_people": 0, "closed_at": base_ts + 30.0}},
    )
    st_claim = service.submit_help_claim(
        "tok_GraceStarter1",
        viewer_uid=h_starter_guest["uid"],
        pdd_nick="啊夭夭",
        clicked_at=base_ts + 10.0,
    )
    assert st_claim["claim"]["status"] == CLAIM_STATUS_PENDING
    assert st_claim["claim"]["is_starter_bonus"] is True
    assert st_claim["claim"]["reward_cards"] == 1

    # 站内从未被任何人点击过的团（click_count==0 且无服务端记录）：未传 clicked_at 报普通满员；即使伪造 clicked_at 也不放行，分流客服
    repo.upsert_parsed_group(
        {
            "group_order_id": "tok_GraceZeroClick",
            "goods_name": "零点击满员团",
            "group_price": 9.9,
            "remain_people": 1,
            "total_people": 2,
            "source": "user_text",
            "owner_uid": "",
            "created_at": base_ts - 60.0,
            "expires_at": base_ts + 86400.0,
        }
    )
    repo.col.update_one(
        {"group_order_id": "tok_GraceZeroClick"},
        {"$set": {"group_status": GROUP_STATUS_FULL, "remain_people": 0, "closed_at": base_ts + 30.0, "click_count": 0}},
    )
    h_zero = user_svc.register_or_login("13900007109", "pass1234", mode="register")["user"]
    with pytest.raises(ValueError) as no_click_err:
        service.submit_help_claim("tok_GraceZeroClick", viewer_uid=h_zero["uid"], pdd_nick="未点过的人")
    assert "满员" in str(no_click_err.value)
    with pytest.raises(GroupHelpInputError) as zero_click_err:
        service.submit_help_claim(
            "tok_GraceZeroClick",
            viewer_uid=h_zero["uid"],
            pdd_nick="零点击伪造",
            clicked_at=base_ts + 10.0,
        )
    assert zero_click_err.value.error_code == "claim_needs_support"

    # 有真实服务端点击记录的老用户提交满员补领；托管池只有 1 张真实卡：第 1 位确认消耗托管池(1->0)，第 2 位严禁 0 成本凭空印卡
    exp_claim = service.submit_help_claim("tok_GraceReal1", viewer_uid=h_exp["uid"], pdd_nick="真实补满老用户")
    assert exp_claim["claim"]["status"] == CLAIM_STATUS_PENDING
    assert exp_claim["claim"]["is_starter_bonus"] is False
    assert exp_claim["claim"]["reward_cards"] == 1
    assert repo.get_by_group_order_id("tok_GraceReal1")["escrow_cards"] == 1

    user_repo.col.update_one({"uid": owner["uid"]}, {"$set": {"help_card_balance": 0}})
    confirm1 = service.resolve_help_claim(exp_claim["claim"]["claim_id"], "confirm", viewer_uid=owner["uid"])
    assert confirm1["granted_cards"] == 1
    assert user_repo.get_user_by_uid(h_exp["uid"])["help_card_balance"] == 1
    assert repo.get_by_group_order_id("tok_GraceReal1")["escrow_cards"] == 0
    assert user_repo.get_user_by_uid(owner["uid"])["help_card_balance"] == 0
    with pytest.raises(GroupHelpInputError) as over_budget_err:
        service.resolve_help_claim(resub_full_claim["claim"]["claim_id"], "confirm", viewer_uid=owner["uid"])
    assert over_budget_err.value.error_code == "insufficient_escrow_for_confirm"

    # 托管池归零后，即使是拼多多自动核验也绝不再凭空印卡（统一以真实托管池为准）
    auto_rep = service.auto_verify_claims_from_pdd_members(
        "tok_GraceReal1",
        {
            "groupStatus": 1,
            "groupUserList": [
                {"nickName": "团长号", "isOwner": True, "payTime": int(base_ts - 10)},
                {"nickName": "游客改名重交", "isOwner": False, "payTime": int(base_ts + 20)},
            ],
        },
        now=base_ts + 130.0,
    )
    assert auto_rep["verified"] == 0
    assert user_repo.get_user_by_uid(h_guest["uid"])["help_card_balance"] == 0


def test_resolve_pdd_qr_link_registers_fallback_ips_and_uses_pooled_session(monkeypatch):
    """验证拼多多多人团短链域名已纳入防 Windows DNS 卡死白名单，且默认走连接池会话与 5s 超时（兼容测试注入 http_get）。"""
    import services.group_help_service as svc_mod
    from infrastructure import transport

    for host in ("file-link.pinduoduo.com", "p.pinduoduo.com", "mobile.yangkeduo.com"):
        assert host in transport._GATEWAY_FALLBACK_IPS
        assert len(transport._GATEWAY_FALLBACK_IPS[host]) >= 2

    calls = []

    class _FakeSess:
        def get(self, url, headers=None, allow_redirects=False, timeout=0):
            calls.append((url, allow_redirects, timeout))
            return SimpleNamespace(
                status_code=302,
                headers={"Location": "https://mobile.yangkeduo.com/group7.html?group_order_id=3525684479019302652"},
                text="",
            )

    monkeypatch.setattr(svc_mod, "_get_pdd_link_session", lambda: _FakeSess())
    parsed = svc_mod.resolve_pdd_qr_link("https://file-link.pinduoduo.com/pFOuTxKrCT")
    assert parsed["group_order_id"] == "3525684479019302652"
    assert calls == [("https://file-link.pinduoduo.com/pFOuTxKrCT", False, 5)]


def test_zero_login_initial_account_and_first_card_escrow_topup(tmp_path, monkeypatch):
    """端到端验证统一初始账号(无过期/同IP每小时限5个) + 新人首单扣1张、差额直接补齐进托管卡(跨团不误扣、过期不退系统补卡、防清缓存重薅)。"""
    import time
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from auth import verify_access_token
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)
    user_svc = UserService(user_repo=service.user_repo)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", user_svc)
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 1. 免登录新人 A 发布差 3 人的 4 人团 -> 后台自动分配统一 u_ 初始账号与长期有效令牌（exp=0 无过期时间）
        r_pub_a = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.0.1.1"},
            json={
                "share_text": "H:/⇥InitFlowA1⇤ 29.9元拼团购买德佑湿厕纸8包，仅剩3个名额",
                "goods_name": "德佑湿厕纸8包",
                "group_price": 29.9,
                "remain_people": 3,
                "total_people": 4,
            },
        )
        assert r_pub_a.status_code == 200
        pub_a = r_pub_a.json()
        acct_a_tok = pub_a["auth_token"]
        acct_a_uid = pub_a["viewer_guard"]["uid"]
        assert acct_a_tok and acct_a_uid.startswith("u_")
        assert acct_a_tok.split(".")[1] == "0"
        assert verify_access_token(acct_a_tok) == acct_a_uid
        assert verify_access_token(acct_a_tok[:-1] + ("0" if acct_a_tok[-1] != "0" else "1")) is None
        assert "is_guest" not in pub_a["viewer_guard"]
        assert pub_a["viewer_guard"]["first_card_boost_eligible"] is True
        assert pub_a["viewer_guard"]["help_card_balance"] == 0
        gid_a = pub_a["data"]["group_order_id"]
        assert pub_a["data"]["is_owner"] is True
        acct_a_h = {"Authorization": f"Bearer {acct_a_tok}", "X-Forwarded-For": "10.0.1.1"}

        # 未绑定手机号的初始账号不可开启推手模式
        r_prom = client.post("/api/user/promoter_mode", headers=acct_a_h, json={"enabled": True})
        assert r_prom.status_code == 400

        # 2. 路人 B 发布普通团 -> 新人 A 帮 B 拼 1 单领卡 -> 自动审核到账 +1 张卡
        r_pub_b = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.0.1.2"},
            json={
                "share_text": "H:/⇥InitFlowB1⇤ 15.9元拼团购买维达抽纸18包，仅剩1个名额",
                "goods_name": "维达抽纸18包",
                "group_price": 15.9,
                "remain_people": 1,
                "total_people": 2,
            },
        )
        assert r_pub_b.status_code == 200
        gid_b = r_pub_b.json()["data"]["group_order_id"]

        assert client.post(f"/api/group_help/click/{gid_b}", headers=acct_a_h).status_code == 200
        r_claim_a = client.post(
            f"/api/group_help/claims/{gid_b}",
            headers=acct_a_h,
            json={"pdd_nick": "拼多多真实新人A"},
        )
        assert r_claim_a.status_code == 200
        assert r_claim_a.json()["claim"]["is_starter_bonus"] is True

        now = time.time()
        rep_a = service.auto_verify_claims_from_pdd_members(
            gid_b,
            {
                "groupOrderId": "3495229659187888881",
                "groupUserList": [{"nickName": "拼多多真实新人A", "isOwner": False, "payTime": int(now + 5)}],
            },
            now=now + 10,
        )
        assert rep_a["verified"] == 1
        guard_a = service.get_viewer_guard(acct_a_uid)
        assert guard_a["help_card_balance"] == 1
        assert guard_a["has_used_help_card"] is False
        assert guard_a["first_card_boost_eligible"] is True

        # 3. 新人 A 用这 1 张卡为自己差 3 人的团开启必成卡 -> 用户出 1 张，系统直接补齐 2 张作为普通托管卡（不再区分系统补卡，escrow_cards=3）
        r_boost = client.post(f"/api/group_help/reward/{gid_a}", headers=acct_a_h, json={"reward_per_helper": 1})
        assert r_boost.status_code == 200
        assert r_boost.json()["frozen_delta"] == 1
        assert r_boost.json()["bonus_cards"] == 2
        assert r_boost.json()["viewer_guard"]["help_card_balance"] == 0
        assert r_boost.json()["viewer_guard"]["help_card_frozen"] == 3
        assert r_boost.json()["viewer_guard"]["has_used_help_card"] is True
        assert r_boost.json()["viewer_guard"]["first_card_boost_eligible"] is False
        assert r_boost.json()["data"]["escrow_cards"] == 3
        assert r_boost.json()["data"]["has_custom_reward"] is True
        raw_a = repo.get_by_group_order_id(gid_a)
        assert raw_a["escrow_cards"] == 3

        # 4. 跨团冻结隔离 + 全程置顶验证：
        #    - 老用户 1 帮拼后：escrow_cards 3->2，团长冻结 3->2，团保持置顶
        #    - 期间团长 A 又攒了 2 张卡并开启了第 2 个差 2 人的团（冻结 2->4）
        #    - 老用户 2、老用户 3 帮拼团 A 均正常拿到 1 张卡（escrow 2->1->0），且绝不误扣团长 A 在第 2 个团里冻结的 2 张卡！
        old1 = client.post("/api/user/register_or_login", json={"phone": "13900009101", "password": "password123", "mode": "register"}).json()["user"]
        old2 = client.post("/api/user/register_or_login", json={"phone": "13900009102", "password": "password123", "mode": "register"}).json()["user"]
        old3 = client.post("/api/user/register_or_login", json={"phone": "13900009103", "password": "password123", "mode": "register"}).json()["user"]
        for u in (old1, old2, old3):
            service.user_repo.col.update_one({"uid": u["uid"]}, {"$set": {"has_used_help_card": True}})
        old1_h = {"Authorization": f"Bearer {old1['auth_token']}"}
        old2_h = {"Authorization": f"Bearer {old2['auth_token']}"}
        old3_h = {"Authorization": f"Bearer {old3['auth_token']}"}

        assert client.post(f"/api/group_help/claims/{gid_a}", headers=old1_h, json={"pdd_nick": "热心老用户一号"}).status_code == 200
        rep_h1 = service.auto_verify_claims_from_pdd_members(
            gid_a,
            {
                "groupOrderId": "3495229659187888882",
                "groupUserList": [{"nickName": "热心老用户一号", "isOwner": False, "payTime": int(now + 20)}],
            },
            now=now + 25,
            decrement_remain=True,
        )
        assert rep_h1["verified"] == 1
        assert service.get_viewer_guard(old1["uid"])["help_card_balance"] == 1
        assert service.get_viewer_guard(acct_a_uid)["help_card_frozen"] == 2
        assert repo.get_by_group_order_id(gid_a)["escrow_cards"] == 2

        # 团长 A 再发团 A2（差 2 人，正常消耗 2 张冻结 2 张，累计冻结 4 张）
        r_pub_a2 = client.post(
            "/api/group_help/submit_text",
            headers=acct_a_h,
            json={
                "share_text": "H:/⇥InitFlowA2⇤ 21.9元拼团购买维达湿巾6包，仅剩2个名额",
                "goods_name": "维达湿巾6包",
                "group_price": 21.9,
                "remain_people": 2,
                "total_people": 3,
            },
        )
        gid_a2 = r_pub_a2.json()["data"]["group_order_id"]
        service.user_repo.grant_help_cards(acct_a_uid, 2)
        assert client.post(f"/api/group_help/reward/{gid_a2}", headers=acct_a_h, json={"reward_per_helper": 1}).status_code == 200
        assert service.get_viewer_guard(acct_a_uid)["help_card_frozen"] == 4

        # 团 A 依然保持正常置顶，老用户 2（自动核验）和老用户 3（团长手动确认）均正常拿卡，且团长 A 在团 A2 冻结的 2 张卡丝毫不动
        det_old2 = client.get(f"/api/group_help/detail/{gid_a}", headers=old2_h).json()["data"]
        assert det_old2["has_custom_reward"] is True and det_old2["escrow_cards"] == 2
        assert client.post(f"/api/group_help/claims/{gid_a}", headers=old2_h, json={"pdd_nick": "热心老用户二号"}).status_code == 200
        rep_h2 = service.auto_verify_claims_from_pdd_members(
            gid_a,
            {
                "groupOrderId": "3495229659187888882",
                "groupUserList": [
                    {"nickName": "热心老用户一号", "isOwner": False, "payTime": int(now + 20)},
                    {"nickName": "热心老用户二号", "isOwner": False, "payTime": int(now + 30)},
                ],
            },
            now=now + 35,
            decrement_remain=True,
        )
        assert rep_h2["verified"] == 1
        assert service.get_viewer_guard(old2["uid"])["help_card_balance"] == 1
        assert service.get_viewer_guard(acct_a_uid)["help_card_frozen"] == 3

        r_cl3 = client.post(f"/api/group_help/claims/{gid_a}", headers=old3_h, json={"pdd_nick": "热心老用户三号"})
        assert r_cl3.status_code == 200
        cid3 = r_cl3.json()["claim"]["claim_id"]
        assert client.post(f"/api/group_help/claims/{cid3}/resolve", headers=acct_a_h, json={"decision": "confirm"}).status_code == 200
        assert service.get_viewer_guard(old3["uid"])["help_card_balance"] == 1
        assert service.get_viewer_guard(acct_a_uid)["help_card_frozen"] == 2
        assert repo.get_by_group_order_id(gid_a)["escrow_cards"] == 0

        # 5. 统一退卡逻辑 A（无人帮拼）：补齐后的托管卡与普通卡完全一致，过期后全部退回团长余额（3 张）
        r_pub_c = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.0.1.3"},
            json={
                "share_text": "H:/⇥InitExpC1⇤ 19.9元拼团购买心相印抽纸20包，仅剩3个名额",
                "goods_name": "心相印抽纸20包",
                "group_price": 19.9,
                "remain_people": 3,
                "total_people": 4,
            },
        )
        c_uid = r_pub_c.json()["viewer_guard"]["uid"]
        c_h = {"Authorization": f"Bearer {r_pub_c.json()['auth_token']}", "X-Forwarded-For": "10.0.1.3"}
        gid_c = r_pub_c.json()["data"]["group_order_id"]
        service.user_repo.grant_help_cards(c_uid, 1)
        assert client.post(f"/api/group_help/reward/{gid_c}", headers=c_h, json={"reward_per_helper": 1}).status_code == 200
        assert service.get_viewer_guard(c_uid)["help_card_balance"] == 0
        repo.col.update_one({"group_order_id": gid_c}, {"$set": {"expires_at": time.time() - 10}})
        service.process_pending_batch(batch_size=1)
        assert service.get_viewer_guard(c_uid)["help_card_balance"] == 3
        assert service.get_viewer_guard(c_uid)["help_card_frozen"] == 0

        # 5b. 统一退卡逻辑 B（有 1 条待核对申请时关团，立即退回未预留的 2 张，驳回该申请后再退回剩余 1 张）
        r_pub_c2 = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.0.1.4"},
            json={
                "share_text": "H:/⇥InitExpC2⇤ 18.9元拼团购买洁柔抽纸16包，仅剩3个名额",
                "goods_name": "洁柔抽纸16包",
                "group_price": 18.9,
                "remain_people": 3,
                "total_people": 4,
            },
        )
        c2_uid = r_pub_c2.json()["viewer_guard"]["uid"]
        c2_h = {"Authorization": f"Bearer {r_pub_c2.json()['auth_token']}", "X-Forwarded-For": "10.0.1.4"}
        gid_c2 = r_pub_c2.json()["data"]["group_order_id"]
        service.user_repo.grant_help_cards(c2_uid, 1)
        assert client.post(f"/api/group_help/reward/{gid_c2}", headers=c2_h, json={"reward_per_helper": 1}).status_code == 200
        r_pend = client.post(f"/api/group_help/claims/{gid_c2}", headers=old1_h, json={"pdd_nick": "待审后驳回拼友"})
        assert r_pend.status_code == 200
        pend_cid = r_pend.json()["claim"]["claim_id"]
        # 关团退卡：保留 1 张给待审申请，立即退回未预留的 2 张
        r_td = client.post(f"/api/group_help/feedback/{gid_c2}", headers=c2_h, json={"action": "mark_expired"})
        assert r_td.status_code == 200
        assert r_td.json()["refunded_cards"] == 2
        assert service.get_viewer_guard(c2_uid)["help_card_balance"] == 2
        assert service.get_viewer_guard(c2_uid)["help_card_frozen"] == 1
        assert repo.get_by_group_order_id(gid_c2)["escrow_cards"] == 1
        # 随后团长驳回该待审申请 -> 退回最后的 1 张，余额恢复 3、冻结归 0
        assert client.post(f"/api/group_help/claims/{pend_cid}/resolve", headers=c2_h, json={"decision": "reject"}).status_code == 200
        assert service.get_viewer_guard(c2_uid)["help_card_balance"] == 3
        assert service.get_viewer_guard(c2_uid)["help_card_frozen"] == 0

        # 6. 取消跨账号同名拼多多昵称误杀：普通重名用户（如“拼多多真实新人A”）作为独立新账号依然享有首单特权
        r_pub_d = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.0.1.5"},
            json={
                "share_text": "H:/⇥InitAbuseD1⇤ 35.9元拼团购买清风卷纸24卷，仅剩2个名额",
                "goods_name": "清风卷纸24卷",
                "group_price": 35.9,
                "remain_people": 2,
                "total_people": 3,
            },
        )
        d_uid = r_pub_d.json()["viewer_guard"]["uid"]
        d_h = {"Authorization": f"Bearer {r_pub_d.json()['auth_token']}", "X-Forwarded-For": "10.0.1.5"}
        gid_d = r_pub_d.json()["data"]["group_order_id"]
        client.post("/api/group_help/profile/pdd_nick", headers=d_h, json={"pdd_nick": "拼多多真实新人A"})
        service.user_repo.grant_help_cards(d_uid, 1)
        assert service.get_viewer_guard(d_uid)["first_card_boost_eligible"] is True
        r_same_nick = client.post(f"/api/group_help/reward/{gid_d}", headers=d_h, json={"reward_per_helper": 1})
        assert r_same_nick.status_code == 200 and r_same_nick.json()["bonus_cards"] == 1

        # 7. 每昵称每周 4 次改为按「当前账号 + 昵称」计数：4 个陌生重名账号不连坐第 5 个陌生重名用户；同一账号同昵称第 5 次仍被拦
        for i in range(4):
            g_tmp = f"tok_CapGrp000{i}"
            repo.upsert_parsed_group(
                {
                    "group_order_id": g_tmp,
                    "source": "user_text",
                    "goods_name": f"抽纸测试{i}包",
                    "group_price": 12.9,
                    "remain_people": 1,
                    "share_text": f"H:/⇥CapGrp000{i}⇤",
                    "share_code": f"CapGrp000{i}",
                }
            )
            assert client.post(
                f"/api/group_help/claims/{g_tmp}",
                headers={"X-Forwarded-For": f"10.0.2.{i + 1}"},
                json={"pdd_nick": "阳光重名拼友"},
            ).status_code == 200
        g_tmp5 = "tok_CapGrp0005"
        repo.upsert_parsed_group(
            {
                "group_order_id": g_tmp5,
                "source": "user_text",
                "goods_name": "抽纸测试5包",
                "group_price": 12.9,
                "remain_people": 1,
                "share_text": "H:/⇥CapGrp0005⇤",
                "share_code": "CapGrp0005",
            }
        )
        r_stranger5 = client.post(
            f"/api/group_help/claims/{g_tmp5}",
            headers={"X-Forwarded-For": "10.0.2.5"},
            json={"pdd_nick": "阳光重名拼友"},
        )
        assert r_stranger5.status_code == 200
        stranger_h = {"Authorization": f"Bearer {r_stranger5.json()['auth_token']}", "X-Forwarded-For": "10.0.2.5"}
        # 同一个账号用同一昵称连续申请到第 5 次仍被 429 拦下
        for j in range(3):
            g_same = f"tok_SameAccN{j}"
            repo.upsert_parsed_group(
                {
                    "group_order_id": g_same,
                    "source": "user_text",
                    "goods_name": f"同号限额商品{j}",
                    "group_price": 15.9 + j,
                    "remain_people": 1,
                    "share_text": f"H:/⇥SameAccN{j}⇤",
                    "share_code": f"SameAccN{j}",
                },
                check_similar=False,
            )
            assert client.post(f"/api/group_help/claims/{g_same}", headers=stranger_h, json={"pdd_nick": "阳光重名拼友"}).status_code == 200
        repo.upsert_parsed_group(
            {
                "group_order_id": "tok_SameAccN9",
                "source": "user_text",
                "goods_name": "同号限额超限商品",
                "group_price": 29.9,
                "remain_people": 1,
                "share_text": "H:/⇥SameAccN9⇤",
                "share_code": "SameAccN9",
            },
            check_similar=False,
        )
        r_cap5 = client.post(
            "/api/group_help/claims/tok_SameAccN9",
            headers=stranger_h,
            json={"pdd_nick": "阳光重名拼友"},
        )
        assert r_cap5.status_code == 429 and r_cap5.json()["error_code"] == "weekly_pdd_nick_limit"

        # 8. 同 IP 建号限频收紧验证：同一个 IP 每小时最多自动创建 5 个初始账号，第 6 次立刻 429 拦截
        for idx in range(5):
            r_ok = client.post(
                "/api/group_help/profile/pdd_nick",
                headers={"X-Forwarded-For": "10.0.9.9"},
                json={"pdd_nick": f"限频测试昵称{idx}"},
            )
            assert r_ok.status_code == 200 and r_ok.json().get("auth_token")
        r_6th = client.post(
            "/api/group_help/profile/pdd_nick",
            headers={"X-Forwarded-For": "10.0.9.9"},
            json={"pdd_nick": "限频测试昵称5"},
        )
        assert r_6th.status_code == 429 and r_6th.json()["error_code"] == "account_rate_limited"


def test_unified_initial_account_phone_bind_and_merge(tmp_path, monkeypatch):
    """验证全站统一初始账号：绑定新手机号原地升级保留全量资产；登录已有手机号原子合并卡/团/申请并失效旧初始令牌。"""
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)
    user_svc = UserService(user_repo=service.user_repo)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", user_svc)
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 1. 初始账号 A 发团 + 持有 2 张卡 -> 原地绑定新手机号 13800112233
        r_pub_a = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.8.0.1"},
            json={
                "share_text": "H:/⇥BindNew01⇤ 19.9元拼团购买维达纸巾12包，仅剩1个名额",
                "goods_name": "维达纸巾12包",
                "group_price": 19.9,
                "remain_people": 1,
            },
        )
        assert r_pub_a.status_code == 200
        tok_a = r_pub_a.json()["auth_token"]
        uid_a = r_pub_a.json()["viewer_guard"]["uid"]
        gid_a = r_pub_a.json()["data"]["group_order_id"]
        service.user_repo.grant_help_cards(uid_a, 2)

        r_info_pre = client.get("/api/user/info", headers={"Authorization": f"Bearer {tok_a}"})
        assert r_info_pre.status_code == 200
        assert r_info_pre.json()["user"]["has_phone"] is False
        assert r_info_pre.json()["user"]["help_card_balance"] == 2

        r_bind = client.post(
            "/api/user/register_or_login",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"phone": "13800112233", "password": "password123", "mode": "register"},
        )
        assert r_bind.status_code == 200
        bind_body = r_bind.json()
        assert bind_body["action"] == "bound"
        assert bind_body["user"]["uid"] == uid_a
        assert bind_body["user"]["has_phone"] is True
        assert bind_body["user"]["help_card_balance"] == 2
        assert repo.get_by_group_order_id(gid_a)["owner_uid"] == uid_a

        # 2. 另一个初始账号 B 发团 + 持有 1 张卡 + 提交一条领卡申请 -> 登录已有手机号 13800112233 纯切换账号（绝不跨账号合并，根除自审自批漏洞）
        r_pub_b = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.8.0.2"},
            json={
                "share_text": "H:/⇥MergeOld1⇤ 25.9元拼团购买清风抽纸20包，仅剩2个名额",
                "goods_name": "清风抽纸20包",
                "group_price": 25.9,
                "remain_people": 2,
            },
        )
        assert r_pub_b.status_code == 200
        tok_b = r_pub_b.json()["auth_token"]
        uid_b = r_pub_b.json()["viewer_guard"]["uid"]
        gid_b = r_pub_b.json()["data"]["group_order_id"]
        service.user_repo.grant_help_cards(uid_b, 1)
        r_cl_b = client.post(
            f"/api/group_help/claims/{gid_a}",
            headers={"Authorization": f"Bearer {tok_b}"},
            json={"pdd_nick": "切换前拼友B"},
        )
        assert r_cl_b.status_code == 200
        cid_b = r_cl_b.json()["claim"]["claim_id"]

        # 未绑手机初始账号在“绑定新手机号”或默认模式下误填已注册手机号 -> 严格报错拦截，绝不静默切走丢掉当前本机资产
        for bad_payload in (
            {"phone": "13800112233", "password": "password123", "mode": "register"},
            {"phone": "13800112233", "password": "password123"},
        ):
            r_bind_dup = client.post(
                "/api/user/register_or_login",
                headers={"Authorization": f"Bearer {tok_b}"},
                json=bad_payload,
            )
            assert r_bind_dup.status_code == 400
            assert "已注册" in r_bind_dup.json()["detail"]
        assert service.user_repo.get_user_by_uid(uid_b)["help_card_balance"] == 1
        assert repo.get_by_group_order_id(gid_b)["owner_uid"] == uid_b

        r_switch = client.post(
            "/api/user/register_or_login",
            headers={"Authorization": f"Bearer {tok_b}"},
            json={"phone": "13800112233", "password": "password123", "mode": "login"},
        )
        assert r_switch.status_code == 200
        switch_body = r_switch.json()
        assert switch_body["action"] == "logged_in"
        assert switch_body["user"]["uid"] == uid_a
        assert switch_body["user"]["help_card_balance"] == 2
        assert repo.get_by_group_order_id(gid_b)["owner_uid"] == uid_b
        assert service.claim_repo.get_by_claim_id(cid_b)["helper_uid"] == uid_b
        assert service.user_repo.get_user_by_uid(uid_b) is not None
        assert service.user_repo.get_user_by_uid(uid_b)["help_card_balance"] == 1

        # 3. 携带无效/过期旧令牌登录已有手机号不受阻塞，仍可正常登录
        r_stale_login = client.post(
            "/api/user/register_or_login",
            headers={"Authorization": "Bearer invalid.expired.token"},
            json={"phone": "13800112233", "password": "password123", "mode": "login"},
        )
        assert r_stale_login.status_code == 200
        assert r_stale_login.json()["user"]["uid"] == uid_a


def test_starter_first_boost_max_4_bonus_cap_and_zero_card_block(tmp_path, monkeypatch):
    """验证新人首单必成卡规则：0卡拦截；1卡最多补4张（覆盖差5人）；差6人缺5张需再攒1张；用过一次后即使下架也不再享新人补卡。"""
    import time
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 1. 0 卡新人连差 1 人的团也不能开卡
        r0 = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.9.0.1"},
            json={"share_text": "H:/⇥ZeroBlk01⇤ 9.9元拼团购买维达抽纸10包，仅剩1个名额", "goods_name": "维达抽纸10包", "group_price": 9.9, "remain_people": 1},
        ).json()
        h0 = {"Authorization": f"Bearer {r0['auth_token']}"}
        r0_rew = client.post(f"/api/group_help/reward/{r0['data']['group_order_id']}", headers=h0, json={"reward_per_helper": 1})
        assert r0_rew.status_code == 400 and r0_rew.json()["error_code"] == "insufficient_help_cards"

        # 2. 1 卡新人开差 5 人的团 -> 补 4 张成功（总托管 5 张）；立刻下架 -> 5 张全部退回余额；再用第 2 个差 3 人团不再补卡
        r5 = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.9.0.2"},
            json={"share_text": "H:/⇥CapFive01⇤ 19.9元拼团购买洗衣液5瓶，仅剩5个名额", "goods_name": "洗衣液5瓶", "group_price": 19.9, "remain_people": 5, "total_people": 6},
        ).json()
        u5_uid = r5["viewer_guard"]["uid"]
        h5 = {"Authorization": f"Bearer {r5['auth_token']}"}
        gid5 = r5["data"]["group_order_id"]
        service.user_repo.grant_help_cards(u5_uid, 1)
        r5_rew = client.post(f"/api/group_help/reward/{gid5}", headers=h5, json={"reward_per_helper": 1})
        assert r5_rew.status_code == 200
        assert r5_rew.json()["frozen_delta"] == 1
        assert r5_rew.json()["bonus_cards"] == 4
        assert r5_rew.json()["data"]["escrow_cards"] == 5
        assert r5_rew.json()["viewer_guard"]["has_used_help_card"] is True

        r5_td = client.post(f"/api/group_help/feedback/{gid5}", headers=h5, json={"action": "mark_full"})
        assert r5_td.status_code == 200 and r5_td.json()["refunded_cards"] == 0
        assert r5_td.json()["pending_refund_cards"] == 5
        repo.col.update_one({"group_order_id": gid5}, {"$set": {"closed_at": time.time() - 1805}})
        service.process_pending_batch(batch_size=1)
        assert service.get_viewer_guard(u5_uid)["help_card_balance"] == 5
        # 扣光至 1 张后发第 2 个差 3 人团 -> 已经没有新人特权，1 张卡不可覆盖 3 人团
        service.user_repo.col.update_one({"uid": u5_uid}, {"$set": {"help_card_balance": 1}})
        r5_2 = client.post(
            "/api/group_help/submit_text",
            headers=h5,
            json={"share_text": "H:/⇥CapFive02⇤ 19.9元拼团购买洗衣液3瓶，仅剩3个名额", "goods_name": "洗衣液3瓶", "group_price": 19.9, "remain_people": 3},
        ).json()
        r5_2_rew = client.post(f"/api/group_help/reward/{r5_2['data']['group_order_id']}", headers=h5, json={"reward_per_helper": 1})
        assert r5_2_rew.status_code == 400 and r5_2_rew.json()["error_code"] == "insufficient_help_cards"

        # 3. 1 卡新人开差 6 人的团（差额 5 > 4）-> 拦截；再攒 1 张（余额 2，差额 4 <= 4）-> 成功补 4 张
        r6 = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.9.0.3"},
            json={"share_text": "H:/⇥CapSix001⇤ 29.9元拼团购买大米6袋，仅剩6个名额", "goods_name": "大米6袋", "group_price": 29.9, "remain_people": 6, "total_people": 7},
        ).json()
        u6_uid = r6["viewer_guard"]["uid"]
        h6 = {"Authorization": f"Bearer {r6['auth_token']}"}
        gid6 = r6["data"]["group_order_id"]
        service.user_repo.grant_help_cards(u6_uid, 1)
        r6_fail = client.post(f"/api/group_help/reward/{gid6}", headers=h6, json={"reward_per_helper": 1})
        assert r6_fail.status_code == 400 and r6_fail.json()["error_code"] == "insufficient_help_cards"
        service.user_repo.grant_help_cards(u6_uid, 1)
        r6_ok = client.post(f"/api/group_help/reward/{gid6}", headers=h6, json={"reward_per_helper": 1})
        assert r6_ok.status_code == 200
        assert r6_ok.json()["frozen_delta"] == 2
        assert r6_ok.json()["bonus_cards"] == 4
        assert r6_ok.json()["data"]["escrow_cards"] == 6


def test_confirmed_helpers_privacy_physical_ttl_relist_and_input_guards(tmp_path, monkeypatch):
    """验证隐私收口、24小时物理有效期解耦恢复上架、显式remain_people=1不被覆盖、价格到分校验及并发护栏。"""
    import time
    from dataclasses import replace
    from pymongo.errors import DuplicateKeyError
    import config
    import main as main_module
    from api import user as user_api
    from models.group_help import GROUP_STATUS_EXPIRED, parse_pdd_group_share_fields
    from services.user_service import UserService

    # 1. 显式 remain_people=1 不被口令里的「仅剩3个名额」覆盖；价格 0.001 到分校验失败
    parsed = parse_pdd_group_share_fields(
        share_text="H:/⇥RemainOne⇤ 19.9元拼团购买维达抽纸10包，仅剩3个名额",
        remain_people=1,
    )
    assert parsed["remain_people"] == 1
    parsed_default = parse_pdd_group_share_fields(share_text="H:/⇥RemainOne⇤ 19.9元拼团购买维达抽纸10包，仅剩3个名额")
    assert parsed_default["remain_people"] == 3

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 价格 0.001 拦截（按分四舍五入后 < 0.01）
        r_bad_price = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.10.0.1"},
            json={"share_text": "H:/⇥TinyPr001⇤", "goods_name": "测试商品", "group_price": 0.001, "remain_people": 1},
        )
        assert r_bad_price.status_code == 400

        # 2. 团长发团并有已核对拼友 -> 大厅与路人详情不暴露 confirmed_helpers，仅团长本人可见
        r_pub = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "10.10.0.2"},
            json={"share_text": "H:/⇥PrivTtl01⇤ 19.9元拼团购买洗衣凝珠，仅剩3个名额", "goods_name": "洗衣凝珠", "group_price": 19.9, "remain_people": 1},
        ).json()
        gid = r_pub["data"]["group_order_id"]
        assert r_pub["data"]["remain_people"] == 1
        owner_h = {"Authorization": f"Bearer {r_pub['auth_token']}"}
        repo.record_confirmed_helper(gid, pdd_nick="隐私拼友小李", source="owner_confirm", decrement_remain=False, now=time.time())

        lst_item = next(x for x in client.get("/api/group_help/list").json()["data"]["items"] if x["group_order_id"] == gid)
        assert lst_item["confirmed_helpers"] == [] and lst_item["confirmed_helper_count"] == 1
        det_stranger = client.get(f"/api/group_help/detail/{gid}").json()["data"]
        assert det_stranger["confirmed_helpers"] == [] and det_stranger["confirmed_helper_count"] == 1
        det_owner = client.get(f"/api/group_help/detail/{gid}", headers=owner_h).json()["data"]
        assert [h["pdd_nick"] for h in det_owner["confirmed_helpers"]] == ["隐私拼友小李"]

        # 3. 路人误点 mark_expired -> 24小时物理倒计时 remaining_seconds 仍 > 0 -> 团长可顺利恢复上架
        r_exp = client.post(
            f"/api/group_help/feedback/{gid}",
            headers={"X-Forwarded-For": "10.10.0.3"},
            json={"action": "mark_expired"},
        )
        assert r_exp.status_code == 200
        assert r_exp.json()["data"]["group_status"] == GROUP_STATUS_EXPIRED
        assert r_exp.json()["data"]["remaining_seconds"] > 0

        r_relist = client.post(
            f"/api/group_help/feedback/{gid}",
            headers=owner_h,
            json={"action": "set_remain", "remain_people": 1},
        )
        assert r_relist.status_code == 200
        assert r_relist.json()["data"]["group_status"] == "active"

        # 4. 并发 DuplicateKeyError 防护返回友好 400（不抛 500）
        orig_insert = service.claim_repo.col.insert_one

        def _dup_insert(_doc):
            raise DuplicateKeyError("dup key")

        monkeypatch.setattr(service.claim_repo.col, "insert_one", _dup_insert)
        r_dup = client.post(
            f"/api/group_help/claims/{gid}",
            headers={"X-Forwarded-For": "10.10.0.4"},
            json={"pdd_nick": "并发拼友"},
        )
        monkeypatch.setattr(service.claim_repo.col, "insert_one", orig_insert)
        assert r_dup.status_code == 400 and r_dup.json()["error_code"] == "already_claimed"

        # 5. 非 active 团放卡失败时原路退还已扣必成卡
        owner_uid = r_pub["viewer_guard"]["uid"]
        service.user_repo.grant_help_cards(owner_uid, 2)
        repo.col.update_one({"group_order_id": gid}, {"$set": {"group_status": "full"}})
        r_closed_rew = client.post(f"/api/group_help/reward/{gid}", headers=owner_h, json={"reward_per_helper": 1})
        assert r_closed_rew.status_code == 400
        assert service.get_viewer_guard(owner_uid)["help_card_balance"] == 2


def test_round2_public_ip_guards_takedown_consensus_and_local_bypass(tmp_path, monkeypatch):
    """验证公网 IP 级防恶意刷团/刷下架/刷申请护栏：内网与本地回环自动豁免；公网 IP 严格执行共识与封禁。"""
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from models.group_help import is_public_client_ip
    from services.user_service import UserService

    # 1. 公网 IP 判定矩阵（内网/回环/空值/映射回环一律 False，避免代理误配群体误杀）
    for non_pub in ("", "testclient", "127.0.0.1", "::1", "10.0.0.8", "172.16.1.2", "192.168.1.9", "::ffff:127.0.0.1"):
        assert is_public_client_ip(non_pub) is False, non_pub
    for pub in ("114.114.114.10", "223.5.5.20", "::ffff:114.114.114.10", "114.114.114.10:54321"):
        assert is_public_client_ip(pub) is True, pub

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 2. 同公网 IP 领自己 0 卡团新人免费卡：付款前在列表/详情/点击接口即如实隐藏奖卡并告知原因（不泄露 IP），提交亦被拦
        pub_ip_a = "114.114.114.11"
        r_g0 = client.post(
            "/api/group_help/submit_text",
            headers={"X-Real-IP": pub_ip_a},
            json={
                "share_text": "H:/⇥PubIpZero1⇤ 19.9元拼团购买维达抽纸10包，仅剩1个名额",
                "goods_name": "维达抽纸10包",
                "group_price": 19.9,
                "remain_people": 1,
            },
        )
        assert r_g0.status_code == 200
        gid0 = r_g0.json()["data"]["group_order_id"]
        assert repo.get_by_group_order_id(gid0)["creator_ip"] == pub_ip_a

        # 付款前列表 / 详情 / 复制点击接口统一如实返回 help_reward_cards=0 与 claim_block_reason，绝不先诱骗付款再报错
        r_list_same_ip = client.get("/api/group_help/list", headers={"X-Real-IP": pub_ip_a})
        assert r_list_same_ip.status_code == 200
        g0_in_list = next(item for item in r_list_same_ip.json()["data"]["items"] if item["group_order_id"] == gid0)
        assert g0_in_list["help_reward_cards"] == 0
        assert g0_in_list["is_starter_reward"] is False
        assert "同一网络" in g0_in_list["claim_block_reason"]
        assert pub_ip_a not in g0_in_list["claim_block_reason"]

        r_det_same_ip = client.get(f"/api/group_help/detail/{gid0}", headers={"X-Real-IP": pub_ip_a})
        assert r_det_same_ip.status_code == 200
        det_same = r_det_same_ip.json()["data"]
        assert det_same["help_reward_cards"] == 0
        assert "同一网络" in det_same["claim_block_reason"]
        assert pub_ip_a not in det_same["claim_block_reason"]

        r_click_same_ip = client.post(f"/api/group_help/click/{gid0}", headers={"X-Real-IP": pub_ip_a})
        assert r_click_same_ip.status_code == 200
        assert r_click_same_ip.json()["data"]["help_reward_cards"] == 0
        assert "同一网络" in r_click_same_ip.json()["data"]["claim_block_reason"]

        # 换一个不同公网 IP 浏览该 0 卡团，正常展示新人 1 张免费卡且无拦截原因
        r_det_other_ip = client.get(f"/api/group_help/detail/{gid0}", headers={"X-Real-IP": "223.5.5.44"})
        assert r_det_other_ip.status_code == 200
        assert r_det_other_ip.json()["data"]["help_reward_cards"] == 1
        assert r_det_other_ip.json()["data"]["is_starter_reward"] is True
        assert r_det_other_ip.json()["data"]["claim_block_reason"] == ""

        r_self_ip_starter = client.post(
            f"/api/group_help/claims/{gid0}",
            headers={"X-Real-IP": pub_ip_a},
            json={"pdd_nick": "同网无痕小号"},
        )
        assert r_self_ip_starter.status_code == 400
        assert r_self_ip_starter.json()["error_code"] == "same_ip_starter_forbidden"

        r_local_g = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "127.0.0.1"},
            json={
                "share_text": "H:/⇥LocalDev01⇤ 19.9元拼团购买清风卷纸12卷，仅剩1个名额",
                "goods_name": "清风卷纸12卷",
                "group_price": 19.9,
                "remain_people": 1,
            },
        )
        assert r_local_g.status_code == 200
        r_local_claim = client.post(
            f"/api/group_help/claims/{r_local_g.json()['data']['group_order_id']}",
            headers={"X-Forwarded-For": "127.0.0.1"},
            json={"pdd_nick": "本地调试拼友"},
        )
        assert r_local_claim.status_code == 200

        # 3. 极简下架策略：必成卡置顶团同样直接靠账号 + 公网 IP 限频与 2 次追责封禁兜底，不搞脆弱多 IP 投票状态机
        r_boost = client.post(
            "/api/group_help/submit_text",
            headers={"X-Forwarded-For": "114.114.114.20"},
            json={
                "share_text": "H:/⇥BoostSafe1⇤ 29.9元拼团购买心相印湿巾10包，仅剩1个名额",
                "goods_name": "心相印湿巾10包",
                "group_price": 29.9,
                "remain_people": 1,
            },
        ).json()
        boost_uid = r_boost["viewer_guard"]["uid"]
        boost_h = {"Authorization": f"Bearer {r_boost['auth_token']}", "X-Forwarded-For": "114.114.114.20"}
        boost_gid = r_boost["data"]["group_order_id"]
        service.user_repo.grant_help_cards(boost_uid, 2)
        assert client.post(f"/api/group_help/reward/{boost_gid}", headers=boost_h, json={"reward_per_helper": 1}).status_code == 200

        # 真实放了必成卡的置顶团，即使同公网 IP 路人查看仍正常展示奖卡（不受 0 卡团新人规则误伤）
        r_boost_same_ip = client.get(f"/api/group_help/detail/{boost_gid}", headers={"X-Forwarded-For": "114.114.114.20"})
        assert r_boost_same_ip.status_code == 200
        assert r_boost_same_ip.json()["data"]["help_reward_cards"] == 1
        assert r_boost_same_ip.json()["data"]["claim_block_reason"] == ""

        # 路人反馈满员直接下架，托管卡保留 30 分钟补领期；若团长发现误标，恢复上架即自动追责该账号与 IP 且托管卡完好保留
        r_v1 = client.post(
            f"/api/group_help/feedback/{boost_gid}",
            headers={"X-Forwarded-For": "223.5.5.31"},
            json={"action": "mark_full"},
        )
        assert r_v1.status_code == 200
        assert "pending_verify" not in r_v1.json()
        assert r_v1.json()["data"]["group_status"] == "full"
        assert r_v1.json()["refunded_cards"] == 0
        assert r_v1.json()["pending_refund_cards"] == 1
        assert r_v1.json()["data"]["escrow_cards"] == 1
        r_boost_relist = client.post(
            f"/api/group_help/feedback/{boost_gid}",
            headers=boost_h,
            json={"action": "set_remain", "remain_people": 1},
        )
        assert r_boost_relist.status_code == 200
        assert r_boost_relist.json()["penalized_saboteur"] is True
        assert r_boost_relist.json()["data"]["escrow_cards"] == 1

        # 4. 同公网 IP 换无痕刷普通团下架：10 分钟上限 3 次 + 被团长恢复追责满 2 次封该公网 IP 24 小时
        saboteur_ip = "223.5.5.88"
        plain_gids = []
        owner_headers = []
        for idx in range(4):
            r_p = client.post(
                "/api/group_help/submit_text",
                headers={"X-Forwarded-For": f"114.114.115.{idx + 1}"},
                json={
                    "share_text": f"H:/⇥PlainTd00{idx}⇤ {10 + idx}.9元拼团购买洁柔抽纸{idx}箱，仅剩1个名额",
                    "goods_name": f"洁柔抽纸{idx}箱",
                    "group_price": 10.9 + idx,
                    "remain_people": 1,
                },
            ).json()
            plain_gids.append(r_p["data"]["group_order_id"])
            owner_headers.append({"Authorization": f"Bearer {r_p['auth_token']}"})

        for idx in range(3):
            r_td = client.post(
                f"/api/group_help/feedback/{plain_gids[idx]}",
                headers={"X-Forwarded-For": saboteur_ip},
                json={"action": "mark_full"},
            )
            assert r_td.status_code == 200 and r_td.json()["data"]["group_status"] == "full"
        # 第 4 次即使换全新无痕账号（不带 token）也被公网 IP 10 分钟限频 429 拦住
        r_td4 = client.post(
            f"/api/group_help/feedback/{plain_gids[3]}",
            headers={"X-Forwarded-For": saboteur_ip},
            json={"action": "mark_full"},
        )
        assert r_td4.status_code == 429 and r_td4.json()["error_code"] == "takedown_rate_limited"

        # 两位团长相继恢复上架 -> 该公网 IP 累积 2 次误标追责 -> 24 小时封禁（即使清空限频窗口仍 403）
        for idx in range(2):
            r_rl = client.post(
                f"/api/group_help/feedback/{plain_gids[idx]}",
                headers=owner_headers[idx],
                json={"action": "set_remain", "remain_people": 1},
            )
            assert r_rl.status_code == 200 and r_rl.json()["penalized_saboteur"] is True
        service._ip_takedown_limiter._cache.clear()
        r_banned_ip = client.post(
            f"/api/group_help/feedback/{plain_gids[3]}",
            headers={"X-Forwarded-For": saboteur_ip},
            json={"action": "mark_full"},
        )
        assert r_banned_ip.status_code == 403 and r_banned_ip.json()["error_code"] == "takedown_banned"

        # 5. 同公网 IP 同时在架活跃团上限 5 个（即使换无痕小号也无法刷屏大厅）
        spam_ip = "223.5.5.99"
        for idx in range(5):
            r_sp = client.post(
                "/api/group_help/submit_text",
                headers={"X-Forwarded-For": spam_ip},
                json={
                    "share_text": f"H:/⇥IpSpam00{idx}⇤ {20 + idx}.0元拼团购买洗衣液组合{idx}瓶，仅剩1个名额",
                    "goods_name": f"洗衣液组合{idx}瓶",
                    "group_price": 20.0 + idx,
                    "remain_people": 1,
                },
            )
            assert r_sp.status_code == 200, r_sp.text
        # 第 6 条换一个已有老号从同一公网 IP 发团（绕开自动建号限频），命中 5 个活跃团硬上限
        r_other = client.post(
            "/api/group_help/profile/pdd_nick",
            headers={"X-Forwarded-For": "114.114.116.1"},
            json={"pdd_nick": "备用发团号"},
        ).json()
        r_sp6 = client.post(
            "/api/group_help/submit_text",
            headers={"Authorization": f"Bearer {r_other['auth_token']}", "X-Forwarded-For": spam_ip},
            json={
                "share_text": "H:/⇥IpSpam009⇤ 29.0元拼团购买洗衣液组合超额，仅剩1个名额",
                "goods_name": "洗衣液组合超额",
                "group_price": 29.0,
                "remain_people": 1,
            },
        )
        assert r_sp6.status_code == 429 and r_sp6.json()["error_code"] == "ip_active_group_limit"

        # 6. 同公网 IP 并发 pending 领卡申请上限 3 个（跨无痕小号防假申请轰炸）
        claim_spam_ip = "223.5.5.77"
        for idx in range(3):
            g_c = f"tok_IpClm000{idx}"
            repo.upsert_parsed_group(
                {
                    "group_order_id": g_c,
                    "source": "user_text",
                    "goods_name": f"防刷申请测试{idx}",
                    "group_price": 19.9,
                    "remain_people": 1,
                    "creator_ip": "114.114.118.1",
                    "share_text": f"H:/⇥IpClm000{idx}⇤",
                    "share_code": f"IpClm000{idx}",
                }
            )
            r_c = client.post(
                f"/api/group_help/claims/{g_c}",
                headers={"X-Forwarded-For": claim_spam_ip},
                json={"pdd_nick": f"刷申请小号{idx}"},
            )
            assert r_c.status_code == 200, r_c.text
        repo.upsert_parsed_group(
            {
                "group_order_id": "tok_IpClm0009",
                "source": "user_text",
                "goods_name": "防刷申请测试超限商品",
                "group_price": 29.9,
                "remain_people": 1,
                "creator_ip": "114.114.118.1",
                "share_text": "H:/⇥IpClm0009⇤",
                "share_code": "IpClm0009",
            },
            check_similar=False,
        )
        r_c4_list = client.get("/api/group_help/list?limit=50", headers={"X-Forwarded-For": claim_spam_ip})
        assert r_c4_list.status_code == 200
        c4_in_list = next(item for item in r_c4_list.json()["data"]["items"] if item["group_order_id"] == "tok_IpClm0009")
        assert c4_in_list["help_reward_cards"] == 0
        assert "待核对" in c4_in_list["claim_block_reason"]
        assert claim_spam_ip not in c4_in_list["claim_block_reason"]

        r_c4_det = client.get("/api/group_help/detail/tok_IpClm0009", headers={"X-Forwarded-For": claim_spam_ip})
        assert r_c4_det.status_code == 200
        assert r_c4_det.json()["data"]["help_reward_cards"] == 0
        assert "待核对" in r_c4_det.json()["data"]["claim_block_reason"]
        assert claim_spam_ip not in r_c4_det.json()["data"]["claim_block_reason"]

        r_c4 = client.post(
            "/api/group_help/claims/tok_IpClm0009",
            headers={"X-Forwarded-For": claim_spam_ip},
            json={"pdd_nick": "刷申请小号超限"},
        )
        assert r_c4.status_code == 429 and r_c4.json()["error_code"] == "ip_claim_rate_limited"


def test_round2_ledger_self_approval_no_50_cap_rollback_and_roster_missing_24h(tmp_path, monkeypatch):
    """验证账本四项修复：严禁自审自批、发卡不截断、开卡失败恢复新人资格、完整已结团名单未查到者 24h 自动关闭不赔卡。"""
    import time
    from models.group_help import (
        CLAIM_STATUS_CLOSED,
        GroupHelpInputError,
        HELPER_SOURCE_OWNER_CONFIRM,
        parse_pdd_group_share_fields,
    )
    from repositories.group_help_ledger import settle_claim_confirmed
    from repositories.group_help_repo import format_claim_doc

    # 1. 口令缺省还差人数：C 端严格拦截 missing_remain_people，外部同步显式 allow_default_remain=True 可兼容
    with pytest.raises(GroupHelpInputError) as exc_info:
        parse_pdd_group_share_fields(
            share_text="H:/⇥NoRemain1⇤ 19.9元拼团购买清风抽纸20包",
            goods_name="清风抽纸20包",
            group_price=19.9,
            remain_people=None,
        )
    assert exc_info.value.error_code == "missing_remain_people"
    synced = parse_pdd_group_share_fields(
        share_text="H:/⇥NoRemain1⇤ 19.9元拼团购买清风抽纸20包",
        goods_name="清风抽纸20包",
        group_price=19.9,
        remain_people=None,
        allow_default_remain=True,
    )
    assert synced["remain_people"] == 1

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)

    owner = service.user_repo.create_initial_user()
    helper = service.user_repo.create_initial_user()
    owner_uid = owner["uid"]
    helper_uid = helper["uid"]

    # 2. 新人首单放卡若遇团状态竞态失败 -> 退回自出卡且恢复 has_used_help_card=False
    service.user_repo.grant_help_cards(owner_uid, 1)
    g_rb = "tok_RollBack1"
    repo.upsert_parsed_group(
        {
            "group_order_id": g_rb,
            "source": "user_text",
            "owner_uid": owner_uid,
            "goods_name": "回滚测试抽纸",
            "group_price": 19.9,
            "remain_people": 2,
            "share_text": "H:/⇥RollBack1⇤",
            "share_code": "RollBack1",
        }
    )
    orig_set_escrow = service.repo.set_reward_escrow
    monkeypatch.setattr(service.repo, "set_reward_escrow", lambda *a, **kw: None)
    with pytest.raises(ValueError, match="状态已变更"):
        service.set_group_reward(g_rb, reward_per_helper=1, viewer_uid=owner_uid)
    monkeypatch.setattr(service.repo, "set_reward_escrow", orig_set_escrow)
    guard_after_rb = service.get_viewer_guard(owner_uid)
    assert guard_after_rb["help_card_balance"] == 1
    assert guard_after_rb["has_used_help_card"] is False
    assert guard_after_rb["first_card_boost_eligible"] is True

    # 3. 账本底线：严禁 helper_uid == owner_uid 自审自批；高余额帮拼人（49 张）获 3 张必成卡全额到账（52 张不截断）
    g_led = "tok_LedgerCk1"
    repo.upsert_parsed_group(
        {
            "group_order_id": g_led,
            "source": "user_text",
            "owner_uid": owner_uid,
            "goods_name": "账本测试商品",
            "group_price": 29.9,
            "remain_people": 2,
            "share_text": "H:/⇥LedgerCk1⇤",
            "share_code": "LedgerCk1",
        }
    )
    repo.set_reward_escrow(g_led, reward_per_helper=3, add_escrow=6, owner_uid=owner_uid)
    self_claim = service.claim_repo.create_claim(
        {
            "group_order_id": g_led,
            "goods_name": "账本测试商品",
            "owner_uid": owner_uid,
            "helper_uid": owner_uid,
            "helper_pdd_nick": "自己审自己",
            "reward_cards": 3,
            "is_starter_bonus": False,
        }
    )
    self_out = settle_claim_confirmed(
        repo.col,
        service.claim_repo.col,
        service.user_repo.col,
        claim=self_claim,
        group_doc=repo.get_by_group_order_id(g_led),
        resolve_by_uid=owner_uid,
        resolve_source=HELPER_SOURCE_OWNER_CONFIRM,
    )
    assert self_out["ok"] is False and self_out["reason"] == "self_claim_forbidden"
    with pytest.raises(ValueError, match="不能确认自己"):
        service.resolve_help_claim(self_claim["claim_id"], "confirm", viewer_uid=owner_uid)

    service.user_repo.grant_help_cards(helper_uid, 49)
    real_claim = service.claim_repo.create_claim(
        {
            "group_order_id": g_led,
            "goods_name": "账本测试商品",
            "owner_uid": owner_uid,
            "helper_uid": helper_uid,
            "helper_pdd_nick": "高余额拼友",
            "reward_cards": 3,
            "is_starter_bonus": False,
        }
    )
    res_hi = service.resolve_help_claim(real_claim["claim_id"], "confirm", viewer_uid=owner_uid)
    assert res_hi["granted_cards"] == 3
    assert service.user_repo.get_user_by_uid(helper_uid)["help_card_balance"] == 52

    # 4. 统一付款前账号级领卡资格判断 + 立即自动驳回闭环 + 历史自领脏数据自动关闭：
    now = time.time()
    # (a) 账号本周已领满 12 次 -> 付款前 list / detail / click 即隐藏奖励并告知 12 次上限
    heavy_user = service.user_repo.create_initial_user()
    heavy_uid = heavy_user["uid"]
    for idx in range(12):
        service.claim_repo.create_claim(
            {
                "group_order_id": f"tok_WkLim{idx:02d}",
                "goods_name": f"周限额历史{idx}",
                "owner_uid": owner_uid,
                "helper_uid": heavy_uid,
                "helper_pdd_nick": f"老用户号{idx % 4}",
                "reward_cards": 1,
                "created_at": now - 60,
            }
        )
    g_pre = "tok_PreCheck12"
    repo.upsert_parsed_group(
        {
            "group_order_id": g_pre,
            "source": "user_text",
            "owner_uid": owner_uid,
            "goods_name": "周限额付款前提示测试商品",
            "group_price": 29.9,
            "remain_people": 1,
            "created_at": now - 600,
            "expires_at": now + 36000,
            "share_text": "H:/⇥PreCheck12⇤",
            "share_code": "PreCheck12",
        },
        now=now,
        check_similar=False,
    )
    repo.set_reward_escrow(g_pre, reward_per_helper=1, add_escrow=1, owner_uid=owner_uid, now=now)
    pre_list = service.list_groups(limit=50, viewer_uid=heavy_uid)
    pre_item = next(it for it in pre_list["items"] if it["group_order_id"] == g_pre)
    assert pre_item["help_reward_cards"] == 0 and "12" in pre_item["claim_block_reason"]
    pre_det = service.get_group_detail(g_pre, viewer_uid=heavy_uid)
    assert pre_det["help_reward_cards"] == 0 and "12" in pre_det["claim_block_reason"]
    pre_clk = service.record_jump_click(g_pre, viewer_uid=heavy_uid)
    assert pre_clk["help_reward_cards"] == 0 and "12" in pre_clk["claim_block_reason"]

    # (b) 账号本周驳回满 3 次 -> 付款前 detail 即隐藏奖励并告知本周暂停领卡
    rej_user = service.user_repo.create_initial_user()
    rej_uid = rej_user["uid"]
    for idx in range(3):
        c_rj = service.claim_repo.create_claim(
            {
                "group_order_id": f"tok_RejPre0{idx}",
                "goods_name": f"驳回记录{idx}",
                "owner_uid": owner_uid,
                "helper_uid": rej_uid,
                "helper_pdd_nick": f"驳回号{idx}",
                "reward_cards": 1,
                "created_at": now - 120,
            }
        )
        service.claim_repo.col.update_one(
            {"claim_id": c_rj["claim_id"]},
            {"$set": {"status": "rejected", "resolved_at": now - 60}},
        )
    rej_det = service.get_group_detail(g_pre, viewer_uid=rej_uid)
    assert rej_det["help_reward_cards"] == 0 and "暂停领卡" in rej_det["claim_block_reason"]

    # (c) 有效拼多多名单未命中 -> 无论团长卡还是新人卡，立即原子驳回；且已满团驳回后立即可退还无人占用的托管卡
    fake_helper = service.user_repo.create_initial_user()
    fake_helper_uid = fake_helper["uid"]
    g_rej = "3510310577796888999"
    repo.upsert_parsed_group(
        {
            "group_order_id": g_rej,
            "source": "user_text",
            "owner_uid": owner_uid,
            "goods_name": "立即驳回测试商品",
            "group_price": 39.9,
            "remain_people": 1,
            "created_at": now - 3600,
            "expires_at": now + 3600,
            "share_text": "H:/⇥RejNow01⇤",
            "share_code": "RejNow01",
        },
        now=now,
    )
    repo.set_reward_escrow(g_rej, reward_per_helper=2, add_escrow=2, owner_uid=owner_uid, now=now)
    unmatched_cl = service.claim_repo.create_claim(
        {
            "group_order_id": g_rej,
            "goods_name": "立即驳回测试商品",
            "owner_uid": owner_uid,
            "helper_uid": fake_helper_uid,
            "helper_pdd_nick": "未在名单名字",
            "reward_cards": 2,
            "is_starter_bonus": False,
            "created_at": now - 5,
        }
    )
    repo.col.update_one({"group_order_id": g_rej}, {"$set": {"group_status": "full", "remain_people": 0}})
    owner_bal_before = service.user_repo.get_user_by_uid(owner_uid)["help_card_balance"]
    rep_imm = service.auto_verify_claims_from_pdd_members(
        g_rej,
        {
            "groupStatus": 1,
            "groupUserList": [
                {"nickName": "团长本人", "isOwner": True, "payTime": int(now - 3500)},
                {"nickName": "其他真实路人", "isOwner": False, "payTime": int(now - 2500)},
            ],
        },
        now=now,
    )
    assert rep_imm["rejected"] == 1 and rep_imm["skipped"] == 0
    assert service.claim_repo.get_by_claim_id(unmatched_cl["claim_id"])["status"] == "rejected"
    assert "auto_check_hint" not in format_claim_doc(service.claim_repo.get_by_claim_id(unmatched_cl["claim_id"]))
    assert service.user_repo.get_user_by_uid(owner_uid)["help_card_balance"] == owner_bal_before + 2

    # (d) 遗留的 self_claim（helper_uid == owner_uid）在团满员超 24h 后被干净关闭（CLAIM_STATUS_CLOSED），不发卡不卡死
    repo.col.update_one(
        {"group_order_id": g_led},
        {"$set": {"group_status": "full", "remain_people": 0, "closed_at": now - 86500}},
    )
    settle_stats = service.auto_settle_overdue_claims(now=now)
    assert settle_stats["closed"] >= 1
    assert service.claim_repo.get_by_claim_id(self_claim["claim_id"])["status"] == CLAIM_STATUS_CLOSED


def test_round5_ux_audit_fixes_pending_confirm_orphan_account_clean_title_and_user_pending_count(
    tmp_path, monkeypatch
):
    """验证第5轮体验审计根因修复：pending_confirm 水合、无效领卡零孤儿建号、外采截断省略号保留、个人中心待核对数、过期即退 vs 满员30分钟延迟退卡。"""
    import time
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from services.group_help_sync import _clean_external_goods_name
    from services.user_service import UserService

    # 1. 外采截断商品标题保留自然省略号，不再硬剥离成残缺半词；若 raw_text 能提取出更完整的 smart_title 则仍优先采用
    assert _clean_external_goods_name("【光明】0蔗糖酸奶150g*10袋低温原...", "19.9元拼团购买【光明】0蔗糖酸奶150g*10袋低温原...") == "【光明】0蔗糖酸奶150g*10袋低温原..."
    assert _clean_external_goods_name("四川爱媛38号果冻橙整箱当季水…", "12.9元拼团购买四川爱媛38号果冻橙整箱当季水…") == "四川爱媛38号果冻橙整箱当季水…"
    assert _clean_external_goods_name("维达超韧抽纸...", "12.9元拼团购买维达超韧抽纸24包整箱装") == "维达超韧抽纸24包整箱装"

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)
    user_svc = UserService(user_repo=service.user_repo)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", user_svc)
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    app = create_app()
    with TestClient(app) as client:
        # 2. pending_confirm 草稿在 /api/group_help/my_center 自动水合 matched_group，对方失效后显式置 None
        r_a = client.post(
            "/api/group_help/submit_text",
            headers={"X-Real-IP": "114.114.114.51"},
            json={
                "share_text": "H:/⇥R5MatchA1⇤ 19.9元拼团购买维达超韧抽纸24包整箱，仅剩2个名额",
                "goods_name": "维达超韧抽纸24包整箱",
                "group_price": 19.9,
                "remain_people": 2,
            },
        ).json()
        gid_a = r_a["data"]["group_order_id"]
        owner_a_h = {"Authorization": f"Bearer {r_a['auth_token']}", "X-Real-IP": "114.114.114.51"}

        r_b = client.post(
            "/api/group_help/submit_text",
            headers={"X-Real-IP": "114.114.114.52"},
            json={
                "share_text": "H:/⇥R5MatchB1⇤ 19.9元拼团购买维达超韧抽纸24包整箱，仅剩2个名额",
                "goods_name": "维达超韧抽纸24包整箱",
                "group_price": 19.9,
                "remain_people": 2,
            },
        ).json()
        gid_b = r_b["data"]["group_order_id"]
        owner_b_h = {"Authorization": f"Bearer {r_b['auth_token']}", "X-Real-IP": "114.114.114.52"}
        assert r_b["data"]["group_status"] == "pending_confirm"

        mc_active = client.post("/api/group_help/my_center", headers=owner_b_h, json={"owner_tokens": {}}).json()["data"]
        b_item = next(it for it in mc_active["owner_groups"] if it["group_order_id"] == gid_b)
        assert b_item["group_status"] == "pending_confirm"
        assert b_item["matched_group"] and b_item["matched_group"]["group_order_id"] == gid_a

        # 对方同款团满员后，my_center 明确返回 matched_group: None，前端不再误落入 published 分支
        assert client.post(f"/api/group_help/feedback/{gid_a}", headers=owner_a_h, json={"action": "mark_full"}).status_code == 200
        mc_gone = client.post("/api/group_help/my_center", headers=owner_b_h, json={"owner_tokens": {}}).json()["data"]
        b_item_gone = next(it for it in mc_gone["owner_groups"] if it["group_order_id"] == gid_b)
        assert b_item_gone["group_status"] == "pending_confirm"
        assert b_item_gone["matched_group"] is None

        # 3. 游客点已满/已过期/外采无卡团提交领卡 -> 400 拦停，且绝不创建孤儿初始账号、不消耗 IP 建号额度
        repo.upsert_parsed_group(
            {
                "group_order_id": "tok_R5ExtNoCard",
                "goods_name": "外采无卡测试商品",
                "group_price": 9.9,
                "remain_people": 1,
                "total_people": 2,
                "source": "acdog",
                "created_at": time.time() - 60,
                "expires_at": time.time() + 3600,
            }
        )
        users_before = service.user_repo.col.count_documents({})
        bad_ip = "223.5.5.91"
        for _ in range(6):
            r_inv = client.post(
                "/api/group_help/claims/tok_R5ExtNoCard",
                headers={"X-Real-IP": bad_ip},
                json={"pdd_nick": "无卡游客"},
            )
            assert r_inv.status_code == 400
        assert service.user_repo.col.count_documents({}) == users_before

        # 4. /api/user/info 准确透出 pending_owner_claims_count；mark_expired 立刻退卡而 mark_full 保留 30 分钟
        r_c = client.post(
            "/api/group_help/submit_text",
            headers={"X-Real-IP": "114.114.114.53"},
            json={
                "share_text": "H:/⇥R5InfoC01⇤ 15.9元拼团购买心相印抽纸12包，仅剩2个名额",
                "goods_name": "心相印抽纸12包",
                "group_price": 15.9,
                "remain_people": 2,
            },
        ).json()
        gid_c = r_c["data"]["group_order_id"]
        owner_c_uid = r_c["viewer_guard"]["uid"]
        owner_c_h = {"Authorization": f"Bearer {r_c['auth_token']}", "X-Real-IP": "114.114.114.53"}
        service.user_repo.grant_help_cards(owner_c_uid, 4)
        assert client.post(f"/api/group_help/reward/{gid_c}", headers=owner_c_h, json={"reward_per_helper": 1}).status_code == 200

        info0 = client.get("/api/user/info", headers=owner_c_h).json()["user"]
        assert info0["pending_owner_claims_count"] == 0

        # 刚经历了 6 次无效领卡拦截的 bad_ip 仍保有完整建号额度，真正帮拼带卡团一次成功
        r_cl = client.post(
            f"/api/group_help/claims/{gid_c}",
            headers={"X-Real-IP": bad_ip},
            json={"pdd_nick": "待核对真实买家"},
        )
        assert r_cl.status_code == 200
        cl_id = r_cl.json()["claim"]["claim_id"]
        info1 = client.get("/api/user/info", headers=owner_c_h).json()["user"]
        assert info1["pending_owner_claims_count"] == 1

        assert client.post(f"/api/group_help/claims/{cl_id}/resolve", headers=owner_c_h, json={"decision": "confirm"}).status_code == 200
        info2 = client.get("/api/user/info", headers=owner_c_h).json()["user"]
        assert info2["pending_owner_claims_count"] == 0

        # mark_expired 依然立刻退回剩余未发托管卡
        r_exp = client.post(f"/api/group_help/feedback/{gid_c}", headers=owner_c_h, json={"action": "mark_expired"})
        assert r_exp.status_code == 200
        assert r_exp.json()["refunded_cards"] == 1
        assert r_exp.json()["pending_refund_cards"] == 0
        assert r_exp.json()["data"]["escrow_cards"] == 0


def test_round6_privacy_503_viewer_clicked_and_expired_resubmit(tmp_path, monkeypatch):
    """验证第 6 轮修复：公网接口脱敏、DB 故障结构化 503、详情 viewer_clicked 与过期团驳回单转客服。"""
    import time
    from dataclasses import replace
    import config
    import main as main_module
    from api import user as user_api
    from models.group_help import FULL_CLAIM_GRACE_SECONDS, HELPER_SOURCE_PDD_AUTO_VERIFY
    from services.user_service import UserService

    mem_db = _MemoryDB()
    repo = GroupHelpRepository(db_instance=mem_db)
    service = GroupHelpService(repo=repo, poster_dir=tmp_path)
    monkeypatch.setattr(group_help_api, "group_help_service", service)
    monkeypatch.setattr(user_api, "user_service", UserService(user_repo=service.user_repo))
    monkeypatch.setattr(
        main_module,
        "settings",
        replace(config.settings, warmup_enabled=False, detail_prefetch_enabled=False),
    )

    now = time.time()
    # 1. 插入 1 条第三方外采团 + 1 条本平台团（含内部字段与 confirmed_helpers）
    repo.col.insert_one({
        "group_order_id": "tok_R6ExtLeak1",
        "entry_type": "token",
        "parse_status": "parsed",
        "group_status": "active",
        "goods_name": "外部抓团卫生纸",
        "group_price": 12.9,
        "remain_people": 1,
        "total_people": 2,
        "source": "miaozhuli",
        "publisher_nick": "秒友zj6sb3",
        "exported_targets": {"peiqi": {"status": "done"}},
        "last_exported_at": int(now),
        "offline_reason": "",
        "created_at": now - 60,
        "expires_at": now + 3600,
    })

    app = create_app()
    with TestClient(app) as client:
        r_pub = client.post(
            "/api/group_help/submit_text",
            headers={"X-Real-IP": "114.114.114.61"},
            json={
                "share_text": "H:/⇥R6LocOwn01⇤ 18.8元拼团购买维达抽纸24包，仅剩2个名额",
                "goods_name": "维达抽纸24包",
                "group_price": 18.8,
                "remain_people": 2,
            },
        )
        assert r_pub.status_code == 200
        pub_json = r_pub.json()
        gid_loc = pub_json["data"]["group_order_id"]
        owner_uid = pub_json["viewer_guard"]["uid"]
        owner_h = {"Authorization": f"Bearer {pub_json['auth_token']}", "X-Real-IP": "114.114.114.61"}

        repo.col.update_one(
            {"group_order_id": gid_loc},
            {
                "$set": {
                    "exported_targets": {"wechat": {"status": "done"}},
                    "last_exported_at": int(now),
                    "publisher_nick": "内部团长昵称",
                    "confirmed_helpers": [
                        {"pdd_nick": "实测拼友", "source": HELPER_SOURCE_PDD_AUTO_VERIFY, "confirmed_at": int(now)}
                    ],
                }
            },
        )

        # (a) /list 脱敏：剥离内部运营字段、外部 source 归一化为 external，本平台保留 user_text 与 is_local_user
        r_list = client.get("/api/group_help/list")
        assert r_list.status_code == 200
        by_id = {it["group_order_id"]: it for it in r_list.json()["data"]["items"]}
        ext_item = by_id["tok_R6ExtLeak1"]
        assert ext_item["is_local_user"] is False
        assert ext_item["source"] == "external"
        for forbidden_key in ("exported_targets", "last_exported_at", "offline_reason", "publisher_nick"):
            assert forbidden_key not in ext_item
        loc_item = by_id[gid_loc]
        assert loc_item["is_local_user"] is True
        assert loc_item["source"] == "user_text"
        for forbidden_key in ("exported_targets", "last_exported_at", "offline_reason", "publisher_nick"):
            assert forbidden_key not in loc_item

        # (b) /detail 保留团长 confirmed_helpers[].source 且返回 viewer_clicked
        r_det_owner = client.get(f"/api/group_help/detail/{gid_loc}", headers=owner_h)
        assert r_det_owner.status_code == 200
        det_owner = r_det_owner.json()["data"]
        assert det_owner["confirmed_helpers"][0]["source"] == HELPER_SOURCE_PDD_AUTO_VERIFY
        assert det_owner["viewer_clicked"] is False

        helper = client.post(
            "/api/user/register_or_login",
            json={"phone": "13900006601", "password": "password123", "mode": "register"},
        ).json()["user"]
        helper_h = {"Authorization": f"Bearer {helper['auth_token']}", "X-Real-IP": "223.5.5.61"}
        assert client.get(f"/api/group_help/detail/{gid_loc}", headers=helper_h).json()["data"]["viewer_clicked"] is False
        assert client.post(f"/api/group_help/click/{gid_loc}", headers=helper_h).status_code == 200
        assert client.get(f"/api/group_help/detail/{gid_loc}", headers=helper_h).json()["data"]["viewer_clicked"] is True

        # (c) 驳回单对应的拼团过期或超过 30 分钟宽限期后，my_center 自动把 can_resubmit 置 False、needs_support 置 True
        service.user_repo.grant_help_cards(owner_uid, 4)
        assert client.post(f"/api/group_help/reward/{gid_loc}", headers=owner_h, json={"reward_per_helper": 1}).status_code == 200
        r_cl = client.post(f"/api/group_help/claims/{gid_loc}", headers=helper_h, json={"pdd_nick": "错字拼友"})
        assert r_cl.status_code == 200
        cl_id = r_cl.json()["claim"]["claim_id"]
        assert client.post(f"/api/group_help/claims/{cl_id}/resolve", headers=owner_h, json={"decision": "reject"}).status_code == 200

        mc_active = client.post("/api/group_help/my_center", headers=helper_h, json={}).json()["data"]["my_submitted_claims"][0]
        assert mc_active["can_resubmit"] is True
        assert mc_active["needs_support"] is False

        # 模拟该团已满且超过 30 分钟宽限期
        repo.col.update_one(
            {"group_order_id": gid_loc},
            {"$set": {"group_status": "full", "remain_people": 0, "closed_at": now - FULL_CLAIM_GRACE_SECONDS - 60}},
        )
        mc_past_grace = client.post("/api/group_help/my_center", headers=helper_h, json={}).json()["data"]["my_submitted_claims"][0]
        assert mc_past_grace["can_resubmit"] is False
        assert mc_past_grace["needs_support"] is True

        # (d) 后端/数据库突发异常时返回结构化 503，不再吐裸 500
        monkeypatch.setattr(service, "get_my_help_center", lambda **_kw: (_ for _ in ()).throw(RuntimeError("mongo down")))
        r_503 = client.post("/api/group_help/my_center", headers=helper_h, json={})
        assert r_503.status_code == 503
        assert r_503.json()["error_code"] == "service_temporarily_unavailable"


















