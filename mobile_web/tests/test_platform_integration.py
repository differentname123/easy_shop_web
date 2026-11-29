"""平台共用边界回归：配置、可信渠道身份、推广凭证与HTTP鉴权。"""
import json
import time
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from auth import create_access_token
from infrastructure.settings import load_settings, SettingsError
from infrastructure.tb_client import clean_tb_goods_item, call_tb_api, check_publisher_relation
from models.product import ProductRef
from repositories.user_repo import UserRepository
from services.user_service import UserService
from services.promote_service import PromoteService
from services.product_service import ProductService
from services.order_service import OrderService
from tests.offline_support import _CONFIG


UID = "u_1234abcd"


class ChannelAdapter:
    active = True
    platform_code = "fixture"
    platform_name = "测试平台"
    required_identity_fields = ("relation_id",)
    requires_authorized_promotion = True

    def __init__(self):
        self.check_authority = MagicMock(return_value={
            "status": "success", "is_authorized": True, "bind": 1,
            "identity": {"relation_id": "relation-a", "external_id": UID},
        })
        self.generate_authority_url = MagicMock(return_value={"status": "success", "auth_url": "https://example.com/auth"})
        self.convert_promotion_url = MagicMock(return_value={
            "status": "success", "final_link": "https://example.com/promotion",
            "promotion_token": "￥真实凭证￥", "token_type": "tpwd", "expires_at": time.time() + 60,
        })

    def resolve_product_ref(self, raw="", goods_id=None, goods_sign=None):
        return ProductRef("fixture", goods_id or (raw if not goods_sign else ""), goods_sign or "")

    def build_command_text(self, title, link, price=None, coupon=None):
        return f"{title}\n{link}"


def config_file(tmp_path, **values):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(dict(_CONFIG, **values)), encoding="utf-8")
    return path


def test_taobao_only_config_preserves_json_credentials_and_derives_adzone(tmp_path):
    path = config_file(tmp_path, pdd_enabled=False, taobao_enabled=True,
                       myself_pdd_client_id="", myself_pdd_client_secret="", myself_pdd_pid="",
                       myself_taobao_app_key="key", myself_taobao_app_secret="tb-private-secret",
                       myself_taobao_pid="mm_123_456_789", taobao_session="private-session",
                       haodanku_api_key="private-hdk", zhetaoke_appkey="private-ztk", zhetaoke_sid="private-sid")
    settings = load_settings(path)
    assert not settings.pdd_enabled and settings.taobao_enabled
    assert settings.tb_adzone_id == "789"
    for secret in ("tb-private-secret", "private-session", "private-hdk", "private-ztk", "private-sid"):
        assert secret not in repr(settings)


def test_explicitly_enabled_incomplete_platform_fails_without_echoing_secrets(tmp_path):
    path = config_file(tmp_path, taobao_enabled=True, myself_taobao_app_secret="must-not-echo")
    with pytest.raises(SettingsError) as error:
        load_settings(path)
    assert "myself_taobao_app_key" in str(error.value)
    assert "must-not-echo" not in str(error.value)


def test_optional_third_party_credentials_do_not_disable_official_catalog(tmp_path):
    settings = load_settings(config_file(tmp_path, taobao_enabled=True, myself_taobao_app_key="key",
                                        myself_taobao_app_secret="secret", taobao_adzone_id="123"))
    assert settings.taobao_enabled and not settings.hdk_api_key and not settings.ztk_appkey


def user_service(monkeypatch, saved=None):
    adapter = ChannelAdapter()
    repo = MagicMock()
    repo.get_user_by_uid.return_value = {"uid": UID, "auth_status": {"fixture": saved or {}}}
    repo.update_auth_status.return_value = True
    order_repo = MagicMock()
    monkeypatch.setattr("services.user_service.get_adapter", lambda platform: adapter)
    return UserService(repo, order_repo), adapter, repo, order_repo


def test_old_authorized_record_without_identity_is_revalidated_and_backfilled(monkeypatch):
    service, adapter, repo, orders = user_service(monkeypatch, {
        "is_authorized": True, "bind": 1, "updated_at": datetime.now(timezone.utc),
    })
    result = service.check_and_get_auth(UID, "fixture")
    assert result["is_authorized"] is True and "identity" not in result
    adapter.check_authority.assert_called_once_with(uid=UID)
    assert repo.update_auth_status.call_args.kwargs["extra"]["identity"]["relation_id"] == "relation-a"
    orders.assign_unmatched_orders.assert_called_once_with("fixture", {"relation_id": "relation-a"}, UID)


