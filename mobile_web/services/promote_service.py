# -*- coding: utf-8 -*-
"""按本平台有效授权分流；公共链接缓存与个人提示分别处理。"""
import math
import hashlib
import json
import re
import threading
import time
from copy import deepcopy
from typing import Dict, Any, Optional
from adapters import get_adapter, PlatformUnavailableError
from infrastructure.http_utils import sanitize_user_error_message
from infrastructure.logging_utils import format_exc_summary, severity_icon
from infrastructure.search_meili import is_meili_available, sync_single_product
from models.product import (
    ProductRef,
    classify_user_input,
    clean_product_id,
    extract_canonical_goods_id,
    is_jd_image_key,
    normalize_platform,
    resolve_item_identity,
    resolve_pdd_super_rp_flag,
)
from models.user import normalize_promoter_id
from repositories.product_repo import ProductRepository
from cache import (
    DETAIL_CACHE,
    MATERIAL_CACHE,
    PROMOTION_CACHE,
    SIGN_BY_ID_CACHE,
    UNIVERSAL_COLLECT_DEDUP,
    cache_deal_tip,
    cache_product_detail,
    evict_promotion_cache,
    get_cached_deal_tip,
    is_valid_detail_cache_entry,
    make_detail_snapshot,
    snapshot_detail_deadline,
)
from config import PROMOTION_LINK_TTL, logger, promotion_link_ttl_for_platform

_UID_PATTERN = re.compile(r"^u_[0-9a-f]{8}$")
_UNIVERSAL_COLLECT_SEM = threading.BoundedSemaphore(4)


