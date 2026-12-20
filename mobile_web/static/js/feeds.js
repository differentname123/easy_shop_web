// Unified curated deal feed controller with local-first search and on-demand full-network expansion.
(function (global) {
  'use strict';
  const shop = global.EasyShop = global.EasyShop || {};

  shop.createFeeds = function ({ ref, api, getScope = () => 'guest', showToast }) {
    const platforms = ref([]);
    const platformsError = ref(false);
    const filterPlatforms = ref([{ code: 'all', name: '全部', active: true }]);
    const platform = ref('all');

    const searchKeyword = ref('');
    const activeKeyword = ref('');
    const sortBy = ref('score');

    const goodsList = ref([]);
    const loading = ref(false);
    const hasMore = ref(true);
    const error = ref(false);
    const emptyMessage = ref('');

    const networkExpanded = ref(false);
    const networkPlatform = ref('');
    const networkGoodsList = ref([]);
    const networkLoading = ref(false);
    const networkHasMore = ref(false);
    const networkError = ref(false);
    const networkEmptyMessage = ref('');

    let page = 1;
    let networkPage = 1;
    let generation = 0;
    let platformGeneration = 0;
    let networkGeneration = 0;
    let disposed = false;
    let stateScope = getScope();

    const key = kind => `easy_shop_${kind}:${getScope()}`;
    const current = (gen, scope) => !disposed && gen === generation && scope === getScope();
    const store = (kind, value) => {
      try { global.sessionStorage.setItem(key(kind), JSON.stringify(value)); } catch (_) {}
    };
    const read = kind => {
      try { return JSON.parse(global.sessionStorage.getItem(key(kind)) || 'null'); } catch (_) { return null; }
    };
    const removeStored = kind => {
      try { global.sessionStorage.removeItem(key(kind)); } catch (_) {}
    };

    const platformName = (code = platform.value) => {
      if (!code || code === 'all') return '全平台';
      return platforms.value.find(item => item.code === code)?.name || code;
    };
    const networkPlatformName = () => platformName(networkPlatform.value || '');
    const isSearchablePlatform = item => Boolean(item && item.active && item.capabilities?.search !== false);
    const searchablePlatforms = () => platforms.value.filter(isSearchablePlatform);
    const hasMultipleActivePlatforms = () => platforms.value.filter(item => item.active).length > 1;

    const resolveTargetNetworkPlatform = preferred => {
      const available = searchablePlatforms();
      if (!available.length) return '';
      if (preferred && available.some(item => item.code === preferred)) return preferred;
      if (platform.value !== 'all') {
        return available.some(item => item.code === platform.value) ? platform.value : '';
      }
      return available[0].code;
    };
    const canExpandNetworkSearch = () => Boolean(activeKeyword.value && resolveTargetNetworkPlatform(networkPlatform.value));

    const resetNetworkState = () => {
      networkGeneration += 1;
      networkExpanded.value = false;
      networkPlatform.value = '';
      networkGoodsList.value = [];
      networkLoading.value = false;
      networkHasMore.value = false;
      networkError.value = false;
      networkEmptyMessage.value = '';
      networkPage = 1;
    };

    const loadPlatforms = async () => {
      if (disposed) return false;
      const gen = ++platformGeneration;
      try {
        const { ok, data } = await api.get('/api/home/platforms');
        if (disposed || gen !== platformGeneration) return false;
        if (!ok || data.status !== 'success' || !Array.isArray(data.data)) throw new Error('Invalid platforms');
        platforms.value = data.data
          .filter(item => item.code && item.code !== 'all')
          .map(item => ({ ...item, active: item.active === true }));
        filterPlatforms.value = [{ code: 'all', name: '全部', active: true }, ...platforms.value];
        platformsError.value = false;
        return true;
      } catch (_) {
        if (!disposed && gen === platformGeneration) platformsError.value = true;
        return false;
      }
    };

    const syncSearchToUrl = keyword => {
      try {
        const url = new URL(global.location.href);
        if (platform.value && platform.value !== 'all') url.searchParams.set('platform', platform.value);
        else url.searchParams.delete('platform');
        if (keyword) url.searchParams.set('keyword', keyword);
        else { url.searchParams.delete('keyword'); url.searchParams.delete('q'); }
        store('search_keyword', keyword);
        if (!keyword) removeStored('search_state');
        global.history.replaceState({ keyword, platform: platform.value, scope: getScope(), tab: 'home' }, '', url.toString());
      } catch (_) {}
    };

    const snapshotList = () => ({
      scope: stateScope,
      platform: platform.value,
      keyword: activeKeyword.value,
      sortBy: sortBy.value,
      list: [...goodsList.value],
      page,
      hasMore: hasMore.value,
      networkExpanded: networkExpanded.value,
      networkPlatform: networkPlatform.value,
      networkList: [...networkGoodsList.value],
      networkPage,
      networkHasMore: networkHasMore.value,
      networkEmptyMessage: networkEmptyMessage.value,
      scrollTop: global.pageYOffset || (global.document && global.document.documentElement ? global.document.documentElement.scrollTop : 0) || 0,
    });

    const saveState = () => {
      if (stateScope !== getScope() || disposed) return;
      const snapshot = snapshotList();
      store('return_state', snapshot);
      if (activeKeyword.value) store('search_state', snapshot);
    };

    const applySnapshot = cached => {
      stateScope = getScope();
      platform.value = cached.platform || 'all';
      activeKeyword.value = cached.keyword || '';
      sortBy.value = activeKeyword.value ? 'cost_performance' : 'score';
      goodsList.value = [...cached.list];
      page = cached.page || 1;
      hasMore.value = cached.hasMore !== false;
      loading.value = false;
      error.value = false;
      emptyMessage.value = '';
      networkExpanded.value = Boolean(activeKeyword.value && cached.networkExpanded);
      networkPlatform.value = networkExpanded.value ? (cached.networkPlatform || '') : '';
      networkGoodsList.value = networkExpanded.value && Array.isArray(cached.networkList) ? [...cached.networkList] : [];
      networkPage = networkExpanded.value ? (cached.networkPage || 1) : 1;
      networkHasMore.value = networkExpanded.value ? Boolean(cached.networkHasMore) : false;
      networkLoading.value = false;
      networkError.value = false;
      networkEmptyMessage.value = networkExpanded.value ? (cached.networkEmptyMessage || '') : '';
    };

    const loadGoods = async (isReset = false, isPullRefresh = false) => {
      if (stateScope !== getScope()) isReset = true;
      if (disposed || (!isReset && (loading.value || !hasMore.value || error.value))) return false;
      const gen = ++generation, scope = getScope();
      stateScope = scope;
      if (isReset) {
        page = 1;
        if (!isPullRefresh) goodsList.value = [];
        hasMore.value = true;
        error.value = false;
        emptyMessage.value = '';
      }
      sortBy.value = activeKeyword.value ? 'cost_performance' : 'score';
      const query = {
        platform: platform.value,
        keyword: activeKeyword.value,
        sort_by: sortBy.value,
        page,
        page_size: 20,
      };
      if (!isPullRefresh) loading.value = true;
      try {
        const response = await api.get(`/api/goods/list?${new URLSearchParams(query)}`);
        if (!current(gen, scope)) return false;
        const data = response.data;
        if (!response.ok || data.status !== 'success' || !Array.isArray(data.data)) {
          if (data && data.error_code === 'INVALID_ARGUMENT') {
            error.value = false;
            hasMore.value = false;
            emptyMessage.value = data.error_msg || '搜索关键词格式有误，请调整后重试';
            showToast(emptyMessage.value);
            return false;
          }
          error.value = true;
          showToast('加载好价商品失败，点击重试');
          return false;
        }
        error.value = false;
        emptyMessage.value = '';
        goodsList.value = shop.mergeGoods(isReset ? [] : goodsList.value, data.data);
        hasMore.value = Boolean(data.has_more);
        page = query.page + 1;
        saveState();
        return true;
      } catch (_) {
        if (current(gen, scope)) {
          error.value = true;
          showToast('网络连接异常，请重试');
        }
        return false;
      } finally {
        if (current(gen, scope) && !isPullRefresh) loading.value = false;
      }
    };

    const loadNetworkGoods = async (isReset = false) => {
      const targetPlat = resolveTargetNetworkPlatform(networkPlatform.value);
      if (!activeKeyword.value || !targetPlat || disposed) return false;
      if (!isReset && (networkLoading.value || !networkHasMore.value || networkError.value)) return false;
      networkPlatform.value = targetPlat;
      networkExpanded.value = true;
      const gen = ++networkGeneration, scope = getScope();
      if (isReset) {
        networkPage = 1;
        networkGoodsList.value = [];
        networkHasMore.value = true;
        networkError.value = false;
        networkEmptyMessage.value = '';
      }
      const query = {
        platform: targetPlat,
        keyword: activeKeyword.value,
        page: networkPage,
        page_size: 20,
      };
      networkLoading.value = true;
      try {
        const response = await api.get(`/api/home/search?${new URLSearchParams(query)}`);
        if (disposed || gen !== networkGeneration || scope !== getScope() || !networkExpanded.value) return false;
        const data = response.data;
        if (!response.ok || data.status !== 'success' || !Array.isArray(data.data)) {
          if (data && data.error_code === 'INVALID_ARGUMENT') {
            networkError.value = false;
            networkHasMore.value = false;
            networkEmptyMessage.value = data.error_msg || '搜索关键词格式有误，请调整后重试';
            showToast(networkEmptyMessage.value);
            return false;
          }
          networkError.value = true;
          showToast('加载全网商品失败，点击重试');
          return false;
        }
        networkError.value = false;
        const existingCodes = new Set(goodsList.value.map(shop.itemCode).filter(Boolean));
        const incoming = data.data.filter(item => {
          const code = shop.itemCode(item);
          return !code || !existingCodes.has(code);
        });
        networkGoodsList.value = shop.mergeGoods(isReset ? [] : networkGoodsList.value, incoming);
        networkHasMore.value = data.has_more !== undefined ? Boolean(data.has_more) : data.data.length >= 20;
        networkPage = query.page + 1;
        if (networkGoodsList.value.length === 0 && !networkHasMore.value) {
          networkEmptyMessage.value = data.data.length > 0
            ? '以上已是全部相关商品'
            : '暂无更多结果';
        } else {
          networkEmptyMessage.value = '';
        }
        saveState();
        return true;
      } catch (_) {
        if (!disposed && gen === networkGeneration && scope === getScope()) {
          networkError.value = true;
          showToast('全网搜索连接异常，请重试');
        }
        return false;
      } finally {
        if (gen === networkGeneration && scope === getScope()) networkLoading.value = false;
      }
    };

    const expandNetworkSearch = () => {
      if (!activeKeyword.value) return false;
      const target = resolveTargetNetworkPlatform(platform.value !== 'all' ? platform.value : networkPlatform.value);
      if (!target) {
        showToast('当前所选平台暂不支持全网搜索');
        return false;
      }
      networkPlatform.value = target;
      networkExpanded.value = true;
      return loadNetworkGoods(true);
    };

    const switchNetworkPlatform = code => {
      const target = platforms.value.find(item => item.code === code);
      if (!isSearchablePlatform(target)) {
        showToast('该平台暂不支持全网搜索');
        return false;
      }
      if (code === networkPlatform.value && networkExpanded.value) return false;
      networkPlatform.value = code;
      networkExpanded.value = true;
      return loadNetworkGoods(true);
    };

    const retryLoadNetworkGoods = () => {
      networkError.value = false;
      return loadNetworkGoods(networkGoodsList.value.length === 0);
    };

    const refreshGoods = async () => {
      if (disposed) return false;
      resetNetworkState();
      return loadGoods(true, true);
    };

    const retryLoad = () => {
      if (platformsError.value) return initialize(new URLSearchParams(global.location.search));
      error.value = false;
      return loadGoods(false);
    };

    const onSearch = options => {
      const preservePlatform = Boolean(options && options.preservePlatform);
      activeKeyword.value = searchKeyword.value.trim();
      if (!preservePlatform && platform.value !== 'all' && hasMultipleActivePlatforms()) {
        platform.value = 'all';
      }
      sortBy.value = activeKeyword.value ? 'cost_performance' : 'score';
      resetNetworkState();
      syncSearchToUrl(activeKeyword.value);
      global.scrollTo(0, 0);
      return loadGoods(true);
    };

    const clearSearch = () => {
      searchKeyword.value = '';
      return onSearch();
    };

    const switchPlatform = code => {
      if (code !== 'all' && !platforms.value.find(item => item.code === code)?.active) {
        showToast('该平台暂未接入或未配置');
        return false;
      }
      if (code === platform.value) return false;
      const preservedKeyword = (activeKeyword.value || searchKeyword.value || '').trim();
      generation += 1;
      platform.value = code;
      searchKeyword.value = preservedKeyword;
      activeKeyword.value = preservedKeyword;
      sortBy.value = preservedKeyword ? 'cost_performance' : 'score';
      resetNetworkState();
      syncSearchToUrl(preservedKeyword);
      global.scrollTo(0, 0);
      return loadGoods(true);
    };

    const isBackForwardNavigation = () => {
      try {
        const navEntries = global.performance && typeof global.performance.getEntriesByType === 'function'
          ? global.performance.getEntriesByType('navigation')
          : null;
        if (Array.isArray(navEntries) && navEntries[0] && navEntries[0].type === 'back_forward') {
          return true;
        }
        return Boolean(global.performance && global.performance.navigation && global.performance.navigation.type === 2);
      } catch (_) {
        return false;
      }
    };

    const initializeFeed = params => {
      const isExplicitReset = params.get('reset') === '1';
      const requestedPlat = (params.get('platform') || '').trim().toLowerCase();
      const validRequestedPlat = requestedPlat && requestedPlat !== 'all'
        ? (platforms.value.find(item => item.code === requestedPlat && item.active)?.code || 'all')
        : 'all';
      const tabParam = params.get('tab');
      const isMainTab = !tabParam || tabParam === 'home' || tabParam === 'boom';
      const urlKeyword = (params.get('keyword') || params.get('q') || '').trim();
      const canRestoreStoredSearch = !isExplicitReset && isMainTab && isBackForwardNavigation();
      let keyword = isExplicitReset
        ? ''
        : (urlKeyword || (canRestoreStoredSearch ? (read('search_keyword') || '') : '')).trim();
      if (!isMainTab) keyword = '';

      if (isExplicitReset || (!keyword && !isBackForwardNavigation())) {
        removeStored('search_keyword');
        removeStored('search_state');
      }
      if (isExplicitReset) {
        removeStored('return_state');
        platform.value = 'all';
        try {
          const url = new URL(global.location.href);
          url.searchParams.delete('reset');
          url.searchParams.delete('tab');
          url.searchParams.delete('keyword');
          url.searchParams.delete('q');
          url.searchParams.delete('platform');
          global.history.replaceState({ tab: 'home', scope: getScope() }, '', url.toString());
        } catch (_) {}
      } else {
        platform.value = validRequestedPlat;
      }

      if (keyword || !searchKeyword.value || activeKeyword.value) {
        searchKeyword.value = keyword;
      }
      activeKeyword.value = keyword;
      sortBy.value = keyword ? 'cost_performance' : 'score';
      resetNetworkState();

      const cached = isExplicitReset ? null : read(keyword ? 'search_state' : 'return_state');
      const platMatchesCache = !requestedPlat || (cached && cached.platform === validRequestedPlat);
      if (
        cached &&
        cached.scope === getScope() &&
        cached.keyword === keyword &&
        platMatchesCache &&
        Array.isArray(cached.list) &&
        (keyword || cached.list.length > 0)
      ) {
        applySnapshot(cached);
        const gen = ++generation, scope = getScope();
        global.setTimeout(() => {
          if (current(gen, scope)) global.scrollTo(0, cached.scrollTop || 0);
        }, 60);
        return;
      }
      return loadGoods(true);
    };

    const initialize = async params => {
      if (disposed) return;
      const scope = getScope(), gen = ++generation;
      loading.value = true;
      const loaded = await loadPlatforms();
      if (!current(gen, scope)) return;
      if (!loaded) {
        loading.value = false;
        error.value = true;
        return;
      }
      return initializeFeed(params);
    };

    const resetSession = () => {
      generation += 1;
      resetNetworkState();
      goodsList.value = [];
      loading.value = false;
      error.value = false;
      searchKeyword.value = '';
      activeKeyword.value = '';
      sortBy.value = 'score';
      platform.value = 'all';
      return initialize(new URLSearchParams(global.location.search));
    };

    const syncGoodsPatches = () => {
      if (disposed) return;
      const syncKey = `easy_shop_bfcache_sync:${getScope()}`;
      let payload = null;
      try {
        payload = JSON.parse(global.sessionStorage.getItem(syncKey) || 'null');
        if (payload) global.sessionStorage.removeItem(syncKey);
      } catch (_) {}
      const codes = Array.isArray(payload?.codes) ? payload.codes.filter(Boolean) : [];
      if (!payload || !codes.length) return;
      const codeSet = new Set(codes);
      const applyList = list => {
        if (!Array.isArray(list) || !list.length) return list;
        let changed = false;
        const next = payload.offPromotion
          ? list.filter(it => {
              const matched = Boolean(it && codeSet.has(shop.itemCode(it)));
              if (matched) changed = true;
              return !matched;
            })
          : list.map(it => {
              if (!it || !codeSet.has(shop.itemCode(it))) return it;
              changed = true;
              return { ...it, ...(payload.patch || {}) };
            });
        return changed ? next : list;
      };
      const nextMain = applyList(goodsList.value);
      if (nextMain !== goodsList.value) goodsList.value = nextMain;
      const nextNet = applyList(networkGoodsList.value);
      if (nextNet !== networkGoodsList.value) networkGoodsList.value = nextNet;
    };

    return {
      platforms, platformsError, filterPlatforms, platform, platformName, searchablePlatforms,
      searchKeyword, activeKeyword, sortBy,
      goodsList, loading, hasMore, error, emptyMessage,
      networkExpanded, networkPlatform, networkPlatformName, networkGoodsList,
      networkLoading, networkHasMore, networkError, networkEmptyMessage, canExpandNetworkSearch,
      loadPlatforms, loadGoods, refreshGoods, retryLoad, onSearch, clearSearch, switchPlatform,
      expandNetworkSearch, switchNetworkPlatform, loadNetworkGoods, retryLoadNetworkGoods,
      initializeFeed, initialize, resetSession, saveState, syncGoodsPatches,
      dispose: () => { disposed = true; generation += 1; platformGeneration += 1; networkGeneration += 1; },
    };
  };
})(globalThis);