def test_fresh_complete_identity_avoids_upstream_and_invite(monkeypatch):
    service, adapter, repo, _ = user_service(monkeypatch, {
        "is_authorized": True, "updated_at": datetime.now(timezone.utc),
        "identity": {"relation_id": "relation-a", "external_id": UID},
    })
    assert service.get_promotion_context(UID, "fixture")["identity"]["relation_id"] == "relation-a"
    adapter.check_authority.assert_not_called()
    adapter.generate_authority_url.assert_not_called()
    repo.update_auth_status.assert_not_called()


@pytest.mark.parametrize("response", [
    {"status": "success", "is_authorized": True, "identity": {}},
    {"status": "success", "is_authorized": True, "identity": {"relation_id": "x", "external_id": "someone-else"}},
    {"status": "error", "error_code": "SESSION_EXPIRED", "error_msg": "平台凭据已失效"},
])
def test_invalid_or_unverified_channel_is_not_saved(monkeypatch, response):
    service, adapter, repo, orders = user_service(monkeypatch)
    adapter.check_authority.return_value = response
    assert service.get_promotion_context(UID, "fixture")["status"] == "error"
    repo.update_auth_status.assert_not_called()
    orders.assign_unmatched_orders.assert_not_called()


def test_confirmed_revocation_clears_identity_without_generating_invite_for_conversion(monkeypatch):
    service, adapter, repo, _ = user_service(monkeypatch)
    adapter.check_authority.return_value = {"status": "success", "is_authorized": False, "bind": 0}
    assert service.get_promotion_context(UID, "fixture")["identity"] == {}
    assert repo.update_auth_status.call_args.kwargs["extra"] == {"identity": {}}
    adapter.generate_authority_url.assert_not_called()


def test_identity_repository_has_unique_partial_index_and_rejects_field_injection():
    db = MagicMock()
    col = db.get_collection.return_value
    col.update_one.return_value = SimpleNamespace(modified_count=1, matched_count=1)
    repo = UserRepository(db_instance=db)
    col.create_index.reset_mock()
    assert repo.update_auth_status(UID, "tb", True, extra={"identity": {"relation_id": "123"}})
    assert repo.update_auth_status("u_deadbeef", "tb", True, extra={"identity": {"relation_id": "456"}})
    assert any(call.kwargs.get("partialFilterExpression") == {
        "auth_status.taobao.identity.relation_id": {"$type": "string"}
    } and call.kwargs.get("unique") is True for call in col.create_index.call_args_list)
    # 同一集合实例后续写入不应重复执行 DDL
    assert not any(call.kwargs.get("unique") is True for call in col.create_index.call_args_list[3:])
    with pytest.raises(ValueError):
        repo.update_auth_status(UID, "tb", True, extra={"identity.relation_id": "123"})
    with pytest.raises(ValueError):
        repo.update_auth_status(UID, "tb", True, extra={"identity": {"$where": "bad"}})


def test_identity_reverse_lookup_does_not_choose_an_ambiguous_user():
    db = MagicMock()
    col = db.get_collection.return_value
    repo = UserRepository(db_instance=db)
    col.find.return_value.limit.return_value = [{"uid": UID}, {"uid": "u_deadbeef"}]
    assert repo.get_uid_by_platform_identity("tb", {"relation_id": "123"}) is None
    col.find.return_value.limit.return_value = [{"uid": UID}]
    assert repo.get_uid_by_platform_identity("tb", {"relation_id": "123"}) == UID


def promotion_service(monkeypatch):
    adapter = ChannelAdapter()
    repo = MagicMock()
    repo.get_product_identity.return_value = None
    repo.get_promotion_link_cache.return_value = None
    users = MagicMock()
    users.get_promotion_context.return_value = {"status": "success", "is_authorized": True,
                                                "identity": {"relation_id": "a"}}
    monkeypatch.setattr("services.promote_service.get_adapter", lambda platform: adapter)
    return PromoteService(repo, users), adapter, repo, users


def test_uncacheable_tokens_and_expired_results_do_not_enter_cache(monkeypatch):
    service, adapter, repo, _ = promotion_service(monkeypatch)
    adapter.convert_promotion_url.return_value["cacheable"] = False
    service.convert_link("fixture", goods_id="123")
    service.convert_link("fixture", goods_id="123")
    assert adapter.convert_promotion_url.call_count == 2
    repo.save_promotion_link_cache.assert_not_called()
    adapter.convert_promotion_url.return_value["expires_at"] = time.time() - 1
    assert service.convert_link("fixture", goods_id="123")["status"] == "error"