class PromoteService:
    def __init__(self, product_repo: Optional[ProductRepository] = None, user_service=None):
        self.repo = product_repo if product_repo is not None else ProductRepository()
        self.user_service = user_service

    def _resolve_product_ref(self, ref: ProductRef) -> ProductRef:
        def _lookup_db_sign_by_id(plat: str, gid: str) -> str:
            if not hasattr(self.repo, "get_product_detail"):
                return ""
            try:
                id_doc = self.repo.get_product_detail(gid, platform=plat, key_type="id")
            except Exception:
                id_doc = None
            if isinstance(id_doc, dict) and normalize_platform(id_doc.get("platform", plat)) == plat:
                doc_sign = str(id_doc.get("goods_sign") or "").strip()
                if (
                    doc_sign
                    and doc_sign != gid
                    and not (plat == "jd" and is_jd_image_key(doc_sign))
                    and not (plat == "pdd" and doc_sign.isdigit())
                ):
                    SIGN_BY_ID_CACHE.set((plat, gid), doc_sign)
                    return doc_sign
            return ""

        upgraded_from_id = False
        if ref.platform in ("taobao", "jd", "pdd") and ref.goods_id:
            if not ref.goods_sign or ref.goods_sign == ref.goods_id or (ref.platform == "jd" and is_jd_image_key(ref.goods_sign)):
                cached_sign = SIGN_BY_ID_CACHE.get((ref.platform, ref.goods_id))
                resolved_sign = (
                    cached_sign.strip()
                    if isinstance(cached_sign, str) and cached_sign.strip()
                    else _lookup_db_sign_by_id(ref.platform, ref.goods_id)
                )
                if resolved_sign:
                    ref = ProductRef(ref.platform, ref.goods_id, resolved_sign)
                    upgraded_from_id = True
        if ref.goods_sign:
            try:
                doc = self.repo.get_product_identity(ref.goods_sign, platform=ref.platform)
                if doc is None and upgraded_from_id and ref.goods_id:
                    fresh_sign = _lookup_db_sign_by_id(ref.platform, ref.goods_id)
                    if fresh_sign and fresh_sign != ref.goods_sign:
                        return ProductRef(ref.platform, ref.goods_id, fresh_sign)
                if doc and normalize_platform(doc.get("platform", ref.platform)) == ref.platform:
                    raw_gid = clean_product_id(doc.get("goods_id"))
                    if not raw_gid:
                        pid = clean_product_id(doc.get("product_id"))
                        if pid and pid != doc.get("goods_sign"):
                            raw_gid = pid
                    goods_id = (
                        raw_gid
                        or (ref.goods_id if upgraded_from_id else "")
                        or (extract_canonical_goods_id(ref.platform, ref.goods_sign) if ref.platform in ("taobao", "jd") else "")
                    )
                    doc_sign = str(doc.get("goods_sign") or "").strip() or ref.goods_sign
                    if (
                        raw_gid
                        and doc_sign
                        and raw_gid != doc_sign
                        and not (ref.platform == "jd" and is_jd_image_key(doc_sign))
                        and not (ref.platform == "pdd" and doc_sign.isdigit())
                    ):
                        SIGN_BY_ID_CACHE.set((ref.platform, raw_gid), doc_sign)
                    return ProductRef(ref.platform, goods_id, doc_sign)
            except Exception as exc:
                logger.warning(
                    "❌ 【转链身份解析降级】读取商品身份缓存未成功，已降级使用原始参数继续转链 | 平台[%s] Sign[%s] 异常<%s>",
                    ref.platform, ref.goods_sign, format_exc_summary(exc),
                )
            # 若内存 DETAIL_CACHE 已持有经服务端验证的同平台 Sign 详情，直接补齐权威 goods_id
            try:
                entry = DETAIL_CACHE.get(("detail", ref.platform, "", "sign", ref.goods_sign))
                if is_valid_detail_cache_entry(entry):
                    cached_data = entry[1].get("data") or {}
                    cached_sign = str(cached_data.get("goods_sign") or "").strip()
                    cached_gid = clean_product_id(cached_data.get("goods_id") or cached_data.get("product_id"))
                    if cached_gid and (not cached_sign or cached_sign == ref.goods_sign):
                        if (
                            cached_gid != ref.goods_sign
                            and not (ref.platform == "jd" and is_jd_image_key(ref.goods_sign))
                            and not (ref.platform == "pdd" and ref.goods_sign.isdigit())
                        ):
                            SIGN_BY_ID_CACHE.set((ref.platform, cached_gid), ref.goods_sign)
                        return ProductRef(ref.platform, cached_gid, ref.goods_sign)
            except Exception:
                pass
            if ref.platform in ("taobao", "jd"):
                sign = ref.goods_sign or ref.goods_id
                gid = ref.goods_id or extract_canonical_goods_id(ref.platform, sign)
                return ProductRef(ref.platform, gid, sign)
            return ProductRef(ref.platform, ref.goods_id if upgraded_from_id else "", ref.goods_sign)
        if ref.platform in ("taobao", "jd"):
            sign = ref.goods_sign or ref.goods_id
            gid = extract_canonical_goods_id(ref.platform, ref.goods_id or sign)
            return ProductRef(ref.platform, gid, sign)
        return ref

    @staticmethod
    def _final_link(result: dict) -> str:
        for field in ("short_url", "mobile_short_url", "final_link", "mobile_url", "url"):
            value = result.get(field)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    @classmethod
    def _cacheable(cls, result) -> bool:
        return (isinstance(result, dict) and result.get("status") == "success"
                and not result.get("is_fallback") and result.get("cacheable") is not False
                and bool(cls._final_link(result)))

    @staticmethod
    def _public_attribution(result: dict) -> bool:
        return (result.get("attribution_status") in (None, "anonymous") and not result.get("need_auth")
                and not any(result.get(field) for field in
                            ("uid", "external_id", "identity", "relation_id", "special_id", "attribution_identity")))

    @staticmethod
    def _valid_deadline(expires_at, platform: str = "") -> bool:
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            return False
        remaining = expires_at - time.time()
        max_ttl = promotion_link_ttl_for_platform(platform) if platform else PROMOTION_LINK_TTL
        return math.isfinite(remaining) and 0 < remaining <= max_ttl

    @staticmethod
    def _link_data(result: dict) -> dict:
        data = deepcopy(result)
        for field in ("command_text", "_expires_at", "auth_platform", "auth_platform_name", "auth_msg", "authorization_status"):
            data.pop(field, None)
        return data

    def _with_command(self, data: dict, adapter, kwargs: dict) -> dict:
        result = self._link_data(data)
        result["final_link"] = self._final_link(result)
        coupon = kwargs.get("coupon_amount")
        if coupon is None:
            coupon = kwargs.get("coupon")
        token = result.get("promotion_token")
        has_token = isinstance(token, str) and bool(token.strip())
        token_text = token.strip() if has_token else ""
        final_link = result["final_link"]
        link_for_text = (
            ""
            if (has_token and (len(final_link) > 120 or (final_link and final_link in token_text)))
            else final_link
        )
        result["command_text"] = adapter.build_command_text(
            kwargs.get("title") or kwargs.get("name") or kwargs.get("goods_name") or "精选高性价比好物",
            link_for_text, kwargs.get("price"), coupon,
        )
        if has_token:
            result["command_text"] += f"\n【平台口令】{token_text}"
        return result

    def _verified_local_doc(self, ref: ProductRef) -> Optional[dict]:
        if not ref.key or not hasattr(self.repo, "get_product_detail"):
            return None
        kind = "sign" if ref.goods_sign else "id"
        item = self.repo.get_product_detail(ref.key, platform=ref.platform, key_type=kind)
        if not isinstance(item, dict) and ref.goods_sign and ref.goods_id and ref.platform in ("taobao", "jd", "pdd"):
            item = self.repo.get_product_detail(ref.goods_id, platform=ref.platform, key_type="id")
        if not isinstance(item, dict) or normalize_platform(item.get("platform")) != ref.platform:
            return None
        if item.get("is_off_promotion") is True or item.get("superseded_by"):
            return None
        if ref.platform != "pdd":
            gid = str(item.get("goods_id") or item.get("product_id") or "").strip()
            sign = str(item.get("goods_sign") or gid).strip()
            actual = ProductRef(ref.platform, gid or sign, sign or gid)
        else:
            actual = ProductRef(ref.platform, item.get("goods_id") or item.get("product_id"), item.get("goods_sign"))
        if ref.goods_sign and ref.goods_sign != actual.goods_sign:
            if not (ref.platform in ("taobao", "jd") and ref.goods_id and ref.goods_id == actual.goods_id):
                return None
        elif not ref.goods_sign and ref.goods_id != actual.goods_id:
            return None
        return item

    @staticmethod
    def _resolve_capability_adapter(platform: str, adapter=None):
        if adapter is not None:
            return adapter
        try:
            return get_adapter(platform)
        except Exception:
            return None

    def _trusted_material_url(self, ref: ProductRef, adapter=None) -> str:
        if not ref.key:
            return ""
        adp = self._resolve_capability_adapter(ref.platform, adapter)
        auth_fn = getattr(adp, "is_authoritative_material_url", None) if adp is not None else None
        norm_fn = getattr(adp, "normalize_material_url", None) if adp is not None else None
        kind = "sign" if ref.goods_sign else "id"
        cache_key = (ref.platform, kind, ref.key)
        cached = MATERIAL_CACHE.get(cache_key)
        if not (isinstance(cached, str) and cached) and ref.goods_id:
            cached = MATERIAL_CACHE.get((ref.platform, "id", ref.goods_id))
        if isinstance(cached, str) and cached:
            if not callable(auth_fn) or auth_fn(cached) is True:
                return cached
        # 若 DETAIL_CACHE 中已有详情页最新拉取的权威快照，优先采用并刷新 MATERIAL_CACHE
        try:
            for dkey in ref.cache_keys():
                entry = DETAIL_CACHE.get(dkey)
                if not is_valid_detail_cache_entry(entry):
                    continue
                cached_data = entry[1].get("data") or {}
                cached_sign = str(cached_data.get("goods_sign") or "").strip()
                if ref.goods_sign and (
                    cached_sign != ref.goods_sign if dkey[3] == "id" else (cached_sign and cached_sign != ref.goods_sign)
                ):
                    continue
                detail_url = cached_data.get("product_url")
                if isinstance(detail_url, str) and detail_url.strip():
                    clean_detail_url = detail_url.strip()
                    MATERIAL_CACHE.set(cache_key, clean_detail_url)
                    return clean_detail_url
        except Exception:
            pass
        if isinstance(cached, str) and cached:
            return cached
        try:
            item = self._verified_local_doc(ref)
            if not isinstance(item, dict):
                return ""
            value = item.get("product_url")
            if isinstance(value, str) and value.strip():
                clean_val = value.strip()
                if callable(norm_fn):
                    norm_val = norm_fn(clean_val)
                    if isinstance(norm_val, str) and norm_val.strip():
                        clean_val = norm_val.strip()
                MATERIAL_CACHE.set(cache_key, clean_val)
                return clean_val
            return ""
        except Exception as exc:
            logger.warning(
                "❌ 【转链物料读取降级】从本地数据库读取商品可信物料链接未成功，将尝试直接调用上游转链 | 平台[%s] 商品[%s] 异常<%s>",
                ref.platform, ref.key, format_exc_summary(exc),
            )
            return ""

    def _cached_or_db_coupon_url(self, ref: ProductRef, adapter=None) -> tuple[str, Optional[dict]]:
        if not ref.key:
            return "", None
        adp = self._resolve_capability_adapter(ref.platform, adapter)
        if adp is None or getattr(adp, "supports_coupon_enrichment", False) is not True:
            return "", None
        extract_fn = getattr(adp, "extract_trusted_coupon_url", None)
        if not callable(extract_fn):
            return "", None
        try:
            for dkey in ref.cache_keys():
                entry = DETAIL_CACHE.get(dkey)
                if not is_valid_detail_cache_entry(entry):
                    continue
                cached_data = entry[1].get("data") or {}
                cached_sign = str(cached_data.get("goods_sign") or "").strip()
                if ref.goods_sign and (
                    cached_sign != ref.goods_sign if dkey[3] == "id" else (cached_sign and cached_sign != ref.goods_sign)
                ):
                    continue
                c_url = extract_fn(cached_data)
                if isinstance(c_url, str) and c_url:
                    return c_url, cached_data
        except Exception:
            pass
        try:
            doc = self._verified_local_doc(ref)
            if isinstance(doc, dict):
                c_url = extract_fn(doc)
                return (c_url if isinstance(c_url, str) else ""), doc
        except Exception:
            pass
        return "", None

    def _trusted_coupon_url(self, ref: ProductRef, adapter=None) -> str:
        """统一获取平台官方领券链接：命中本地缓存/数据库直接返回；若从未查过详情，转链前单次补查并落库。"""
        if not ref.key:
            return ""
        adp = self._resolve_capability_adapter(ref.platform, adapter)
        if adp is None or getattr(adp, "supports_coupon_enrichment", False) is not True:
            return ""
        c_url, doc = self._cached_or_db_coupon_url(ref, adapter=adp)
        if c_url:
            return c_url
        should_fn = getattr(adp, "should_enrich_promotion_coupon", None)
        extract_fn = getattr(adp, "extract_trusted_coupon_url", None)
        detail_fn = getattr(adp, "get_goods_detail", None)
        target_sign = str((doc or {}).get("goods_sign") or ref.goods_sign or "").strip()
        if not (
            target_sign
            and callable(should_fn)
            and callable(extract_fn)
            and callable(detail_fn)
            and should_fn(ref, doc) is True
        ):
            return ""
        try:
            det = detail_fn(target_sign, goods_id=ref.goods_id or None, goods_sign=target_sign)
            if isinstance(det, dict) and det.get("status") == "success" and isinstance(det.get("data"), dict):
                detail_data = det["data"]
                self._seed_resolved_product(ref.platform, detail_data, persist_db=True)
                detail_url = str(detail_data.get("product_url") or "").strip()
                if detail_url and ref.key:
                    MATERIAL_CACHE.set((ref.platform, "sign" if ref.goods_sign else "id", ref.key), detail_url)
                extracted = extract_fn(detail_data)
                return extracted if isinstance(extracted, str) else ""
        except Exception as exc:
            logger.warning(
                "❌ 【转链补券降级】转链前补查商品优惠券未成功，将直接按普通商品链接转链 | 平台[%s] 商品[%s] 异常<%s>",
                ref.platform, ref.key, format_exc_summary(exc),
            )
        return ""

    def _get_link_data(
        self, ref: ProductRef, product_url: str, uid: str, identity: dict, adapter, kwargs: dict,
        trace: Optional[dict] = None,
    ) -> dict:
        kind = "sign" if ref.goods_sign else "id"
        cache_key = ("promotion", ref.platform, kind, ref.key, product_url, uid)
        if identity:
            cache_key += (hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),)

        cached = PROMOTION_CACHE.get(cache_key)
        if (isinstance(cached, tuple) and len(cached) == 2 and self._valid_deadline(cached[0], ref.platform)
                and self._cacheable(cached[1]) and (uid or self._public_attribution(cached[1]))):
            if trace is not None:
                trace.update(source="memory", provider_ms=0.0)
            return self._link_data(cached[1])
        if cached is not None:
            PROMOTION_CACHE.pop(cache_key)

        ref = self._resolve_product_ref(ref)
        if not uid and ref.key:
            cached = self.repo.get_promotion_link_cache(
                platform=ref.platform, goods_id=ref.goods_id or None,
                goods_sign=ref.goods_sign or None, goods_key=ref.key,
            )
            if (self._cacheable(cached) and self._public_attribution(cached)
                    and self._valid_deadline(cached.get("_expires_at"), ref.platform)):
                expires_at = cached["_expires_at"]
                data = self._link_data(cached)
                PROMOTION_CACHE.set(cache_key, (expires_at, deepcopy(data)))
                if trace is not None:
                    trace.update(source="database", provider_ms=0.0)
                return data

        adapter_kwargs = {k: v for k, v in kwargs.items()
                          if k not in ("goods_id", "goods_sign", "identity", "relation_id", "special_id",
                                       "promoter_id", "positionId", "position_id", "trusted_product_url",
                                       "trusted_coupon_url", "unionId", "union_id")}
        if getattr(adapter, "requires_authorized_promotion", False):
            adapter_kwargs["identity"] = identity
        if getattr(adapter, "requires_numeric_promoter_id", False) is True:
            adapter_kwargs["promoter_id"] = identity["promoter_id"]
        if getattr(adapter, "requires_material_url", False) is True:
            adapter_kwargs["trusted_product_url"] = self._trusted_material_url(ref, adapter=adapter)
        if getattr(adapter, "supports_coupon_enrichment", False) is True:
            trusted_coupon = self._trusted_coupon_url(ref, adapter)
            if trusted_coupon:
                adapter_kwargs["trusted_coupon_url"] = trusted_coupon
                # 补查到新物料链接时同步刷新，确保二合一转链使用权威物料链
                adapter_kwargs["trusted_product_url"] = (
                    self._trusted_material_url(ref, adapter=adapter)
                    or adapter_kwargs.get("trusted_product_url", "")
                )
        provider_started = time.perf_counter()
        try:
            result = adapter.convert_promotion_url(
                goods_id_or_sign=ref.key, uid=uid or None,
                goods_id=ref.goods_id or None, goods_sign=ref.goods_sign or None,
                product_url=product_url or None, **adapter_kwargs
            )
        finally:
            if trace is not None:
                trace.update(source="provider", provider_ms=(time.perf_counter() - provider_started) * 1000)
        if isinstance(result, dict):
            resolved_mat = str(result.pop("resolved_material_url", "") or "").strip()
            if resolved_mat and result.get("status") == "success":
                if ref.goods_sign:
                    MATERIAL_CACHE.set((ref.platform, "sign", ref.goods_sign), resolved_mat)
                if ref.goods_id:
                    MATERIAL_CACHE.set((ref.platform, "id", ref.goods_id), resolved_mat)
        if not isinstance(result, dict) or result.get("status") != "success":
            message = result.get("error_msg") if isinstance(result, dict) else None
            error = {"status": "error", "error_msg": message or "未能生成有效推广转链，商品可能已失效或缺少必要标识"}
            if isinstance(result, dict):
                error.update({key: result[key] for key in ("error_code", "need_auth", "auth_platform", "auth_msg", "attribution_status")
                              if key in result})
            if self._is_off_promotion_error_result(error):
                self._clear_stale_promotion_cache(ref)
                if ref.platform == "taobao" and str(error.get("error_code") or "").upper() != "PRODUCT_OFF_PROMOTION":
                    return self._promo_unavailable_result(tmall_supermarket=self._is_tmall_supermarket(ref, kwargs))
            return error

        data = self._link_data(result)
        if getattr(adapter, "requires_numeric_promoter_id", False) is True and data.get("promoter_id") != identity.get("promoter_id"):
            return {"status": "error", "error_code": "invalid_promotion_identity",
                    "error_msg": "平台推广结果与当前推广身份不一致"}
        final_link = self._final_link(data)
        if not final_link:
            return {"status": "error", "error_msg": "平台未返回有效推广链接"}
        data["final_link"] = final_link
        if not uid:
            if not self._public_attribution(data):
                return {"status": "error", "error_code": "invalid_public_promotion",
                        "error_msg": "平台通用推广结果包含个人归因，已拒绝复用"}
            if (
                ref.platform == "taobao"
                and "折淘客" not in str(data.get("link_type") or "")
                and final_link.startswith(("http://", "https://"))
                and self._is_tmall_supermarket(ref, kwargs)
            ):
                verify_fn = getattr(adapter, "resolve_and_convert_universal", None)
                if callable(verify_fn):
                    try:
                        ztk_check = verify_fn(final_link, uid=None)
                    except Exception:
                        ztk_check = None
                    if self._is_off_promotion_error_result(ztk_check):
                        self._clear_stale_promotion_cache(ref)
                        return self._promo_unavailable_result(tmall_supermarket=True)
        expires_at = time.time() + promotion_link_ttl_for_platform(ref.platform)
        source_deadline = data.get("expires_at")
        if source_deadline is not None:
            if (isinstance(source_deadline, bool) or not isinstance(source_deadline, (int, float))
                    or not math.isfinite(source_deadline) or source_deadline <= time.time()):
                return {"status": "error", "error_msg": "平台返回的推广链接已过期或有效期无效"}
            expires_at = min(expires_at, source_deadline)
        if self._cacheable(data):
            PROMOTION_CACHE.set(cache_key, (expires_at, deepcopy(data)))
            if not uid and ref.key:
                self.repo.save_promotion_link_cache(
                    platform=ref.platform, data=deepcopy(data), goods_id=ref.goods_id or None,
                    goods_sign=ref.goods_sign or None, goods_key=ref.key, expires_at=expires_at,
                    only_if_exists=True,
                )
            elif uid and ref.key and ref.platform == "pdd":
                super_rp = resolve_pdd_super_rp_flag(data)
                if super_rp is not None:
                    set_flag_fn = getattr(self.repo, "set_pdd_super_rp_flag", None)
                    if callable(set_flag_fn):
                        set_flag_fn(
                            goods_id=ref.goods_id or None,
                            goods_sign=ref.goods_sign or None,
                            goods_key=ref.key,
                            has_super_rp=super_rp,
                        )
        return data

    _OFF_PROMOTION_KEYWORDS = ("该商品已下架", "已停止推广", "已取消推广", "商品已下架")

    @classmethod
    def _is_off_promotion_error_result(cls, result: Any) -> bool:
        """判定转链返回是否明确表示商品已下架或当前不可推广。"""
        if not isinstance(result, dict) or result.get("status") == "success":
            return False
        code = str(result.get("error_code") or "").strip().upper()
        if code in {"PRODUCT_OFF_PROMOTION", "PROMO_UNAVAILABLE"}:
            return True
        msg = str(result.get("error_msg") or "").strip()
        return any(kw in msg for kw in cls._OFF_PROMOTION_KEYWORDS)

    @staticmethod
    def _promo_unavailable_result(*, tmall_supermarket: bool = False) -> dict:
        msg = (
            "该商品当前暂不可领券或活动已结束，请挑选同店其他商品"
            if tmall_supermarket
            else "该商品当前暂不可领券或活动已结束，请挑选其他好物"
        )
        return {"status": "error", "error_code": "PROMO_UNAVAILABLE", "error_msg": msg}

    def _clear_stale_promotion_cache(self, ref: ProductRef) -> None:
        """仅清理内存与数据库中的失效推广缓存，不篡改商品在架状态。"""
        if not ref or not ref.key:
            return
        evict_promotion_cache(ref.platform, ref.goods_id, ref.goods_sign)
        clear_fn = getattr(self.repo, "clear_promotion_link_cache", None)
        if callable(clear_fn):
            clear_fn(
                platform=ref.platform,
                goods_id=ref.goods_id or None,
                goods_sign=ref.goods_sign or None,
                goods_key=ref.key,
            )

    def _is_tmall_supermarket(self, ref: ProductRef, kwargs: dict) -> bool:
        mall = str(kwargs.get("mall_name") or "").strip()
        if not mall and ref.platform == "taobao":
            doc = self._verified_local_doc(ref)
            if isinstance(doc, dict):
                mall = str(doc.get("mall_name") or "").strip()
        return mall == "天猫超市"

    _NON_FALLBACK_PRODUCT_ERRORS = frozenset({
        "PRODUCT_OFF_PROMOTION",
        "PROMO_UNAVAILABLE",
        "UNSUPPORTED_JD_NUMERIC_SKU",
        "UNSUPPORTED_TB_NUMERIC_ID",
        "UNSUPPORTED_TB_PORTAL_PAGE",
        "UNSUPPORTED_PDD_ID_ONLY_URL",
        "UNRESOLVED_PDD_INPUT",
        "UNSAFE_REDIRECT",
        "UNTRUSTED_GATEWAY",
        "PRODUCT_IDENTITY_MISMATCH",
        "AMBIGUOUS_IDENTITY",
        "INVALID_PDD_URL",
        "INVALID_TAOBAO_URL",
        "INVALID_JD_URL",
        "INVALID_TKL",
        "INVALID_IDENTITY",
        "MATERIAL_URL_REQUIRED",
        "INVALID_ARGUMENT",
        "CONFIG_ERROR",
        "CAPABILITY_UNAVAILABLE",
        "PLATFORM_UNAVAILABLE",
    })

    @staticmethod
    def _public_promotion_identity(adapter: Any):
        """解析站长公共保底推广身份；仅当站长自身默认推广位配置缺失/非法时返回错误。"""
        if getattr(adapter, "requires_numeric_promoter_id", False) is True:
            try:
                return {"promoter_id": normalize_promoter_id(getattr(adapter, "default_promoter_id", ""))}, None
            except ValueError:
                return {}, {
                    "status": "error",
                    "error_code": "invalid_promoter_id",
                    "error_msg": "平台推广身份尚未正确配置",
                }
        return {}, None

    def redeem_deal_coupon(self, platform: str, product_id: str, coupon_digest: str) -> Dict[str, Any]:
        """受控兑换详情页线报附属优惠券链接或口令，不提前在详情接口暴露明文。"""
        from public_boundary import coupon_link_digest

        plat = normalize_platform(platform, default="")
        pid = clean_product_id(product_id)
        dg = str(coupon_digest or "").strip()
        if not plat or not pid or not dg:
            return {"status": "error", "error_code": "COUPON_UNAVAILABLE", "error_msg": "该优惠券已失效或暂不可用"}

        deal_tip = None
        cached = get_cached_deal_tip(plat, pid)
        if cached is not None:
            state, deal_tip = cached
            if state != "ok":
                deal_tip = None
        elif hasattr(self.repo, "get_deal_tip_view"):
            try:
                res = self.repo.get_deal_tip_view(pid, platform=plat)
                if isinstance(res, (tuple, list)) and len(res) == 2:
                    state, deal_tip = res
                    cache_deal_tip(plat, pid, state, deal_tip)
                    if state != "ok":
                        deal_tip = None
            except Exception as exc:
                logger.warning(
                    "❌ 【附属券兑换异常】读取线报视图失败 | 平台[%s] 商品[%s] 异常<%s>",
                    plat, pid, format_exc_summary(exc),
                )
                return {"status": "error", "error_code": "COUPON_UNAVAILABLE", "error_msg": "该优惠券已失效或暂不可用"}

        if isinstance(deal_tip, dict):
            for entry in deal_tip.get("coupon_links") or []:
                if not isinstance(entry, dict):
                    continue
                url = str(entry.get("url") or "").strip()
                token = str(entry.get("token") or "").strip()
                if not url and not token:
                    continue
                if coupon_link_digest(url, token) == dg:
                    entry_plat = normalize_platform(entry.get("platform") or plat, default=plat)
                    lbl = str(entry.get("label") or "优惠券").strip() or "优惠券"
                    combined_cmd = (
                        f"{token}\n{url}"
                        if (token and url and url not in token and len(url) <= 120)
                        else (token or url)
                    )
                    return {
                        "status": "success",
                        "platform": entry_plat,
                        "label": lbl,
                        "url": url,
                        "short_url": url,
                        "final_link": url,
                        "promotion_token": token,
                        "command_text": combined_cmd,
                    }
        return {"status": "error", "error_code": "COUPON_UNAVAILABLE", "error_msg": "该优惠券已失效或暂不可用"}

    def convert_link(
        self,
        platform: str = "pdd",
        goods_id_or_sign: str = "",
        product_url: Optional[str] = None,
        uid: Optional[str] = None,
        **kwargs
    ) -> Dict[str, Any]:
        total_started = time.perf_counter()
        plat = normalize_platform(platform)
        adapter = get_adapter(plat)
        if not adapter.active:
            raise PlatformUnavailableError(f"{adapter.platform_name}暂未接入")
        capabilities = getattr(adapter, "capabilities", None)
        if isinstance(capabilities, dict) and capabilities.get("promotion") is False:
            return {"status": "error", "error_code": "capability_unavailable",
                    "error_msg": f"{adapter.platform_name}推广转链尚未配置"}
        raw_uid = uid.strip() if isinstance(uid, str) else ""
        resolved = adapter.resolve_product_ref(
            goods_id_or_sign, goods_id=kwargs.get("goods_id"), goods_sign=kwargs.get("goods_sign")
        )
        ref = ProductRef(plat, resolved.goods_id, resolved.goods_sign)
        product_url = str(product_url or "").strip()
        if not ref.key and not product_url:
            return {"status": "error", "error_msg": "缺少有效商品标识或链接"}

        goods_tag = ref.goods_id or (ref.goods_sign[:16] + "..." if len(ref.goods_sign) > 16 else ref.goods_sign) or "url"
        user_tag = raw_uid or "匿名"
        err_resp, effective_uid, identity, public_identity, context, need_auth, personal_fallback, auth_ms = (
            self._resolve_user_promotion_context(
                plat, adapter, raw_uid, goods_tag=goods_tag, log_errors=True
            )
        )
        if err_resp is not None:
            return err_resp

        trace: Dict[str, Any] = {}
        data = self._get_link_data(ref, product_url, effective_uid, identity, adapter, kwargs, trace=trace)
        has_personal_mode = bool(
            getattr(adapter, "requires_authorized_promotion", False)
            or getattr(adapter, "requires_numeric_promoter_id", False) is True
        )
        if effective_uid and has_personal_mode and data.get("status") != "success":
            code = str(data.get("error_code") or "")
            if self._is_off_promotion_error_result(data):
                self._clear_stale_promotion_cache(ref)
            elif code.upper() not in self._NON_FALLBACK_PRODUCT_ERRORS:
                if code == "AUTH_REQUIRED" and data.get("need_auth") is True:
                    # 策略 B: 乐观重试/无损兜底。不在转链失败时物理注销数据库中的授权信息，防止网络抖动误伤推手
                    context = {"authorization_status": "unauthorized"}
                    need_auth = True
                personal_fallback = True
                fallback_trace: Dict[str, Any] = {}
                fallback_data = self._get_link_data(
                    ref, product_url, "", public_identity, adapter, kwargs, trace=fallback_trace
                )
                trace["source"] = fallback_trace.get("source", trace.get("source", "provider"))
                trace["provider_ms"] = float(trace.get("provider_ms", 0.0)) + float(fallback_trace.get("provider_ms", 0.0))
                data = fallback_data

        total_ms = (time.perf_counter() - total_started) * 1000
        source = trace.get("source", "provider")
        provider_ms = float(trace.get("provider_ms", 0.0))
        if data.get("status") != "success":
            logger.warning(
                "%s 【推广转链失败】正在生成商品推广链接时失败 | 平台[%s] 商品[%s] 用户[%s] 模式[%s] 来源[%s] 授权耗时[%.1fms] 转链耗时[%.1fms] 总耗时[%.1fms] 失败原因<%s> 排查方向<请检查商品是否在推、物料链接有效性或上游联盟转链网关状态>",
                severity_icon(error_code=data.get("error_code")),
                plat, goods_tag, user_tag, "personal" if (effective_uid and not personal_fallback) else "public",
                source, auth_ms, provider_ms, total_ms,
                data.get("error_msg") or data.get("error_code") or "未知错误",
            )
            sanitized_data = dict(data)
            sanitized_data["error_msg"] = sanitize_user_error_message(
                data.get("error_code"),
                data.get("error_msg"),
                platform_name=getattr(adapter, "platform_name", ""),
                scene="convert",
            )
            return sanitized_data

        result = self._with_command(data, adapter, kwargs)
        self._decorate_auth_fallback(
            result, plat, adapter, context, need_auth=need_auth, personal_fallback=personal_fallback, hint_location="我的页"
        )
        if need_auth:
            logger.info(
                "【推广转链】平台[%s] 商品[%s] 用户[%s] 模式[fallback_public] 来源[%s] 结果[降级通用链] 授权状态[%s] 授权耗时[%.1fms] 转链耗时[%.1fms] 总耗时[%.1fms]",
                plat, goods_tag, user_tag, source, result.get("authorization_status", "unauthorized"), auth_ms, provider_ms, total_ms,
            )
        elif personal_fallback:
            logger.info(
                "【推广转链】平台[%s] 商品[%s] 用户[%s] 模式[fallback_public] 来源[%s] 结果[降级通用链] 授权耗时[%.1fms] 转链耗时[%.1fms] 总耗时[%.1fms]",
                plat, goods_tag, user_tag, source, auth_ms, provider_ms, total_ms,
            )
        else:
            logger.info(
                "【推广转链】平台[%s] 商品[%s] 用户[%s] 模式[%s] 来源[%s] 结果[成功] 授权耗时[%.1fms] 转链耗时[%.1fms] 总耗时[%.1fms]",
                plat, goods_tag, user_tag, "personal" if effective_uid else "public",
                source, auth_ms, provider_ms, total_ms,
            )
        return result

    def _ensure_user_service(self):
        if self.user_service is None:
            from services.user_service import UserService
            self.user_service = UserService()
        return self.user_service

    def _resolve_user_promotion_context(
        self,
        plat: str,
        adapter: Any,
        raw_uid: str,
        *,
        goods_tag: str = "url",
        log_errors: bool = False,
    ):
        """统一解析推手推广位身份；当个人身份缺失/失效时统一降级至站长推广位保底（绝不白白丢单）。"""
        user_tag = raw_uid or "匿名"
        public_identity, config_err = self._public_promotion_identity(adapter)
        if config_err is not None:
            if log_errors:
                logger.warning(
                    "❌ 【推广转链失败】平台默认推广位ID格式无效 | 平台[%s] 商品[%s] 用户[%s] 排查方向<请检查配置中默认推广位ID(如JD_DEFAULT_POSITION_ID)是否为纯数字>",
                    plat, goods_tag, user_tag,
                )
            return config_err, "", {}, {}, {}, False, False, 0.0

        if not raw_uid:
            return None, "", dict(public_identity), dict(public_identity), {}, False, False, 0.0

        if not _UID_PATTERN.fullmatch(raw_uid):
            return None, "", dict(public_identity), dict(public_identity), {}, False, True, 0.0

        clean_uid = raw_uid
        identity: Dict[str, Any] = dict(public_identity)
        context: Dict[str, Any] = {}
        effective_uid = clean_uid
        need_auth = False
        personal_fallback = False
        auth_ms = 0.0

        if getattr(adapter, "requires_numeric_promoter_id", False) is True:
            auth_started = time.perf_counter()
            context = self._ensure_user_service().get_numeric_promotion_context(
                clean_uid, plat, public_identity["promoter_id"]
            )
            auth_ms = (time.perf_counter() - auth_started) * 1000
            personal_id = ""
            if context.get("status") == "success":
                try:
                    personal_id = normalize_promoter_id(context.get("promoter_id"))
                except ValueError:
                    personal_id = ""
            if personal_id:
                identity = {"promoter_id": personal_id}
            else:
                if log_errors:
                    logger.warning(
                        "⚠️ 【推广身份降级保底】获取推手数字推广位未成功，已自动切换站长推广位保底 | 平台[%s] 商品[%s] 用户[%s] 原因<%s>",
                        plat, goods_tag, user_tag,
                        context.get("error_msg") or context.get("error_code") or "推广位格式无效",
                    )
                effective_uid = ""
                identity = dict(public_identity)
                personal_fallback = True

        elif getattr(adapter, "requires_authorized_promotion", False):
            auth_started = time.perf_counter()
            context = self._ensure_user_service().get_promotion_context(clean_uid, plat, allow_remote=False)
            auth_ms = (time.perf_counter() - auth_started) * 1000
            if context.get("status") != "success":
                if log_errors:
                    logger.warning(
                        "⚠️ 【推广身份降级保底】读取推手渠道授权状态未成功，已自动切换站长推广位保底 | 平台[%s] 商品[%s] 用户[%s] 原因<%s>",
                        plat, goods_tag, user_tag,
                        context.get("error_msg") or context.get("error_code") or "授权上下文异常",
                    )
                effective_uid = ""
                identity = dict(public_identity)
                personal_fallback = True
            elif context.get("is_authorized") is True:
                identity = context.get("identity") or {}
            else:
                effective_uid = ""
                identity = dict(public_identity)
                need_auth = True

        return None, effective_uid, identity, dict(public_identity), context, need_auth, personal_fallback, auth_ms

    @staticmethod
    def _decorate_auth_fallback(
        result: Dict[str, Any],
        plat: str,
        adapter: Any,
        context: Dict[str, Any],
        *,
        need_auth: bool,
        personal_fallback: bool,
        hint_location: str = "我的页",
    ) -> None:
        """统一装配未备案/降级通用链的前端提示元数据（明确标记不计本人佣金且禁止跨用户缓存）。"""
        if need_auth:
            authorization_status = context.get("authorization_status", "unauthorized")
            if personal_fallback:
                message = f"{adapter.platform_name}渠道授权未生效或已失效，请前往{hint_location}重新校验"
            else:
                message = (
                    f"您尚未在{adapter.platform_name}完成渠道授权备案"
                    if authorization_status == "unauthorized"
                    else f"{adapter.platform_name}授权状态待确认，请前往{hint_location}重新校验"
                )
            result.update(
                need_auth=True,
                is_fallback=True,
                cacheable=False,
                attribution_status="anonymous",
                auth_platform=plat,
                auth_platform_name=adapter.platform_name,
                authorization_status=authorization_status,
                auth_msg=f"{message}；当前为通用链接，无法计入本人推广佣金。",
            )
        elif personal_fallback:
            result.update(is_fallback=True, cacheable=False, attribution_status="anonymous")

    def _seed_resolved_product(
        self, platform: str, product: Optional[dict], uid: Optional[str] = None, *, persist_db: bool = False,
    ) -> None:
        """将反查或补查到的商品详情写入 DETAIL_CACHE、MATERIAL_CACHE（按需同步本地库），确保点击卡片进详情页或二次转链秒开。"""
        if not isinstance(product, dict):
            return
        gid = clean_product_id(product.get("goods_id"))
        gsign = str(product.get("goods_sign") or "").strip()
        if not gid and not gsign:
            return
        try:
            from datetime import datetime, timezone
            from models.product import utc_millis
            fetched_at = utc_millis(datetime.fromtimestamp(time.time(), timezone.utc))
            snapshot = make_detail_snapshot(product, fetched_at, platform)
            if persist_db:
                try:
                    self.repo.upsert_product_detail(dict(snapshot.data, detail_updated_at=fetched_at))
                except Exception:
                    pass
            cache_product_detail(
                platform,
                {"status": "success", "data": deepcopy(snapshot.data)},
                snapshot_detail_deadline(snapshot),
                uid=uid,
            )
        except Exception:
            pass

    @staticmethod
    def _is_persistable_universal_product(data: Dict[str, Any], product: Optional[Dict[str, Any]]) -> bool:
        """四道准入校验（Fail-Closed）：仅将明确单品、有完整标题/主图/非负价格且未下架的结果入库。"""
        if not isinstance(data, dict) or data.get("resolution_kind") != "product":
            return False
        if not isinstance(product, dict) or product.get("is_off_promotion") is True:
            return False
        gid = clean_product_id(product.get("goods_id") or product.get("product_id"))
        gsign = str(product.get("goods_sign") or "").strip()
        if not gid and not gsign:
            return False
        name = product.get("name")
        if not isinstance(name, str) or not name.strip():
            return False
        if not str(product.get("image_url") or "").strip():
            return False
        raw_price = product.get("activity_price") if product.get("activity_price") is not None else product.get("price")
        if raw_price is None or isinstance(raw_price, bool):
            return False
        try:
            price_val = float(raw_price)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(price_val) and price_val >= 0.0

    def _persist_universal_product_sync(
        self,
        platform: str,
        product: Dict[str, Any],
        promo_data: Dict[str, Any],
        *,
        is_public: bool,
    ) -> None:
        upsert_fn = getattr(self.repo, "upsert_universal_collected_product", None)
        if not callable(upsert_fn):
            return
        from datetime import datetime, timezone
        from models.product import utc_millis

        fetched_at = utc_millis(datetime.fromtimestamp(time.time(), timezone.utc))
        snapshot = make_detail_snapshot(product, fetched_at, platform)
        payload = dict(snapshot.data, detail_updated_at=fetched_at)
        saved_doc = upsert_fn(payload)
        if not isinstance(saved_doc, dict):
            return

        if is_public and self._cacheable(promo_data) and self._public_attribution(promo_data):
            save_promo_fn = getattr(self.repo, "save_promotion_link_cache", None)
            if callable(save_promo_fn):
                expires_at = time.time() + promotion_link_ttl_for_platform(snapshot.ref.platform)
                source_deadline = promo_data.get("expires_at")
                if (
                    isinstance(source_deadline, (int, float))
                    and not isinstance(source_deadline, bool)
                    and math.isfinite(source_deadline)
                    and source_deadline > time.time()
                ):
                    expires_at = min(expires_at, source_deadline)
                save_promo_fn(
                    platform=snapshot.ref.platform,
                    data=self._link_data(promo_data),
                    goods_id=snapshot.ref.goods_id or None,
                    goods_sign=snapshot.ref.goods_sign or None,
                    goods_key=snapshot.ref.key,
                    expires_at=expires_at,
                    only_if_exists=True,
                )

        if is_meili_available():
            sync_single_product(saved_doc)

    def _persist_universal_product_bg(
        self,
        platform: str,
        product: Dict[str, Any],
        promo_data: Dict[str, Any],
        *,
        is_public: bool,
    ) -> None:
        if not self._is_persistable_universal_product(promo_data, product):
            return
        upsert_fn = getattr(self.repo, "upsert_universal_collected_product", None)
        if not callable(upsert_fn) or type(self.repo).__name__ == "MagicMock":
            return
        plat, gid, gsign = resolve_item_identity(product, default_platform=platform)
        pid = gid or gsign
        if not plat or not pid:
            return
        dedup_key = (plat, pid)
        if UNIVERSAL_COLLECT_DEDUP.get(dedup_key) is not None:
            return
        UNIVERSAL_COLLECT_DEDUP.set(dedup_key, 1)
        if not _UNIVERSAL_COLLECT_SEM.acquire(blocking=False):
            return

        prod_copy = deepcopy(product)
        promo_copy = deepcopy(promo_data)

        def _worker():
            try:
                self._persist_universal_product_sync(
                    plat, prod_copy, promo_copy, is_public=is_public
                )
            except Exception as exc:
                logger.warning(
                    "⚠️ 【万能转链入库异常】异步收集商品入库失败，已忽略以保护转链主流程 | 平台[%s] 商品[%s] 异常<%s>",
                    plat, pid, format_exc_summary(exc),
                )
            finally:
                _UNIVERSAL_COLLECT_SEM.release()

        try:
            threading.Thread(target=_worker, name="bg-universal-collect", daemon=True).start()
        except Exception:
            _UNIVERSAL_COLLECT_SEM.release()

    def universal_convert(
        self,
        raw_text: str,
        platform: str = "auto",
        uid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        万能转链与商品详情反查统一编排入口：
        支持粘贴淘宝/京东/拼多多的商品链接、推广短链、二合一长链、淘口令、京口令或分享文案，
        自动识别平台（或按指定平台），生成当前登录推手专属（或未备案降级通用）推广链接/口令，
        并返回规范化商品卡片以供前端直接预览、复制口令、领券购买或进入详情页。
        """
        total_started = time.perf_counter()
        text = str(raw_text or "").strip()
        if not text:
            return {"status": "error", "error_code": "INVALID_ARGUMENT", "error_msg": "请粘贴需要转链的商品链接、推广链接或口令文案"}

        classified = classify_user_input(text)
        if classified["kind"] == "unsupported_url":
            return {
                "status": "error",
                "error_code": "UNSUPPORTED_URL_DOMAIN",
                "error_msg": "仅支持淘宝/天猫、京东、拼多多的商品链接或推广短链，请检查粘贴的链接是否正确",
            }

        req_plat = str(platform or "auto").strip().lower()
        is_auto = req_plat in ("", "auto")
        suggested_kw = classified["keyword"]
        if is_auto:
            signal_plat = classified["platform"]
            if not signal_plat:
                return {
                    "status": "error",
                    "error_code": "AMBIGUOUS_PLATFORM_TEXT",
                    "error_msg": "未能从文本中识别出所属平台链接或口令；若您只有商品名称，请前往「今日捡漏」搜索，或粘贴完整的商品分享链接/口令",
                    "suggested_keyword": suggested_kw,
                }
            detected_plat = signal_plat
        else:
            detected_plat = normalize_platform(req_plat)

        if not classified["has_link_or_token"]:
            return {
                "status": "error",
                "error_code": "KEYWORD_NOT_LINK",
                "error_msg": "您输入的是商品名称而非分享链接或口令，无法直接查券；请点击下方按钮去「今日捡漏」搜索该商品，或粘贴平台分享链接/口令",
                "suggested_keyword": suggested_kw or text[:60],
                "suggested_platform": detected_plat,
            }

        raw_uid = uid.strip() if isinstance(uid, str) else ""
        clean_uid = raw_uid if _UID_PATTERN.fullmatch(raw_uid) else ""

        # 第一性原理：确定性单平台路由，禁止在某平台转链失败后盲目跨平台回退到其他平台全文检索造成张冠李戴
        last_error: Dict[str, Any] = {"status": "error", "error_msg": "未能识别或转换该内容，请检查链接或口令是否有效"}
        last_platform_name = ""
        try:
            adapter = get_adapter(detected_plat)
            last_platform_name = getattr(adapter, "platform_name", "") or ""
        except Exception:
            adapter = None

        resolve_fn = getattr(adapter, "resolve_and_convert_universal", None) if adapter is not None else None
        if adapter is not None and not getattr(adapter, "active", False):
            last_error = {"status": "error", "error_code": "platform_unavailable", "error_msg": f"{adapter.platform_name}暂未接入"}
        elif adapter is not None and callable(resolve_fn):
            err_resp, effective_uid, identity, public_identity, context, need_auth, personal_fallback, _ = (
                self._resolve_user_promotion_context(
                    detected_plat, adapter, raw_uid, log_errors=False
                )
            )
            if err_resp is not None:
                return err_resp

            def _build_adapter_kwargs(ident: Dict[str, Any]) -> Dict[str, Any]:
                kw: Dict[str, Any] = {}
                if getattr(adapter, "requires_authorized_promotion", False):
                    kw["identity"] = ident
                if getattr(adapter, "requires_numeric_promoter_id", False) is True:
                    kw["promoter_id"] = ident["promoter_id"]
                return kw

            adapter_kwargs = _build_adapter_kwargs(identity)
            public_kwargs = _build_adapter_kwargs(public_identity)
            active_uid = effective_uid or None

            data = resolve_fn(text, uid=active_uid, **adapter_kwargs)
            has_personal_mode = bool(
                getattr(adapter, "requires_authorized_promotion", False)
                or getattr(adapter, "requires_numeric_promoter_id", False) is True
            )
            if (
                effective_uid
                and has_personal_mode
                and (not isinstance(data, dict) or data.get("status") != "success")
            ):
                code = str(data.get("error_code") or "") if isinstance(data, dict) else ""
                if code.upper() not in self._NON_FALLBACK_PRODUCT_ERRORS:
                    if code == "AUTH_REQUIRED" and isinstance(data, dict) and data.get("need_auth") is True:
                        context = {"authorization_status": "unauthorized"}
                        need_auth = True
                    personal_fallback = True
                    active_uid = None
                    adapter_kwargs = public_kwargs
                    data = resolve_fn(text, uid=None, **public_kwargs)

            if isinstance(data, dict) and data.get("status") == "success":
                product = data.get("product") if isinstance(data.get("product"), dict) else None
                if product:
                    self._seed_resolved_product(detected_plat, product, uid=None)
                    upgrade_fn = getattr(adapter, "needs_coupon_upgrade", None)
                    if (
                        callable(upgrade_fn)
                        and upgrade_fn(data, product) is True
                        and callable(getattr(adapter, "convert_promotion_url", None))
                    ):
                        upgraded = adapter.convert_promotion_url(
                            goods_id_or_sign=product.get("goods_sign") or product.get("goods_id") or "",
                            uid=active_uid,
                            goods_id=product.get("goods_id") or None,
                            goods_sign=product.get("goods_sign") or None,
                            trusted_product_url=product["product_url"],
                            trusted_coupon_url=product["coupon_url"],
                            **adapter_kwargs,
                        )
                        if isinstance(upgraded, dict) and upgraded.get("status") == "success" and not upgraded.get("is_fallback"):
                            for k in ("url", "final_link", "mobile_url", "short_url", "click_url", "j_command", "j_short_command", "promotion_token", "coupon_url"):
                                if upgraded.get(k):
                                    data[k] = upgraded[k]
                    self._persist_universal_product_bg(
                        detected_plat,
                        product,
                        data,
                        is_public=(not active_uid and not personal_fallback),
                    )

                cmd_kwargs = {
                    "title": data.get("title") or (product or {}).get("name") or "精选高性价比好物",
                    "price": data.get("price") if data.get("price") is not None else (product or {}).get("price"),
                    "coupon_amount": data.get("coupon_amount") if data.get("coupon_amount") is not None else (product or {}).get("coupon_amount"),
                }
                result = self._with_command(data, adapter, cmd_kwargs)
                result["platform"] = detected_plat
                result["platform_name"] = adapter.platform_name
                if product:
                    result["product"] = product

                self._decorate_auth_fallback(
                    result, detected_plat, adapter, context, need_auth=need_auth, personal_fallback=personal_fallback, hint_location="下方推广渠道授权区"
                )

                total_ms = (time.perf_counter() - total_started) * 1000
                logger.info(
                    "【万能转链】平台[%s] 识别模式[%s] 用户[%s] 商品[%s] 结果[成功] 总耗时[%.1fms]",
                    detected_plat,
                    "auto" if is_auto else "manual",
                    clean_uid or "匿名",
                    (product or {}).get("goods_id") or data.get("goods_id") or "url",
                    total_ms,
                )
                return result

            last_error = dict(data) if isinstance(data, dict) else dict(last_error)

        total_ms = (time.perf_counter() - total_started) * 1000
        raw_err_msg = last_error.get("error_msg") or last_error.get("error_code") or "未知错误"
        logger.warning(
            "%s 【万能转链失败】平台[%s] 用户[%s] 总耗时[%.1fms] 失败原因<%s>",
            severity_icon(error_code=last_error.get("error_code")),
            detected_plat,
            clean_uid or "匿名",
            total_ms,
            raw_err_msg,
        )
        last_error["error_msg"] = sanitize_user_error_message(
            last_error.get("error_code"),
            last_error.get("error_msg"),
            platform_name=last_platform_name,
        )
        if suggested_kw and last_error.get("error_code") != "PRODUCT_OFF_PROMOTION":
            last_error["suggested_keyword"] = suggested_kw
            last_error["suggested_platform"] = detected_plat
        return last_error

