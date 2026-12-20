// Homepage composition: controllers own business state; this file owns navigation and gestures.
(function (global) {
  'use strict';
  const { createApp, ref, computed, onMounted, onUnmounted, watch } = global.Vue;
  const shop = global.EasyShop;
  createApp({
    setup() {
      const api = shop.createApi();
      const session = shop.createSessionStore();
      const browser = shop.createBrowserTools({ ref });
      let feeds = null;
      const currentTab = ref('home');
      const isHeaderHidden = ref(false);
      const showBackToTop = ref(false);
      let lastScrollTop = 0;
      const scrollToTop = () => {
        isHeaderHidden.value = false;
        showBackToTop.value = false;
        lastScrollTop = 0;
        global.scrollTo(0, 0);
      };
      const jumpToKeywordSearch = async (keyword, suggestedPlatform) => {
        const cleanKw = String(keyword || '').trim();
        if (!cleanKw || !feeds) return;
        currentTab.value = 'home';
        scrollToTop();
        feeds.searchKeyword.value = cleanKw;
        feeds.activeKeyword.value = cleanKw;
        if (suggestedPlatform && feeds.platforms.value.some(p => p.code === suggestedPlatform && p.active)) {
          if (feeds.platform.value !== suggestedPlatform) {
            return feeds.switchPlatform(suggestedPlatform);
          }
          return feeds.onSearch({ preservePlatform: true });
        }
        return feeds.onSearch();
      };
      let pendingReturnPath = '';
      let pendingAuthPlatform = '';
      const consumeReturnPath = (tip = '正在返回原页面...') => {
        const target = typeof shop.sanitizeReturnPath === 'function' ? shop.sanitizeReturnPath(pendingReturnPath) : '';
        if (!target) return false;
        pendingReturnPath = '';
        pendingAuthPlatform = '';
        try {
          const url = new URL(global.location.href);
          url.searchParams.delete('redirect');
          global.history.replaceState(global.history.state, '', url.toString());
        } catch (_) {}
        if (tip) browser.showToast(tip);
        global.setTimeout(() => {
          if (typeof global.location?.replace === 'function') global.location.replace(target);
          else if (global.location) global.location.href = target;
        }, 350);
        return true;
      };
      const account = shop.createAccount({
        ref, api, session, getPlatforms: () => feeds ? feeds.platforms.value : [],
        copyText: browser.copyText, showToast: browser.showToast,
        onSearchKeyword: jumpToKeywordSearch,
        shouldBlockDirectJump: browser.shouldBlockDirectJump,
        composeCopyContent: browser.composeCopyContent,
        navigateCurrentWindow: browser.navigateCurrentWindow,
        onLoginSuccess: () => {
          if (pendingAuthPlatform && pendingReturnPath) return false;
          return consumeReturnPath('登录成功，正在返回原页面...');
        },
        onAuthorizedSuccess: platform => {
          if (!pendingReturnPath) return false;
          if (!pendingAuthPlatform || pendingAuthPlatform === platform) {
            return consumeReturnPath('授权已确认，正在返回原页面...');
          }
          return false;
        },
      });
      let initialized = false;
      let bottomObserver = null;
      let observerTimer = null;
      let walletRestore = null;
      const ime = shop.createImeGuard();
      const searchInputRef = ref(null);
      feeds = shop.createFeeds({
        ref, api, getScope: session.scope, showToast: browser.showToast,
      });
      const resolveImeModelRef = key => (key === 'nickname' ? account.formNickname : feeds.searchKeyword);
      const isUiEvent = ev => Boolean(ev && typeof ev === 'object' && ('target' in ev || 'type' in ev || 'preventDefault' in ev));
      const smartSearch = async (fromUiEvent = false) => {
        const inputRef = feeds.searchKeyword;
        const inputEl = searchInputRef.value;
        ime.syncElementToRef(inputRef, inputEl, fromUiEvent);
        if (inputEl && typeof inputEl.blur === 'function') {
          try { inputEl.blur(); } catch (_) {}
        }
        const raw = String(inputRef.value || '').trim();
        if (raw && typeof shop.extractInternalShareRoute === 'function') {
          const internalRoute = shop.extractInternalShareRoute(raw, global.location ? global.location.origin : '');
          if (internalRoute) {
            ime.clearElementAndRef(inputRef, inputEl);
            global.location.href = internalRoute;
            return;
          }
        }
        if (raw && typeof shop.detectLinkOrToken === 'function') {
          const detected = shop.detectLinkOrToken(raw);
          if (detected.isEtbShareWithTitle && detected.keyword) {
            ime.clearElementAndRef(inputRef, inputEl);
            browser.showToast('已提取分享文案中的商品名称，正在按性价比为您查找好价...');
            return jumpToKeywordSearch(detected.keyword, 'taobao');
          }
          if (detected.isLinkOrToken) {
            ime.clearElementAndRef(inputRef, inputEl);
            currentTab.value = 'user';
            account.universalPlatform.value = 'auto';
            account.universalInput.value = raw;
            scrollToTop();
            browser.showToast('已识别分享链接，正在为您查询好价并生成专属口令...');
            return account.handleUniversalConvert();
          }
        }
        return feeds.onSearch();
      };
      const onSearchGoods = ev => smartSearch(isUiEvent(ev));
      const clearSearch = () => {
        ime.clearElementAndRef(feeds.searchKeyword, searchInputRef.value);
        return feeds.clearSearch();
      };
      const onSearchKeydownEnter = event =>
        ime.onEnterKeydown(feeds.searchKeyword, searchInputRef.value, () => smartSearch(false), event);
      const onAuthInputEnter = (key, event) =>
        ime.onEnterKeydown(resolveImeModelRef(key), event && event.target, () => account.handleRegisterOrLogin(), event);
      const restoreAccount = () => {
        if (walletRestore) return walletRestore;
        walletRestore = account.fetchUserInfo().then(restored => {
          if (initialized && restored) {
            account.resumePendingAuthorization();
            if (currentTab.value === 'user' && account.isPromoterMode.value) return account.syncAndQueryOrders(false);
          }
        }).finally(() => { walletRestore = null; });
        return walletRestore;
      };
      const openGoodsDetail = item => {
        const code = shop.itemCode(item);
        if (!code) return;
        try {
          global.sessionStorage.setItem(`current_goods_summary:${session.scope()}:${code}`, JSON.stringify(item));
          global.sessionStorage.setItem(`easy_shop_last_active_tab:${session.scope()}`, currentTab.value);
        } catch (_) {}
        feeds.saveState();
        global.location.href = shop.buildDetailUrl(code);
      };
      const executeRefresh = async () => {
        if (currentTab.value === 'home') {
          await feeds.refreshGoods();
        } else if (currentTab.value === 'user') {
          await restoreAccount();
          if (account.isLoggedIn.value && account.isPromoterMode.value) await account.syncAndQueryOrders(false);
        }
      };
      let lastFeedFetchTime = 0;
      const triggerLoadFeed = () => {
        if (!initialized || currentTab.value !== 'home') return;
        if (feeds.loading.value || !feeds.hasMore.value || feeds.error.value) return;
        const now = Date.now();
        if (now - lastFeedFetchTime < 350) return;
        lastFeedFetchTime = now;
        feeds.loadGoods(false);
      };
      const handleGlobalScroll = () => {
        const document = global.document;
        const top = global.pageYOffset || document.documentElement.scrollTop || document.body.scrollTop || (document.scrollingElement ? document.scrollingElement.scrollTop : 0);
        const height = Math.max(document.documentElement.scrollHeight, document.body.scrollHeight, document.scrollingElement ? document.scrollingElement.scrollHeight : 0);
        const viewport = global.innerHeight || document.documentElement.clientHeight || document.body.clientHeight;
        const isScrollingDown = top > lastScrollTop;
        showBackToTop.value = top > 500;
        if (top <= 15) isHeaderHidden.value = false;
        else if (top - lastScrollTop > 5 && top > 50) isHeaderHidden.value = true;
        else if (top - lastScrollTop < -5) isHeaderHidden.value = false;
        lastScrollTop = Math.max(0, top);
        if (isScrollingDown && height - top - viewport < 300) {
          triggerLoadFeed();
        }
      };
      const setupBottomObserver = () => {
        if (typeof global.IntersectionObserver === 'undefined') return;
        bottomObserver = new global.IntersectionObserver(entries => {
          for (const entry of entries) {
            if (entry.isIntersecting && entry.target && entry.target.id === 'feedBottomSentinel' && currentTab.value === 'home') {
              triggerLoadFeed();
            }
          }
        }, { rootMargin: '250px' });
        observerTimer = global.setTimeout(() => {
          const sentinel = global.document.getElementById('feedBottomSentinel');
          if (sentinel) bottomObserver.observe(sentinel);
        }, 300);
      };
      const refreshAuthorization = () => {
        if (!global.document.hidden) {
          account.syncPromoterModeFromSession?.();
          account.refreshAuthorization();
        }
      };
      const handlePageShow = () => {
        feeds.syncGoodsPatches();
        refreshAuthorization();
      };
      onMounted(async () => {
        const params = new URLSearchParams(global.location.search);
        pendingReturnPath = typeof shop.sanitizeReturnPath === 'function' ? shop.sanitizeReturnPath(params.get('redirect')) : '';
        pendingAuthPlatform = (params.get('platform') || '').trim().toLowerCase();
        const urlInvite = params.get('invite_code') || '';
        if (urlInvite && session.savePendingInvite) session.savePendingInvite(urlInvite);
        account.formInviteCode.value = urlInvite || (session.pendingInvite ? session.pendingInvite() : '') || '';
        if (account.formInviteCode.value) account.isRegisterMode.value = true;
        if (params.get('tab') === 'user') {
          currentTab.value = 'user';
          try { global.sessionStorage.removeItem(`easy_shop_last_active_tab:${session.scope()}`); } catch (_) {}
        } else {
          currentTab.value = 'home';
          try { global.sessionStorage.removeItem(`easy_shop_last_active_tab:${session.scope()}`); } catch (_) {}
        }
        const boot = (async () => {
          await restoreAccount();
          await feeds.initialize(params);
          account.initializeOrderPlatform(params.get('platform'));
          initialized = true;
          account.resumePendingAuthorization();
          if (currentTab.value === 'user' && account.isLoggedIn.value && account.isPromoterMode.value) {
            account.syncAndQueryOrders(false);
          }
        })();
        global.addEventListener('pageshow', handlePageShow);
        global.addEventListener('focus', refreshAuthorization);
        global.document.addEventListener('visibilitychange', refreshAuthorization);
        global.addEventListener('scroll', handleGlobalScroll, { passive: true });
        setupBottomObserver();
        await boot;
      });
      onUnmounted(() => {
        global.removeEventListener('pageshow', handlePageShow);
        global.removeEventListener('focus', refreshAuthorization);
        global.document.removeEventListener('visibilitychange', refreshAuthorization);
        global.removeEventListener('scroll', handleGlobalScroll);
        global.clearTimeout(observerTimer);
        if (bottomObserver) bottomObserver.disconnect();
        feeds.dispose();
        account.dispose();
        browser.dispose();
      });
      watch(account.uid, () => {
        if (initialized) feeds.resetSession();
      });
      watch(feeds.platform, () => {
        isHeaderHidden.value = false; showBackToTop.value = false; lastScrollTop = 0;
      });
      const onClickHomeTab = () => {
        if (currentTab.value !== 'home') {
          currentTab.value = 'home';
          return;
        }
        if (feeds.activeKeyword.value) {
          clearSearch();
        } else {
          scrollToTop();
        }
      };
      watch(currentTab, newTab => {
        isHeaderHidden.value = false; showBackToTop.value = false; lastScrollTop = 0;
        global.scrollTo(0, 0);
        try {
          global.sessionStorage.removeItem(`easy_shop_last_active_tab:${session.scope()}`);
          const url = new URL(global.location.href);
          if (newTab === 'home') {
            pendingReturnPath = '';
            pendingAuthPlatform = '';
            url.searchParams.delete('tab');
            url.searchParams.delete('redirect');
            if (feeds.platform.value && feeds.platform.value !== 'all') url.searchParams.set('platform', feeds.platform.value);
            else url.searchParams.delete('platform');
            if (feeds.activeKeyword.value) url.searchParams.set('keyword', feeds.activeKeyword.value);
            else { url.searchParams.delete('keyword'); url.searchParams.delete('q'); }
          } else {
            url.searchParams.set('tab', newTab);
            url.searchParams.delete('keyword');
            url.searchParams.delete('q');
            if (newTab !== 'user') {
              pendingReturnPath = '';
              pendingAuthPlatform = '';
              url.searchParams.delete('platform');
              url.searchParams.delete('redirect');
            }
          }
          global.history.replaceState({ tab: newTab, scope: session.scope() }, '', url.toString());
        } catch (_) {}
        if (newTab === 'user') restoreAccount();
      });
      return {
        ...browser, ...account, ...feeds,
        searchInputRef,
        onSearchKeydownEnter, onAuthInputEnter,
        onSearchGoods, clearSearch,
        currentTab, onClickHomeTab, isHeaderHidden, showBackToTop, scrollToTop,
        executeRefresh,
        formatPhone: shop.formatPhone, formatMoney: shop.formatMoney,
        goodsKey: shop.goodsKey, openGoodsDetail,
      };
    },
  }).mount('#app');
})(globalThis);