def test_upstream_authorization_error_cannot_use_previous_promotion_cache(monkeypatch):
    service, adapter, _, users = promotion_service(monkeypatch)
    service.convert_link("fixture", goods_id="123", uid=UID)
    users.get_promotion_context.return_value = {"status": "error", "error_code": "SESSION_EXPIRED"}
    res = service.convert_link("fixture", goods_id="123", uid=UID)
    assert res["status"] == "success"
    assert res["is_fallback"] is True and res["attribution_status"] == "anonymous" and res["cacheable"] is False
    assert adapter.convert_promotion_url.call_count == 2
    assert adapter.convert_promotion_url.call_args.kwargs["uid"] is None
    assert adapter.convert_promotion_url.call_args.kwargs["identity"] == {}


def test_personal_conversion_requires_token_and_rejects_forged_uid(monkeypatch):
    import api.promote as promote_api
    from main import app
    from public_boundary import encode_item_code
    convert = MagicMock(return_value={"status": "success", "final_link": "https://example.com"})
    monkeypatch.setattr(promote_api, "promote_service", SimpleNamespace(convert_link=convert))
    monkeypatch.setattr(promote_api.user_service, "is_promoter_mode_enabled", lambda _uid: True)
    client = TestClient(app)
    payload = {"item_code": encode_item_code("pdd", "123"), "uid": UID}
    assert client.post("/api/promote/convert", json=payload).status_code == 403
    assert client.post("/api/promote/convert", json=payload, headers={"Authorization": "Bearer invalid"}).status_code == 401
    token = create_access_token(UID)
    assert client.post("/api/promote/convert", json=payload, headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert convert.call_args.kwargs["uid"] == UID
    payload["uid"] = "u_deadbeef"
    assert client.post("/api/promote/convert", json=payload, headers={"Authorization": f"Bearer {token}"}).status_code == 403
    # 未显式传本人 uid（买家模式）或未开启推手模式时，服务端统一降为公共通道（uid=None）
    assert client.post("/api/promote/convert", json={"item_code": encode_item_code("pdd", "123")}, headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert convert.call_args.kwargs["uid"] is None
    monkeypatch.setattr(promote_api.user_service, "is_promoter_mode_enabled", lambda _uid: False)
    assert client.post("/api/promote/convert", json={"item_code": encode_item_code("pdd", "123"), "uid": UID}, headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert convert.call_args.kwargs["uid"] is None
    payload["uid"] = None
    assert client.post("/api/promote/convert", json=payload).status_code == 200
    assert convert.call_args.kwargs["uid"] is None


def test_promoter_mode_opt_in_gates_auth_and_attribution(monkeypatch):
    from fastapi import FastAPI
    from api import promote as promote_api
    from api import user as user_api
    from cache import PROMOTION_CACHE
    from public_boundary import encode_item_code
    from services.user_service import UserService

    PROMOTION_CACHE.clear()

    profiles = {
        UID: {
            "uid": UID,
            "phone": "13800138000",
            "nickname": "买家测试",
            "invite_code": "INV_TEST",
            "auth_status": {"taobao": {"is_authorized": False, "bind": 0}},
        }
    }

    class MemUserRepo:
        def get_user_by_uid(self, uid):
            return deepcopy(profiles.get(uid))

        def set_promoter_mode(self, uid, enabled):
            if uid not in profiles:
                return None
            profiles[uid]["promoter_mode"] = bool(enabled)
            return bool(enabled)

    mem_user_svc = UserService(user_repo=MemUserRepo(), order_repo=MagicMock())
    monkeypatch.setattr(user_api, "user_service", mem_user_svc)
    monkeypatch.setattr(promote_api, "user_service", mem_user_svc)

    adapter = ChannelAdapter()
    adapter.platform_code = "taobao"
    adapter.platform_name = "淘宝"
    adapter.capabilities = {"detail": True, "promotion": True}
    adapter.requires_numeric_promoter_id = False
    adapter.check_authority.return_value = {"status": "success", "is_authorized": False, "bind": 0}
    adapter.convert_promotion_url.return_value = {
        "status": "success", "final_link": "https://s.click.taobao.com/public",
        "promotion_token": "￥PUB￥", "attribution_status": "anonymous", "need_auth": False,
    }
    adapter.resolve_and_convert_universal = MagicMock(return_value={
        "status": "success", "resolution_kind": "product",
        "final_link": "https://s.click.taobao.com/public",
        "short_url": "https://s.click.taobao.com/public",
        "promotion_token": "￥PUB￥",
        "goods_id": "101", "goods_sign": "101", "title": "测试商品", "price": 9.9, "coupon_amount": 0,
    })
    products = MagicMock()
    products.get_product_identity.return_value = None
    products.get_promotion_link_cache.return_value = None
    promo_svc = PromoteService(products, user_service=mem_user_svc)
    monkeypatch.setattr(promote_api, "promote_service", promo_svc)
    monkeypatch.setattr("services.promote_service.get_adapter", lambda _p: adapter)
    monkeypatch.setattr("services.user_service.get_adapter", lambda _p: adapter)

    app = FastAPI()
    app.include_router(user_api.router)
    app.include_router(promote_api.router)
    headers = {"Authorization": f"Bearer {create_access_token(UID)}"}
    item_code = encode_item_code("taobao", "101")

    with TestClient(app) as client:
        # 1. 未开启推手模式：/api/user/info 返回 false；未登录调切换接口报 401
        info0 = client.get("/api/user/info", headers=headers)
        assert info0.status_code == 200 and info0.json()["user"]["promoter_mode"] is False
        assert client.post("/api/user/promoter_mode", json={"enabled": True}).status_code == 401

        # 2. 买家模式下淘宝未备案用户下单与万能转链均不触发 need_auth
        conv_buyer = client.post("/api/promote/convert", headers=headers, json={"item_code": item_code, "uid": UID}).json()
        assert conv_buyer["status"] == "success" and not conv_buyer.get("need_auth")
        uni_buyer = client.post("/api/promote/universal", headers=headers, json={"text": "https://m.tb.cn/h.demo1", "platform": "taobao", "uid": UID}).json()
        assert uni_buyer["status"] == "success" and not uni_buyer.get("need_auth")

        # 3. 主动开启推手模式并持久化
        enable_res = client.post("/api/user/promoter_mode", headers=headers, json={"enabled": True})
        assert enable_res.status_code == 200 and enable_res.json()["promoter_mode"] is True
        assert client.get("/api/user/info", headers=headers).json()["user"]["promoter_mode"] is True

        # 4. 推手模式下未备案淘宝请求触发 need_auth=True 引导备案
        conv_promo = client.post("/api/promote/convert", headers=headers, json={"item_code": item_code, "uid": UID}).json()
        assert conv_promo["status"] == "success" and conv_promo["need_auth"] is True and conv_promo["auth_platform"] == "taobao"
        uni_promo = client.post("/api/promote/universal", headers=headers, json={"text": "https://m.tb.cn/h.demo1", "platform": "taobao", "uid": UID}).json()
        assert uni_promo["status"] == "success" and uni_promo["need_auth"] is True and uni_promo["auth_platform"] == "taobao"

        # 5. 切回关闭推手模式后，再次转链立即免备案
        disable_res = client.post("/api/user/promoter_mode", headers=headers, json={"enabled": False})
        assert disable_res.status_code == 200 and disable_res.json()["promoter_mode"] is False
        conv_back = client.post("/api/promote/convert", headers=headers, json={"item_code": item_code, "uid": UID}).json()
        assert conv_back["status"] == "success" and not conv_back.get("need_auth")

    # 6. 验证 UserRepository 新用户默认 promoter_mode=False 及原子持久化开关
    db = MagicMock()
    col = db.get_collection.return_value
    col.find_one.return_value = None
    col.update_one.return_value = SimpleNamespace(modified_count=1, matched_count=1)
    repo = UserRepository(db_instance=db)
    new_user = repo.register_or_login("13900139000", "secret123")
    assert new_user["promoter_mode"] is False
    assert repo.set_promoter_mode(new_user["uid"], True) is True
    assert col.update_one.call_args.args[1]["$set"]["promoter_mode"] is True


@pytest.mark.parametrize("disabled", [True, False])
def test_unavailable_catalog_cannot_bypass_flags_with_direct_api_calls(monkeypatch, disabled):
    adapter = MagicMock()
    adapter.active = not disabled
    adapter.platform_name = "测试平台"
    adapter.capabilities = {"recommend": False, "search": False, "detail": False}
    monkeypatch.setattr("services.product_service.get_adapter", lambda platform: adapter)
    service = ProductService(MagicMock())
    assert service.get_home_recommendations(platform="fixture")["status"] == "error"
    assert service.search_home_goods("商品", platform="fixture")["status"] == "error"
    assert service.get_goods_detail(platform="fixture", goods_id="123")["status"] == "error"
    adapter.get_recommend_goods.assert_not_called()
    adapter.search_goods.assert_not_called()
    adapter.get_goods_detail.assert_not_called()


def test_unconfigured_orders_do_not_start_sync_or_query_repository(monkeypatch):
    adapter = SimpleNamespace(capabilities={"orders": False}, platform_name="测试平台")
    monkeypatch.setattr("services.order_service.require_adapter", lambda platform: adapter)
    orders, sync, users = MagicMock(), MagicMock(), MagicMock()
    result = OrderService(orders, sync, users).sync_and_query_orders("fixture", UID)
    assert result["error_code"] == "capability_unavailable"
    sync.get_state.assert_not_called()
    orders.query_user_orders.assert_not_called()


def test_catalog_cursor_is_opaque_but_part_of_cache_scope(monkeypatch):
    adapter = SimpleNamespace(active=True, platform_name="测试平台", channels=(), capabilities=None,
                              get_recommend_goods=MagicMock(return_value={"status": "success", "data": [], "has_more": False}))
    monkeypatch.setattr("services.product_service.get_adapter", lambda platform: adapter)
    service = ProductService(MagicMock())
    service.get_home_recommendations(platform="fixture", cursor={"page": 2})
    service.get_home_recommendations(platform="fixture", cursor={"page": 2})
    service.get_home_recommendations(platform="fixture", cursor={"page": 3})
    assert adapter.get_recommend_goods.call_count == 2
    assert adapter.get_recommend_goods.call_args.kwargs["cursor"] == {"page": 3}


@pytest.mark.parametrize("price", [{}, {"final_promotion_price": "NaN"}, {"final_promotion_price": "bad"},
                                   {"final_promotion_price": -1}, {"final_promotion_price": True}])
def test_unknown_or_invalid_official_prices_do_not_become_zero_yuan_products(price):
    assert clean_tb_goods_item({"item_id": "opaque", "item_basic_info": {"title": "商品"},
                                "price_promotion_info": price}) is None


def test_explicit_zero_and_opaque_input_proof_are_preserved_without_fake_raw_id():
    item = clean_tb_goods_item({"item_id": "opaque", "input_item_iid": "original-A",
                               "item_basic_info": {"title": "商品"},
                               "price_promotion_info": {"final_promotion_price": "0"}})
    assert item["price"] == 0
    assert item["goods_id"] == "" and item["goods_sign"] == "opaque"
    assert item["input_item_iid"] == "original-A"
    assert clean_tb_goods_item({"item_id": "opaque", "item_basic_info": ["invalid"]}) is None


def test_top_business_errors_cannot_echo_credentials():
    http = MagicMock()
    http.post.return_value.status_code = 200
    http.post.return_value.json.return_value = {"error_response": {
        "code": 15, "msg": "bad session secret-session / secret-app-key / secret-value",
    }}
    response = call_tb_api("secret-app-key", "secret-value", "test.read", session_key="secret-session", http_session=http)
    for secret in ("secret-session", "secret-app-key", "secret-value"):
        assert secret not in json.dumps(response)
    assert response["status"] == "error"
    http.post.return_value.json.return_value = {"error_response": []}
    assert call_tb_api("key", "secret", "test.read", http_session=http)["error_code"] == "PROTOCOL_ERROR"


def test_html_revalidates_and_versioned_assets_resolve_without_external_calls():
    from main import app
    client = TestClient(app)
    for path in ("/", "/detail"):
        response = client.get(path)
        assert response.headers["cache-control"] == "no-cache"
        assert "session.js?v=" in response.text
    assert client.get("/static/js/session.js?v=offline-check").status_code == 200


def test_catalog_query_uid_is_not_a_personal_identity(monkeypatch):
    import api.home as home_api
    from main import app
    products = SimpleNamespace(get_home_recommendations=MagicMock(return_value={"status": "success", "data": []}))
    monkeypatch.setattr(home_api, "product_service", products)
    response = TestClient(app).get(f"/api/home/recommend?uid={UID}&cursor=%7B%7D")
    assert response.status_code == 200
    assert products.get_home_recommendations.call_args.kwargs["uid"] is None
    assert products.get_home_recommendations.call_args.kwargs["cursor"] == "{}"
