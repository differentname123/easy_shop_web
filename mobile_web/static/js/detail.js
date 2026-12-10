// Detail page controller; the HTML remains a presentation-only Vue template.
(function (global) {
  'use strict';
  const shop = global.EasyShop = global.EasyShop || {};
  shop.createDetailController = function ({ ref, computed, api, session, browser }) {
    const goods = ref(null);
    const carouselRef = ref(null);
    const currentImgIndex = ref(0);
    const isLoggedIn = ref(false);
    const isPromoterMode = ref(session.promoterMode ? session.promoterMode() : false);
    const uid = ref('');
    const myInviteCode = ref('');
    const isDeepLoading = ref(true);
    const detailError = ref(false);
    const detailErrorMsg = ref('');
    const isOffPromotion = ref(false);
    const isFavorited = ref(false);
    const isFavoriteBusy = ref(false);
    const priceFeedbackChoice = ref('');
    const canOperateDetail = computed(() => Boolean(goods.value && !isOffPromotion.value));
    const syncDocumentTitle = () => {
      if (!global.document) return;
      if (goods.value && goods.value.name && !isOffPromotion.value) {
        const shortName = String(goods.value.name).trim().slice(0, 28);
        global.document.title = `【好价商品 ¥${shop.formatMoney(goods.value.price)}】${shortName} - 好价商品`;
      } else {
        global.document.title = '商品详情 - 好价商品';
      }
    };
    let jumpFallbackModalTimer = null;
    const clearJumpFallbackModal = () => {
      global.clearTimeout(jumpFallbackModalTimer);
      jumpFallbackModalTimer = null;
    };
    const commandModal = ref({ visible: false, text: '', wechatGuide: false });
    const closeCommandModal = () => {
      clearJumpFallbackModal();
      commandModal.value = { visible: false, text: '', wechatGuide: false };
    };
    const copyCommandFromModal = () => {
      if (!commandModal.value.text) return;
      browser.copyText(
        commandModal.value.text,
        `已复制，打开${platformName.value} App 即可购买`,
      );
    };
    let requestedCode = '';
    let detailGeneration = 0;
    let identityRestore = null;
    let identitySnapshot = null;
    let verifiedSession = null;
    let pendingConversion = null;
    // Keep the original API object for WeakMap/session checks; Vue deeply proxies modal display state.
    let pendingAuthorizationInfo = null;
    let conversionGeneration = 0;
    let disposed = false;
    const HOME_RESET_URL = '/?tab=home&reset=1';
    let isExternalLanding = false;
    let externalTrapArmed = false;
    let isNavigatingHomeViaBack = false;
    let goBackFallbackTimer = null;
    let touchStartX = 0;
    let touchStartY = 0;
    let touchMoved = false;
    const promotionSessions = new WeakMap();
    const dealAuxPromoCache = new Map();
    const dealAuxInFlight = new Map();
    const platformName = computed(() => goods.value?.platform_name || goods.value?.platform || '平台');
    const canUse = info => !disposed && info && promotionSessions.has(info) && session.isCurrent(promotionSessions.get(info));
    const invalidateSession = () => {
      session.clear(); verifiedSession = null; identityRestore = null; uid.value = ''; myInviteCode.value = ''; isLoggedIn.value = false; isPromoterMode.value = false;
      closeCommandModal(); closeAuthModal(); browser.showToast('登录凭证已过期，请重新登录');
    };
    const brokenProductImages = ref({});
    const normalizeImg = raw => {
      const s = typeof raw === 'string' ? raw.trim() : '';
      if (!s) return '';
      return s.startsWith('//') ? 'https:' + s : s;
    };
    const rawCarouselCandidates = computed(() => {
      if (!goods.value) return [];
      const rawList = Array.isArray(goods.value.carousel_images) && goods.value.carousel_images.length
        ? goods.value.carousel_images
        : (goods.value.image_url ? [goods.value.image_url] : []);
      const seen = new Set();
      const out = [];
      for (const item of rawList) {
        const clean = normalizeImg(item);
        if (clean && !seen.has(clean)) {
          seen.add(clean);
          out.push(clean);
        }
      }
      return out;
    });
    const carouselList = computed(() => rawCarouselCandidates.value.filter(u => !brokenProductImages.value[u]));
    const detailGalleryList = computed(() => (carouselList.value.length > 1 ? carouselList.value.slice(1) : carouselList.value));
    const hasNoAvailableImages = computed(() => !isDeepLoading.value && !isOffPromotion.value && carouselList.value.length === 0);
    const persistCurrentSummary = item => {
      if (!item || !requestedCode) return;
      const actualCode = shop.itemCode(item) || requestedCode;
      const summary = {
        item_code: actualCode,
        platform: item.platform || '',
        platform_name: item.platform_name || platformName.value,
        name: item.name || '',
        price: item.price ?? 0,
        original_price: item.original_price ?? item.price ?? 0,
        coupon_amount: item.coupon_amount ?? 0,
        saved_price: item.saved_price ?? item.coupon_amount ?? 0,
        has_coupon: Boolean(item.has_coupon),
        commission_rate: item.commission_rate ?? 0,
        commission_amount: item.commission_amount ?? 0,
        sales_tip: item.sales_tip || '0',
        image_url: carouselList.value[0] || '',
        mall_name: item.mall_name || '',
      };
      try {
        global.sessionStorage.setItem(`current_goods_summary:${session.scope()}:${requestedCode}`, JSON.stringify(summary));
        if (actualCode && actualCode !== requestedCode) {
          global.sessionStorage.setItem(`current_goods_summary:${session.scope()}:${actualCode}`, JSON.stringify(summary));
        }
      } catch (_) {}
    };
    const syncOuterSnapshots = (detailItem, offPromotion = false) => {
      if (!requestedCode) return;
      const scope = session.scope();
      const plat = detailItem?.platform || goods.value?.platform || '';
      const codes = [...new Set([requestedCode, shop.itemCode(detailItem)].filter(Boolean))];
      if (!codes.length) return;
      const patch = {};
      if (!offPromotion && detailItem) {
        for (const k of ['price', 'display_price', 'original_price', 'compare_price', 'coupon_amount', 'saved_price', 'commission_rate', 'commission_amount']) {
          const n = Number(detailItem[k]);
          if (detailItem[k] !== undefined && detailItem[k] !== null && Number.isFinite(n)) patch[k] = Number(n.toFixed(2));
        }
        if (patch.coupon_amount !== undefined && patch.saved_price === undefined) patch.saved_price = patch.coupon_amount;
        if (detailItem.has_coupon !== undefined) patch.has_coupon = Boolean(detailItem.has_coupon);
        else if (patch.coupon_amount !== undefined) patch.has_coupon = patch.coupon_amount > 0;
        for (const k of ['name', 'sales_tip', 'mall_name', 'price_label', 'trust_note', 'highlight_badge']) {
          if (typeof detailItem[k] === 'string' && detailItem[k].trim()) patch[k] = detailItem[k].trim();
        }
        const validImg = carouselList.value[0] || normalizeImg(detailItem.image_url);
        if (validImg) patch.image_url = validImg;
      }
      const matchesItem = item => Boolean(item && codes.includes(shop.itemCode(item)));
      const patchArray = arr => {
        if (!Array.isArray(arr) || !arr.length) return { changed: false, next: arr };
        let changed = false;
        const next = offPromotion
          ? arr.filter(it => { const m = matchesItem(it); if (m) changed = true; return !m; })
          : arr.map(it => { if (!matchesItem(it)) return it; changed = true; return { ...it, ...patch }; });
        return { changed, next };
      };
      const storageKeys = [
        `easy_shop_return_state:${scope}`,
        `easy_shop_search_state:${scope}`,
      ];
      for (const sKey of storageKeys) {
        try {
          const snap = JSON.parse(global.sessionStorage.getItem(sKey) || 'null');
          if (!snap) continue;
          const mainRes = patchArray(snap.list);
          const netRes = patchArray(snap.networkList);
          if (mainRes.changed || netRes.changed) {
            global.sessionStorage.setItem(sKey, JSON.stringify({
              ...snap,
              ...(Array.isArray(snap.list) ? { list: mainRes.next } : {}),
              ...(Array.isArray(snap.networkList) ? { networkList: netRes.next } : {}),
            }));
          }
        } catch (_) {}
      }
      try {
        global.sessionStorage.setItem(`easy_shop_bfcache_sync:${scope}`, JSON.stringify({ codes, offPromotion: Boolean(offPromotion), patch }));
      } catch (_) {}
    };
    const onProductImageError = url => {
      const clean = normalizeImg(url);
      if (!url && !clean) return;
      const nextBroken = { ...brokenProductImages.value };
      if (url) nextBroken[url] = true;
      if (clean) nextBroken[clean] = true;
      brokenProductImages.value = nextBroken;
      if (currentImgIndex.value >= carouselList.value.length) {
        currentImgIndex.value = Math.max(0, carouselList.value.length - 1);
      }
      if (requestedCode) {
        try {
          const sKey = `current_goods_summary:${session.scope()}:${requestedCode}`;
          const stored = JSON.parse(global.sessionStorage.getItem(sKey) || 'null');
          if (stored && normalizeImg(stored.image_url) === clean) {
            stored.image_url = carouselList.value[0] || '';
            global.sessionStorage.setItem(sKey, JSON.stringify(stored));
          }
        } catch (_) {}
      }
    };
    const brokenDealImages = ref({});
    const previewImageUrl = ref('');
    const previewTrackRef = ref(null);
    const previewIndex = ref(0);
    const isCopywritingExpanded = ref(false);
    const isExpiredDealExpanded = ref(false);
    const dealTip = computed(() => {
      const tip = goods.value?.deal_tip;
      return tip && typeof tip === 'object' ? tip : null;
    });
    const isExpiredDealTip = computed(() => Boolean(dealTip.value && dealTip.value.is_deal_tip === false));
    const isDealBodyVisible = computed(() => !isExpiredDealTip.value || isExpiredDealExpanded.value);
    const hasDealGuide = computed(() => Boolean(
      dealTip.value && Array.isArray(dealTip.value.tutorial_steps) && dealTip.value.tutorial_steps.length,
    ));
    const dealShareImages = computed(() => {
      const list = dealTip.value?.share_images;
      return Array.isArray(list) ? list.filter(u => typeof u === 'string' && u && !brokenDealImages.value[u]) : [];
    });
    const previewImages = computed(() => {
      if (!previewImageUrl.value) return [];
      return dealShareImages.value.includes(previewImageUrl.value)
        ? dealShareImages.value
        : [previewImageUrl.value];
    });
    const isLongCopywriting = computed(() => {
      const text = dealTip.value?.original_copywriting || '';
      return text.length > 140 || text.split('\n').length > 5;
    });
    const onDealImageError = url => {
      if (url) brokenDealImages.value = { ...brokenDealImages.value, [url]: true };
    };
    const schedulePreviewScroll = fn => {
      if (typeof global.requestAnimationFrame === 'function') global.requestAnimationFrame(fn);
      else if (typeof global.setTimeout === 'function') global.setTimeout(fn, 0);
    };
    const openImagePreview = url => {
      if (!url) return;
      const idx = dealShareImages.value.indexOf(url);
      previewIndex.value = idx >= 0 ? idx : 0;
      previewImageUrl.value = url;
      schedulePreviewScroll(() => {
        if (!previewTrackRef.value) return;
        const width = previewTrackRef.value.clientWidth || global.innerWidth || 0;
        if (width > 0) previewTrackRef.value.scrollLeft = previewIndex.value * width;
      });
    };
    const closeImagePreview = () => {
      previewImageUrl.value = '';
      previewIndex.value = 0;
    };
    const onPreviewScroll = () => {
      if (!previewTrackRef.value) return;
      const width = previewTrackRef.value.clientWidth || global.innerWidth;
      if (!width) return;
      const maxIdx = Math.max(0, previewImages.value.length - 1);
      const nextIdx = Math.min(maxIdx, Math.max(0, Math.round(previewTrackRef.value.scrollLeft / width)));
      previewIndex.value = nextIdx;
      if (previewImages.value[nextIdx]) {
        previewImageUrl.value = previewImages.value[nextIdx];
      }
    };
    const toggleCopywritingExpand = () => {
      isCopywritingExpanded.value = !isCopywritingExpanded.value;
    };
    const toggleExpiredDealExpand = () => {
      isExpiredDealExpanded.value = !isExpiredDealExpanded.value;
    };
    const copyDealTutorial = () => {
      const steps = dealTip.value?.tutorial_steps;
      if (Array.isArray(steps) && steps.length) browser.copyText(steps.join('\n'), '购买教程已复制');
    };
    const copyDealCopywriting = () => {
      const text = dealTip.value?.original_copywriting;
      if (typeof text === 'string' && text.trim()) browser.copyText(text.trim(), '爆料说明已复制');
    };
    const redeemDealAuxCoupon = async item => {
      const couponCode = String(item?.coupon_code || '').trim();
      if (!couponCode) return null;
      if (dealAuxPromoCache.has(couponCode)) return dealAuxPromoCache.get(couponCode);
      if (dealAuxInFlight.has(couponCode)) return dealAuxInFlight.get(couponCode);
      const pending = (async () => {
        try {
          const token = session.token ? session.token() : '';
          const res = await api.post('/api/promote/convert', { coupon_code: couponCode }, token ? { token } : undefined);
          if (disposed) return null;
          if (res.status === 401) { invalidateSession(); return null; }
          const data = res.data || {};
          if (res.ok && data.status === 'success' && (data.final_link || data.url || data.promotion_token || data.command_text)) {
            dealAuxPromoCache.set(couponCode, data);
            return data;
          }
          browser.showToast(data.error_msg || data.detail || '该优惠券暂不可用');
        } catch (_) {
          if (!disposed) browser.showToast('获取优惠券失败，请稍后重试');
        }
        return null;
      })().finally(() => {
        dealAuxInFlight.delete(couponCode);
      });
      dealAuxInFlight.set(couponCode, pending);
      return pending;
    };
    const copyDealAuxItem = async item => {
      if (!item?.coupon_code) return;
      const info = await redeemDealAuxCoupon(item);
      if (disposed || !info) return;
      const token = typeof info.promotion_token === 'string' ? info.promotion_token.trim() : '';
      const url = typeof (info.final_link || info.url) === 'string' ? (info.final_link || info.url).trim() : '';
      const content = token || info.command_text || url;
      if (content) {
        commandModal.value = {
          visible: true,
          text: content,
          wechatGuide: false,
        };
        browser.copyText(content, token ? '口令已复制，请打开对应 App 使用' : '链接已复制');
      }
    };
    const openDealAuxItem = async item => {
      if (!item?.coupon_code) return;
      const info = await redeemDealAuxCoupon(item);
      if (disposed || !info) return;
      const url = typeof (info.final_link || info.url) === 'string' ? (info.final_link || info.url).trim() : '';
      const token = typeof info.promotion_token === 'string' ? info.promotion_token.trim() : '';
      if (!url && !token) return;
      const pseudoInfo = { final_link: url, promotion_token: token };
      if (!url || (browser.shouldBlockDirectJump && browser.shouldBlockDirectJump(pseudoInfo, url))) {
        const content = token || info.command_text || url;
        commandModal.value = {
          visible: true,
          text: content,
          wechatGuide: Boolean(url),
        };
        browser.copyText(content, url ? `口令已复制，请打开${platformName.value} App 使用` : '口令已复制，请打开对应 App 使用');
        return;
      }
      if (token) browser.copyText(token, '已复制口令，正在打开链接...');
      browser.jumpToLink(pseudoInfo, url);
    };
    const onCarouselScroll = () => {
      if (!carouselRef.value) return;
      const width = carouselRef.value.clientWidth || global.innerWidth;
      currentImgIndex.value = Math.round(carouselRef.value.scrollLeft / width);
    };
    const currentReturnPath = () => {
      try {
        const loc = global.location;
        return loc ? `${loc.pathname || '/detail'}${loc.search || ''}` : '';
      } catch (_) {
        return '';
      }
    };
    const goHome = () => { global.location.href = HOME_RESET_URL; };
    const isSameOriginReferrer = () => {
      try {
        const ref = String(global.document?.referrer || '').trim();
        if (!ref) return false;
        const origin = String(global.location?.origin || '').trim();
        if (!origin || origin === 'null') return false;
        return new global.URL(ref).origin === origin;
      } catch (_) {
        return false;
      }
    };
    const isAppleTouchDevice = () => {
      const ua = String(global.navigator?.userAgent || '');
      return /iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && Number(global.navigator?.maxTouchPoints || 0) > 1);
    };
    const replaceWithHome = () => {
      if (disposed || isNavigatingHomeViaBack) return;
      isNavigatingHomeViaBack = true;
      global.clearTimeout(goBackFallbackTimer);
      goBackFallbackTimer = null;
      if (typeof global.location?.replace === 'function') global.location.replace(HOME_RESET_URL);
      else if (global.location) global.location.href = HOME_RESET_URL;
    };
    const onTrapTouchStart = event => {
      const t = event?.touches?.[0];
      if (!t) return;
      touchStartX = Number(t.clientX || 0);
      touchStartY = Number(t.clientY || 0);
      touchMoved = false;
    };
    const onTrapTouchMove = event => {
      if (touchMoved) return;
      const t = event?.touches?.[0];
      if (!t) return;
      if (Math.abs(Number(t.clientX || 0) - touchStartX) > 10 || Math.abs(Number(t.clientY || 0) - touchStartY) > 10) {
        touchMoved = true;
      }
    };
    const removeTrapGestureListeners = () => {
      if (typeof global.removeEventListener !== 'function') return;
      global.removeEventListener('touchstart', onTrapTouchStart, true);
      global.removeEventListener('touchmove', onTrapTouchMove, true);
      global.removeEventListener('touchend', onTrapUserGesture, true);
      global.removeEventListener('pointerup', onTrapUserGesture, true);
      global.removeEventListener('click', onTrapUserGesture, true);
      global.removeEventListener('keydown', onTrapUserGesture, true);
    };
    const armExternalBackTrap = () => {
      if (disposed || externalTrapArmed) return false;
      if (typeof global.history?.replaceState !== 'function' || typeof global.history?.pushState !== 'function') return false;
      const currentState = global.history.state;
      if (currentState && typeof currentState === 'object' && currentState.easyShopExternalTrap) {
        externalTrapArmed = true;
        removeTrapGestureListeners();
        return true;
      }
      if (currentState && typeof currentState === 'object' && currentState.easyShopExternalRoot) {
        return false;
      }
      try {
        const baseState = (currentState && typeof currentState === 'object') ? currentState : {};
        const currentUrl = global.location?.href || undefined;
        global.history.replaceState({ ...baseState, easyShopExternalRoot: true }, '', currentUrl);
        global.history.pushState({ ...baseState, easyShopExternalTrap: true }, '', currentUrl);
        externalTrapArmed = true;
        removeTrapGestureListeners();
        return true;
      } catch (_) {
        return false;
      }
    };
    function onTrapUserGesture(event) {
      if (disposed || externalTrapArmed || !isExternalLanding) {
        removeTrapGestureListeners();
        return;
      }
      if (event && event.isTrusted === false) return;
      if (event?.type === 'touchend' && touchMoved) return;
      if (event?.type === 'keydown' && event.key === 'Escape') return;
      const uaActive = global.navigator?.userActivation;
      if (uaActive && uaActive.isActive === false && event?.type !== 'click') return;
      armExternalBackTrap();
    }
    const onDetailPopState = event => {
      if (disposed || !isExternalLanding || !externalTrapArmed) return;
      const state = event?.state;
      if (state && typeof state === 'object' && state.easyShopExternalTrap) return;
      if (state && typeof state === 'object' && state.easyShopExternalRoot) {
        replaceWithHome();
      }
    };
    const setupExternalBackNavigation = () => {
      isExternalLanding = !isSameOriginReferrer();
      if (!isExternalLanding) return;
      if (typeof global.addEventListener === 'function') {
        global.addEventListener('popstate', onDetailPopState);
      }
      const currentState = global.history?.state;
      if (currentState && typeof currentState === 'object' && currentState.easyShopExternalTrap) {
        externalTrapArmed = true;
        return;
      }
      if (currentState && typeof currentState === 'object' && currentState.easyShopExternalRoot) {
        return;
      }
      // On iOS/WebKit, defer pushState until the first genuine user tap so Safari 16+ does not mark it skippable.
      if (isAppleTouchDevice()) {
        if (typeof global.addEventListener === 'function') {
          global.addEventListener('touchstart', onTrapTouchStart, { capture: true, passive: true });
          global.addEventListener('touchmove', onTrapTouchMove, { capture: true, passive: true });
          global.addEventListener('touchend', onTrapUserGesture, { capture: true, passive: true });
          global.addEventListener('pointerup', onTrapUserGesture, { capture: true, passive: true });
          global.addEventListener('click', onTrapUserGesture, { capture: true, passive: true });
          global.addEventListener('keydown', onTrapUserGesture, { capture: true, passive: true });
        }
      } else {
        armExternalBackTrap();
      }
    };
    const goToRegister = () => {
      const inv = session.pendingInvite ? session.pendingInvite() : '';
      const url = typeof shop.buildUserTabUrl === 'function'
        ? shop.buildUserTabUrl({ redirect: currentReturnPath(), inviteCode: inv })
        : (inv ? `/?${new URLSearchParams({ tab: 'user', invite_code: inv })}` : '/?tab=user');
      global.location.href = url;
    };
    const PRICE_FEEDBACK_STORAGE_KEY = 'easy_shop_price_feedback_v1';
    const PRICE_FEEDBACK_TTL_MS = 24 * 3600 * 1000;
    const currentProductStatsIdentity = () => {
      const code = shop.itemCode(goods.value) || requestedCode;
      return { item_code: code };
    };
    const sendGoodsAction = action => {
      const { item_code } = currentProductStatsIdentity();
      if (!item_code || !api?.post) return;
      const token = session.token ? session.token() : '';
      try {
        Promise.resolve(api.post('/api/goods/action', { item_code, action }, { token, keepalive: true })).catch(() => {});
      } catch (_) {}
    };
    const readPriceFeedbackStore = () => {
      try {
        const raw = JSON.parse(global.localStorage?.getItem(PRICE_FEEDBACK_STORAGE_KEY) || '{}');
        if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
        const now = Date.now();
        const cleaned = {};
        for (const [k, v] of Object.entries(raw)) {
          if (v && typeof v === 'object' && (v.choice === 'buyable' || v.choice === 'unbuyable') && Number(v.ts) > now - PRICE_FEEDBACK_TTL_MS) {
            cleaned[k] = v;
          }
        }
        return cleaned;
      } catch (_) {
        return {};
      }
    };
    const loadPriceFeedback = () => {
      const { item_code } = currentProductStatsIdentity();
      if (!item_code) { priceFeedbackChoice.value = ''; return; }
      const store = readPriceFeedbackStore();
      priceFeedbackChoice.value = store[item_code]?.choice || '';
    };
    const submitPriceFeedback = action => {
      if (!canOperateDetail.value || (action !== 'buyable' && action !== 'unbuyable')) return;
      const { item_code } = currentProductStatsIdentity();
      if (!item_code) return;
      if (priceFeedbackChoice.value) {
        browser.showToast('您已反馈过该商品，感谢参与');
        return;
      }
      priceFeedbackChoice.value = action;
      try {
        const store = readPriceFeedbackStore();
        store[item_code] = { choice: action, ts: Date.now() };
        const entries = Object.entries(store).sort((a, b) => Number(b[1]?.ts || 0) - Number(a[1]?.ts || 0)).slice(0, 100);
        global.localStorage?.setItem(PRICE_FEEDBACK_STORAGE_KEY, JSON.stringify(Object.fromEntries(entries)));
      } catch (_) {}
      browser.showToast('感谢反馈');
      sendGoodsAction(action);
    };
    const handleToggleFavorite = async () => {
      if (!canOperateDetail.value || isFavoriteBusy.value) return;
      await restoreIdentity();
      if (disposed) return;
      const token = session.token ? session.token() : '';
      if (!isLoggedIn.value || !token) {
        browser.showToast('请先登录后使用收藏');
        goToRegister();
        return;
      }
      const { item_code } = currentProductStatsIdentity();
      if (!item_code) return;
      isFavoriteBusy.value = true;
      try {
        if (isFavorited.value) {
          const res = await api.post('/api/favorites/remove', { item_code }, { token });
          if (res.status === 401) { invalidateSession(); return; }
          if (res.ok && res.data?.status === 'success') {
            isFavorited.value = false;
            browser.showToast('已移出收藏');
          } else {
            browser.showToast(res.data?.detail || res.data?.error_msg || '移除收藏失败');
          }
        } else {
          const dealPrice = dealTip.value && Number(dealTip.value.deal_price) > 0 ? Number(dealTip.value.deal_price) : null;
          const payload = {
            item_code,
            name: goods.value?.name || '',
            image_url: carouselList.value[0] || goods.value?.image_url || '',
            price: dealPrice !== null ? dealPrice : Number(goods.value?.price || 0),
          };
          const res = await api.post('/api/favorites/add', payload, { token });
          if (res.status === 401) { invalidateSession(); return; }
          if (res.ok && res.data?.status === 'success') {
            isFavorited.value = true;
            browser.showToast('已加入收藏');
          } else {
            browser.showToast(res.data?.detail || res.data?.error_msg || '加入收藏失败');
          }
        }
      } catch (_) {
        browser.showToast('操作失败，请稍后重试');
      } finally {
        isFavoriteBusy.value = false;
      }
    };
    const handleShareDetail = () => {
      if (!canOperateDetail.value || !goods.value) return;
      const origin = (global.location && global.location.origin) || '';
      const inv = isLoggedIn.value ? (myInviteCode.value || (session.myInviteCode ? session.myInviteCode() : '')) : '';
      const shareText = shop.buildDetailShareText(goods.value, origin, inv);
      if (shareText) {
        browser.copyText(shareText, '✅ 好价分享文案已复制，快发给微信好友吧！');
        sendGoodsAction('share');
      }
    };
    const goToSubmitDeal = async () => {
      if (!canOperateDetail.value || !goods.value) return;
      await restoreIdentity();
      if (disposed) return;
      const token = session.token ? session.token() : '';
      if (!isLoggedIn.value || !token) {
        browser.showToast('请先登录后提交好价爆料');
        goToRegister();
        return;
      }
      persistCurrentSummary(goods.value);
      const { item_code } = currentProductStatsIdentity();
      if (!item_code) return;
      global.location.href = `/submit_deal?${new URLSearchParams({ item: item_code }).toString()}`;
    };
    const goBack = () => {
      if (isExternalLanding) {
        if (externalTrapArmed && global.history?.state?.easyShopExternalTrap) {
          global.clearTimeout(goBackFallbackTimer);
          goBackFallbackTimer = global.setTimeout(replaceWithHome, 150);
          global.history.back();
          return;
        }
        replaceWithHome();
        return;
      }
      if (global.history.length > 1) return global.history.back();
      const platform = goods.value?.platform || '';
      let keyword = '';
      try { keyword = JSON.parse(global.sessionStorage.getItem(`easy_shop_search_keyword:${session.scope()}`) || 'null') || ''; } catch (_) {}
      const params = new URLSearchParams();
      if (platform) params.set('platform', platform);
      if (keyword) params.set('keyword', keyword);
      const qs = params.toString();
      global.location.href = qs ? `/?${qs}` : '/';
    };
    const restoreIdentity = () => {
      if (identityRestore && identitySnapshot && session.isCurrent(identitySnapshot)) return identityRestore;
      closeCommandModal();
      identitySnapshot = session.capture();
      identityRestore = session.restore(api).then(result => {
        if (disposed) return;
        if (result.user && session.isCurrent(result.session)) {
          verifiedSession = result.session;
          identitySnapshot = result.session;
          uid.value = result.user.uid;
          myInviteCode.value = result.user.invite_code || '';
          isLoggedIn.value = true;
          isPromoterMode.value = Boolean(result.user.promoter_mode);
        } else if (!result.stale) {
          verifiedSession = null;
          uid.value = '';
          myInviteCode.value = '';
          isLoggedIn.value = false;
          isPromoterMode.value = false;
          if (result.missing) session.clear();
          identitySnapshot = session.capture();
          if (result.unavailable) identityRestore = null;
        }
      }).catch(error => {
        identityRestore = null;
        global.console.warn('获取用户信息失败:', error);
      });
      return identityRestore;
    };
    const loadDeepDetail = async () => {
      if (disposed || !requestedCode) return;
      const generation = ++detailGeneration;
      isDeepLoading.value = true;
      detailError.value = false;
      detailErrorMsg.value = '';
      isOffPromotion.value = false;
      try {
        const params = new URLSearchParams({ item_code: requestedCode });
        const token = session.token ? session.token() : '';
        let { ok, status, data } = await api.get(`/api/home/detail?${params}`, token ? { token } : undefined);
        if (generation !== detailGeneration) return;
        if (status === 401 && token) {
          invalidateSession();
          ({ ok, status, data } = await api.get(`/api/home/detail?${params}`));
          if (generation !== detailGeneration) return;
        }
        if (ok && data.status === 'success' && data.data) {
          const detail = data.data;
          const prevBroken = brokenProductImages.value;
          const prevImages = Array.isArray(goods.value?.carousel_images)
            ? goods.value.carousel_images.filter(u => { const c = normalizeImg(u); return c && !prevBroken[u] && !prevBroken[c]; })
            : [];
          const prevMain = normalizeImg(goods.value?.image_url);
          const safePrevMain = (prevMain && !prevBroken[prevMain]) ? prevMain : '';
          brokenProductImages.value = {};
          brokenDealImages.value = {};
          currentImgIndex.value = 0;
          isCopywritingExpanded.value = false;
          isExpiredDealExpanded.value = false;
          const prevGoods = goods.value || {};
          const nextImageUrl = normalizeImg(detail.image_url)
            || normalizeImg(Array.isArray(detail.carousel_images) ? detail.carousel_images[0] : '')
            || safePrevMain;
          let staleCardReset = {};
          if (detail.display_price === undefined && detail.price !== undefined && prevGoods.display_price !== undefined) {
            const nextPrice = Number(detail.price);
            if (
              detail.deal_tip?.is_deal_tip === false
              || !Number.isFinite(nextPrice)
              || nextPrice !== Number(prevGoods.price)
              || Number(prevGoods.display_price) >= nextPrice
            ) {
              staleCardReset = {
                display_price: nextPrice,
                price_label: (detail.has_coupon || Number(detail.coupon_amount) > 0) ? '券后' : '特惠',
                compare_price: 0,
              };
            }
          }
          goods.value = {
            ...prevGoods, ...detail, ...staleCardReset,
            item_code: shop.itemCode(detail) || requestedCode,
            image_url: nextImageUrl,
            carousel_images: (Array.isArray(detail.carousel_images) && detail.carousel_images.length) ? detail.carousel_images : prevImages,
            deal_tip: detail.deal_tip !== undefined ? detail.deal_tip : (prevGoods.deal_tip || null),
          };
          if (detail.is_favorited !== undefined) {
            isFavorited.value = Boolean(detail.is_favorited);
          }
          syncDocumentTitle();
          syncOuterSnapshots(goods.value, false);
          persistCurrentSummary(goods.value);
          loadPriceFeedback();
          if (carouselList.value.length === 0 && data.source === 'database_fallback') {
            detailError.value = true;
            detailErrorMsg.value = '商品图片暂未加载成功，请点击重新获取';
          }
        } else {
          if (data?.error_msg || data?.detail) detailErrorMsg.value = data.error_msg || data.detail;
          if (data?.error_code === 'PRODUCT_OFF_PROMOTION') {
            isOffPromotion.value = true;
            detailErrorMsg.value = data.error_msg || '该商品已取消推广或已下架，请挑选其他好物';
            goods.value = null;
            syncDocumentTitle();
            syncOuterSnapshots(null, true);
            try { global.sessionStorage.removeItem(`current_goods_summary:${session.scope()}:${requestedCode}`); } catch (_) {}
            browser.showToast(detailErrorMsg.value);
          } else if (data?.error_code === 'missing_product_identity' || data?.error_code === 'INVALID_ARGUMENT' || status === 400 || status === 422) {
            isOffPromotion.value = true;
            if (!detailErrorMsg.value) detailErrorMsg.value = '商品编号无效，请返回今日捡漏挑选';
          }
          detailError.value = true;
        }
      } catch (error) {
        if (generation === detailGeneration) {
          detailError.value = true;
          global.console.warn('获取商品深度详情失败，保留已有数据:', error);
        }
      } finally {
        if (generation === detailGeneration) isDeepLoading.value = false;
      }
    };
    const retryLoadDeepDetail = () => loadDeepDetail();
    const handleGenerateLink = async (title, failureTip = '生成口令失败，请稍后重试') => {
      if (disposed || !goods.value) return null;
      await restoreIdentity();
      if (disposed) return null;
      const product = { ...goods.value, item_code: shop.itemCode(goods.value) || requestedCode };
      const snapshot = session.capture();
      // A token removed or changed in another tab must not retain the old UID.
      const accountUid = isLoggedIn.value && isPromoterMode.value && verifiedSession && session.isCurrent(verifiedSession) ? uid.value : '';
      const payload = shop.promotionPayload(product, accountUid);
      // Merge only in-flight requests with the same complete payload and session.
      // Completed links and command text must be refreshed on the next action.
      const key = JSON.stringify([payload, snapshot.token]);
      if (pendingConversion && pendingConversion.key === key && session.isCurrent(pendingConversion.session)) return pendingConversion.promise;
      const generation = ++conversionGeneration;
      browser.startSmartLoading(title || `正在前往${platformName.value}...`, [
        `正在打开${platformName.value}官方页面...`,
        '请稍候，马上就好...',
      ]);
      const promise = (async () => {
        try {
          const response = await api.post('/api/promote/convert', payload, { token: snapshot.token });
          if (disposed || generation !== conversionGeneration || !session.isCurrent(snapshot)) return null;
          const { ok, data } = response;
          if (response.status === 401) { invalidateSession(); return null; }
          const hasLink = typeof data.final_link === 'string' && Boolean(data.final_link.trim());
          if ((ok && data.status === 'success' && hasLink) || (response.status !== 403 && data.need_auth)) {
            if (data.is_fallback && !data.need_auth) browser.showToast(data.attribution_status === 'anonymous'
              ? '专属推广暂不可用，已提供通用信息（不计本人佣金）' : '专属优惠暂不可用，已提供商品原链接');
            // command_text (including a real promotion_token) belongs to the backend, not a client-side imitation.
            promotionSessions.set(data, snapshot);
            return data;
          }
          if (response.status === 403) { browser.showToast(data.detail || '推广身份不匹配，请重新登录'); return null; }
          browser.showToast(data?.error_msg || data?.detail || '平台未返回有效推广链接，请稍后重试');
          return null;
        } catch (error) {
          global.console.warn('转链异常:', error);
          if (!disposed && generation === conversionGeneration && session.isCurrent(snapshot)) browser.showToast(failureTip);
          return null;
        } finally {
          if (generation === conversionGeneration) {
            pendingConversion = null;
            browser.stopSmartLoading();
          }
        }
      })();
      pendingConversion = { key, promise, session: snapshot };
      return promise;
    };
    const authModal = ref({ visible: false, platform: '', platformName: '', msg: '', action: 'copy', pendingInfo: null });
    const recheck = shop.createAuthRecheck({ api, session, onInvalid: invalidateSession,
      onResult: (data, snapshot) => {
        if (disposed || !session.isCurrent(snapshot)) return;
        if (data.is_authorized) {
          closeAuthModal();
          browser.showToast(`${data.platform_name || platformName.value}授权已确认，请重新生成专属链接`);
        }
      }, onError: () => { if (!disposed) browser.showToast('授权复查失败，请点击重新校验'); } });
    const syncPromoterModeFromSession = () => {
      if (!isLoggedIn.value || !session.promoterMode) {
        isPromoterMode.value = false;
        return;
      }
      isPromoterMode.value = session.promoterMode();
    };
    const refreshAuthorization = () => {
      if (global.document && global.document.hidden) {
        clearJumpFallbackModal();
        return;
      }
      if (!disposed) {
        syncPromoterModeFromSession();
        return recheck.refresh();
      }
    };
    const showAuthorization = (info, action) => {
      if (!canUse(info)) return;
      recheck.stop();
      const platform = info.auth_platform || goods.value?.platform || '';
      pendingAuthorizationInfo = info;
      authModal.value = { visible: true, platform,
        platformName: info.auth_platform_name || (platform === goods.value?.platform ? platformName.value : platform),
        msg: info.auth_msg || info.error_msg || '尚未完成平台渠道授权备案；通用链接不保证计入本人推广佣金。',
        action, pendingInfo: info };
    };
    const executeJumpToBuy = info => {
      if (!canUse(info)) return;
      clearJumpFallbackModal();
      const content = info.command_text || info.promotion_token || info.final_link;
      if (browser.shouldBlockDirectJump && browser.shouldBlockDirectJump(info, '')) {
        if (content) {
          commandModal.value = {
            visible: true,
            text: content,
            wechatGuide: true,
          };
          browser.copyText(content, `已复制，打开${platformName.value} App 即可购买`);
        } else {
          browser.showToast('暂无有效跳转链接或口令');
        }
        return;
      }
      if (content) {
        browser.copyText(content, `正在打开${platformName.value}...`);
      }
      browser.jumpToLink(info, '', () => canUse(info));
      if (content) {
        jumpFallbackModalTimer = global.setTimeout(() => {
          jumpFallbackModalTimer = null;
          if (!canUse(info) || (global.document && global.document.hidden)) return;
          commandModal.value = {
            visible: true,
            text: content,
            wechatGuide: false,
          };
          browser.copyText(content, `已复制，打开${platformName.value} App 即可购买`);
        }, 1800);
      }
    };
    const executeCopyPromoteLink = (info, successTip) => {
      if (!canUse(info)) return;
      const content = info.command_text || info.final_link;
      if (content) {
        commandModal.value = {
          visible: true,
          text: content,
          wechatGuide: false,
        };
        browser.copyText(content, successTip || `已复制，打开${platformName.value} App 即可购买`);
      }
      else browser.showToast('暂无有效口令');
    };
    const handleJumpToBuy = async () => {
      if (!canOperateDetail.value) return;
      const info = await handleGenerateLink(`正在前往${platformName.value}...`, '获取购买链接失败，请重试');
      if (disposed || !info) return;
      if (info.need_auth) {
        showAuthorization(info, 'buy');
        return;
      }
      executeJumpToBuy(info);
    };
    const handleCopyPromoteLink = async () => {
      if (!canOperateDetail.value) return;
      const info = await handleGenerateLink('正在准备复制内容...');
      if (disposed || !info) return;
      if (info.need_auth) {
        showAuthorization(info, 'copy');
        return;
      }
      executeCopyPromoteLink(info);
    };
    const closeAuthModal = () => {
      recheck.stop();
      pendingAuthorizationInfo = null;
      authModal.value.visible = false;
      authModal.value.pendingInfo = null;
    };
    const handleProceedWithoutAuth = () => {
      const info = pendingAuthorizationInfo;
      const action = authModal.value.action;
      closeAuthModal();
      if (!info?.final_link) return;
      if (action === 'buy') {
        executeJumpToBuy(info);
      } else {
        executeCopyPromoteLink(info, '抢购口令已复制（未授权本单不计佣金）');
      }
    };
    const handleGoToAuth = () => {
      if (!authModal.value.visible || !canUse(pendingAuthorizationInfo)) return;
      const platform = authModal.value.platform;
      closeAuthModal();
      // Keep the user gesture synchronous; the account page owns URL generation and authorization return checks.
      global.location.href = typeof shop.buildUserTabUrl === 'function'
        ? shop.buildUserTabUrl({ redirect: currentReturnPath(), platform })
        : `/?${new URLSearchParams({ tab: 'user', platform })}`;
    };
    const resumePendingAuthorization = () => {
      if (disposed || !isLoggedIn.value || !verifiedSession || !session.isCurrent(verifiedSession)) return;
      const platform = session.consumePendingAuthorization(verifiedSession);
      if (!platform) return;
      recheck.start(platform, verifiedSession);
      return recheck.refresh();
    };
    const initialize = async () => {
      setupExternalBackNavigation();
      const params = new URLSearchParams(global.location.search);
      const incomingInvite = params.get('invite_code') || '';
      if (incomingInvite && session.savePendingInvite) session.savePendingInvite(incomingInvite);
      requestedCode = String(params.get('item') || '').trim();
      if (!requestedCode) {
        isDeepLoading.value = false;
        detailError.value = true;
        isOffPromotion.value = true;
        detailErrorMsg.value = '缺少商品参数，请返回今日捡漏挑选';
        syncDocumentTitle();
        global.addEventListener('pageshow', refreshAuthorization);
        global.addEventListener('focus', refreshAuthorization);
        global.document.addEventListener('visibilitychange', refreshAuthorization);
        await restoreIdentity();
        resumePendingAuthorization();
        return;
      }
      let hasSummary = false;
      try {
        const summary = JSON.parse(global.sessionStorage.getItem(`current_goods_summary:${session.scope()}:${requestedCode}`) || 'null');
        if (shop.matchesGoodsSummary(summary, requestedCode)) {
          goods.value = summary;
          hasSummary = true;
          syncDocumentTitle();
        }
      } catch (_) {}
      if (!hasSummary) browser.startSmartLoading('正在加载商品详情...', [
        '正在请求商品信息...', '正在加载商品图片与优惠...',
        '正在获取价格与优惠券信息...', '商品信息以平台展示为准...',
      ]);
      global.addEventListener('pageshow', refreshAuthorization);
      global.addEventListener('focus', refreshAuthorization);
      global.document.addEventListener('visibilitychange', refreshAuthorization);
      const identity = restoreIdentity();
      await loadDeepDetail();
      browser.stopSmartLoading();
      await identity;
      loadPriceFeedback();
      resumePendingAuthorization();
      // Promotion conversion is deliberately triggered only by a user action.
    };
    const dispose = () => {
      disposed = true;
      global.clearTimeout(goBackFallbackTimer);
      goBackFallbackTimer = null;
      removeTrapGestureListeners();
      if (typeof global.removeEventListener === 'function') {
        global.removeEventListener('popstate', onDetailPopState);
      }
      closeImagePreview();
      closeCommandModal();
      closeAuthModal();
      global.removeEventListener('pageshow', refreshAuthorization);
      global.removeEventListener('focus', refreshAuthorization);
      global.document.removeEventListener('visibilitychange', refreshAuthorization);
      detailGeneration += 1;
      conversionGeneration += 1;
      browser.dispose();
    };
    return {
      ...browser, goods, carouselRef, currentImgIndex, carouselList, detailGalleryList, hasNoAvailableImages, onProductImageError, isLoggedIn, isPromoterMode, uid,
      dealTip, isExpiredDealTip, isExpiredDealExpanded, isDealBodyVisible, hasDealGuide, dealShareImages, previewImageUrl, previewTrackRef, previewIndex, previewImages, isCopywritingExpanded, isLongCopywriting,
      onDealImageError, openImagePreview, closeImagePreview, onPreviewScroll, toggleCopywritingExpand, toggleExpiredDealExpand,
      copyDealTutorial, copyDealCopywriting, copyDealAuxItem, openDealAuxItem,
      isDeepLoading, detailError, detailErrorMsg, isOffPromotion, canOperateDetail, commandModal, closeCommandModal, copyCommandFromModal,
      isFavorited, isFavoriteBusy, handleToggleFavorite, priceFeedbackChoice, submitPriceFeedback,
      onCarouselScroll, goHome, goBack, goToRegister, handleShareDetail, goToSubmitDeal,
      authModal, closeAuthModal, handleProceedWithoutAuth, handleGoToAuth, resumePendingAuthorization, platformName,
      retryLoadDeepDetail, handleJumpToBuy, handleCopyPromoteLink, initialize, dispose,
      formatMoney: shop.formatMoney, formatSales: shop.formatSales,
    };
  };
  const { createApp, ref, computed, onMounted, onUnmounted } = global.Vue;
  createApp({
    setup() {
      const controller = shop.createDetailController({
        ref, computed, api: shop.createApi(), session: shop.createSessionStore(), browser: shop.createBrowserTools({ ref, enableDesktopBanner: false }),
      });
      onMounted(controller.initialize);
      onUnmounted(controller.dispose);
      return controller;
    },
  }).mount('#app');
})(globalThis);
