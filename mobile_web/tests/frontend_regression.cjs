'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '..');
const scripts = path.join(root, 'static', 'js');
const flush = async () => { for (let index = 0; index < 20; index += 1) await Promise.resolve(); };
const platformFixtures = [
  { code: 'pdd', name: '拼多多', active: true, authorization_required: true, capabilities: { orders: true, authorization: true } },
  { code: 'taobao', name: '淘宝', active: true, authorization_required: true, capabilities: { orders: true, authorization: true } },
  { code: 'jd', name: '京东', active: false },
];
const channelFixtures = [{ channel_type: 5, name: '适配器实时榜' }, { channel_type: 1, name: '适配器今日榜' }];

function harness({ url = 'https://shop.test/', saved = {}, sessionSaved = {}, clipboardFailure = false, useRealVue = false } = {}) {
  const requests = [], mounted = [], unmounted = [], copied = [], toasts = [], opened = [], scrolled = [];
  const listeners = new Map();
  const addListener = (name, callback) => {
    if (!listeners.has(name)) listeners.set(name, new Set());
    listeners.get(name).add(callback);
  };
  const removeListener = (name, callback) => listeners.get(name)?.delete(callback);
  const watchers = new Map(), timers = new Map();
  let timerId = 0, page;
  const storage = seed => {
    const values = new Map(Object.entries(seed || {}));
    return { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, String(value)), removeItem: key => values.delete(key) };
  };
  let ref = initial => {
    let value = initial;
    const target = {};
    Object.defineProperty(target, 'value', {
      get: () => value,
      set: next => {
        const previous = value;
        value = next;
        if (previous !== next && watchers.has(target)) Promise.resolve().then(() => watchers.get(target)(next, previous));
      },
    });
    return target;
  };
  const document = {
    documentElement: { scrollTop: 0, scrollHeight: 2000, clientHeight: 800 },
    body: { scrollTop: 0, scrollHeight: 2000, clientHeight: 800, appendChild() {}, removeChild() {} },
    addEventListener: addListener, removeEventListener: removeListener, getElementById: () => null,
    createElement: () => ({ value: '', select() {} }), execCommand: () => true,
  };
  const context = {
    URL, URLSearchParams, document,
    location: { href: url, search: new URL(url).search, origin: new URL(url).origin },
    history: { length: 1, replaceState() {}, pushState() {}, back() {} },
    localStorage: storage(saved), sessionStorage: storage(sessionSaved),
    pageYOffset: 0, innerHeight: 800, innerWidth: 375,
    addEventListener: addListener, removeEventListener: removeListener,
    scrollTo: (x, y) => scrolled.push([x, y]), open: url => opened.push(url),
    console: { warn() {}, error() {}, log() {} },
    setTimeout: (callback, delay) => { timers.set(++timerId, { callback, delay }); return timerId; },
    clearTimeout: id => timers.delete(id), setInterval: () => ++timerId, clearInterval() {},
    navigator: { userAgent: 'mobile', clipboard: { writeText: async text => { if (clipboardFailure) throw new Error('denied'); copied.push(text); } } },
    fetch: (url, options) => new Promise((resolve, reject) => requests.push({ url, options, resolve, reject })),
    Vue: {
      ref, computed: getter => ({ get value() { return getter(); } }),
      onMounted: callback => mounted.push(callback), onUnmounted: callback => unmounted.push(callback),
      watch: (target, callback) => watchers.set(target, callback),
      createApp: options => ({ mount() { page = options.setup(); } }),
    },
  };
  context.window = context;
  vm.createContext(context);
  if (useRealVue) {
    // Exercise production deep-reactive refs/computed without mounting a DOM application.
    const { createApp, onMounted, onUnmounted } = context.Vue;
    vm.runInContext(fs.readFileSync(path.join(scripts, 'vue.global.prod.js'), 'utf8'), context, { filename: 'vue.global.prod.js' });
    context.Vue = { ...context.Vue, createApp, onMounted, onUnmounted };
    ref = context.Vue.ref;
  }
  const load = (...names) => names.forEach(name => {
    if (name === 'group_help' && !(context.EasyShop && context.EasyShop.createGroupHelpRecsController)) {
      vm.runInContext(fs.readFileSync(path.join(scripts, 'group_help_recs.js'), 'utf8'), context, { filename: 'group_help_recs.js' });
    }
    vm.runInContext(fs.readFileSync(path.join(scripts, `${name}.js`), 'utf8'), context, { filename: `${name}.js` });
  });
  load('api', 'session', 'format', 'browser', 'feeds', 'account');
  const api = context.EasyShop.createApi();
  const session = context.EasyShop.createSessionStore();
  const makeFeeds = () => {
    const feed = context.EasyShop.createFeeds({ ref, api, getUid: () => '', getScope: session.scope, showToast: message => toasts.push(message) });
    // Direct controller tests have already loaded these explicit API fixtures. Composition tests exercise loading itself.
    feed.platforms.value = [...platformFixtures];
    feed.filterPlatforms.value = [{ code: 'all', name: '全部', active: true }, ...platformFixtures];
    return feed;
  };
  const makeAccount = (platforms = platformFixtures) => context.EasyShop.createAccount({ ref, api, session,
    getPlatforms: () => platforms, copyText: text => copied.push(text), showToast: message => toasts.push(message) });
  const summaryKey = goods => `current_goods_summary:${session.scope()}:${context.EasyShop.goodsKey(goods)}`;
  const feedKey = kind => `easy_shop_${kind}:${session.scope()}`;
  const finish = async (index, data, { status = 200 } = {}) => {
    assert.ok(requests[index], `Request ${index} exists`);
    requests[index].resolve({ ok: status >= 200 && status < 300, status, json: async () => data });
    await flush();
  };
  return { context, api, session, requests, mounted, unmounted, copied, timers, toasts, opened, scrolled,
    fire: (name, event) => [...(listeners.get(name) || [])].forEach(callback => callback(event)),
    load, makeFeeds, makeAccount, finish, summaryKey, feedKey, get page() { return page; } };
}
const goodsResponse = (id, hasMore = true) => ({ status: 'success', data: [{ item_code: id, platform: 'pdd' }], has_more: hasMore });
const user = (uid = 'A', token = 'token-A') => ({ uid, phone: '13800000000', nickname: uid, auth_token: token });

test('transport preserves HTTP errors and carries JSON and Bearer credentials', async () => {
  const h = harness();
  const pending = h.api.post('/example', { value: 1 }, { token: 'secret' });
  assert.equal(h.requests[0].options.headers.Authorization, 'Bearer secret');
  assert.equal(h.requests[0].options.headers['Content-Type'], 'application/json');
  assert.equal(h.requests[0].options.body, '{"value":1}');
  await h.finish(0, { detail: 'bad request' }, { status: 422 });
  const result = await pending;
  assert.equal(result.ok, false);
  assert.equal(result.status, 422);
  assert.equal(result.data.detail, 'bad request');
});

test('format and product identity helpers reject empty-key and duplicate item_code matches', () => {
  const { context: { EasyShop: shop } } = harness();
  assert.equal(shop.formatPhone('13800000000'), '138****0000');
  assert.equal(shop.formatMoney('1.2'), '1.20');
  assert.equal(shop.formatMoney('bad'), '0.00');
  assert.equal(shop.matchesGoodsSummary({ item_code: 'p1_A' }, { item_code: 'p1_B' }), false);
  assert.equal(shop.matchesGoodsSummary({ item_code: 'p1_A' }, { item_code: '' }), false);
  assert.equal(shop.matchesGoodsSummary({ item_code: 'p1_A', platform: 'pdd' }, { item_code: 'p1_A', platform: 'pdd' }), true);
  assert.equal(shop.itemCode({ item_code: ' p1_TB_TOKEN ' }), 'p1_TB_TOKEN');
  assert.equal(shop.buildDetailUrl({ item_code: 'p1_TB_TOKEN' }, { inviteCode: 'INV_1' }), '/detail?item=p1_TB_TOKEN&invite_code=INV_1');
  assert.equal(shop.buildDetailUrl({ item_code: '' }), '');
});

test('platform switch resets feed during loading and ignores older responses', async () => {
  const h = harness(), feed = h.makeFeeds();
  const old = feed.loadGoods(true);
  const latest = feed.switchPlatform('taobao');
  assert.equal(h.requests.length, 2);
  assert.equal(new URL(h.requests[1].url, 'https://shop.test').searchParams.get('platform'), 'taobao');
  await h.finish(1, goodsResponse('tb-1'));
  await latest;
  await h.finish(0, goodsResponse('all-stale'));
  await old;
  assert.equal(feed.platform.value, 'taobao');
  assert.equal(feed.goodsList.value[0].item_code, 'tb-1');
});

test('platform switch also invalidates an in-flight page append', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.loadGoods(true); await h.finish(0, goodsResponse('A'));
  const oldPage = feed.loadGoods(false);
  const sw = feed.switchPlatform('pdd');
  await h.finish(2, goodsResponse('B'));
  await sw;
  await h.finish(1, goodsResponse('late-A2'));
  await oldPage;
  assert.equal(feed.goodsList.value.length, 1);
  assert.equal(feed.goodsList.value[0].item_code, 'B');
});

test('a stale completion cannot hide the current loading state; append requests are deduplicated', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.loadGoods(true);
  feed.switchPlatform('taobao');
  await h.finish(0, goodsResponse('old'));
  assert.equal(feed.loading.value, true);
  await feed.loadGoods(false);
  assert.equal(h.requests.length, 2);
  await h.finish(1, goodsResponse('new'));
  assert.equal(feed.loading.value, false);
});

test('search commits a separate query so draft edits cannot corrupt pagination or snapshots', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.searchKeyword.value = 'A'; feed.onSearch();
  assert.equal(new URL(h.requests[0].url, 'https://shop.test').searchParams.get('sort_by'), 'cost_performance');
  await h.finish(0, goodsResponse('A1'));
  feed.searchKeyword.value = 'unsubmitted B'; feed.loadGoods(false);
  const query = new URL(h.requests[1].url, 'https://shop.test').searchParams;
  assert.equal(query.get('keyword'), 'A');
  assert.equal(query.get('page'), '2');
  assert.equal(query.get('sort_by'), 'cost_performance');
  await h.finish(1, goodsResponse('A2'));
  feed.saveState();
  const saved = JSON.parse(h.context.sessionStorage.getItem(h.feedKey('search_state')));
  assert.equal(saved.keyword, 'A');
  assert.equal(saved.list.length, 2);
  feed.onSearch();
  assert.equal(new URL(h.requests[2].url, 'https://shop.test').searchParams.get('page'), '1');
  assert.equal(new URL(h.requests[2].url, 'https://shop.test').searchParams.get('keyword'), 'unsubmitted B');
  await h.finish(2, goodsResponse('B1'));
});

test('business-error pagination retry requests the failed page instead of ending the feed', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.loadGoods(true); await h.finish(0, goodsResponse('A'));
  feed.loadGoods(false); await h.finish(1, { status: 'error' });
  assert.equal(feed.error.value, true);
  const retry = feed.retryLoad();
  assert.equal(h.requests.length, 3);
  assert.equal(h.requests[2].url, h.requests[1].url);
  await h.finish(2, goodsResponse('A2', false)); await retry;
  assert.equal(feed.goodsList.value.length, 2);
  await feed.loadGoods(false);
  assert.equal(h.requests.length, 3);
});

test('returning from detail restores committed list, page, terminal state and expanded network results', () => {
  const h = harness(), feed = h.makeFeeds();
  h.context.sessionStorage.setItem(h.feedKey('search_state'), JSON.stringify({
    scope: h.session.scope(),
    platform: 'all',
    keyword: 'A',
    list: [{ item_code: 'p1_A' }],
    page: 3,
    hasMore: false,
    networkExpanded: true,
    networkPlatform: 'pdd',
    networkList: [{ item_code: 'p1_NET_1' }],
    networkPage: 2,
    networkHasMore: true,
    scrollTop: 100,
  }));
  feed.initializeFeed(new URLSearchParams('keyword=A'));
  assert.equal(h.requests.length, 0);
  assert.equal(feed.searchKeyword.value, 'A');
  assert.equal(feed.sortBy.value, 'cost_performance');
  assert.equal(feed.hasMore.value, false);
  assert.equal(feed.networkExpanded.value, true);
  assert.equal(feed.networkPlatform.value, 'pdd');
  assert.equal(feed.networkGoodsList.value[0].item_code, 'p1_NET_1');
});

test('local-first search expands to full-network search at bottom, deduplicates, switches platform, paginates and guards stale responses', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.searchKeyword.value = '抽纸';
  const localP = feed.onSearch();
  const localReq = new URL(h.requests[0].url, 'https://shop.test');
  assert.equal(localReq.pathname, '/api/goods/list');
  assert.equal(localReq.searchParams.get('platform'), 'all');
  assert.equal(localReq.searchParams.get('sort_by'), 'cost_performance');
  await h.finish(0, { status: 'success', data: [{ item_code: 'p1_LOCAL_1', platform: 'pdd' }], has_more: false });
  await localP;
  assert.equal(feed.networkExpanded.value, false);
  assert.equal(feed.canExpandNetworkSearch(), true);

  // 点击查看更多全网商品 -> 在 all 下默认选中首个可搜平台 pdd，自动去重已在好价库的 p1_LOCAL_1
  const expandP = feed.expandNetworkSearch();
  const netUrl1 = new URL(h.requests[1].url, 'https://shop.test');
  assert.equal(netUrl1.pathname, '/api/home/search');
  assert.equal(netUrl1.searchParams.get('platform'), 'pdd');
  assert.equal(netUrl1.searchParams.get('keyword'), '抽纸');
  await h.finish(1, {
    status: 'success',
    data: [{ item_code: 'p1_LOCAL_1', platform: 'pdd' }, { item_code: 'p1_NET_PDD_1', platform: 'pdd' }],
    has_more: true,
  });
  await expandP;
  assert.equal(feed.networkExpanded.value, true);
  assert.deepEqual([...feed.networkGoodsList.value.map(i => i.item_code)], ['p1_NET_PDD_1']);

  // 加载第 2 页全网结果失败后可单独重试
  const page2Err = feed.loadNetworkGoods(false);
  await h.finish(2, { status: 'error' }, { status: 500 });
  await page2Err;
  assert.equal(feed.networkError.value, true);
  const retryNet = feed.retryLoadNetworkGoods();
  assert.equal(h.requests[3].url, h.requests[2].url);
  await h.finish(3, { status: 'success', data: [{ item_code: 'p1_NET_PDD_2', platform: 'pdd' }], has_more: false });
  await retryNet;
  assert.equal(feed.networkError.value, false);
  assert.equal(feed.networkHasMore.value, false);
  assert.deepEqual([...feed.networkGoodsList.value.map(i => i.item_code)], ['p1_NET_PDD_1', 'p1_NET_PDD_2']);

  // 全网区切换平台至淘宝；若旧请求尚未返回后清空搜索，旧全网响应必须被丢弃
  const switchTb = feed.switchNetworkPlatform('taobao');
  assert.equal(new URL(h.requests[4].url, 'https://shop.test').searchParams.get('platform'), 'taobao');
  const clearP = feed.clearSearch();
  assert.equal(feed.networkExpanded.value, false);
  assert.equal(feed.sortBy.value, 'score');
  await h.finish(4, { status: 'success', data: [{ item_code: 'p1_STALE_TB', platform: 'taobao' }], has_more: false });
  await switchTb;
  await h.finish(5, goodsResponse('SCORE-1', false));
  await clearP;
  assert.equal(feed.networkExpanded.value, false);
  assert.equal(feed.networkGoodsList.value.length, 0);
  assert.deepEqual([...feed.goodsList.value.map(i => i.item_code)], ['SCORE-1']);
});

test('platform metadata keeps unavailable platforms as non-querying placeholders', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.loadPlatforms();
  await h.finish(0, { status: 'success', data: [{ code: 'pdd', name: '拼多多', active: true }, { code: 'taobao', name: '淘宝', active: false }, { code: 'jd', name: '京东', active: false }] });
  feed.switchPlatform('jd');
  assert.equal(h.requests.length, 1);
  assert.equal(feed.platform.value, 'all');
  assert.equal(h.toasts.length, 1);
});

test('concurrent session restores use one request and logout invalidates its response', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } });
  const first = h.session.restore(h.api), second = h.session.restore(h.api);
  assert.equal(first, second);
  assert.equal(h.requests.length, 1);
  h.session.clear();
  await h.finish(0, { status: 'success', user: user() });
  assert.equal((await first).stale, true);
  assert.equal(h.context.localStorage.getItem('easy_shop_uid'), null);
});

test('logout prevents old profile and order responses from restoring private state', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
  account.isLoggedIn.value = true; account.uid.value = 'A';
  const profile = account.fetchUserInfo(), orders = account.syncAndQueryOrders();
  account.handleLogout();
  await h.finish(0, { status: 'success', user: user() });
  await h.finish(1, { status: 'success', data: { order_list: [{ order_sn: 'A-order' }] } });
  await Promise.all([profile, orders]);
  assert.equal(account.isLoggedIn.value, false);
  assert.equal(account.uid.value, '');
  assert.equal(account.userOrdersData.value.order_list.length, 0);
  assert.equal(h.context.localStorage.getItem('easy_shop_token'), null);
});

test('the latest account order date filter wins when responses arrive backwards', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
  account.isLoggedIn.value = true; account.uid.value = 'A';
  account.switchOrderDays(1); account.switchOrderDays(30);
  await h.finish(1, { status: 'success', data: { period: 30, order_list: [] } });
  await h.finish(0, { status: 'success', data: { period: 1, order_list: [] } });
  assert.equal(account.orderDays.value, 30);
  assert.equal(account.userOrdersData.value.period, 30);
  assert.equal(account.isSyncingOrders.value, false);
});

test('a newer login prevents an old restore from replacing the account', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
  account.fetchUserInfo();
  account.formPhone.value = '13800000000'; account.formPassword.value = 'password';
  const login = account.handleRegisterOrLogin();
  await h.finish(1, { status: 'success', user: { ...user('B', 'token-B'), promoter_mode: true } }); await login;
  await h.finish(0, { status: 'success', user: user('A', 'token-A') });
  assert.equal(account.uid.value, 'B');
  assert.equal(h.context.localStorage.getItem('easy_shop_token'), 'token-B');
  assert.equal(h.requests[2].options.headers.Authorization, 'Bearer token-B');
  await h.finish(2, { status: 'success', data: { order_list: [] } });
});

test('opening the account with a saved session queries orders after authentication settles', async () => {
  const h = harness({ url: 'https://shop.test/?tab=user', saved: { easy_shop_token: 'token-A' } });
  h.load('app'); h.mounted[0](); await flush();
  assert.equal(h.requests.filter(request => request.url === '/api/user/info').length, 1);
  const infoIndex = h.requests.findIndex(request => request.url === '/api/user/info');
  assert.equal(h.requests.filter(request => request.url.startsWith('/api/order/')).length, 0);
  await h.finish(infoIndex, { status: 'success', user: { ...user(), promoter_mode: true } });
  await h.finish(h.requests.findIndex(request => request.url === '/api/home/platforms'), { status: 'success', data: platformFixtures });
  await h.finish(h.requests.findIndex(request => request.url.startsWith('/api/goods/list')), goodsResponse('A'));
  const orderIndex = h.requests.findIndex(request => request.url.startsWith('/api/order/'));
  assert.ok(orderIndex >= 0);
  assert.equal(h.requests[orderIndex].options.headers.Authorization, 'Bearer token-A');
  await h.finish(orderIndex, { status: 'success', data: { order_list: [{ order_sn: 'restored-order' }] } });
  assert.equal(h.page.userOrdersData.value.order_list[0].order_sn, 'restored-order');
});

test('homepage card navigation preserves encrypted item code and omits plaintext product coordinates', () => {
  const h = harness(); h.load('app');
  h.page.openGoodsDetail({ item_code: 'p1_PDD_123', platform: 'pdd', name: 'A' });
  const query = new URL(h.context.location.href, 'https://shop.test').searchParams;
  assert.equal(query.get('item'), 'p1_PDD_123');
  assert.equal(query.get('goods_id'), null);
  assert.equal(query.get('goods_sign'), null);
  assert.equal(query.get('platform'), null);
  assert.equal(JSON.parse(h.context.sessionStorage.getItem(h.summaryKey({ item_code: 'p1_PDD_123' }))).name, 'A');
});

test('detail rejects another product cache and a saved phone alone is not a session', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_B&uid=untrusted', saved: { easy_shop_phone: '13800000000', easy_shop_uid: 'old' } });
  h.context.sessionStorage.setItem(h.summaryKey({ item_code: 'p1_B' }), JSON.stringify({ item_code: 'p1_A', platform: 'pdd' }));
  h.load('detail'); const init = h.mounted[0](); await flush();
  assert.equal(h.page.goods.value, null);
  assert.equal(h.page.isLoggedIn.value, false);
  assert.equal(h.page.uid.value, '');
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests.filter(request => request.options.method === 'POST').length, 0);
  assert.equal(new URL(h.requests[0].url, 'https://shop.test').searchParams.get('item_code'), 'p1_B');
  await h.finish(0, { status: 'success', data: { item_code: 'p1_B', platform: 'pdd', name: 'B' } }); await init;
  assert.equal(h.page.goods.value.item_code, 'p1_B');
});

test('detail uses verified UID, converts only on demand and deduplicates concurrent actions', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A&uid=untrusted', saved: { easy_shop_token: 'token-A', easy_shop_phone: '13800000000', easy_shop_uid: 'A' } });
  h.load('detail'); const init = h.mounted[0]();
  const info = h.requests.findIndex(request => request.url === '/api/user/info');
  const detail = h.requests.findIndex(request => request.url.startsWith('/api/home/detail'));
  await h.finish(info, { status: 'success', user: { ...user(), promoter_mode: true } });
  await h.finish(detail, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd', name: 'A', price: 10 } }); await init;
  assert.equal(h.page.uid.value, 'A');
  assert.equal(h.requests.filter(request => request.options.method === 'POST').length, 0);
  const first = h.page.handleCopyPromoteLink(), second = h.page.handleCopyPromoteLink(); await flush();
  const conversions = h.requests.filter(request => request.url === '/api/promote/convert');
  assert.equal(conversions.length, 1);
  const convBody = JSON.parse(conversions[0].options.body);
  assert.equal(convBody.uid, 'A');
  assert.equal(convBody.item_code, 'p1_A');
  assert.equal(convBody.goods_id, undefined);
  assert.equal(convBody.goods_sign, undefined);
  await h.finish(h.requests.indexOf(conversions[0]), { status: 'success', final_link: 'https://buy.test/A', command_text: 'command-A' });
  await Promise.all([first, second]);
  const repeat = h.page.handleCopyPromoteLink(); await flush();
  const refreshed = h.requests.filter(request => request.url === '/api/promote/convert');
  assert.equal(refreshed.length, 2, 'a completed conversion is not cached');
  assert.equal(refreshed[1].options.body, conversions[0].options.body);
  await h.finish(h.requests.indexOf(refreshed[1]), { status: 'success', final_link: 'https://buy.test/fresh-A', command_text: 'fresh-command-A' });
  await repeat;
  assert.equal(h.copied[0], 'command-A');
  assert.equal(h.copied.at(-1), 'fresh-command-A');
});

test('detail fallback links are usable but not cached as a successful activation', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A' });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd', name: 'A' } }); await init;
  const first = h.page.handleCopyPromoteLink(); await flush();
  await h.finish(1, { status: 'success', is_fallback: true, final_link: 'https://goods.test/A' }); await first;
  const second = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(h.requests.length, 3);
  assert.equal(JSON.parse(h.requests[2].options.body).uid, null);
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/A' }); await second;
});

test('detail retries retain the summary and ignore superseded detail responses', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A' });
  h.context.sessionStorage.setItem(h.summaryKey({ item_code: 'p1_A' }), JSON.stringify({ item_code: 'p1_A', platform: 'pdd', name: 'summary' }));
  h.load('detail'); const init = h.mounted[0]();
  assert.equal(h.page.goods.value.name, 'summary');
  await h.finish(0, { status: 'error' }); await init;
  assert.equal(h.page.goods.value.name, 'summary');
  h.page.retryLoadDeepDetail(); h.page.retryLoadDeepDetail();
  await h.finish(2, { status: 'success', data: { item_code: 'p1_A', name: 'latest', carousel_images: ['one', 'two'] } });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_A', name: 'stale' } });
  assert.equal(h.page.goods.value.name, 'latest');
  assert.equal(h.page.carouselList.value.length, 2);
  assert.equal(h.page.detailError.value, false);
});

test('clipboard denial falls back and mobile purchase launches schema cleanly without 800ms race timer', async () => {
  const h = harness({ clipboardFailure: true });
  const browser = h.context.EasyShop.createBrowserTools({ ref: h.context.Vue.ref });
  await browser.copyText('text');
  assert.equal(browser.toastMessage.value, '已复制到剪贴板');
  const navInfo = browser.jumpToLink({ schema_url: 'pdd://goods/A', final_link: 'https://buy.test/A' });
  assert.equal(navInfo.mode, 'schema');
  assert.equal(navInfo.target, 'https://buy.test/A');
  const initial = [...h.timers.values()].find(timer => timer.delay === 400); initial.callback();
  assert.equal(h.context.location.href, 'pdd://goods/A');
  assert.equal([...h.timers.values()].some(timer => timer.delay === 800), false, 'never races iOS confirmation dialog with an 800ms forced redirect');
  browser.dispose();
});

test('sign-only goods retain distinct encrypted keys and deduplicate without changing paging offsets', async () => {
  const h = harness(), feed = h.makeFeeds(), shop = h.context.EasyShop;
  const first = { item_code: 'p1_pdd_sign_A', platform: 'pdd' };
  const second = { item_code: 'p1_pdd_sign_B', platform: 'pdd' };
  assert.notEqual(shop.goodsKey(first), shop.goodsKey(second));
  assert.equal(shop.matchesGoodsSummary(first, { item_code: 'p1_pdd_sign_A' }), true);
  assert.equal(shop.matchesGoodsSummary(first, { item_code: '' }), false);
  feed.loadGoods(true);
  await h.finish(0, { status: 'success', data: [first, second], has_more: true });
  feed.loadGoods(false);
  await h.finish(1, { status: 'success', data: [first, { item_code: 'p1_pdd_sign_C', platform: 'pdd' }], has_more: true });
  assert.equal(feed.goodsList.value.length, 3);
  feed.loadGoods(false);
  assert.equal(new URL(h.requests[2].url, 'https://shop.test').searchParams.get('page'), '3');
  await h.finish(2, { status: 'success', data: [], has_more: false });
  const source = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.equal((source.match(/:key="goodsKey\(item\)"/g) || []).length, 2);
});

test('a removed detail session cannot copy or reuse an old personalized conversion', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A', saved: { easy_shop_token: 'token-A' } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', user: user() });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd', name: 'A' } }); await init;
  const personalized = h.page.handleCopyPromoteLink(); await flush();
  h.context.localStorage.removeItem('easy_shop_token');
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/personal-A', command_text: 'private-A' });
  await personalized;
  assert.equal(h.copied.length, 0);
  const anonymous = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(JSON.parse(h.requests[3].options.body).uid, null);
  await h.finish(3, { status: 'success', final_link: 'https://buy.test/guest' }); await anonymous;
  assert.equal(h.page.isLoggedIn.value, false);
});

test('homepage shared script dependencies exist and toast is outside the authorization backdrop', () => {
  const source = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const dependencies = [...source.matchAll(/<script src="\/static\/js\/([^"]+)"/g)].map(match => match[1].split('?')[0]);
  for (const name of dependencies) assert.equal(fs.existsSync(path.join(scripts, name)), true, name);
  assert.ok(dependencies.indexOf('api.js') < dependencies.indexOf('app.js'));
  assert.ok(dependencies.indexOf('account.js') < dependencies.indexOf('app.js'));
  const backdrop = source.indexOf('class="modal-backdrop"');
  const loader = source.indexOf('class="toast-box"');
  const between = source.slice(backdrop, loader);
  const divStarts = (between.match(/<div\b/g) || []).length;
  const divEnds = (between.match(/<\/div>/g) || []).length;
  assert.equal(divStarts, divEnds, 'authorization backdrop is closed before the global loader and toast');
});

test('detail HTML loads shared dependencies and the external controller exactly once', () => {
  const source = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const dependencies = [...source.matchAll(/<script src="\/static\/js\/([^"]+)"/g)].map(match => match[1].split('?')[0]);
  for (const name of dependencies) assert.equal(fs.existsSync(path.join(scripts, name)), true, name);
  assert.equal(dependencies.filter(name => name === 'detail.js').length, 1);
  assert.ok(dependencies.indexOf('session.js') < dependencies.indexOf('detail.js'));
  assert.ok(dependencies.indexOf('browser.js') < dependencies.indexOf('detail.js'));
  assert.equal(source.includes('const { createApp, ref, computed, onMounted } = Vue;'), false);
  assert.equal(source.includes('service_guarantees'), false);
  assert.equal(source.includes('specs-table'), false);
});

test('homepage and detail use one asset version to avoid mixing stale session and new controllers', () => {
  const versions = new Set();
  for (const page of ['index.html', 'detail.html']) {
    const source = fs.readFileSync(path.join(root, 'static', page), 'utf8');
    const urls = [...source.matchAll(/(?:src|href)="(\/static\/(?:js|css)\/[^\"]+)"/g)].map(match => new URL(match[1], 'https://offline.test'));
    assert.ok(urls.length > 4);
    for (const url of urls) {
      assert.ok(url.searchParams.get('v'), url.pathname);
      versions.add(url.searchParams.get('v'));
    }
  }
  assert.equal(versions.size, 1);
});

test('a transient profile server failure does not erase a valid saved token', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } });
  const pending = h.session.restore(h.api);
  await h.finish(0, { error_msg: 'database unavailable' }, { status: 503 });
  assert.equal((await pending).unavailable, true);
  assert.equal(h.session.token(), 'token-A');
  const retry = h.session.restore(h.api);
  await h.finish(1, { detail: 'expired' }, { status: 401 });
  assert.equal((await retry).invalid, true);
  assert.equal(h.session.token(), '');
});

test('platform metadata can add a test platform without changing the list controller', async () => {
  const h = harness(), feed = h.makeFeeds();
  const loading = feed.loadPlatforms();
  await h.finish(0, { status: 'success', data: [
    { code: 'pdd', name: '拼多多', active: true },
    { code: 'fixture', name: '测试替身', active: true },
  ] });
  await loading;
  assert.equal(feed.filterPlatforms.value.find(item => item.code === 'fixture').active, true);
  const query = feed.switchPlatform('fixture');
  assert.equal(new URL(h.requests[1].url, 'https://shop.test').searchParams.get('platform'), 'fixture');
  await h.finish(1, { status: 'success', data: [], has_more: false });
  await query;
});

test('manual order refresh does not claim an unfinished background sync succeeded', async () => {
  const h = harness(), account = h.makeAccount();
  h.session.saveUser(user());
  account.isLoggedIn.value = true;
  account.uid.value = 'A';
  const query = account.syncAndQueryOrders(true);
  await h.finish(0, { status: 'success', data: { sync_status: 'running', order_list: [] } });
  await query;
  assert.equal(h.toasts.at(-1), '已刷新本地订单，后台同步进行中');
});

test('summary identity uses opaque item_code and preserves known zero coupon values', () => {
  const shop = harness().context.EasyShop;
  assert.equal(shop.matchesGoodsSummary(
    { item_code: 'p1_SIGN_B' }, { item_code: 'p1_SIGN_A' }), false);
  assert.equal(shop.itemCode({ goods_id: '0', goods_sign: 'SIGN_A' }), '');
  assert.notEqual(shop.goodsKey({ item_code: 'p1_A' }), shop.goodsKey({ item_code: 'p1_B' }));
  assert.equal(shop.promotionPayload({ item_code: 'p1_A', price: 0, coupon_amount: 0, saved_price: 10 }, '').coupon_amount, 0);
});

test('scroll anchoring is disabled in CSS and app.js enforces sentinel tab-isolation', () => {
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  assert.ok(css.includes('overflow-anchor: none'), 'CSS disables scroll anchoring');
  assert.ok(css.includes('#feedBottomSentinel'), 'CSS includes sentinel selector for overflow-anchor');

  const appSource = fs.readFileSync(path.join(scripts, 'app.js'), 'utf8');
  assert.ok(appSource.includes("entry.target.id === 'feedBottomSentinel' && currentTab.value === 'home'"),
    'app.js isolates feed sentinel to main home tab');
  assert.ok(appSource.includes('lastFeedFetchTime'),
    'app.js enforces cooldown on automatic bottom feed fetches');
});

test('visual fixes: single unified feed header removes channel scroller and sort bar', () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');

  assert.equal(indexHtml.includes('channel-scroller'), false, 'leaderboard channel bar removed from UI');
  assert.equal(indexHtml.includes('sort-bar'), false, 'extra sort bar removed from UI');
  assert.ok(indexHtml.includes('v-if="showValueGuide && !activeKeyword"'), 'guide strip hides cleanly during search');

  assert.ok(css.includes('.tab-page.tab-home'), 'CSS defines single feed padding');
  assert.ok(css.includes('var(--safe-top)'), 'CSS uses safe-top for top header');
});

test('visual fixes: unified tab has flame icon, clear search button, and disabled platform badges', () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');

  assert.ok(indexHtml.includes('d="M13.5.67s.74 2.65.74 4.8'), 'Main deal tab bar uses flame SVG icon');
  assert.ok(indexHtml.includes('clearSearch'), 'Unified feed includes clear search button');
  assert.ok(indexHtml.includes('plat-chip-badge'), 'Platform chip includes badge');
  assert.ok(css.includes('.plat-chip[aria-disabled="true"]'), 'CSS defines disabled state styling for unavailable platform');
});

test('clearSearch clears keyword and reloads default curated feed sorted by score', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.searchKeyword.value = '蓝牙耳机';
  const searchPromise = feed.onSearch();
  assert.equal(new URL(h.requests[0].url, 'https://shop.test').searchParams.get('keyword'), '蓝牙耳机');
  assert.equal(new URL(h.requests[0].url, 'https://shop.test').searchParams.get('sort_by'), 'cost_performance');
  await h.finish(0, { status: 'success', data: [], has_more: false });
  await searchPromise;

  const resetPromise = feed.clearSearch();
  assert.equal(feed.searchKeyword.value, '');
  assert.equal(new URL(h.requests[1].url, 'https://shop.test').searchParams.get('keyword'), '');
  assert.equal(new URL(h.requests[1].url, 'https://shop.test').searchParams.get('sort_by'), 'score');
  await h.finish(1, { status: 'success', data: [], has_more: false });
  await resetPromise;
});

test('visual fixes: avatar error fallback, receipt order icon, and orderDays 0 message', () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const accountJs = fs.readFileSync(path.join(scripts, 'account.js'), 'utf8');

  // Avatar error fallback
  assert.ok(accountJs.includes('DEFAULT_AVATAR'), 'account.js defines inline SVG DEFAULT_AVATAR');
  assert.ok(accountJs.includes('handleAvatarError'), 'account.js exports handleAvatarError');
  assert.ok(indexHtml.includes('handleAvatarError'), 'index.html attaches handleAvatarError to user avatar');

  // Order icon is receipt (path with M19 3H5... 10H7v-2h10v2...)
  assert.ok(indexHtml.includes('10H7v-2h10v2zm0-4H7V7h10v2zm0 8H7v-2h10v2z'), 'Order section title uses receipt SVG icon');

  // PDD badge is CSS badge matching Taobao and JD
  assert.ok(indexHtml.includes('class="auth-platform-icon" :class="p.code"'), 'all authorization cards reuse the CSS text badge');
  assert.ok(indexHtml.includes('p.name.slice(0, 1)'), 'the adapter descriptor supplies each platform badge');

  // orderDays === 0 empty state
  assert.ok(indexHtml.includes("orderDays === 0 ? '全部历史暂无出单记录"), 'Empty order message correctly addresses all-history (0 days)');
});

test('visual fixes: detail page safe-top, word break, preserved platform badge, and gallery flow', () => {
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const detailCss = fs.readFileSync(path.join(root, 'static', 'css', 'detail.css'), 'utf8');
  const detailJs = fs.readFileSync(path.join(scripts, 'detail.js'), 'utf8');

  // Safe area on detail navbar and container
  assert.ok(detailCss.includes('height: calc(48px + var(--safe-top));'), 'Detail nav bar uses safe-top');
  assert.ok(detailCss.includes('padding-top: calc(48px + var(--safe-top));'), 'Detail container offsets content by safe-top');

  // Word breaking
  assert.ok(detailCss.includes('overflow-wrap: break-word;'), 'Detail h1 title uses overflow-wrap: break-word');

  // Unused footer and redundant detail blocks removed; platform badge preserved
  assert.ok(!detailHtml.includes('.detail-fixed-footer') && !detailCss.includes('.detail-fixed-footer'), 'Dead .detail-fixed-footer CSS removed');
  assert.ok(detailHtml.includes('class="plat-badge"'), 'Detail preserves platform badge');
  assert.equal(detailHtml.includes('shop-ratings-strip'), false);
  assert.equal(detailHtml.includes('service-guarantees-grid'), false);
  assert.equal(detailHtml.includes('specs-table'), false);

  // Gallery flow uses detailGalleryList to avoid hero image duplication
  assert.ok(detailJs.includes('detailGalleryList'), 'detail.js exports detailGalleryList');
  assert.ok(detailHtml.includes('detailGalleryList'), 'detail.html iterates over detailGalleryList');
});

test('formatSales produces universal sales text across multi-platform formats', () => {
  const shop = harness().context.EasyShop;
  assert.equal(shop.formatSales('1869'), '已售 1869');
  assert.equal(shop.formatSales('已拼 1869'), '已售 1869');
  assert.equal(shop.formatSales('已拼10万+'), '已售 10万+');
  assert.equal(shop.formatSales('月销 2000'), '月销 2000');
  assert.equal(shop.formatSales('热销1000件'), '热销1000件');
  assert.equal(shop.formatSales('100+'), '已售 100+');
  assert.equal(shop.formatSales('0'), '');
  assert.equal(shop.formatSales(''), '');
  assert.equal(shop.formatSales(null), '');
});

test('goods card layout removes verification noise, gates guest commission, showcases real value savings, and avoids weak copy', () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');

  // No hardcoded "已拼" in index.html or detail.html; detail keeps formatSales while thumbnail cards focus on clear savings & value
  assert.ok(!indexHtml.includes("'已拼 '"), 'index.html no longer hardcodes 已拼');
  assert.ok(!detailHtml.includes('已拼 {{'), 'detail.html no longer hardcodes 已拼');
  assert.ok(detailHtml.includes('formatSales(goods.sales_tip)'), 'detail.html still uses formatSales');
  assert.equal(indexHtml.includes('meta-row'), false, 'index.html removes .meta-row from thumbnail cards');
  assert.equal(indexHtml.includes('verified-badge'), false, 'index.html removes泛滥的价格核验角标');
  assert.equal(indexHtml.includes('价格核验'), false, 'index.html removes 价格核验 label');
  assert.equal(indexHtml.includes('好价库已全部展示'), false, 'index.html avoids self-diminishing exhausted-pool copy');
  assert.equal(indexHtml.includes('好价库暂未收录'), false, 'index.html avoids weak missing-library phrasing');

  // Platform badges preserved on Home & Boom grids, with clean value labels, compare anchor, and login-gated commission pills
  assert.equal((indexHtml.match(/<div class="goods-thumb-wrap">[\s\S]*?class="plat-badge"/g) || []).length, 2,
    'both Home and Boom product cards preserve platform badge');
  assert.equal((indexHtml.match(/v-else-if="item\.has_coupon && item\.coupon_amount > 0"/g) || []).length, 2,
    'both Home and Boom product cards render exclusive deal-highlight or coupon tag');
  assert.equal((indexHtml.match(/<span class="price-label">\{\{ item\.price_label/g) || []).length, 2,
    'both Home and Boom product cards display semantic price label (券后/特惠)');
  assert.equal((indexHtml.match(/v-if="isLoggedIn && isPromoterMode && Number\(item\.commission_amount\) > 0" class="card-commission-pill"/g) || []).length, 2,
    'both Home and Boom product cards show commission pill only when promoter mode is enabled');
  assert.equal((indexHtml.match(/v-else-if="item\.trust_note" class="card-trust-pill"/g) || []).length, 2,
    'both Home and Boom product cards show subtle trust note for guests');
  assert.equal((indexHtml.match(/Number\(item\.compare_price\) > Number\(item\.display_price \?\? item\.price\)/g) || []).length, 2,
    'both Home and Boom product cards support controlled compare anchor');
  assert.equal((indexHtml.match(/formatMoney\(item\.display_price \?\? item\.price\)/g) || []).length, 2,
    'both Home and Boom product cards render display_price with official price fallback');
  assert.equal((groupHelpHtml.match(/formatMoney\(deal\.display_price \?\? deal\.price\)/g) || []).length, 3,
    'all 3 group_help recommendation card lists render display_price with official price fallback');
  assert.ok(!indexHtml.includes('单件券后') && !indexHtml.includes('预估佣 '), 'index.html removes legacy 券后/预估佣 labels');
  assert.equal(indexHtml.includes('goods-action-btn'), false, 'index.html removes redundant goods-action-btn');
  assert.equal(indexHtml.includes('deal-time-badge'), false, 'index.html removes deal-time-badge');
  assert.equal(indexHtml.includes('预估推广佣金'), false, 'index.html hides legacy product-level commission labels');
  assert.equal(indexHtml.includes('rebate-tag'), false, 'index.html removes legacy commission tags');
  assert.equal(css.includes('.goods-action-btn'), false, 'CSS removes dead goods-action-btn');
  assert.equal(css.includes('.verified-badge'), false, 'CSS removes dead .verified-badge');
  assert.equal(css.includes('.rebate-tag'), false, 'CSS removes dead rebate-tag');
  assert.equal(css.includes('.meta-row'), false, 'CSS removes dead .meta-row');
  assert.ok(css.includes('.card-commission-pill'), 'CSS defines .card-commission-pill');
  assert.ok(css.includes('.card-trust-pill'), 'CSS defines .card-trust-pill');
  assert.ok(css.includes('.price-original-row'), 'CSS defines .price-original-row');
  assert.ok(css.includes('font-size: 13px;') && css.includes('-webkit-line-clamp: 2;'), 'CSS enlarges deal-highlight-text to prominent 2-line badge');
  assert.ok(css.includes('.goods-footer'), 'CSS defines goods-footer layout');
  assert.ok(css.includes('.coupon-tag .tag-badge'), 'CSS defines dual-tone coupon badge');
});

for (const [field, changed, payloadField] of [
  ['price', 12, 'price'],
  ['name', 'updated title', 'title'],
  ['coupon_amount', 3, 'coupon_amount'],
  ['item_code', 'p1_B', 'item_code'],
]) {
  test(`detail does not merge an in-flight conversion after ${field} changes`, async () => {
    const h = harness({ url: 'https://shop.test/detail?item=p1_A' });
    h.load('detail'); const init = h.mounted[0]();
    await h.finish(0, { status: 'success', data: {
      item_code: 'p1_A', platform: 'pdd', name: 'A', price: 10,
      coupon_amount: 0, saved_price: 5,
    } }); await init;
    const first = h.page.handleCopyPromoteLink(); await flush();
    assert.equal(JSON.parse(h.requests[1].options.body).coupon_amount, 0, 'a known zero coupon is preserved');
    h.page.goods.value = { ...h.page.goods.value, [field]: changed };
    const second = h.page.handleCopyPromoteLink(); await flush();
    assert.equal(h.requests.length, 3, 'a different complete payload starts another request');
    assert.equal(JSON.parse(h.requests[2].options.body)[payloadField], changed);
    const samePayload = h.page.handleCopyPromoteLink(); await flush();
    assert.equal(h.requests.length, 3, 'the new identical pending payload still merges');
    await h.finish(1, { status: 'success', final_link: 'https://buy.test/stale', command_text: 'stale-command' });
    await first;
    assert.equal(h.copied.length, 0, 'the superseded payload cannot copy stale command text');
    assert.equal(h.page.smartLoading.value.visible, true, 'a stale completion cannot stop current loading');
    await h.finish(2, { status: 'success', final_link: 'https://buy.test/latest', command_text: 'latest-command' });
    await Promise.all([second, samePayload]);
    assert.deepEqual(h.copied, ['latest-command', 'latest-command']);
    assert.equal(h.page.smartLoading.value.visible, false);
  });
}

test('guest purchase and copy ignore share-page UID and stored identity without a verified session', async () => {
  const h = harness({
    url: 'https://shop.test/detail?item=p1_A&uid=SHARER&shareUid=SHARER',
    saved: { easy_shop_uid: 'OLD-ACCOUNT', easy_shop_phone: '13800000000' },
  });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd', name: 'A', price: 10 } }); await init;
  assert.equal(h.page.isLoggedIn.value, false);
  assert.equal(h.page.uid.value, '');
  assert.equal(h.requests.length, 1, 'viewing a shared page does not trigger conversion');
  const buy = h.page.handleJumpToBuy(), copy = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(h.requests.length, 2, 'purchase and copy merge the same pending guest payload');
  assert.equal(JSON.parse(h.requests[1].options.body).uid, null, 'the backend selects the default station promotion position');
  assert.equal(h.requests[1].options.headers.Authorization, undefined);
  await h.finish(1, { status: 'success', final_link: 'https://buy.test/default', command_text: 'guest-command' });
  await Promise.all([buy, copy]);
  assert.deepEqual(h.copied, ['guest-command', 'guest-command']);
  const navigation = [...h.timers.values()].find(timer => timer.delay === 400);
  assert.ok(navigation, 'guest purchase schedules navigation just like a signed-in purchase');
  navigation.callback();
  assert.equal(h.context.location.href, 'https://buy.test/default');
});

test('switching the saved token verifies the new account and isolates pending conversion responses', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A&uid=SHARER', saved: { easy_shop_token: 'token-A' } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', user: { ...user(), promoter_mode: true } });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd', name: 'A' } }); await init;
  const oldAccount = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(JSON.parse(h.requests[2].options.body).uid, 'A');
  h.context.localStorage.setItem('easy_shop_token', 'token-B');
  const newAccount = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(h.requests[3].url, '/api/user/info');
  assert.equal(h.requests[3].options.headers.Authorization, 'Bearer token-B');
  assert.equal(h.requests.filter(request => request.url === '/api/promote/convert').length, 1,
    'the new token cannot convert as the old UID while verification is pending');
  await h.finish(3, { status: 'success', user: { ...user('B', 'token-B'), promoter_mode: true } });
  assert.equal(JSON.parse(h.requests[4].options.body).uid, 'B');
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/private-A', command_text: 'private-A' }); await oldAccount;
  assert.equal(h.copied.length, 0);
  assert.equal(h.page.smartLoading.value.visible, true);
  await h.finish(4, { status: 'success', final_link: 'https://buy.test/private-B', command_text: 'private-B' }); await newAccount;
  assert.equal(h.page.uid.value, 'B');
  assert.deepEqual(h.copied, ['private-B']);
});

test('changing only the session token does not merge otherwise identical pending payloads', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A', saved: { easy_shop_token: 'token-A' } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', user: user() });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd', name: 'A' } }); await init;
  const oldToken = h.page.handleCopyPromoteLink(); await flush();
  h.context.localStorage.setItem('easy_shop_token', 'renewed-token-A');
  const renewedToken = h.page.handleCopyPromoteLink(); await flush();
  await h.finish(3, { status: 'success', user: user('A', 'renewed-token-A') });
  assert.equal(h.requests[4].options.body, h.requests[2].options.body, 'the payload and UID are unchanged');
  assert.equal(h.requests.filter(request => request.url === '/api/promote/convert').length, 2,
    'pending requests are scoped to the verified session, not only the payload');
  await h.finish(4, { status: 'success', final_link: 'https://buy.test/renewed', command_text: 'renewed' }); await renewedToken;
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/old', command_text: 'old' }); await oldToken;
  assert.deepEqual(h.copied, ['renewed']);
});

test('conversion business failures never invent a plaintext product_url fallback and allow the next action to retry', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A' });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', data: { item_code: 'p1_A', name: 'A', price: 0 } }); await init;
  const failed = h.page.handleCopyPromoteLink(); await flush();
  await h.finish(1, { status: 'error' }, { status: 503 }); await failed;
  assert.equal(h.copied.length, 0);
  assert.equal(JSON.parse(h.requests[1].options.body).price, 0, 'known zero price is still sent unchanged');
  assert.equal(h.page.toastMessage.value, '平台未返回有效推广链接，请稍后重试');
  assert.equal(h.page.smartLoading.value.visible, false);
  const retry = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(h.requests.length, 3);
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/retry', command_text: 'retry' }); await retry;
  assert.equal(h.copied.at(-1), 'retry');
});

for (const action of ['copy', 'buy']) {
  for (const status of ['error', 'success']) {
    test(`${action} conversion ${status} without a real URL exposes the backend failure, never a fake fallback`, async () => {
      const h = harness({ url: 'https://shop.test/detail?item=p1_A' });
      h.load('detail'); const init = h.mounted[0]();
      await h.finish(0, { status: 'success', data: { item_code: 'p1_A', name: 'A' } }); await init;
      const pending = action === 'copy' ? h.page.handleCopyPromoteLink() : h.page.handleJumpToBuy(); await flush();
      await h.finish(1, { status, error_msg: '平台服务暂不可用，请稍后重试' }, { status: status === 'error' ? 503 : 200 }); await pending;
      assert.equal(h.page.toastMessage.value, '平台服务暂不可用，请稍后重试');
      assert.equal(h.page.toastMessage.value.includes('已提供'), false);
      assert.equal(h.copied.length, 0); assert.equal(h.opened.length, 0);
      assert.equal([...h.timers.values()].some(timer => timer.delay === 400), false);
      assert.equal(h.page.smartLoading.value.visible, false);
    });
  }
}

test('network conversion errors do not copy an invalid command and do not block retries', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A' });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', data: { item_code: 'p1_A', name: 'A' } }); await init;
  const failed = h.page.handleCopyPromoteLink(); await flush();
  h.requests[1].reject(new Error('offline')); await failed;
  assert.equal(h.copied.length, 0);
  assert.equal(h.page.toastMessage.value, '生成口令失败，请稍后重试');
  assert.equal(h.page.smartLoading.value.visible, false);
  const retry = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(h.requests.length, 3);
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/retry' }); await retry;
  assert.deepEqual(h.copied, ['https://buy.test/retry']);
});

test('disposing detail invalidates a pending purchase before copy or navigation', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A' });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', data: { item_code: 'p1_A', name: 'A' } }); await init;
  const buy = h.page.handleJumpToBuy(); await flush();
  h.page.dispose();
  await h.finish(1, { status: 'success', final_link: 'https://buy.test/late', command_text: 'late' }); await buy;
  assert.equal(h.copied.length, 0);
  assert.equal(h.context.location.href, 'https://shop.test/detail?item=p1_A');
});

test('disposing detail while identity restoration is pending prevents conversion, copy and navigation', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A', saved: { easy_shop_token: 'token-A' } });
  h.context.sessionStorage.setItem(h.summaryKey({ item_code: 'p1_A' }), JSON.stringify({ item_code: 'p1_A', platform: 'pdd', name: 'A' }));
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(1, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd', name: 'A' } });
  const buy = h.page.handleJumpToBuy(), copy = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(h.requests.length, 2, 'both user actions wait for the same pending identity request');
  assert.equal(h.requests[0].url, '/api/user/info');
  h.page.dispose();
  await h.finish(0, { status: 'success', user: user() });
  assert.equal(h.requests.length, 2, 'a late identity result cannot start conversion after disposal');
  await Promise.all([init, buy, copy]);
  await Promise.all([h.page.handleJumpToBuy(), h.page.handleCopyPromoteLink()]);
  assert.equal(h.requests.length, 2, 'actions invoked after disposal also remain inert');
  assert.equal(h.copied.length, 0);
  assert.equal([...h.timers.values()].some(timer => timer.delay === 400), false, 'no navigation is scheduled');
  assert.equal(h.context.location.href, 'https://shop.test/detail?item=p1_A');
  assert.equal(h.page.smartLoading.value.visible, false);
  assert.equal(h.page.toastMessage.value, '', 'disposed actions do not show failure toasts');
});

test('account order statistics preserve zero and never fall back to profile placeholder balances', () => {
  const source = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const formatMoney = harness().context.EasyShop.formatMoney;
  assert.ok(source.includes('订单佣金参考'));
  assert.ok(source.includes('结算口径佣金'));
  assert.equal(source.includes("orderPlatform === 'taobao'"), false, 'shared order labels do not branch by platform');
  assert.equal(/userProfile\.(?:balance|total_rebate)/.test(source), false);
  for (const field of ['total_commission', 'settled_commission']) {
    const expression = source.match(new RegExp(`{{\\s*(formatMoney\\(userOrdersData\\.${field}[^}]+)\\s*}}`))?.[1];
    assert.ok(expression, `${field} is displayed directly from order statistics`);
    for (const [value, expected] of [[0, '0.00'], [null, '0.00'], [undefined, '0.00'], [12.34, '12.34']]) {
      assert.equal(vm.runInNewContext(expression, {
        formatMoney, userOrdersData: { [field]: value }, userProfile: { balance: 999, total_rebate: 888 },
      }), expected);
    }
  }
});

test('detail highlights price, original price, coupon and estimated commission cleanly without redundant price cards', () => {
  const source = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const formatMoney = harness().context.EasyShop.formatMoney;
  const priceStrip = source.match(/<div class="price-strip-main">([\s\S]*?)<\/div>/)?.[1] || '';
  assert.ok(priceStrip.includes('formatMoney(goods.price)'));
  assert.ok(priceStrip.includes('formatMoney(goods.original_price)'));
  assert.ok(priceStrip.includes('formatMoney(goods.coupon_amount)'));
  assert.ok(priceStrip.includes('isLoggedIn && isPromoterMode && Number(goods.commission_amount) > 0') && priceStrip.includes('commission-pill-detail') && priceStrip.includes('佣金 ¥{{ formatMoney(goods.commission_amount) }}'));
  assert.equal((source.match(/detail-submit-row[\s\S]*?formatMoney\(goods\.commission_amount\)/g) || []).length, 2,
    'both deal-submit encouragement banners surface estimated commission amount');
  assert.equal(vm.runInNewContext('formatMoney(goods.price)', {
    formatMoney, goods: { price: 10, commission_amount: 30 },
  }), '10.00');
  assert.equal(vm.runInNewContext('formatMoney(goods.price)', {
    formatMoney, goods: { price: 0, commission_amount: 30 },
  }), '0.00');
  assert.equal(/预估推广佣金|privilege-box|折合到手|购物补贴/.test(source), false);
});

test('account copy describes current attribution and unavailable capabilities without cash promises', () => {
  const index = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detail = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const controller = fs.readFileSync(path.join(scripts, 'detail.js'), 'utf8');
  for (const source of [index, detail, controller]) {
    assert.equal(/自动存入钱包|随时提现|次月20日|购物补贴|确认收货返利|适配器已就绪|relation_id|subUnionId|全网比价|运费险核验/.test(source), false);
  }
  assert.ok(index.includes('平台已结算佣金不代表可提现余额，本页面不提供提现或资金账本'));
  assert.ok(index.includes('游客使用站长默认推广位，不按分享页 UID 归因'));
  assert.equal(detail.includes('login-unlock-banner'), false);
  assert.ok(index.includes('v-for="p in platforms"'), 'authorization placeholders use platform descriptors');
  assert.ok(index.includes("!supportsPlatform(p.code, 'authorization') ? '暂未接入 / 未配置'"));
  assert.equal(index.includes("handleCheckAndGetAuth('pdd')"), false, 'authorization actions are not hardcoded to one platform');
  assert.equal(controller.includes('拼多多'), false, 'detail effects and authorization copy are platform-neutral');
  assert.ok(controller.includes('正在加载商品详情...'));
});

for (const platform of ['taobao', 'pdd']) {
  for (const action of ['copy', 'buy']) {
    for (const choice of ['proceed', 'auth']) {
      test(`${platform} ${action} shares the auth choices: ${choice} uses no extra request or authorization popup`, async () => {
        const h = harness({ url: `https://shop.test/detail?item=p1_${platform}_A`, saved: { easy_shop_token: 'token-A' } });
        h.load('detail'); const init = h.mounted[0]();
        await h.finish(0, { status: 'success', user: { ...user(), promoter_mode: true } });
        await h.finish(1, { status: 'success', data: { item_code: `p1_${platform}_A`, platform, name: 'A' } }); await init;
        const pending = action === 'copy' ? h.page.handleCopyPromoteLink() : h.page.handleJumpToBuy(); await flush();
        await h.finish(2, { status: 'success', final_link: 'https://buy.test/station-A', command_text: 'station-command-A',
          is_fallback: true, need_auth: true, auth_platform: platform, auth_msg: '尚未完成渠道授权备案' }); await pending;
        assert.equal(h.page.authModal.value.visible, true);
        assert.equal(h.page.authModal.value.action, action);
        assert.equal(h.page.authModal.value.platform, platform);
        assert.equal(h.copied.length, 0);
        if (choice === 'auth') {
          assert.equal(h.page.handleGoToAuth(), undefined, 'account navigation is synchronous, not an async authorization request');
          const authUrl = new URL(h.context.location.href, 'https://shop.test');
          assert.equal(authUrl.pathname, '/');
          assert.equal(authUrl.searchParams.get('tab'), 'user');
          assert.equal(authUrl.searchParams.get('platform'), platform);
          assert.equal(authUrl.searchParams.get('redirect'), `/detail?item=p1_${platform}_A`);
          assert.equal(h.copied.length, 0);
          assert.equal(h.context.sessionStorage.getItem('easy_shop_pending_authorization'), null,
            'entering the account page is not an external authorization attempt');
        } else {
          h.page.handleProceedWithoutAuth(); await flush();
          assert.equal(h.copied.at(-1), 'station-command-A', 'the existing pending command is consumed verbatim');
          if (action === 'buy') {
            const navigation = [...h.timers.values()].find(timer => timer.delay === 400);
            assert.ok(navigation); navigation.callback();
            assert.equal(h.context.location.href, 'https://buy.test/station-A');
          }
        }
        assert.equal(h.page.authModal.value.visible, false);
        assert.equal(h.requests.length, 3, 'neither choice re-converts or fetches an authorization URL');
        assert.deepEqual(h.opened, [], 'detail never opens a new window for authorization');
      });
    }
  }
}

for (const platform of ['taobao', 'pdd']) {
  for (const action of ['copy', 'buy']) {
    for (const choice of ['proceed', 'auth']) {
      for (const state of ['current', 'switch-token']) {
        test(`real Vue ${platform} ${action} ${choice} handles proxied pending info with ${state} session`, async () => {
          const original = `https://shop.test/detail?item=p1_${platform}_A`;
          const h = harness({ url: original, saved: { easy_shop_token: 'token-A' }, useRealVue: true });
          h.load('detail'); const init = h.mounted[0]();
          await h.finish(0, { status: 'success', user: { ...user(), promoter_mode: true } });
          await h.finish(1, { status: 'success', data: { item_code: `p1_${platform}_A`, platform, name: 'A' } }); await init;
          const pending = action === 'copy' ? h.page.handleCopyPromoteLink() : h.page.handleJumpToBuy(); await flush();
          const rawInfo = { status: 'success', final_link: 'https://buy.test/station-A', command_text: 'station-command-A',
            need_auth: true, auth_platform: platform, authorization_status: 'unauthorized' };
          await h.finish(2, rawInfo); await pending;
          const modalInfo = h.page.authModal.value.pendingInfo;
          assert.equal(h.context.Vue.isProxy(modalInfo), true, 'production ref deeply proxies the pending API object');
          assert.notEqual(modalInfo, rawInfo);
          assert.equal(h.context.Vue.toRaw(modalInfo), rawInfo);
          assert.equal(h.page.authModal.value.visible, true);
          assert.equal(h.page.platformName.value, platform, 'production computed tracks the real reactive goods ref');
          if (state === 'switch-token') h.context.localStorage.setItem('easy_shop_token', 'token-B');
          if (choice === 'auth') h.page.handleGoToAuth();
          else h.page.handleProceedWithoutAuth();
          await flush();
          if (state === 'switch-token') {
            assert.deepEqual(h.copied, []);
            assert.equal(h.context.location.href, original);
            assert.equal([...h.timers.values()].some(timer => timer.delay === 400), false);
          } else {
            assert.equal(h.page.authModal.value.visible, false);
            assert.equal(h.page.authModal.value.pendingInfo, null);
            if (choice === 'auth') {
              const authUrl = new URL(h.context.location.href, 'https://shop.test');
              assert.equal(authUrl.pathname, '/');
              assert.equal(authUrl.searchParams.get('tab'), 'user');
              assert.equal(authUrl.searchParams.get('platform'), platform);
              assert.equal(authUrl.searchParams.get('redirect'), `/detail?item=p1_${platform}_A`);
              assert.deepEqual(h.copied, []);
            } else {
              assert.deepEqual(h.copied, ['station-command-A']);
              if (action === 'buy') {
                const navigation = [...h.timers.values()].find(timer => timer.delay === 400);
                assert.ok(navigation, 'the original authorized-session result can schedule purchase navigation');
                navigation.callback();
                assert.equal(h.context.location.href, 'https://buy.test/station-A');
              }
              h.page.handleProceedWithoutAuth(); await flush();
              assert.deepEqual(h.copied, ['station-command-A'], 'closing consumes the private pending result once');
              const location = h.context.location.href;
              h.page.handleGoToAuth();
              assert.equal(h.context.location.href, location, 'a consumed result cannot later navigate to authorization');
            }
          }
          assert.equal(h.requests.length, 3, 'neither choice converts again or fetches an authorization URL');
          assert.deepEqual(h.opened, []);
          h.page.dispose();
        });
      }
    }
  }
}

test('both platforms use exactly the existing detail modal with two choices, without fetch or recheck controls', () => {
  const source = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  assert.equal((source.match(/@click="handleGoToAuth"/g) || []).length, 1);
  assert.equal((source.match(/@click="handleProceedWithoutAuth"/g) || []).length, 1);
  assert.ok(source.includes('v-if="authModal.pendingInfo?.final_link"'));
  assert.ok(source.includes('暂不授权，继续复制通用口令'));
  assert.ok(source.includes('暂不授权，继续领券下单'));
  assert.equal(/isFetchingAuth|authOpened|我已完成授权，重新校验/.test(source), false);
});

test('unified feed loads only adapter-declared platforms and unconfigured Taobao does not block PDD', async () => {
  const h = harness();
  const feed = h.context.EasyShop.createFeeds({ ref: h.context.Vue.ref, api: h.api, getUid: () => '', getScope: h.session.scope, showToast() {} });
  assert.equal(feed.platforms.value.length, 0, 'there is no independent platform registry in the frontend');
  assert.deepEqual([...feed.filterPlatforms.value.map(p => p.code)], ['all']);
  const init = feed.initialize(new URLSearchParams('platform=taobao'));
  await h.finish(0, { status: 'success', data: platformFixtures.map(item => ({ ...item, active: item.code === 'pdd' })) });
  // taobao inactive -> falls back to all
  assert.equal(feed.platform.value, 'all');
  const firstUrl = new URL(h.requests[1].url, 'https://shop.test');
  assert.equal(firstUrl.pathname, '/api/goods/list');
  assert.equal(firstUrl.searchParams.get('platform'), 'all');
  assert.equal(firstUrl.searchParams.get('sort_by'), 'score');
  await h.finish(1, goodsResponse('PDD')); await init;
  await feed.switchPlatform('jd'); await feed.switchPlatform('taobao');
  assert.equal(h.requests.length, 2, 'disabled platforms never generate catalog requests');
  const source = fs.readFileSync(path.join(scripts, 'feeds.js'), 'utf8');
  assert.equal(/百亿补贴|高佣优选|秒杀抢购/.test(source), false);
});

test('platform switching isolates late page appends and preserves search keyword', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.loadGoods(true);
  await h.finish(0, { status: 'success', data: [{ item_code: 'p1_ALL_1', platform: 'pdd' }], has_more: true });
  const old = feed.loadGoods(false);
  const taobao = feed.switchPlatform('taobao');
  assert.equal(feed.goodsList.value.length, 0);
  const query = new URL(h.requests[2].url, 'https://shop.test').searchParams;
  assert.equal(query.get('platform'), 'taobao');
  assert.equal(query.get('page'), '1');
  await h.finish(2, { status: 'success', data: [{ item_code: 'p1_TB', platform: 'taobao' }], has_more: false });
  await taobao;
  await h.finish(1, goodsResponse('late-ALL')); await old;
  assert.equal(feed.goodsList.value[0].item_code, 'p1_TB');
});

test('feed pagination continues when a page is empty with has_more=true and exposes manual load button', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.loadGoods(true);
  await h.finish(0, { status: 'success', data: [], has_more: true });
  assert.equal(feed.hasMore.value, true);
  feed.loadGoods(false);
  assert.equal(new URL(h.requests[1].url, 'https://shop.test').searchParams.get('page'), '2');
  await h.finish(1, goodsResponse('approved-next', false));
  assert.equal(feed.goodsList.value.length, 1);
  const html = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(html.includes('!loading && !error && hasMore'), 'manual continuation remains available if the sentinel stays visible');
});

test('catalog and stored search snapshots cannot cross session or platform scopes', async () => {
  const h = harness(), feed = h.makeFeeds();
  h.session.saveUser(user());
  feed.searchKeyword.value = 'A'; feed.onSearch();
  await h.finish(0, goodsResponse('A-private', false)); feed.saveState();
  const oldKey = h.feedKey('search_state');
  assert.ok(h.context.sessionStorage.getItem(oldKey));
  h.session.saveUser(user('B', 'token-B'));
  const restored = h.makeFeeds(); restored.initializeFeed(new URLSearchParams('keyword=A'));
  assert.equal(h.requests.length, 2, 'a different session does not restore A search results');
  await h.finish(1, goodsResponse('B-result', false));
  feed.switchPlatform('taobao');
  assert.equal(h.requests.length, 3, 'different platform requests fresh results');
  await h.finish(2, goodsResponse('B-tb', false));
  assert.equal(feed.goodsList.value[0].item_code, 'B-tb');
  restored.initializeFeed(new URLSearchParams('platform=pdd&keyword=A'));
  assert.equal(h.requests.length, 4, 'requested platform mismatch does not restore wrong cache');
  assert.equal(new URL(h.requests[3].url, 'https://shop.test').searchParams.get('platform'), 'pdd');
  await h.finish(3, { status: 'success', data: [], has_more: false });
  assert.notEqual(h.feedKey('search_state'), oldKey);
  assert.equal(h.context.sessionStorage.getItem(oldKey).includes('token-A'), false, 'cache payloads do not contain credentials');
});

test('late catalog results and delayed scroll restore are ignored after a session switch', async () => {
  const h = harness(), feed = h.makeFeeds();
  const pending = feed.loadGoods(true);
  h.session.saveUser(user());
  await h.finish(0, goodsResponse('old-guest')); await pending;
  assert.equal(feed.goodsList.value.length, 0);
  h.context.sessionStorage.setItem(h.feedKey('search_state'), JSON.stringify({ scope: h.session.scope(), platform: 'all',
    keyword: 'A', list: [{ goods_id: 'A', platform: 'pdd' }], page: 2, hasMore: false, scrollTop: 350 }));
  const restored = h.makeFeeds(); restored.initializeFeed(new URLSearchParams('keyword=A'));
  const timer = [...h.timers.values()].find(item => item.delay === 60);
  h.session.clear(); timer.callback();
  assert.deepEqual(h.scrolled, [], 'old account return navigation cannot move the new session viewport');
});

test('platforms loading rejects a superseded response', async () => {
  const h = harness(), feed = h.makeFeeds();
  const old = feed.loadPlatforms();
  const next = feed.loadPlatforms();
  await h.finish(1, { status: 'success', data: [{ code: 'taobao', name: '淘宝', active: true }] });
  await next;
  await h.finish(0, { status: 'success', data: platformFixtures });
  await old;
  assert.deepEqual(feed.platforms.value.map(p => p.code), ['taobao']);
});

test('a personalized promotion carries its verified bearer token and copies the server real-token text verbatim', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_TB&uid=SHARER', saved: { easy_shop_token: 'token-A' } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', user: { ...user(), promoter_mode: true } });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_TB', platform: 'taobao', platform_name: '淘宝联盟', name: 'TB' } }); await init;
  const copy = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(h.requests[2].options.headers.Authorization, 'Bearer token-A');
  assert.equal(JSON.parse(h.requests[2].options.body).uid, 'A');
  const command = '平台提供完整文案\n￥REAL_PLATFORM_TOKEN￥\nhttps://buy.test/TB';
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/TB', promotion_token: '￥REAL_PLATFORM_TOKEN￥', command_text: command }); await copy;
  assert.deepEqual(h.copied, [command]);
  assert.equal(h.page.platformName.value, '淘宝联盟');
  assert.equal(h.page.toastMessage.value.includes('淘宝联盟'), true);
});

test('promotion 401 clears the session and never copies an original-link fallback', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A', saved: { easy_shop_token: 'token-A' } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', user: user() });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd' } }); await init;
  const copy = h.page.handleCopyPromoteLink(); await flush();
  assert.equal(h.requests[2].options.headers.Authorization, 'Bearer token-A');
  await h.finish(2, { detail: 'expired' }, { status: 401 }); await copy;
  assert.equal(h.session.token(), ''); assert.equal(h.page.isLoggedIn.value, false); assert.equal(h.copied.length, 0);
});

test('AUTH_REQUIRED errors without a usable link cannot invent a station command or copy it', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_TB', saved: { easy_shop_token: 'token-A' } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', user: { ...user(), promoter_mode: true } });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_TB', platform: 'taobao', platform_name: '淘宝' } }); await init;
  const buy = h.page.handleJumpToBuy(); await flush();
  await h.finish(2, { status: 'error', error_code: 'AUTH_REQUIRED', need_auth: true, auth_platform: 'taobao', auth_msg: '请授权淘宝渠道' }); await buy;
  assert.equal(h.page.authModal.value.visible, true); assert.equal(h.page.authModal.value.platformName, '淘宝');
  assert.equal(h.page.authModal.value.pendingInfo.final_link, undefined);
  assert.equal(h.page.authModal.value.msg, '请授权淘宝渠道');
  h.page.handleProceedWithoutAuth();
  assert.equal(h.copied.length, 0); assert.equal(h.opened.length, 0);
  assert.equal(h.requests.length, 3); assert.equal([...h.timers.values()].some(timer => timer.delay === 400), false);
});

for (const invalidation of ['logout', 'switch-token', 'dispose']) {
  test(`detail pending authorization choices remain inert after ${invalidation}`, async () => {
    const original = 'https://shop.test/detail?item=p1_TB';
    const h = harness({ url: original, saved: { easy_shop_token: 'token-A' } });
    h.load('detail'); const init = h.mounted[0]();
    await h.finish(0, { status: 'success', user: { ...user(), promoter_mode: true } });
    await h.finish(1, { status: 'success', data: { item_code: 'p1_TB', platform: 'taobao', platform_name: '淘宝' } }); await init;
    const copy = h.page.handleCopyPromoteLink(); await flush();
    await h.finish(2, { status: 'success', need_auth: true, auth_platform: 'taobao', final_link: 'https://buy.test/OLD-A', command_text: 'OLD-A' }); await copy;
    if (invalidation === 'logout') h.session.clear();
    else if (invalidation === 'switch-token') h.context.localStorage.setItem('easy_shop_token', 'token-B');
    else h.page.dispose();
    h.page.handleGoToAuth();
    h.page.handleProceedWithoutAuth(); await flush();
    assert.equal(h.requests.length, 3); assert.equal(h.context.location.href, original);
    assert.equal(h.opened.length, 0); assert.equal(h.copied.length, 0);
  });
}

test('account orders are isolated by platform and date, including unavailable capability and stable keys', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
  account.isLoggedIn.value = true; account.uid.value = 'A';
  account.syncAndQueryOrders(); account.switchOrderPlatform('taobao'); account.switchOrderDays(30);
  assert.equal(new URL(h.requests[1].url, 'https://shop.test').searchParams.get('platform'), 'taobao');
  assert.equal(new URL(h.requests[2].url, 'https://shop.test').searchParams.get('days'), '30');
  await h.finish(2, { status: 'success', data: { platform: 'taobao', query_days: 30, order_list: [{ platform: 'taobao', order_sn: 'same-sn' }] } });
  await h.finish(1, { status: 'success', data: { platform: 'taobao', query_days: 7, order_list: [{ order_sn: 'old-date' }] } });
  await h.finish(0, { status: 'success', data: { platform: 'pdd', order_list: [{ order_sn: 'old-platform' }] } });
  assert.equal(account.userOrdersData.value.platform, 'taobao'); assert.equal(account.userOrdersData.value.query_days, 30);
  assert.notEqual(account.orderKey({ platform: 'pdd', order_sn: 'same-sn' }), account.orderKey({ platform: 'taobao', order_sn: 'same-sn' }));
  account.switchOrderPlatform('jd');
  assert.equal(h.requests.length, 3); assert.ok(account.orderMessage.value.includes('订单能力未配置'));
  assert.equal(account.userOrdersData.value.order_list.length, 0);
  const noOrders = h.makeAccount([{ code: 'taobao', name: '淘宝', active: true, capabilities: { orders: false } }]);
  noOrders.isLoggedIn.value = true; noOrders.uid.value = 'A'; noOrders.switchOrderPlatform('taobao');
  assert.equal(h.requests.length, 3); assert.ok(noOrders.orderMessage.value.includes('淘宝订单能力未配置'));
  const source = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(source.includes("ord.is_invalid ? 'invalid'"));
  assert.ok(source.includes('失效订单不等同于退款'));
  assert.ok(source.includes('预估 / 结算口径展示，不代表最终到账或可提现余额'));
});

test('an unavailable order selection invalidates a pending prior-platform response', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
  account.isLoggedIn.value = true; account.uid.value = 'A';
  account.syncAndQueryOrders(); account.switchOrderPlatform('jd');
  await h.finish(0, { status: 'success', data: { order_list: [{ order_sn: 'late-PDD' }] } });
  assert.equal(account.userOrdersData.value.order_list.length, 0); assert.ok(account.orderMessage.value.includes('京东'));
});

test('account authorization rejects logout, disposal and superseded platform responses', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
  account.isLoggedIn.value = true; account.uid.value = 'A';
  account.handleCheckAndGetAuth('pdd'); account.handleCheckAndGetAuth('taobao');
  await h.finish(1, { status: 'success', platform: 'taobao', platform_name: '淘宝', is_authorized: false, auth_url: 'https://auth.test/B' });
  await h.finish(0, { status: 'success', platform: 'pdd', platform_name: '拼多多', is_authorized: false, auth_url: 'https://auth.test/old' });
  assert.equal(account.currentAuthInfo.value.platform, 'taobao');
  account.openAccountAuth(); assert.equal(h.context.location.href, 'https://auth.test/B');
  account.handleCheckAndGetAuth('taobao'); account.handleLogout(false);
  await h.finish(2, { status: 'success', platform: 'taobao', is_authorized: true });
  assert.equal(account.isAuthModalOpen.value, false); assert.equal(account.currentAuthInfo.value, null);
  h.session.saveUser(user()); account.isLoggedIn.value = true; account.uid.value = 'A';
  account.handleCheckAndGetAuth('taobao'); account.dispose();
  await h.finish(3, { status: 'success', platform: 'taobao', is_authorized: false, auth_url: 'https://auth.test/disposed' });
  account.openAccountAuth(); assert.equal(h.context.location.href, 'https://auth.test/B');
});

for (const platform of ['taobao', 'pdd']) {
  test(`${platform} normal authorization gets an invitation; forced status-only checks preserve that same-session URL`, async () => {
    const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
    account.isLoggedIn.value = true; account.uid.value = 'A';
    const initial = account.handleCheckAndGetAuth(platform);
    const initialParams = new URL(h.requests[0].url, 'https://shop.test').searchParams;
    assert.equal(initialParams.has('force'), false); assert.equal(initialParams.has('check_only'), false);
    await h.finish(0, { status: 'success', platform, is_authorized: false, auth_url: `https://auth.test/${platform}-A`, short_url: `https://auth.test/${platform}-short` }); await initial;
    account.openAccountAuth(true);
    for (let index = 1; index <= 3; index += 1) {
      const pending = account.refreshAuthorization();
      const params = new URL(h.requests[index].url, 'https://shop.test').searchParams;
      assert.equal(params.get('force'), 'true'); assert.equal(params.get('check_only'), 'true');
      assert.equal(params.get('platform'), platform);
      await h.finish(index, { status: 'success', platform, is_authorized: false }); await pending;
      assert.equal(account.currentAuthInfo.value.auth_url, `https://auth.test/${platform}-A`);
      assert.equal(account.currentAuthInfo.value.short_url, `https://auth.test/${platform}-short`);
    }
    await account.refreshAuthorization(); assert.equal(h.requests.length, 4, 'automatic status checks remain bounded');
    const manual = account.handleRecheckAuth(platform);
    const params = new URL(h.requests[4].url, 'https://shop.test').searchParams;
    assert.equal(params.get('force'), 'true'); assert.equal(params.get('check_only'), 'true');
    await h.finish(4, { status: 'success', platform, is_authorized: false }); await manual;
    assert.equal(account.currentAuthInfo.value.auth_url, `https://auth.test/${platform}-A`);
    assert.equal(account.openAccountAuth(true), `https://auth.test/${platform}-A`);
    assert.equal(h.requests.length, 5, 'negative checks never ask for another invitation');
    assert.equal(h.opened.length, 0);
    account.dispose();
  });
}

for (const replacement of ['platform', 'session']) {
  test(`status-only results cannot preserve another ${replacement}'s authorization URL`, async () => {
    const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
    account.isLoggedIn.value = true; account.uid.value = 'A';
    const initial = account.handleCheckAndGetAuth('taobao');
    await h.finish(0, { status: 'success', platform: 'taobao', is_authorized: false, auth_url: 'https://auth.test/OLD-A' }); await initial;
    if (replacement === 'session') h.context.localStorage.setItem('easy_shop_token', 'token-B');
    const platform = replacement === 'platform' ? 'pdd' : 'taobao';
    const pending = account.handleRecheckAuth(platform);
    await h.finish(1, { status: 'success', platform, is_authorized: false }); await pending;
    assert.equal(account.currentAuthInfo.value.platform, platform);
    assert.equal(account.currentAuthInfo.value.auth_url, undefined);
    assert.equal(account.currentAuthInfo.value.short_url, undefined);
    account.openAccountAuth();
    assert.equal(h.copied.length, 0); assert.equal(h.opened.length, 0);
  });
}

test('account template separates explicit checks from URL generation, including already-authorized cards', () => {
  const source = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(source.includes('handleRecheckAuth(currentAuthInfo.platform)'));
  assert.ok(source.includes("userProfile.auth_status?.[p.code]?.is_authorized ? handleRecheckAuth(p.code) : handleCheckAndGetAuth(p.code)"));
  assert.equal(source.includes('@click="handleCheckAndGetAuth(currentAuthInfo.platform)">我已完成授权'), false);
  assert.ok(source.includes('获取授权链接'), 'a revoked state with no old invitation offers a deliberate normal request');
});

test('authorization relation recheck is bounded, bearer-scoped and stops on success or session replacement', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), results = [];
  const recheck = h.context.EasyShop.createAuthRecheck({ api: h.api, session: h.session,
    onResult: data => results.push(data.is_authorized), onInvalid: () => h.session.clear() });
  recheck.start('taobao', h.session.capture());
  for (let index = 0; index < 3; index += 1) {
    const check = recheck.refresh();
    assert.equal(h.requests[index].options.headers.Authorization, 'Bearer token-A');
    const params = new URL(h.requests[index].url, 'https://shop.test').searchParams;
    assert.equal(params.get('platform'), 'taobao');
    assert.equal(params.get('force'), 'true'); assert.equal(params.get('check_only'), 'true');
    await h.finish(index, { status: 'success', platform: 'taobao', is_authorized: false }); await check;
  }
  await recheck.refresh(); assert.equal(h.requests.length, 3, 'active checks are limited to three');
  assert.equal(h.timers.size, 0, 'no further active timer remains at the budget limit');
  recheck.start('taobao', h.session.capture()); const success = recheck.refresh();
  await h.finish(3, { status: 'success', platform: 'taobao', is_authorized: true }); await success;
  await recheck.refresh(); assert.equal(h.requests.length, 4); assert.equal(h.timers.size, 0);
  recheck.start('taobao', h.session.capture()); const old = recheck.refresh();
  h.context.localStorage.setItem('easy_shop_token', 'token-B');
  await h.finish(4, { status: 'success', platform: 'taobao', is_authorized: true }); await old;
  assert.deepEqual(results, [false, false, false, true], 'old relation status cannot affect the new account');
  recheck.start('taobao', h.session.capture()); const invalid = recheck.refresh();
  await h.finish(5, { detail: 'expired' }, { status: 401 }); await invalid;
  assert.equal(h.session.token(), ''); assert.equal(h.timers.size, 0);
});

test('authorization recheck refuses a response for another platform', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), results = [], errors = [];
  const recheck = h.context.EasyShop.createAuthRecheck({ api: h.api, session: h.session,
    onResult: data => results.push(data), onInvalid: () => h.session.clear(), onError: () => errors.push('invalid-platform') });
  recheck.start('taobao', h.session.capture());
  const pending = recheck.refresh();
  await h.finish(0, { status: 'success', platform: 'pdd', is_authorized: true }); await pending;
  assert.equal(results.length, 0); assert.deepEqual(errors, ['invalid-platform']); assert.equal(h.timers.size, 0);
});

test('scheduled purchase navigation checks its session again before app and web jumps', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A', saved: { easy_shop_token: 'token-A' } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', user: user() });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd' } }); await init;
  const buy = h.page.handleJumpToBuy(); await flush();
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/private-A', schema_url: 'app://private-A', command_text: 'command' }); await buy;
  const navigation = [...h.timers.values()].find(item => item.delay === 400);
  assert.ok(navigation); h.context.localStorage.setItem('easy_shop_token', 'token-B'); navigation.callback();
  assert.equal(h.context.location.href, 'https://shop.test/detail?item=p1_A');
  assert.equal([...h.timers.values()].some(item => item.delay === 800), false);
});

const pendingAuthKey = 'easy_shop_pending_authorization';
function pendingAuthorizationFixture() {
  const h = harness({ saved: { easy_shop_token: 'token-A' } });
  h.session.rememberAuthorization('taobao', h.session.capture());
  return h.context.sessionStorage.getItem(pendingAuthKey);
}

test('full-page authorization return consumes only its same-session platform after verified identity and descriptors', async () => {
  const first = harness({ saved: { easy_shop_token: 'token-A' } }), account = first.makeAccount();
  account.isLoggedIn.value = true; account.uid.value = 'A';
  const auth = account.handleCheckAndGetAuth('taobao');
  await first.finish(0, { status: 'success', platform: 'taobao', platform_name: '淘宝', is_authorized: false, auth_url: 'https://auth.test/TB-A' }); await auth;
  account.openAccountAuth();
  const marker = first.context.sessionStorage.getItem(pendingAuthKey), parsed = JSON.parse(marker);
  assert.equal(parsed.platform, 'taobao'); assert.equal(parsed.scope, first.session.scope());
  assert.deepEqual(Object.keys(parsed).sort(), ['createdAt', 'platform', 'scope']);
  assert.equal(marker.includes('token-A'), false); assert.equal(marker.includes('https://auth.test'), false);

  const h = harness({ url: 'https://shop.test/?tab=user&platform=taobao', saved: { easy_shop_token: 'token-A' }, sessionSaved: { [pendingAuthKey]: marker } });
  h.load('app'); const boot = h.mounted[0](); await flush();
  assert.equal(h.requests.filter(request => request.url.startsWith('/api/user/auth?')).length, 0, 'a saved token alone does not authorize a recheck');
  await h.finish(h.requests.findIndex(request => request.url === '/api/user/info'), { status: 'success', user: user() });
  assert.equal(h.requests.filter(request => request.url.startsWith('/api/user/auth?')).length, 0, 'platform support is loaded before resuming');
  await h.finish(h.requests.findIndex(request => request.url === '/api/home/platforms'), { status: 'success', data: platformFixtures });
  await h.finish(h.requests.findIndex(request => request.url.startsWith('/api/goods/list')), { status: 'success', data: [], has_more: false }); await boot;
  const authRequests = h.requests.filter(request => request.url.startsWith('/api/user/auth?'));
  assert.equal(authRequests.length, 1, 'return does not enumerate all platform authorization endpoints');
  assert.equal(new URL(authRequests[0].url, 'https://shop.test').searchParams.get('platform'), 'taobao');
  assert.equal(authRequests[0].options.headers.Authorization, 'Bearer token-A');
  assert.equal(h.context.sessionStorage.getItem(pendingAuthKey), null, 'the marker is consumed before the first recheck');
  await h.finish(h.requests.indexOf(authRequests[0]), { status: 'success', platform: 'taobao', platform_name: '淘宝', is_authorized: true, bind: 1 });
  assert.equal(h.page.userProfile.value.auth_status.taobao.is_authorized, true);
  assert.equal(h.page.isAuthModalOpen.value, false, 'return updates status without reopening an old modal or URL');
  await h.page.resumePendingAuthorization();
  assert.equal(h.requests.filter(request => request.url.startsWith('/api/user/auth?')).length, 1, 'another restore cannot replay a consumed marker');
  const orders = h.requests.findIndex(request => request.url.startsWith('/api/order/'));
  if (orders >= 0) await h.finish(orders, { status: 'success', data: { order_list: [] } });
});

for (const [reason, token, mutate] of [
  ['different account', 'token-B', value => value],
  ['expired navigation marker', 'token-A', value => ({ ...value, createdAt: Date.now() - 11 * 60 * 1000 })],
  ['future navigation marker', 'token-A', value => ({ ...value, createdAt: Date.now() + 60000 })],
]) {
  test(`pending authorization does not resume for ${reason}`, async () => {
    const marker = JSON.stringify(mutate(JSON.parse(pendingAuthorizationFixture())));
    const h = harness({ saved: { easy_shop_token: token }, sessionSaved: { [pendingAuthKey]: marker } }), account = h.makeAccount();
    const restore = account.fetchUserInfo();
    await h.finish(0, { status: 'success', user: user(token === 'token-A' ? 'A' : 'B', token) }); await restore;
    await account.resumePendingAuthorization();
    assert.equal(h.requests.length, 1); assert.equal(h.context.sessionStorage.getItem(pendingAuthKey), null);
    assert.equal(account.currentAuthInfo.value, null);
  });
}

test('logout, account replacement and invalid user-info token clear pending authorization without a recheck', async () => {
  const marker = pendingAuthorizationFixture();
  const h = harness({ saved: { easy_shop_token: 'token-A' }, sessionSaved: { [pendingAuthKey]: marker } });
  h.session.clear(); assert.equal(h.context.sessionStorage.getItem(pendingAuthKey), null);
  h.context.localStorage.setItem('easy_shop_token', 'token-A');
  h.context.sessionStorage.setItem(pendingAuthKey, marker); h.session.saveUser(user('B', 'token-B'));
  assert.equal(h.context.sessionStorage.getItem(pendingAuthKey), null, 'explicit account replacement drops the old navigation marker');
  const invalid = harness({ saved: { easy_shop_token: 'token-A' }, sessionSaved: { [pendingAuthKey]: marker } }), account = invalid.makeAccount();
  const restore = account.fetchUserInfo(); await invalid.finish(0, { detail: 'expired' }, { status: 401 }); await restore;
  await account.resumePendingAuthorization();
  assert.equal(invalid.requests.length, 1); assert.equal(invalid.session.token(), '');
  assert.equal(invalid.context.sessionStorage.getItem(pendingAuthKey), null);
  const guest = harness({ sessionSaved: { [pendingAuthKey]: marker } }), guestAccount = guest.makeAccount();
  await guestAccount.fetchUserInfo(); await guestAccount.resumePendingAuthorization();
  assert.equal(guest.requests.length, 0); assert.equal(guest.context.sessionStorage.getItem(pendingAuthKey), null);
});

test('resumed authorization has one bounded budget and a subsequent page cannot restart it', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' }, sessionSaved: { [pendingAuthKey]: pendingAuthorizationFixture() } }), account = h.makeAccount();
  const restore = account.fetchUserInfo(); await h.finish(0, { status: 'success', user: user() }); await restore;
  const first = account.resumePendingAuthorization();
  await h.finish(1, { status: 'success', platform: 'taobao', is_authorized: false }); await first;
  for (let index = 2; index <= 3; index += 1) {
    const check = account.refreshAuthorization();
    await h.finish(index, { status: 'success', platform: 'taobao', is_authorized: false }); await check;
  }
  await account.refreshAuthorization(); await account.resumePendingAuthorization();
  assert.equal(h.requests.filter(request => request.url.startsWith('/api/user/auth?')).length, 3);
  assert.equal(h.timers.size, 0); assert.equal(h.context.sessionStorage.getItem(pendingAuthKey), null);
  const nextPage = h.makeAccount();
  const restoredAgain = nextPage.fetchUserInfo(); await h.finish(4, { status: 'success', user: user() }); await restoredAgain;
  await nextPage.resumePendingAuthorization();
  assert.equal(h.requests.length, 5, 'another page cannot replenish an already consumed budget');
});

for (const invalidation of ['logout', 'switch-token', 'dispose']) {
  test(`late resumed authorization remains isolated after ${invalidation}`, async () => {
    const h = harness({ saved: { easy_shop_token: 'token-A' }, sessionSaved: { [pendingAuthKey]: pendingAuthorizationFixture() } }), account = h.makeAccount();
    const restore = account.fetchUserInfo(); await h.finish(0, { status: 'success', user: user() }); await restore;
    const check = account.resumePendingAuthorization();
    if (invalidation === 'logout') account.handleLogout(false);
    else if (invalidation === 'switch-token') h.context.localStorage.setItem('easy_shop_token', 'token-B');
    else account.dispose();
    await h.finish(1, { status: 'success', platform: 'taobao', platform_name: '淘宝', is_authorized: true }); await check;
    assert.notEqual(account.userProfile.value.auth_status?.taobao?.is_authorized, true);
    assert.equal(account.currentAuthInfo.value, null); assert.equal(h.opened.length, 0); assert.equal(h.copied.length, 0);
  });
}

test('detail page restores one pending authorization only after verified identity, without automatic promotion or navigation', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_TB', saved: { easy_shop_token: 'token-A' },
    sessionSaved: { [pendingAuthKey]: pendingAuthorizationFixture() } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(1, { status: 'success', data: { item_code: 'p1_TB', platform: 'taobao', platform_name: '淘宝' } });
  assert.equal(h.requests.length, 2, 'pending marker alone does not cause authorization calls');
  await h.finish(0, { status: 'success', user: user() }); await init;
  assert.equal(h.requests.length, 3); assert.equal(new URL(h.requests[2].url, 'https://shop.test').searchParams.get('platform'), 'taobao');
  assert.equal(h.requests[2].options.headers.Authorization, 'Bearer token-A');
  await h.finish(2, { status: 'success', platform: 'taobao', platform_name: '淘宝', is_authorized: true });
  assert.equal(h.context.sessionStorage.getItem(pendingAuthKey), null);
  assert.equal(h.requests.filter(request => request.options.method === 'POST').length, 0);
  assert.equal(h.opened.length, 0); assert.equal(h.copied.length, 0);
  assert.equal(h.page.toastMessage.value.includes('授权已确认'), true);
  await h.page.resumePendingAuthorization(); assert.equal(h.requests.length, 3);
});

for (const invalidation of ['logout', 'switch-token', 'dispose']) {
  test(`late detail authorization-return check cannot restore old state after ${invalidation}`, async () => {
    const original = 'https://shop.test/detail?item=p1_TB';
    const h = harness({ url: original, saved: { easy_shop_token: 'token-A' },
      sessionSaved: { [pendingAuthKey]: pendingAuthorizationFixture() } });
    h.load('detail'); const init = h.mounted[0]();
    await h.finish(0, { status: 'success', user: user() });
    await h.finish(1, { status: 'success', data: { item_code: 'p1_TB', platform: 'taobao', platform_name: '淘宝' } }); await init;
    const params = new URL(h.requests[2].url, 'https://shop.test').searchParams;
    assert.equal(params.get('force'), 'true'); assert.equal(params.get('check_only'), 'true');
    if (invalidation === 'logout') h.session.clear();
    else if (invalidation === 'switch-token') h.context.localStorage.setItem('easy_shop_token', 'token-B');
    else h.page.dispose();
    await h.finish(2, { status: 'success', platform: 'taobao', is_authorized: true, auth_url: 'https://auth.test/OLD-A' });
    assert.equal(h.page.toastMessage.value.includes('授权已确认'), false);
    assert.equal(h.page.authModal.value.visible, false);
    assert.equal(h.requests.length, 3); assert.equal(h.context.location.href, original);
    assert.equal(h.copied.length, 0); assert.equal(h.opened.length, 0);
  });
}

test('feeds pull-to-refresh refreshes page 1 without wiping existing list and resets network expansion', async () => {
  const h = harness(), feed = h.makeFeeds();
  const init = feed.loadGoods(true);
  assert.equal(h.requests.length, 1);
  await h.finish(0, goodsResponse('initial-item'));
  await init;
  assert.equal(feed.goodsList.value.length, 1);
  assert.equal(feed.goodsList.value[0].item_code, 'initial-item');

  const refreshPromise = feed.refreshGoods();
  assert.equal(h.requests.length, 2);
  const reqUrl = new URL(h.requests[1].url, 'https://shop.test');
  assert.equal(reqUrl.pathname, '/api/goods/list');
  assert.equal(reqUrl.searchParams.get('page'), '1');
  assert.equal(feed.goodsList.value.length, 1);
  assert.equal(feed.loading.value, false, 'pull-to-refresh does not trigger bottom loading spinner');

  await h.finish(1, goodsResponse('refreshed-item-1'));
  const success = await refreshPromise;
  assert.equal(success, true);
  assert.equal(feed.goodsList.value.length, 1);
  assert.equal(feed.goodsList.value[0].item_code, 'refreshed-item-1');
});

test('app.js removes fragile global hand-rolled pull-to-refresh while preserving executeRefresh', () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const appSource = fs.readFileSync(path.join(scripts, 'app.js'), 'utf8');

  assert.equal(indexHtml.includes('pull-refresh-indicator'), false, 'index.html removes hand-rolled pull-refresh DOM');
  assert.equal(appSource.includes('pullDistance'), false, 'app.js removes global touchmove pull-to-refresh hijack');
  assert.equal(appSource.includes("addEventListener('touchmove'"), false, 'app.js never attaches non-passive global touchmove');
  assert.ok(appSource.includes('executeRefresh'), 'app.js still defines executeRefresh');
});

const activeJD = { code: 'jd', name: '京东', active: true, authorization_required: false,
  capabilities: { recommend: true, search: true, detail: true, promotion: true, authorization: false, orders: true } };

test('testJD no-auth account never opens or calls authorization and does not invent authorized status', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount([activeJD]);
  const restore = account.fetchUserInfo();
  await h.finish(0, { status: 'success', user: user() }); await restore;
  assert.equal(account.requiresAuthorization('jd'), false);
  await account.handleCheckAndGetAuth('jd'); await account.handleRecheckAuth('jd');
  assert.equal(h.requests.length, 1, 'JD never requests /api/user/auth');
  assert.equal(h.toasts.at(-1), '京东无需授权');
  assert.equal(account.isAuthModalOpen.value, false);
  assert.equal(account.userProfile.value.auth_status.jd, undefined, 'no fake is_authorized record');
  assert.equal(h.opened.length, 0);
  const missingAuth = h.makeAccount([{ ...activeJD, code: 'fixture', authorization_required: true }]);
  assert.equal(missingAuth.requiresAuthorization('fixture'), true, 'missing endpoint capability is not no-auth');
  assert.equal(h.makeAccount([{ ...activeJD, active: false }]).requiresAuthorization('jd'), true,
    'an inactive platform remains an unavailable placeholder');
  const index = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(index.includes("!requiresAuthorization(p.code) ? '无需授权'"));
  assert.ok(index.includes('class="auth-actions" v-if="requiresAuthorization(p.code)"'), 'no JD authorization button is rendered');
});

test('testJD catalog-only deployment loads curated deals and local-first + network search without PDD or TB', async () => {
  const h = harness(), feed = h.context.EasyShop.createFeeds({ ref: h.context.Vue.ref, api: h.api,
    getUid: () => '', getScope: h.session.scope, showToast: message => h.toasts.push(message) });
  const init = feed.initialize(new URLSearchParams('platform=jd'));
  await h.finish(0, { status: 'success', data: [activeJD] });
  assert.equal(new URL(h.requests[1].url, 'https://shop.test').pathname, '/api/goods/list');
  assert.equal(new URL(h.requests[1].url, 'https://shop.test').searchParams.get('platform'), 'jd');
  await h.finish(1, { status: 'success', data: [{ goods_id: 'JD_OPAQUE', platform: 'jd' }], has_more: false }); await init;
  feed.searchKeyword.value = '京东纸巾'; const search = feed.onSearch();
  const params = new URL(h.requests[2].url, 'https://shop.test').searchParams;
  assert.equal(params.get('platform'), 'jd'); assert.equal(params.get('keyword'), '京东纸巾');
  assert.equal(params.get('sort_by'), 'cost_performance');
  await h.finish(2, { status: 'success', data: [], has_more: false }); await search;
  assert.equal(feed.platform.value, 'jd'); assert.equal(h.requests.length, 3);
  const expand = feed.expandNetworkSearch();
  const netUrl = new URL(h.requests[3].url, 'https://shop.test');
  assert.equal(netUrl.pathname, '/api/home/search');
  assert.equal(netUrl.searchParams.get('platform'), 'jd');
  await h.finish(3, { status: 'success', data: [{ goods_id: 'JD_NET', platform: 'jd' }], has_more: false });
  await expand;
  assert.equal(feed.networkGoodsList.value[0].goods_id, 'JD_NET');
});

for (const goodsId of ['10001', 'JD_OPAQUE_MATERIAL_2']) {
  for (const action of ['copy', 'buy']) {
    test(`testJD ${goodsId} ${action} uses shared detail, verified identity and real-token text without auth`, async () => {
      const code = `p1_jd_${goodsId}`;
      const original = `https://shop.test/detail?item=${code}&uid=SHARER`;
      const h = harness({ url: original, saved: { easy_shop_token: 'token-A' } });
      h.load('detail'); const init = h.mounted[0]();
      await h.finish(0, { status: 'success', user: { ...user(), promoter_mode: true } });
      await h.finish(1, { status: 'success', data: { item_code: code, platform: 'jd', platform_name: '京东', name: 'JD' } }); await init;
      const pending = action === 'copy' ? h.page.handleCopyPromoteLink() : h.page.handleJumpToBuy(); await flush();
      const request = h.requests[2], body = JSON.parse(request.options.body);
      assert.equal(request.url, '/api/promote/convert'); assert.equal(request.options.headers.Authorization, 'Bearer token-A');
      assert.equal(body.item_code, code); assert.equal(body.uid, 'A');
      assert.equal(body.goods_id, undefined); assert.equal(body.platform, undefined);
      assert.equal(body.promoter_id, undefined, 'only the server chooses numeric attribution');
      const command = '京东测试文案\n￥JD_REAL_PLATFORM_TOKEN￥\nhttps://buy.test/JD';
      await h.finish(2, { status: 'success', final_link: 'https://buy.test/JD', promotion_token: '￥JD_REAL_PLATFORM_TOKEN￥', command_text: command }); await pending;
      assert.deepEqual(h.copied, [command]); assert.equal(h.page.authModal.value.visible, false);
      assert.equal(h.requests.filter(item => item.url.startsWith('/api/user/auth')).length, 0);
      if (action === 'buy') {
        const navigation = [...h.timers.values()].find(item => item.delay === 400);
        assert.ok(navigation); navigation.callback(); assert.equal(h.context.location.href, 'https://buy.test/JD');
      }
    });
  }
}

test('testJD missing trusted material stays an explicit error with no fabricated link or authorization', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_jd_NO_LINK_3' });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', data: { item_code: 'p1_jd_NO_LINK_3', platform: 'jd', name: 'JD' } }); await init;
  const pending = h.page.handleCopyPromoteLink(); await flush();
  await h.finish(1, { status: 'error', error_msg: '缺少可信京东物料链接' }); await pending;
  assert.equal(h.page.toastMessage.value, '缺少可信京东物料链接');
  assert.equal(h.page.authModal.value.visible, false); assert.equal(h.copied.length, 0); assert.equal(h.opened.length, 0);
  assert.equal(h.requests.length, 2);
});

test('testJD order amount and date labels follow canonical evidence, not platform or payment guesses', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount([activeJD]);
  account.isLoggedIn.value = true; account.uid.value = 'A';
  const query = account.switchOrderPlatform('jd');
  const item = { platform: 'jd', order_sn: 'line-1', order_time_basis: 'created', order_amount_basis: 'commissionable',
    order_time_str: '2026-11-06 10:00:00', order_pay_time: null, order_pay_time_str: '', order_amount_yuan: 0 };
  await h.finish(0, { status: 'success', data: { sync_status: 'partial', total_commission: 0, settled_commission: 0, order_list: [item] } }); await query;
  assert.equal(account.orderAmountLabel(item), '计佣金额'); assert.equal(account.orderTimeLabel(item), '下单时间');
  assert.equal(account.orderTimeText(item), '2026-11-06 10:00:00');
  assert.equal(account.orderAmountLabel({ order_amount_basis: 'paid' }), '实付');
  assert.equal(account.orderTimeLabel({ order_time_basis: 'paid' }), '付款时间');
  assert.equal(account.orderAmountLabel({}), '订单金额'); assert.equal(account.orderTimeLabel({}), '订单时间');
  assert.equal(account.orderTimeText({ order_time_basis: 'created', order_pay_time_str: 'not-known-paid' }), '未提供');
  assert.equal(account.userOrdersData.value.sync_status, 'partial'); assert.equal(account.userOrdersData.value.settled_commission, 0);
  const source = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(source.includes('orderAmountLabel(ord)')); assert.ok(source.includes('orderTimeLabel(ord)'));
  assert.equal(source.includes("orderPlatform === 'taobao'"), false);
});

test('testJD missing order credentials do not issue a request or alter no-auth catalog availability', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } });
  const account = h.makeAccount([{ ...activeJD, capabilities: { ...activeJD.capabilities, orders: false } }]);
  account.isLoggedIn.value = true; account.uid.value = 'A'; await account.switchOrderPlatform('jd');
  assert.equal(h.requests.length, 0); assert.ok(account.orderMessage.value.includes('订单能力未配置'));
  assert.equal(account.requiresAuthorization('jd'), false); assert.equal(account.supportsPlatform('jd', 'detail'), true);
});

test('feed error sets error without permanently locking hasMore, and retryLoad recovers', async () => {
  const h = harness(), feed = h.makeFeeds();
  const first = feed.loadGoods(true);
  await h.finish(0, { status: 'error', error_msg: '加载失败' }, { status: 500 });
  await first;
  assert.equal(feed.error.value, true);
  assert.equal(feed.hasMore.value, true, 'transient error does not mark feed as permanently exhausted');

  const retry = feed.retryLoad();
  await h.finish(1, { status: 'success', data: [{ goods_id: 'BOOM_1', platform: 'pdd' }], has_more: false });
  await retry;
  assert.equal(feed.error.value, false);
  assert.equal(feed.goodsList.value.length, 1);
  assert.equal(feed.goodsList.value[0].goods_id, 'BOOM_1');
});

test('feed state snapshot is scoped to session and restores platform, sort, keyword and list on return', async () => {
  const h = harness(), feed = h.makeFeeds();
  feed.searchKeyword.value = '纸巾';
  const load = feed.switchPlatform('pdd');
  await h.finish(0, { status: 'success', data: [{ goods_id: 'B1', platform: 'pdd' }], has_more: true });
  await load;
  feed.saveState();

  const restored = h.makeFeeds();
  restored.initializeFeed(new URLSearchParams('platform=pdd&keyword=纸巾'));
  assert.equal(h.requests.length, 1, 'restores from sessionStorage without issuing a new request');
  assert.equal(restored.platform.value, 'pdd');
  assert.equal(restored.sortBy.value, 'cost_performance');
  assert.equal(restored.searchKeyword.value, '纸巾');
  assert.equal(restored.goodsList.value.length, 1);
  assert.equal(restored.goodsList.value[0].goods_id, 'B1');
});

test('syncAndQueryOrders schedules bounded follow-up polling when sync_status is running and stops on completion or logout', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
  h.session.saveUser(user());
  account.isLoggedIn.value = true;
  account.uid.value = 'A';

  const initial = account.syncAndQueryOrders(false);
  await h.finish(0, { status: 'success', data: { sync_status: 'running', order_list: [] } });
  await initial;

  const pollTimer = [...h.timers.values()].find(t => t.delay === 2000);
  assert.ok(pollTimer, 'schedules a 2000ms follow-up poll when sync_status is running');
  pollTimer.callback();
  assert.equal(h.requests.length, 2);
  await h.finish(1, { status: 'success', data: { sync_status: 'ok', order_list: [{ order_sn: 'ORD-1' }] } });
  await flush();
  assert.equal(account.userOrdersData.value.order_list.length, 1);
  assert.equal([...h.timers.values()].some(t => t.delay === 2000), false, 'stops polling once sync_status is no longer running');

  // Verify defaultOrderThumb and handleOrderThumbError fallback
  assert.ok(account.defaultOrderThumb.startsWith('data:image/svg+xml'));
  const imgTarget = { src: 'https://broken.test/thumb.jpg' };
  account.handleOrderThumbError({ target: imgTarget });
  assert.equal(imgTarget.src, account.defaultOrderThumb);
});

test('detail commandModal stores latest copied promotion command and clears on session invalidation or disposal', async () => {
  const h = harness({ url: 'https://shop.test/detail?item=p1_A', saved: { easy_shop_token: 'token-A' } });
  h.load('detail'); const init = h.mounted[0]();
  await h.finish(0, { status: 'success', user: user() });
  await h.finish(1, { status: 'success', data: { item_code: 'p1_A', platform: 'pdd', name: 'A' } }); await init;
  assert.equal(h.page.commandModal.value.text, '');
  assert.equal(h.page.commandModal.value.visible, false);

  const copy = h.page.handleCopyPromoteLink(); await flush();
  await h.finish(2, { status: 'success', final_link: 'https://buy.test/A', command_text: '专属口令文案 https://buy.test/A' });
  await copy;
  assert.equal(h.page.commandModal.value.visible, true);
  assert.equal(h.page.commandModal.value.text, '专属口令文案 https://buy.test/A');

  h.page.copyCommandFromModal();
  assert.equal(h.copied.at(-1), '专属口令文案 https://buy.test/A');
  h.page.closeCommandModal();
  assert.equal(h.page.commandModal.value.visible, false);

  const copy2 = h.page.handleCopyPromoteLink(); await flush();
  await h.finish(3, { status: 'error', detail: 'expired' }, { status: 401 });
  await copy2;
  assert.equal(h.page.commandModal.value.visible, false);
  assert.equal(h.page.commandModal.value.text, '');

  h.page.dispose();
  assert.equal(h.page.commandModal.value.visible, false);
  assert.equal(h.page.commandModal.value.text, '');
});

test('switching platforms while searching preserves activeKeyword and queries curated good-deal feed for new platform', async () => {
  const h = harness(), feeds = h.makeFeeds();
  feeds.searchKeyword.value = '维达纸巾';
  const searchAll = feeds.onSearch();
  await h.finish(0, { status: 'success', data: [{ goods_id: 'P-SEARCH', platform: 'pdd', name: '拼多多纸巾' }], has_more: false });
  await searchAll;
  assert.equal(feeds.activeKeyword.value, '维达纸巾');

  const switchTb = feeds.switchPlatform('taobao');
  assert.ok(h.requests[1].url.startsWith('/api/goods/list?'));
  assert.ok(h.requests[1].url.includes('platform=taobao'));
  assert.ok(h.requests[1].url.includes('sort_by=cost_performance'));
  assert.ok(h.requests[1].url.includes(encodeURIComponent('维达纸巾')));
  await h.finish(1, { status: 'success', data: [{ goods_id: 'TB-SEARCH', platform: 'taobao', name: '淘宝纸巾' }], has_more: false });
  await switchTb;
  assert.equal(feeds.platform.value, 'taobao');
  assert.equal(feeds.activeKeyword.value, '维达纸巾');
  assert.equal(feeds.goodsList.value[0].goods_id, 'TB-SEARCH');
});

test('universal converter on My tab converts command/link, resolves product card, copies command and clears state', async () => {
  const h = harness({ saved: { easy_shop_token: 'token-A' } }), account = h.makeAccount();
  h.session.saveUser({ ...user('u_8bb0595a', 'token-A'), promoter_mode: true });
  account.isLoggedIn.value = true;
  account.isPromoterMode.value = true;
  account.uid.value = 'u_8bb0595a';

  account.universalInput.value = '3！CEDABDWqj8boqBMC！ CZ154 可口可乐';
  account.universalPlatform.value = 'auto';
  const converting = account.handleUniversalConvert();
  assert.equal(account.universalLoading.value, true);
  assert.equal(h.requests[0].url, '/api/promote/universal');
  assert.deepEqual(JSON.parse(h.requests[0].options.body), {
    text: '3！CEDABDWqj8boqBMC！ CZ154 可口可乐',
    platform: 'auto',
    uid: 'u_8bb0595a',
  });

  await h.finish(0, {
    status: 'success',
    platform: 'jd',
    platform_name: '京东',
    final_link: 'https://u.jd.com/e6UTD49',
    short_url: 'https://u.jd.com/e6UTD49',
    promotion_token: '！V4J3W3uA3RfEwWmX！ CA1331',
    command_text: '【京东】可口可乐\n👉抢购链接：https://u.jd.com/e6UTD49\n【平台口令】！V4J3W3uA3RfEwWmX！ CA1331',
    attribution_status: 'verified',
    product: {
      platform: 'jd',
      goods_id: 'JD_ENC_1',
      goods_sign: 'JD_ENC_1',
      name: '可口可乐汽水整箱',
      price: 49.2,
      coupon_amount: 5.0,
      commission_amount: 1.97,
    },
  });
  await converting;

  assert.equal(account.universalLoading.value, false);
  assert.equal(account.universalResult.value.platform, 'jd');
  assert.equal(account.universalResult.value.product.name, '可口可乐汽水整箱');

  account.copyUniversalCommand();
  assert.ok(h.copied.at(-1).includes('https://u.jd.com/e6UTD49'));

  account.copyUniversalShortLink();
  assert.equal(h.copied.at(-1), 'https://u.jd.com/e6UTD49');

  account.buyUniversalProduct();
  assert.equal(h.context.location.href, 'https://u.jd.com/e6UTD49');

  account.clearUniversalConvert();
  assert.equal(account.universalInput.value, '');
  assert.equal(account.universalResult.value, null);
  assert.equal(account.universalError.value, '');
});

test('formatSales converts raw numeric sales >= 10000 to 万+ format while preserving existing strings', () => {
  const { context: { EasyShop: shop } } = harness();
  assert.equal(shop.formatSales('1000000'), '已售 100万+');
  assert.equal(shop.formatSales('45000'), '已售 4.5万+');
  assert.equal(shop.formatSales('850'), '已售 850');
  assert.equal(shop.formatSales('已拼10万+件'), '已售 10万+件');
});

test('handleRegisterOrLogin sends explicit mode=login vs mode=register and universal product title badge stays inline', async () => {
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  assert.ok(css.includes('.universal-product-title .plat-badge'));
  assert.ok(css.includes('position: static'));

  const h = harness(), account = h.makeAccount();
  account.formPhone.value = '13900001111';
  account.formPassword.value = '123456';
  account.isRegisterMode.value = false;

  const loginAttempt = account.handleRegisterOrLogin();
  assert.equal(h.requests[0].url, '/api/user/register_or_login');
  assert.equal(JSON.parse(h.requests[0].options.body).mode, 'login');
  await h.finish(0, { detail: '该手机号尚未注册，请先切换到「新用户注册」' }, { status: 400 });
  await loginAttempt;
  assert.equal(account.isLoggedIn.value, false);

  account.isRegisterMode.value = true;
  const regAttempt = account.handleRegisterOrLogin();
  assert.equal(JSON.parse(h.requests[1].options.body).mode, 'register');
  await h.finish(1, { status: 'success', user: user('u_new123', 'tok_new') });
  await regAttempt;
  assert.equal(account.isLoggedIn.value, true);
});

test('unified feed removes extra sort tabs, shows 4 platform chips only, and auto-switches score <-> cost_performance on search', async () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.equal(indexHtml.includes('sort-bar'), false, 'index.html removes extra sort tabs');
  assert.equal(indexHtml.includes('switchBoomSort'), false, 'index.html removes sort-tab click handlers');
  assert.equal(indexHtml.includes('channel-scroller'), false, 'index.html removes duplicate channel leaderboard');
  assert.ok(indexHtml.includes('v-for="p in filterPlatforms"'), 'index.html renders 全部 + 3 platform filter chips');
  assert.ok(indexHtml.includes('expandNetworkSearch'), 'index.html provides bottom expand full-network action');

  const h = harness(), feed = h.makeFeeds();
  assert.equal(feed.sortBy.value, 'score');
  const initialLoad = feed.loadGoods(true);
  assert.equal(new URL(h.requests[0].url, 'https://shop.test').searchParams.get('sort_by'), 'score');
  await h.finish(0, goodsResponse('score-1', false));
  await initialLoad;

  feed.searchKeyword.value = '抽纸';
  const searchLoad = feed.onSearch();
  assert.equal(feed.sortBy.value, 'cost_performance');
  const searchQuery = new URL(h.requests[1].url, 'https://shop.test').searchParams;
  assert.equal(searchQuery.get('keyword'), '抽纸');
  assert.equal(searchQuery.get('sort_by'), 'cost_performance');
  await h.finish(1, goodsResponse('cp-1', false));
  await searchLoad;

  const clearLoad = feed.clearSearch();
  assert.equal(feed.sortBy.value, 'score');
  assert.equal(new URL(h.requests[2].url, 'https://shop.test').searchParams.get('sort_by'), 'score');
  await h.finish(2, goodsResponse('score-2', false));
  await clearLoad;
});

test('desktop icon tags, manifest and add-to-home-screen guide work without login state', () => {
  for (const page of ['index.html', 'detail.html', 'group_help.html']) {
    const html = fs.readFileSync(path.join(root, 'static', page), 'utf8');
    assert.ok(html.includes('/static/icons/apple-touch-icon.png'), `${page} links apple-touch-icon`);
    assert.ok(html.includes('/static/icons/icon-192.png'), `${page} links icon-192`);
    assert.ok(html.includes('/manifest.json'), `${page} links manifest.json`);
  }
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(indexHtml.includes('<title>好价商品 - 淘宝京东拼多多隐藏优惠券、算单价与多人团互助</title>'), 'index.html uses updated brand title');
  assert.ok(indexHtml.includes('内部') && indexHtml.includes('隐藏') && indexHtml.includes('实时爆料'), 'index.html hero guide highlights internal, hidden and live deals');
  assert.equal(/专挖三平台|普通页面难刷到的真低价/.test(indexHtml), false, 'index.html removes generic 3-platform phrasing');
  const manifest = JSON.parse(fs.readFileSync(path.join(root, 'static', 'manifest.json'), 'utf8'));
  assert.equal(manifest.name, '好价商品');
  assert.equal(manifest.short_name, '好价商品');
  assert.equal(manifest.display, 'standalone');
  assert.equal(manifest.icons.length, 2);

  // 1. 普通浏览器首次访问：刚进入时不打扰（showDesktopBanner 为 false），使用满 45 秒后才展示引导条
  const h1 = harness({ url: 'https://shop.test/' });
  h1.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15';
  const browser1 = h1.context.EasyShop.createBrowserTools({ ref: h1.context.Vue.ref });
  assert.equal(browser1.isStandalone.value, false);
  assert.equal(browser1.showDesktopBanner.value, false);
  const delayTimers = [...h1.timers.values()].filter(t => t.delay === 45000);
  assert.equal(delayTimers.length, 1);
  delayTimers[0].callback();
  assert.equal(browser1.showDesktopBanner.value, true);
  browser1.triggerAddToDesktop();
  assert.equal(browser1.isDesktopGuideOpen.value, true);
  assert.equal(browser1.desktopGuidePlatform.value, 'ios');
  browser1.closeDesktopGuide(true);
  assert.equal(browser1.isDesktopGuideOpen.value, false);
  assert.equal(browser1.showDesktopBanner.value, false);
  assert.equal(h1.context.localStorage.getItem('easy_shop_desktop_banner_dismissed'), '1');
  browser1.dispose();

  // 2. 微信内置浏览器识别为 wechat 引导
  const h2 = harness({ url: 'https://shop.test/' });
  h2.context.navigator.userAgent = 'Mozilla/5.0 (Linux; Android 14) MicroMessenger/8.0.50';
  const browser2 = h2.context.EasyShop.createBrowserTools({ ref: h2.context.Vue.ref });
  browser2.triggerAddToDesktop();
  assert.equal(browser2.isDesktopGuideOpen.value, true);
  assert.equal(browser2.desktopGuidePlatform.value, 'wechat');
  browser2.dispose();

  // 3. 从桌面图标启动 (?from=desktop)：自动识别为 standalone 并隐藏引导条
  const h3 = harness({ url: 'https://shop.test/?from=desktop' });
  const browser3 = h3.context.EasyShop.createBrowserTools({ ref: h3.context.Vue.ref });
  assert.equal(browser3.isStandalone.value, true);
  assert.equal(browser3.showDesktopBanner.value, false);
  assert.equal(h3.context.localStorage.getItem('easy_shop_desktop_installed'), '1');
  browser3.dispose();
});

test('concept unification: activeKeyword reactivity, first-screen universal convert, clean order sync query and group_help reversible expiry', async () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const groupHelpJs = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const appJs = fs.readFileSync(path.join(root, 'static', 'js', 'app.js'), 'utf8');

  // 1. 搜索态隐藏价值导购提示条，有搜索词时支持在底部展开全网搜索与清空返回
  assert.ok(indexHtml.includes('v-if="showValueGuide && !activeKeyword"'), 'guide strip hides when activeKeyword is committed');
  assert.ok(indexHtml.includes('@click="clearSearch"'), 'search input exposes clearSearch button');

  const h = harness(), feed = h.makeFeeds();
  assert.equal(feed.activeKeyword.value, '');
  feed.searchKeyword.value = '牛奶';
  const searchP = feed.onSearch();
  assert.equal(feed.activeKeyword.value, '牛奶');
  await h.finish(0, goodsResponse('milk-1', false));
  await searchP;
  const clearP = feed.clearSearch();
  assert.equal(feed.activeKeyword.value, '');
  await h.finish(1, goodsResponse('boom-1', false));
  await clearP;

  // 2. 「我的」页面万能查券卡片位于注册/统计卡片之前，确保首屏直达
  assert.ok(
    indexHtml.indexOf('class="universal-convert-card"') < indexHtml.indexOf('class="auth-reg-card"'),
    'universal-convert-card appears before auth-reg-card on My tab'
  );

  // 3. 万能查券错误仅在卡片内联展示，不重复触发顶部 Toast；订单同步不携带冗余 force 参数
  const hAcc = harness({ saved: { easy_shop_token: 'tok_clean' } });
  const account = hAcc.makeAccount();
  hAcc.session.saveUser(user('u_clean', 'tok_clean'));
  account.isLoggedIn.value = true;
  account.uid.value = 'u_clean';
  account.universalInput.value = '一段无法识别的纯文本标题';
  const convP = account.handleUniversalConvert();
  const toastsBeforeFail = hAcc.toasts.length;
  await hAcc.finish(0, { detail: '未能识别出拼多多商品链接' }, { status: 400 });
  await convP;
  assert.equal(account.universalError.value, '未能识别出拼多多商品链接');
  assert.equal(hAcc.toasts.length, toastsBeforeFail, 'universalError does not duplicate showToast');

  const orderP = account.syncAndQueryOrders(false);
  const orderUrl = new URL(hAcc.requests[1].url, 'https://shop.test');
  assert.equal(orderUrl.searchParams.has('force'), false, 'orders query omits dead force parameter');
  await hAcc.finish(1, { status: 'success', sync_status: 'idle', data: [] });
  await orderP;

  // 4. 拼团互助：24h 内被误标 expired 的团允许重新上架，物理到期 (remaining_seconds <= 0) 才彻底锁定
  assert.ok(
    groupHelpHtml.includes("(item.group_status === 'full' || item.group_status === 'expired') && item.remaining_seconds > 0"),
    'group_help.html allows relisting expired groups while remaining_seconds > 0'
  );
  assert.ok(groupHelpJs.includes('⚪ 已下架（可恢复）'), 'group_help.js distinguishes reversible crowd-marked expiry');
  assert.ok(appJs.includes('global.history.replaceState'), 'app.js syncs currentTab to URL via history.replaceState');
});

test('smart search auto-routes links/tokens to universal converter, extracts e.tb.cn titles, and supports 1-click keyword recovery', async () => {
  const h = harness();
  h.load('app');
  const boot = h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: platformFixtures });
  await h.finish(1, goodsResponse('GOODS-1', false));
  await boot;

  // 1. 好价搜索框粘贴京东分享短链 -> 自动切到「我的」页并触发链接解析，无需用户区分入口
  h.page.searchKeyword.value = 'https://u.jd.com/e6UTD49';
  const convertPromise = h.page.onSearchGoods();
  assert.equal(h.page.currentTab.value, 'user');
  assert.equal(h.page.searchKeyword.value, '');
  assert.equal(h.page.universalInput.value, 'https://u.jd.com/e6UTD49');
  assert.equal(h.requests.at(-1).url, '/api/promote/universal');
  await h.finish(h.requests.length - 1, {
    status: 'success',
    platform: 'jd',
    platform_name: '京东',
    final_link: 'https://u.jd.com/e6UTD49',
    command_text: 'https://u.jd.com/e6UTD49',
  });
  await convertPromise;
  assert.equal(h.page.universalResult.value.final_link, 'https://u.jd.com/e6UTD49');

  // 2. 搜索框粘贴带商品标题的 e.tb.cn 手淘短链 -> 自动提取商品标题并在淘宝筛选下检索好价库同款
  h.page.currentTab.value = 'home';
  h.page.searchKeyword.value = '【淘宝】https://e.tb.cn/h.6AbCdEf 「心相印茶语抽纸整箱」点击链接直接打开';
  const etbSearch = h.page.onSearchGoods();
  const searchReq = h.requests.at(-1);
  assert.ok(searchReq.url.startsWith('/api/goods/list?'));
  assert.equal(new URL(searchReq.url, 'https://shop.test').searchParams.get('platform'), 'taobao');
  assert.equal(new URL(searchReq.url, 'https://shop.test').searchParams.get('keyword'), '心相印茶语抽纸整箱');
  assert.equal(new URL(searchReq.url, 'https://shop.test').searchParams.get('sort_by'), 'cost_performance');
  await h.finish(h.requests.length - 1, { status: 'success', data: [{ goods_sign: 'TB-PAPER', platform: 'taobao' }], has_more: false });
  await etbSearch;

  // 3. 在链接解析框误输纯商品名 -> 返回 suggested_keyword 并支持一键跳回好价页搜索
  h.page.currentTab.value = 'user';
  h.page.universalPlatform.value = 'pdd';
  h.page.universalInput.value = '蓝牙耳机';
  const wrongInput = h.page.handleUniversalConvert();
  await h.finish(h.requests.length - 1, {
    status: 'error',
    error_code: 'KEYWORD_NOT_LINK',
    error_msg: '这里用于解析商品分享链接或口令哦～搜索「蓝牙耳机」请点击下方按钮前往好价页搜索。',
    suggested_keyword: '蓝牙耳机',
    suggested_platform: 'pdd',
  });
  await wrongInput;
  assert.equal(h.page.universalSuggestedKeyword.value, '蓝牙耳机');
  const recoverSearch = h.page.searchUniversalKeyword();
  const recUrl = new URL(h.requests.at(-1).url, 'https://shop.test');
  assert.equal(h.page.currentTab.value, 'home');
  assert.equal(recUrl.pathname, '/api/goods/list');
  assert.equal(recUrl.searchParams.get('platform'), 'pdd');
  assert.equal(recUrl.searchParams.get('keyword'), '蓝牙耳机');
  await h.finish(h.requests.length - 1, goodsResponse('EARPHONE-1', false));
  await recoverSearch;
});

test('WeChat browser intercepts Taobao jump into command modal while detail disables CTAs on invalid goods, with zero sensitive words', async () => {
  // 1. 失效商品详情页底部操作按钮处于不可操作态 (canOperateDetail === false)
  const hInvalid = harness({ url: 'https://shop.test/detail?item=p1_INVALID_999' });
  hInvalid.load('detail');
  const initInvalid = hInvalid.mounted[0]();
  await hInvalid.finish(0, { status: 'error', error_code: 'PRODUCT_OFF_PROMOTION', error_msg: '该商品已下架' }, { status: 404 });
  await initInvalid;
  assert.equal(hInvalid.page.canOperateDetail.value, false);
  await hInvalid.page.handleJumpToBuy();
  await hInvalid.page.handleCopyPromoteLink();
  assert.equal(hInvalid.requests.length, 1, 'disabled detail CTAs never fire promote/convert');

  // 2. 微信内置浏览器点击淘宝商品「立即领券下单」时不触发白屏 location 跳转，而是弹出淘口令复制引导窗
  const hWx = harness({ url: 'https://shop.test/detail?item=p1_TB_1' });
  hWx.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) MicroMessenger/8.0.50';
  hWx.load('detail');
  const initWx = hWx.mounted[0]();
  await hWx.finish(0, {
    status: 'success',
    data: { item_code: 'p1_TB_1', platform: 'taobao', platform_name: '淘宝', name: '淘宝测试好物', price: 19.9 },
  });
  await initWx;
  assert.equal(hWx.page.canOperateDetail.value, true);
  const buyWx = hWx.page.handleJumpToBuy();
  await flush();
  await hWx.finish(1, {
    status: 'success',
    final_link: 'https://uland.taobao.com/coupon/edetail?e=test',
    short_url: 'https://s.click.taobao.com/abc',
    promotion_token: '￥TB123456￥',
    command_text: '【淘宝】淘宝测试好物 ￥TB123456￥',
  });
  await buyWx;
  assert.equal(hWx.page.commandModal.value.visible, true);
  assert.equal(hWx.page.commandModal.value.wechatGuide, true);
  assert.equal([...hWx.timers.values()].some(t => t.delay === 400), false, 'WeChat Taobao buy does not navigate into blocked white screen');
  assert.ok(hWx.copied.at(-1).includes('￥TB123456￥'));

  // 3. 底部导航统一精简为「今日捡漏 / 多人团互助 / 我的」且全量前端静态资源零敏感词
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const groupHelpJs = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const groupHelpCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  const detailCss = fs.readFileSync(path.join(root, 'static', 'css', 'detail.css'), 'utf8');
  const styleCss = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  assert.ok(indexHtml.includes('<span>今日捡漏</span>'));
  assert.ok(groupHelpHtml.includes('<span>今日捡漏</span>'));
  assert.equal(indexHtml.includes('<span>首页</span>'), false);
  assert.equal(indexHtml.includes('<span>爆单推广</span>'), false);
  const forbidden = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现/;
  for (const [name, content] of [
    ['index.html', indexHtml],
    ['detail.html', detailHtml],
    ['detail.css', detailCss],
    ['group_help.html', groupHelpHtml],
    ['group_help.js', groupHelpJs],
    ['group_help.css', groupHelpCss],
    ['style.css', styleCss],
  ]) {
    assert.equal(forbidden.test(content), false, `${name} must not contain any WeChat-sensitive rebate/cash words`);
  }
});

test('group_help anti-sabotage UI allows anonymous multi-seat join, prompts inline login on takedown, and keeps non-takedown feedback enabled for banned users', async () => {
  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('group_help');
  h.mounted[0]();
  await flush();
  // Initial /api/group_help/list response
  await h.finish(0, {
    status: 'success',
    data: {
      items: [
        { group_order_id: '3495229659187300001', goods_name: '维达抽纸', group_status: 'active', remain_people: 2, total_people: 3, remaining_seconds: 36000 },
      ],
      total: 1,
      has_more: false,
      pending_count: 0,
      viewer_guard: { logged_in: false, can_takedown: false, strikes: 0, permanent_ban: false, reason: '' },
    },
  });

  // 1. 匿名打开差 2 人的团：未点击去拼多多前反馈按钮禁用防误触；点击复制/跳转后解锁，「我已参团」无需登录即可直接提交 -1
  h.page.openDetail(h.page.items.value[0]);
  assert.equal(h.page.hasNotClickedSelected.value, true);
  assert.equal(h.page.isJoinedBtnDisabled(h.page.selectedGroup.value), true);
  h.page.requestFeedback('joined_one');
  assert.ok(h.page.toastMsg.value.includes('底部按钮'));
  // 模拟点底部按钮去拼多多查看
  h.page.items.value[0].share_code = 'SAB001';
  h.page.selectedGroup.value.share_code = 'SAB001';
  await h.page.copyGroupToken(h.page.selectedGroup.value);
  assert.equal(h.page.hasNotClickedSelected.value, false);
  assert.equal(h.page.isJoinedBtnDisabled(h.page.selectedGroup.value), false);
  h.page.requestFeedback('joined_one');
  assert.equal(h.requests.at(-1).url, '/api/group_help/feedback/3495229659187300001');
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: { group_order_id: '3495229659187300001', goods_name: '维达抽纸', group_status: 'active', remain_people: 1, total_people: 3, remaining_seconds: 35990 },
  });
  assert.equal(h.page.hasJoinedGroup('3495229659187300001'), true);
  assert.equal(h.page.isJoinedBtnDisabled(h.page.selectedGroup.value), true, 'same device cannot click joined_one twice on same group');

  // 2. 免登录点击下架类按钮（「已失效」）-> 不弹登录弹窗，直接拉起首次诚信提醒 -> 确认后提交并保存统一初始账号凭证
  h.page.requestFeedback('mark_expired');
  assert.equal(h.page.creditWarnModal.value.visible, true);
  h.page.confirmCreditWarnAndSubmit();
  assert.equal(h.requests.at(-1).url, '/api/group_help/feedback/3495229659187300001');
  await h.finish(h.requests.length - 1, {
    status: 'success',
    auth_token: 'tok_sab1',
    viewer_guard: { logged_in: true, uid: 'u_sab1', can_takedown: true, strikes: 0, permanent_ban: false, reason: '' },
    data: { group_order_id: '3495229659187300001', goods_name: '维达抽纸', group_status: 'expired', remain_people: 1, total_people: 3, remaining_seconds: 35980 },
  });
  assert.equal(h.context.localStorage.getItem('easy_shop_token'), 'tok_sab1');

  // 3. 当该账号因乱标被团长恢复而限制下架权限 (can_takedown === false) 时：
  //    - 对差 2 人的他人拼团（点击去拼多多后）：「人已满 / 已失效」被禁用 (isTakedownBlockedForSelected === true)，但「我已参团」依然可用！
  //    - 对差 1 人的他人拼团：「我已参团」也被禁用（因为点完会触发下架）！
  //    - 对自己发布的拼团：不受他人下架限制影响！
  const fetchBanned = h.page.fetchGroups(true);
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      items: [
        { group_order_id: '3495229659187300002', goods_name: '清风抽纸(差2人)', share_code: 'SAB002', group_status: 'active', remain_people: 2, total_people: 3, remaining_seconds: 30000 },
        { group_order_id: '3495229659187300003', goods_name: '心相印抽纸(差1人)', share_code: 'SAB003', group_status: 'active', remain_people: 1, total_people: 2, remaining_seconds: 30000 },
      ],
      total: 2,
      has_more: false,
      pending_count: 0,
      viewer_guard: { logged_in: true, uid: 'u_sab1', can_takedown: false, strikes: 2, permanent_ban: true, reason: '下架权限已停用' },
    },
  });
  await fetchBanned;

  h.page.openDetail(h.page.items.value[0]); // remain_people === 2
  await h.page.copyGroupToken(h.page.selectedGroup.value);
  assert.equal(h.page.isTakedownBlockedForSelected.value, true);
  assert.equal(h.page.isJoinedBtnDisabled(h.page.selectedGroup.value), false, 'banned user can still click joined_one when remain_people >= 2');

  h.page.openDetail(h.page.items.value[1]); // remain_people === 1
  await h.page.copyGroupToken(h.page.selectedGroup.value);
  assert.equal(h.page.isTakedownBlockedForSelected.value, true);
  assert.equal(h.page.isJoinedBtnDisabled(h.page.selectedGroup.value), true, 'banned user cannot take down 1-remaining group via joined_one');

  h.page.myGroups.value = [{ group_order_id: '3495229659187300009', owner_token: 'own_tok', group_status: 'full', remain_people: 1, remaining_seconds: 20000 }];
  h.page.openDetail(h.page.myGroups.value[0]);
  assert.equal(h.page.isTakedownBlockedForSelected.value, false, 'banned user can still manage their own group');

  // 4. 极简团长恢复：owner_token 直接走标准 JSON body，不引入自定义 HTTP 请求头
  const relistP = h.page.quickMyGroupRelist(h.page.myGroups.value[0]);
  const relistReq = h.requests.at(-1);
  assert.equal(relistReq.options.headers['X-Group-Owner-Token'], undefined);
  assert.deepEqual(JSON.parse(relistReq.options.body), {
    action: 'set_remain',
    remain_people: 1,
    owner_token: 'own_tok',
  });
  await h.finish(h.requests.length - 1, {
    status: 'success',
    penalized_saboteur: true,
    data: { group_order_id: '3495229659187300009', goods_name: '自有拼团', group_status: 'active', remain_people: 1, remaining_seconds: 19995 },
  });
  await relistP;
});

test('viral sharing & deep-linking: ?gid= auto-open and full-group retention, detail/site share copy, invite_code persistence, and internal link routing', async () => {
  // 1. 多人团分享直达链接 (?gid=...&invite_code=...)：在架拼团自动弹开详情并动态更新标题，复制分享带 invite_code
  const hActive = harness({
    url: 'https://shop.test/group_help?gid=3495229659187300088&invite_code=INV_FROM_FRIEND',
    saved: { easy_shop_invite_code: 'INV_MY_SELF' },
  });
  hActive.load('group_help');
  hActive.mounted[0]();
  await flush();
  assert.equal(hActive.context.localStorage.getItem('easy_shop_pending_invite'), 'INV_FROM_FRIEND');
  const listIdx = hActive.requests.findIndex(r => r.url.startsWith('/api/group_help/list'));
  const detailIdx = hActive.requests.findIndex(r => r.url === '/api/group_help/detail/3495229659187300088');
  assert.ok(listIdx >= 0 && detailIdx >= 0);
  await hActive.finish(listIdx, {
    status: 'success',
    data: { items: [], total: 0, has_more: false, pending_count: 0, viewer_guard: { logged_in: false, can_takedown: false, strikes: 0, reason: '' } },
  });
  await hActive.finish(detailIdx, {
    status: 'success',
    data: {
      group_order_id: '3495229659187300088',
      goods_name: '维达超韧抽纸24包整箱',
      group_price: 26.9,
      parse_status: 'parsed',
      group_status: 'active',
      remain_people: 2,
      total_people: 3,
      remaining_seconds: 36000,
    },
  });
  assert.equal(hActive.page.selectedGroup.value.group_order_id, '3495229659187300088');
  assert.equal(hActive.context.document.title, '【差2人 ¥26.9】维达超韧抽纸24包整箱 - 攒次拼团');
  assert.equal(
    hActive.context.location.href,
    'https://shop.test/group_help?gid=3495229659187300088&invite_code=INV_FROM_FRIEND',
    'opening ?gid= opens group detail drawer on site without auto-redirecting away'
  );
  await hActive.page.shareGroup(hActive.page.selectedGroup.value);
  assert.ok(hActive.copied.at(-1).includes('https://shop.test/group_help?gid=3495229659187300088&invite_code=INV_MY_SELF'));
  hActive.page.closeDetail();
  assert.equal(hActive.context.document.title, '多人团 · 帮拼攒次数');

  // 2. 多人团分享直达链接已拼满或已结束时：优雅留存在互助大厅并弹出友好提示，绝不白屏或报错劝退
  const hFull = harness({ url: 'https://shop.test/group_help?gid=3495229659187300099' });
  hFull.load('group_help');
  hFull.mounted[0]();
  await flush();
  await hFull.finish(0, {
    status: 'success',
    data: { items: [], total: 0, has_more: false, pending_count: 0 },
  });
  await hFull.finish(1, {
    status: 'success',
    data: {
      group_order_id: '3495229659187300099',
      goods_name: '已拼满商品',
      parse_status: 'parsed',
      group_status: 'full',
      remain_people: 0,
      remaining_seconds: 12000,
    },
  });
  assert.equal(hFull.page.selectedGroup.value, null);
  assert.ok(hFull.page.toastMsg.value.includes('该拼团刚刚拼满或已结束'));

  // 3. 商品详情页好价分享 & 访客点开分享链接保留 invite_code 直达注册预填
  const hDetail = harness({
    url: 'https://shop.test/detail?item=p1_G100&invite_code=INV_SHARER',
  });
  hDetail.load('detail');
  const initDetail = hDetail.mounted[0]();
  await hDetail.finish(0, {
    status: 'success',
    data: { item_code: 'p1_G100', platform: 'pdd', name: '农夫山泉矿泉水24瓶', price: 19.9, has_coupon: true, coupon_amount: 5 },
  });
  await initDetail;
  assert.equal(hDetail.context.localStorage.getItem('easy_shop_pending_invite'), 'INV_SHARER', 'guest session.clear preserves pending invite');
  assert.equal(hDetail.context.document.title, '【好价商品 ¥19.90】农夫山泉矿泉水24瓶 - 好价商品');
  await hDetail.page.handleShareDetail();
  assert.ok(!hDetail.requests.some(r => r.url.includes('/api/promote/convert')), 'sharing detail page copies site link without triggering promote/convert');
  assert.equal(hDetail.requests.length, 2, 'sharing detail page only adds lightweight share action telemetry');
  assert.ok(hDetail.requests[1].url.includes('/api/goods/action'));
  assert.equal(JSON.parse(hDetail.requests[1].options.body).action, 'share');
  assert.equal(JSON.parse(hDetail.requests[1].options.body).item_code, 'p1_G100');
  await hDetail.finish(1, { status: 'success' });
  assert.ok(hDetail.copied.at(-1).includes('https://shop.test/detail?'));
  assert.ok(hDetail.copied.at(-1).includes('item=p1_G100'));
  assert.equal(hDetail.copied.at(-1).includes('goods_id='), false);
  assert.ok(hDetail.copied.at(-1).includes('（立减¥5.00）'));
  hDetail.page.goToRegister();
  const regUrl = new URL(hDetail.context.location.href, 'https://shop.test');
  assert.equal(regUrl.pathname, '/');
  assert.equal(regUrl.searchParams.get('tab'), 'user');
  assert.equal(regUrl.searchParams.get('invite_code'), 'INV_SHARER');
  assert.equal(regUrl.searchParams.get('redirect'), '/detail?item=p1_G100&invite_code=INV_SHARER');

  // 4. 主站「我的」页一键分享邀请链接 + 粘贴站内分享文案自动路由直达（不误调电商转链 API）
  const hApp = harness({
    url: 'https://shop.test/?invite_code=INV_URL_INIT',
  });
  hApp.load('app');
  const bootApp = hApp.mounted[0]();
  await flush();
  await hApp.finish(0, { status: 'success', data: platformFixtures });
  await hApp.finish(1, goodsResponse('HOME-1', false));
  await bootApp;
  assert.equal(hApp.page.formInviteCode.value, 'INV_URL_INIT');
  assert.equal(hApp.page.isRegisterMode.value, true);

  // 未登录分享整站推荐链接 -> 纯净根域名链接；登录后分享 -> 自动携带专属 invite_code
  hApp.page.shareSiteInvite();
  assert.ok(hApp.copied.at(-1).includes('https://shop.test/'));
  hApp.session.saveUser({ uid: 'u_inv', phone: '13800001111', auth_token: 'tok_inv', invite_code: 'INV_VIP88' });
  hApp.page.isLoggedIn.value = true;
  hApp.page.userProfile.value = { ...hApp.page.userProfile.value, invite_code: 'INV_VIP88' };
  hApp.page.shareSiteInvite();
  assert.ok(hApp.copied.at(-1).includes('https://shop.test/?invite_code=INV_VIP88'));

  // 搜索框或万能解析框粘贴站内多人团/商品详情分享文案 -> 直接站内跳转，绝不发往 /api/promote/universal
  const reqCountBeforeRoute = hApp.requests.length;
  hApp.page.searchKeyword.value = '🔥 拼多多多人团【还差1人】👉 https://shop.test/group_help?gid=3495229659187300088';
  await hApp.page.onSearchGoods();
  assert.equal(hApp.context.location.href, '/group_help?gid=3495229659187300088');
  assert.equal(hApp.requests.length, reqCountBeforeRoute);

  hApp.page.universalInput.value = '🛒 发现一个好价商品 👉 https://shop.test/detail?item=p1_G100';
  await hApp.page.handleUniversalConvert();
  assert.equal(hApp.context.location.href, '/detail?item=p1_G100');
  assert.equal(hApp.requests.length, reqCountBeforeRoute);

  // 5. 全站新增分享文案与控制器文件零微信敏感词校验
  const forbidden = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现/;
  for (const jsName of ['format.js', 'detail.js', 'account.js', 'app.js', 'session.js', 'group_help.js']) {
    const jsContent = fs.readFileSync(path.join(scripts, jsName), 'utf8');
    assert.equal(forbidden.test(jsContent), false, `${jsName} must remain 100% free of WeChat-sensitive words`);
  }
});

test('group_help detail-first & 1-click join UX: hall card opens detail, WeChat 去拼多多参团 jumps directly to H5 without poster popup, restores feedback sheet on return, and mobile browser falls back to H5', async () => {
  const sampleGroup = {
    group_order_id: '3495229659187300101',
    goods_name: '蓝月亮深层洁净洗衣液6斤装',
    group_price: 29.9,
    poster_url: '/api/group_help/poster/3495229659187300101',
    h5_join_url: 'https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187300101&refer_share_id=wx1',
    app_wake_url: 'pinduoduo://com.xunmeng.pinduoduo/group7.html?group_order_id=3495229659187300101&refer_share_id=wx1',
    parse_status: 'parsed',
    group_status: 'active',
    remain_people: 2,
    total_people: 3,
    remaining_seconds: 36000,
  };

  // 1. 微信内置浏览器：点击大厅卡片先打开「拼团详情」抽屉（绝不直接跳离页面）；在详情里点「🚀 去拼多多参团」才 1 次点击直达拼团 H5（绝不弹截图）！
  const hWx = harness({ url: 'https://shop.test/group_help' });
  hWx.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 MicroMessenger/8.0.50 NetType/WIFI';
  hWx.load('group_help');
  hWx.mounted[0]();
  await flush();
  await hWx.finish(0, {
    status: 'success',
    data: { items: [sampleGroup], total: 1, has_more: false, pending_count: 0 },
  });
  assert.equal(hWx.page.canWakeNativeApp.value, false, 'WeChat hides duplicate H5 button because primary button directly opens H5');

  // 点击大厅商品进入拼团详情（不跳转）
  hWx.page.openDetail(sampleGroup);
  assert.equal(hWx.page.selectedGroup.value.group_order_id, '3495229659187300101');
  assert.equal(hWx.context.location.href, 'https://shop.test/group_help', 'opening detail drawer never redirects away');

  // 在拼团详情内点击「去拼多多参团」：先带 Bearer+keepalive 记点击（最多等 250ms），送达后直接跳 H5，绝不弹海报截图
  const wxJumpP = hWx.page.jumpToApp(hWx.page.selectedGroup.value);
  assert.equal(hWx.page.fullPosterUrl.value, '', 'WeChat must NEVER pop up poster screenshot on join click');
  assert.equal(hWx.requests.at(-1).url, '/api/group_help/click/3495229659187300101');
  assert.equal(hWx.requests.at(-1).options.keepalive, true);
  await hWx.finish(hWx.requests.length - 1, { status: 'success', data: sampleGroup });
  await wxJumpP;
  assert.equal(hWx.context.location.href, sampleGroup.h5_join_url);

  const savedReturnRaw = hWx.context.sessionStorage.getItem('pdd_gh_return_group_v1');
  assert.ok(savedReturnRaw, 'stores return group snapshot before navigating away in WeChat');

  // 2. 用户在拼多多参团后按返回回到 /group_help：自动恢复刚才查看的商品详情抽屉（顺手点「我已参团」），且不重跳
  const hReturn = harness({
    url: 'https://shop.test/group_help',
    sessionSaved: { pdd_gh_return_group_v1: savedReturnRaw },
  });
  hReturn.context.navigator.userAgent = hWx.context.navigator.userAgent;
  hReturn.load('group_help');
  hReturn.mounted[0]();
  await flush();
  assert.equal(hReturn.context.location.href, 'https://shop.test/group_help');
  assert.equal(hReturn.page.selectedGroup.value.group_order_id, '3495229659187300101', 'restores group detail drawer on return');

  // 3. 手机系统浏览器（非微信）：在详情里点「去拼多多参团」优先唤醒 pinduoduo:// App，且不再挂 800ms 抢跳定时器顶掉系统确认框
  const hSafari = harness({ url: 'https://shop.test/group_help' });
  hSafari.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) Version/17.0 Mobile/15E148 Safari/604.1';
  hSafari.load('group_help');
  assert.equal(hSafari.page.canWakeNativeApp.value, true);

  hSafari.page.openDetail(sampleGroup);
  hSafari.page.jumpToApp(hSafari.page.selectedGroup.value);
  assert.equal(hSafari.context.location.href, sampleGroup.app_wake_url);
  assert.equal([...hSafari.timers.values()].some(t => t.delay === 800), false, 'does not race iOS Safari confirmation dialog with 800ms forced H5 redirect');

  // 4. 电脑浏览器 + 首次「传海报发团」1次点击直达相册 + 同款商品弹窗「🚀 直接去拼这个团」1次点击直达拼团
  const hDesktop = harness({ url: 'https://shop.test/group_help' });
  hDesktop.context.navigator.userAgent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36';
  hDesktop.load('group_help');
  assert.equal(hDesktop.page.canWakeNativeApp.value, false);

  let filePickerClicks = 0;
  hDesktop.page.fileInputRef.value = { value: 'dummy', click: () => { filePickerClicks += 1; } };
  hDesktop.page.triggerUpload();
  assert.equal(filePickerClicks, 1, 'first-time upload opens file picker in 1 click without modal interception');
  assert.equal(hDesktop.page.helpModal.value.visible, false);

  hDesktop.page.openUploadResultModal({
    group_order_id: '3495229659187300199',
    parse_status: 'parsed',
    group_status: 'pending_confirm',
    owner_token: 'own_dup',
    matched_group: sampleGroup,
  });
  assert.equal(hDesktop.page.uploadResultModal.value.visible, true);
  hDesktop.page.chooseJoinMatchedGroup();
  assert.equal(hDesktop.page.uploadResultModal.value.visible, false);
  assert.equal(hDesktop.opened.length, 0, 'unified mobile-first jump never pops a desktop-only tab');
  assert.equal(
    hDesktop.page.selectedGroup.value && hDesktop.page.selectedGroup.value.group_order_id,
    sampleGroup.group_order_id,
    'clicking join matched group opens in-app detail page without hijacking tab to external login wall'
  );

  // 5. DOM 模板守卫与静态零微信敏感词校验：大厅列表卡片点击必须绑定 openDetail(item)，绝不可绑定 directJoinGroup
  const forbidden = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现/;
  const htmlContent = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const cssContent = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  assert.ok(htmlContent.includes('@click="openDetail(item)"'), 'hall cards must open detail drawer on click');
  assert.equal(htmlContent.includes('directJoinGroup('), false, 'hall cards must not jump away directly on card click');
  assert.equal(forbidden.test(htmlContent), false, 'group_help.html must remain 100% free of WeChat-sensitive words');
  assert.equal(forbidden.test(cssContent), false, 'group_help.css must remain 100% free of WeChat-sensitive words');
});

test('detail deal_tip card unifies tip display, 1-click tutorial/copywriting copy, broken-image hiding, WeChat aux guard, and zero-impact ordinary goods', async () => {
  // 1. 普通商品（无 deal_tip）：dealTip 为 null，零额外请求，保持原有详情体验
  const hPlain = harness({ url: 'https://shop.test/detail?item=p1_PLAIN_1', useRealVue: true });
  hPlain.load('detail');
  const initPlain = hPlain.mounted[0]();
  await hPlain.finish(0, {
    status: 'success',
    data: { item_code: 'p1_PLAIN_1', platform: 'pdd', platform_name: '拼多多', name: '普通纸巾', price: 9.9, deal_tip: null },
  });
  await initPlain;
  assert.equal(hPlain.page.dealTip.value, null);
  assert.deepEqual([...hPlain.page.dealShareImages.value], []);
  hPlain.page.dispose();

  // 2. 含线报商品（微信内置浏览器打开淘宝线报商品）：展示线报详情、一键复制教程与话术、损坏外链图自动剔除、凑单链接微信内走加密 coupon_code 兑换与口令引导
  const hDeal = harness({ url: 'https://shop.test/detail?item=p1_TB_DEAL_9', useRealVue: true });
  hDeal.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) MicroMessenger/8.0.50';
  hDeal.load('detail');
  const initDeal = hDeal.mounted[0]();
  const sampleTip = {
    publish_time: '2026-11-12 17:04',
    deal_price: 24.9,
    unit_deal_price: '3.11元/斤',
    price_logic: '领15元券+拍凑单品满减后主商品约24.9元',
    coupon_links: [{ label: '15元商品券', coupon_code: 'c1_CPN123', has_url: true, has_token: true, platform: 'taobao' }],
    tutorial_steps: ['1. 先在上方【领券】处领取15元商品券', '2. 加购主商品并自行搭配凑单品一起合并付款'],
    original_copywriting: '立白大师香氛洗衣液8斤好价！香味高级留香久～\n赶紧锁单！',
    share_images: ['https://wx4.sinaimg.cn/mw600/ok.jpg', 'https://wx4.sinaimg.cn/mw600/broken.jpg'],
  };
  await hDeal.finish(0, {
    status: 'success',
    data: {
      item_code: 'p1_TB_DEAL_9',
      platform: 'taobao',
      platform_name: '淘宝',
      name: '立白大师香氛洗衣液8斤',
      price: 49.9,
      deal_tip: sampleTip,
    },
  });
  await initDeal;

  assert.equal(hDeal.page.dealTip.value.deal_price, 24.9);
  assert.equal(hDeal.page.dealShareImages.value.length, 2);

  // 外链防盗链/404 破图自动隐藏，不影响其余正常图片及大图预览
  hDeal.page.onDealImageError('https://wx4.sinaimg.cn/mw600/broken.jpg');
  assert.deepEqual([...hDeal.page.dealShareImages.value], ['https://wx4.sinaimg.cn/mw600/ok.jpg']);
  hDeal.page.openImagePreview('https://wx4.sinaimg.cn/mw600/ok.jpg');
  assert.equal(hDeal.page.previewImageUrl.value, 'https://wx4.sinaimg.cn/mw600/ok.jpg');
  hDeal.page.closeImagePreview();
  assert.equal(hDeal.page.previewImageUrl.value, '');

  // 一键复制购买教程与原始线报话术
  hDeal.page.copyDealTutorial();
  await flush();
  assert.equal(hDeal.copied.at(-1), sampleTip.tutorial_steps.join('\n'));
  hDeal.page.copyDealCopywriting();
  await flush();
  assert.equal(hDeal.copied.at(-1), sampleTip.original_copywriting);

  // 微信内连续双击淘宝领券链接：合并为单次 coupon_code 兑换请求，弹出微信口令引导
  const reqCountBeforeAux = hDeal.requests.length;
  const openAuxP1 = hDeal.page.openDealAuxItem(sampleTip.coupon_links[0]);
  const openAuxP2 = hDeal.page.openDealAuxItem(sampleTip.coupon_links[0]);
  await flush();
  assert.equal(hDeal.requests.length, reqCountBeforeAux + 1, 'concurrent coupon clicks share one in-flight request');
  assert.equal(hDeal.requests.at(-1).url, '/api/promote/convert');
  assert.deepEqual(JSON.parse(hDeal.requests.at(-1).options.body), { coupon_code: 'c1_CPN123' });
  await hDeal.finish(hDeal.requests.length - 1, {
    status: 'success',
    url: 'https://uland.taobao.com/quan/detail?sellerId=1&activityId=2',
    final_link: 'https://uland.taobao.com/quan/detail?sellerId=1&activityId=2',
    promotion_token: '1$CPN123$://',
  });
  await Promise.all([openAuxP1, openAuxP2]);
  assert.equal(hDeal.page.commandModal.value.visible, true);
  assert.equal(hDeal.page.commandModal.value.wechatGuide, true);
  assert.equal(hDeal.copied.at(-1), '1$CPN123$://\nhttps://uland.taobao.com/quan/detail?sellerId=1&activityId=2');

  // 再次点击同一优惠券直接命中本地 dealAuxPromoCache，不重复发请求
  await hDeal.page.openDealAuxItem(sampleTip.coupon_links[0]);
  assert.equal(hDeal.requests.length, reqCountBeforeAux + 1, 'cached coupon_code reuse fires zero extra requests');

  // 点击复制附属券：同步展示口令+短链复制弹窗，避免异步剪贴板在 Safari/微信中被拦截无法手按复制
  hDeal.page.closeCommandModal();
  await hDeal.page.copyDealAuxItem(sampleTip.coupon_links[0]);
  assert.equal(hDeal.page.commandModal.value.visible, true);
  assert.equal(hDeal.page.commandModal.value.wechatGuide, false);
  assert.equal(hDeal.page.commandModal.value.text, '1$CPN123$://\nhttps://uland.taobao.com/quan/detail?sellerId=1&activityId=2');
  assert.equal(hDeal.copied.at(-1), '1$CPN123$://\nhttps://uland.taobao.com/quan/detail?sellerId=1&activityId=2');

  // 分享好价按钮保持原有精简文案，不拼接长篇线报教程
  hDeal.page.handleShareDetail();
  await flush();
  assert.equal(hDeal.copied.at(-1).includes('合并付款'), false);
  hDeal.page.dispose();

  // 3. 已失效历史好价默认灰色+折叠，可点击展开并再次收起
  assert.equal(hDeal.page.isExpiredDealTip.value, false);
  assert.equal(hDeal.page.isDealBodyVisible.value, true);
  hDeal.page.dispose();

  const hExpired = harness({ url: 'https://shop.test/detail?item=p1_TB_EXPIRED_1', useRealVue: true });
  hExpired.load('detail');
  const initExp = hExpired.mounted[0]();
  await hExpired.finish(0, {
    status: 'success',
    data: {
      item_code: 'p1_TB_EXPIRED_1',
      platform: 'taobao',
      platform_name: '淘宝',
      name: '失效好价商品',
      price: 69.9,
      deal_tip: { ...sampleTip, is_deal_tip: false },
    },
  });
  await initExp;
  assert.equal(hExpired.page.isExpiredDealTip.value, true);
  assert.equal(hExpired.page.isExpiredDealExpanded.value, false);
  assert.equal(hExpired.page.isDealBodyVisible.value, false);
  hExpired.page.toggleExpiredDealExpand();
  assert.equal(hExpired.page.isExpiredDealExpanded.value, true);
  assert.equal(hExpired.page.isDealBodyVisible.value, true);
  hExpired.page.toggleExpiredDealExpand();
  assert.equal(hExpired.page.isExpiredDealExpanded.value, false);
  assert.equal(hExpired.page.isDealBodyVisible.value, false);
  hExpired.page.toggleExpiredDealExpand();
  const reloadExp = hExpired.page.retryLoadDeepDetail();
  await hExpired.finish(hExpired.requests.length - 1, {
    status: 'success',
    data: {
      item_code: 'p1_TB_EXPIRED_1',
      platform: 'taobao',
      platform_name: '淘宝',
      name: '失效好价商品',
      price: 69.9,
      deal_tip: { ...sampleTip, is_deal_tip: false },
    },
  });
  await reloadExp;
  assert.equal(hExpired.page.isExpiredDealExpanded.value, false);
  hExpired.page.dispose();

  // 4. 模板与样式守卫：统一条件渲染、外链图片声明 referrerpolicy="no-referrer"，失效灰态折叠样式存在
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const detailCss = fs.readFileSync(path.join(root, 'static', 'css', 'detail.css'), 'utf8');
  assert.ok(detailHtml.includes('class="detail-card-section deal-tip-card" v-if="dealTip"'));
  assert.ok(detailHtml.includes(':class="{ expired: isExpiredDealTip }"'));
  assert.ok(detailHtml.includes('class="deal-expired-bar"'));
  assert.ok(detailHtml.includes('class="deal-tip-body" v-if="isDealBodyVisible"'));
  // 历史好价折叠后，促销引导/佣金奖励爆料入口仍必须在 .deal-tip-body 外部保持可见
  const dealBodyStart = detailHtml.indexOf('class="deal-tip-body" v-if="isDealBodyVisible"');
  const cardCommissionSubmitStart = detailHtml.indexOf('<div class="detail-submit-row" v-if="canOperateDetail" @click="goToSubmitDeal">');
  assert.ok(dealBodyStart >= 0 && cardCommissionSubmitStart > dealBodyStart);
  assert.ok(detailHtml.slice(dealBodyStart, cardCommissionSubmitStart).includes('class="deal-tip-footnote"'));
  assert.ok(detailHtml.slice(cardCommissionSubmitStart).includes('我要爆料'));
  assert.ok(detailCss.includes('.deal-tip-card.expired'));
  assert.ok(detailHtml.includes('dealTip.publish_time'));
  assert.equal(detailHtml.includes('dealTip.updated_at'), false);
  assert.equal(detailHtml.includes('最新更新'), false);
  assert.ok(detailHtml.includes('referrerpolicy="no-referrer"'));
});

test('detail latest price and off-promotion sync back to Home/Boom outer list cards without polluting subsequent server refreshes', async () => {
  const dumpSession = storageObj => {
    const out = {};
    for (const k of [
      'easy_shop_return_state:guest',
      'easy_shop_search_state:guest',
      'easy_shop_bfcache_sync:guest',
      'current_goods_summary:guest:p1_G_SYNC',
      'easy_shop_last_active_tab:guest',
    ]) {
      const v = storageObj.getItem(k);
      if (v !== null) out[k] = v;
    }
    return out;
  };

  // 1. 好价库与全网扩展结果均包含商品（p1_G_SYNC 旧价格 ¥10.0，以及扩展结果 p1_NET_SYNC 旧价格 ¥10.0）
  const hApp = harness({ url: 'https://shop.test/?keyword=%E6%8A%BD%E7%BA%B8' });
  hApp.load('app');
  const boot = hApp.mounted[0]();
  await flush();
  await hApp.finish(0, { status: 'success', data: platformFixtures });
  await hApp.finish(1, {
    status: 'success',
    data: [
      { item_code: 'p1_G_SYNC', platform: 'pdd', name: '心相印抽纸', price: 10.0, original_price: 12.0, coupon_amount: 0, has_coupon: false, image_url: 'https://img.test/old.jpg' },
      { item_code: 'p1_G_KEEP', platform: 'pdd', name: '维达湿巾', price: 15.0, original_price: 18.0, coupon_amount: 0, has_coupon: false, image_url: 'https://img.test/keep.jpg' },
    ],
    has_more: false,
  });
  await boot;

  const netExpand = hApp.page.expandNetworkSearch();
  await hApp.finish(hApp.requests.length - 1, {
    status: 'success',
    data: [
      { item_code: 'p1_NET_KEEP', platform: 'pdd', name: '全网备选抽纸', price: 19.9, coupon_amount: 0, has_coupon: false, image_url: 'https://img.test/net.jpg' },
    ],
    has_more: false,
  });
  await netExpand;

  // 点击进入详情页
  hApp.page.openGoodsDetail(hApp.page.goodsList.value[0]);
  const sharedSession1 = dumpSession(hApp.context.sessionStorage);

  // 2. 详情页拉取到最新真实价格 ¥8.0（含 ¥2.0 优惠券），直接原地更新返回快照并写入一次性 bfcache 同步信标
  const hDetail = harness({
    url: 'https://shop.test/detail?item=p1_G_SYNC',
    sessionSaved: sharedSession1,
  });
  hDetail.load('detail');
  const initDetail = hDetail.mounted[0]();
  await hDetail.finish(0, {
    status: 'success',
    data: {
      item_code: 'p1_G_SYNC',
      platform: 'pdd',
      name: '心相印抽纸',
      price: 8.0,
      original_price: 10.0,
      coupon_amount: 2.0,
      saved_price: 2.0,
      has_coupon: true,
      image_url: 'https://img.test/new8.jpg',
      carousel_images: ['https://img.test/new8.jpg'],
    },
  });
  await initDetail;
  assert.equal(hDetail.page.goods.value.price, 8.0);

  const sharedSession2 = dumpSession(hDetail.context.sessionStorage);
  Object.entries(sharedSession2).forEach(([k, v]) => hApp.context.sessionStorage.setItem(k, v));

  // 3A. 常规历史回退重新挂载读取 sessionStorage 快照：快照已原地更新为 ¥8.0，且保留全网扩展结果
  const hReturn = harness({ url: 'https://shop.test/?keyword=%E6%8A%BD%E7%BA%B8', sessionSaved: sharedSession2 });
  const returnFeed = hReturn.makeFeeds();
  returnFeed.initializeFeed(new URLSearchParams('keyword=%E6%8A%BD%E7%BA%B8'));
  assert.equal(returnFeed.goodsList.value[0].price, 8.0);
  assert.equal(returnFeed.networkExpanded.value, true);
  assert.equal(returnFeed.networkGoodsList.value[0].item_code, 'p1_NET_KEEP');

  // 3B. 浏览器 bfcache 返回触发 pageshow：消费一次性信标同步 ¥8.0，并立即销毁信标
  hApp.fire('pageshow', { persisted: true });
  assert.equal(hApp.page.goodsList.value[0].price, 8.0);
  assert.equal(hApp.page.goodsList.value[0].has_coupon, true);
  assert.equal(hApp.page.goodsList.value[0].coupon_amount, 2.0);
  assert.equal(hApp.page.goodsList.value[0].image_url, 'https://img.test/new8.jpg');
  assert.equal(hApp.context.sessionStorage.getItem('easy_shop_bfcache_sync:guest'), null, 'one-shot bfcache sync key removed immediately');

  // 3C. 零副作用验证：后续用户下拉刷新列表、券过期恢复为 ¥12.0 时，绝不会被旧的 ¥8.0 客户端状态反向覆盖！
  const refreshPromise = hApp.page.refreshGoods();
  await hApp.finish(hApp.requests.length - 1, {
    status: 'success',
    data: [
      { item_code: 'p1_G_SYNC', platform: 'pdd', name: '心相印抽纸', price: 12.0, original_price: 12.0, coupon_amount: 0, has_coupon: false, image_url: 'https://img.test/new8.jpg' },
      { item_code: 'p1_G_KEEP', platform: 'pdd', name: '维达湿巾', price: 15.0, original_price: 18.0, coupon_amount: 0, has_coupon: false, image_url: 'https://img.test/keep.jpg' },
    ],
    has_more: false,
  });
  await refreshPromise;
  assert.equal(hApp.page.goodsList.value[0].price, 12.0, 'fresh server network response is never overwritten by old client patch');

  // 4. 若详情页发现商品已下架 (PRODUCT_OFF_PROMOTION)，返回外层列表后自动剔除下架卡片
  const hOff = harness({
    url: 'https://shop.test/detail?item=p1_G_SYNC',
    sessionSaved: sharedSession2,
  });
  hOff.load('detail');
  const initOff = hOff.mounted[0]();
  await hOff.finish(0, { status: 'error', error_code: 'PRODUCT_OFF_PROMOTION', error_msg: '已下架' }, { status: 404 });
  await initOff;
  hApp.context.sessionStorage.setItem('easy_shop_bfcache_sync:guest', hOff.context.sessionStorage.getItem('easy_shop_bfcache_sync:guest'));
  hApp.fire('pageshow', { persisted: true });
  assert.deepEqual([...hApp.page.goodsList.value].map(i => i.item_code), ['p1_G_KEEP']);
});

test('detail broken/missing images never stick across visits: filters 404 slides, exposes retry placeholder, and recovers cleanly on 2nd entry', async () => {
  const summaryStorageKey = 'current_goods_summary:guest:p1_JD_IMG_9';
  const initialSummary = JSON.stringify({
    item_code: 'p1_JD_IMG_9',
    platform: 'jd',
    platform_name: '京东',
    name: '京东洗衣液',
    price: 29.9,
    image_url: '//img14.360buyimg.com/n1/broken.jpg',
  });

  // 1. 第一次进入详情：摘要携带协议相对地址 //img... 自动补全为 https://；接口拉取失败且图片加载触发 @error
  const h1 = harness({
    url: 'https://shop.test/detail?item=p1_JD_IMG_9',
    sessionSaved: { [summaryStorageKey]: initialSummary },
    useRealVue: true,
  });
  h1.load('detail');
  const mount1 = h1.mounted[0]();
  assert.deepEqual([...h1.page.carouselList.value], ['https://img14.360buyimg.com/n1/broken.jpg']);

  await h1.finish(0, { status: 'error', error_msg: '上游繁忙' }, { status: 502 });
  await mount1;

  // 图片加载也失败 -> 自动从 carouselList 剔除破图，展示重试占位而非破损图标，并清空摘要缓存里的破图 URL
  h1.page.onProductImageError('https://img14.360buyimg.com/n1/broken.jpg');
  assert.deepEqual([...h1.page.carouselList.value], []);
  assert.equal(h1.page.hasNoAvailableImages.value, true);
  assert.equal(JSON.parse(h1.context.sessionStorage.getItem(summaryStorageKey)).image_url, '');

  // 2. 用户第二次进入同一商品详情：不会残留破图，直接重新拉取详情恢复真实图片（无需暴露任何公开 refresh 穿透参数）
  const sessionForVisit2 = {
    [summaryStorageKey]: h1.context.sessionStorage.getItem(summaryStorageKey),
  };
  h1.page.dispose();

  const h2 = harness({
    url: 'https://shop.test/detail?item=p1_JD_IMG_9',
    sessionSaved: sessionForVisit2,
    useRealVue: true,
  });
  h2.load('detail');
  const mount2 = h2.mounted[0]();
  assert.equal(new URL(h2.requests[0].url, 'https://shop.test').searchParams.get('refresh'), null);

  await h2.finish(0, {
    status: 'success',
    data: {
      goods_id: 'JD_IMG_9',
      goods_sign: 'JD_IMG_9',
      platform: 'jd',
      platform_name: '京东',
      name: '京东洗衣液',
      price: 29.9,
      image_url: '//img14.360buyimg.com/n1/real_main.jpg',
      carousel_images: ['//img14.360buyimg.com/n1/real_main.jpg', 'https://img14.360buyimg.com/n1/real_2.jpg'],
    },
  });
  await mount2;

  assert.equal(h2.page.hasNoAvailableImages.value, false);
  assert.deepEqual([...h2.page.carouselList.value], [
    'https://img14.360buyimg.com/n1/real_main.jpg',
    'https://img14.360buyimg.com/n1/real_2.jpg',
  ]);
  assert.equal(JSON.parse(h2.context.sessionStorage.getItem(summaryStorageKey)).image_url, 'https://img14.360buyimg.com/n1/real_main.jpg');
  h2.page.dispose();

  // 3. 模板守卫：详情轮播图与外层卡片均绑定破图兜底与 referrerpolicy="no-referrer"
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(detailHtml.includes('@error="onProductImageError(img)"'));
  assert.ok(detailHtml.includes('v-if="hasNoAvailableImages"'));
  assert.ok(indexHtml.includes('@error="handleOrderThumbError"'));
});

test('Chinese IME composition + Enter never wipes or drops Chinese search keywords across Home, Boom, and Nickname inputs', async () => {
  const h = harness({ url: 'https://shop.test/' });
  h.load('app');
  const boot = h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: platformFixtures });
  await h.finish(1, goodsResponse('INIT-1'));
  await boot;

  const searchEl = { value: '', composing: false };
  h.page.searchInputRef.value = searchEl;
  const baseReqCount = h.requests.length;

  // 1. 中文输入法正在拼音组词时按回车（isComposing=true 或 keyCode=229+target.composing）：绝不提前触发空搜索
  searchEl.value = 'hao you';
  searchEl.composing = true;
  let enterPrevented = false;
  h.page.onSearchKeydownEnter({
    target: searchEl,
    isComposing: true,
    keyCode: 229,
    preventDefault() { enterPrevented = true; },
  });
  h.page.onSearchKeydownEnter({
    target: searchEl,
    isComposing: false,
    keyCode: 229,
    preventDefault() { enterPrevented = true; },
  });
  assert.equal(enterPrevented, false);
  assert.equal(h.requests.length, baseReqCount, 'pressing Enter during IME composition never fires premature search');
  assert.equal(searchEl.value, 'hao you');

  // 候选词上屏「蚝油」后按回车执行搜索，关键词与输入框均完整保留「蚝油」
  searchEl.composing = false;
  searchEl.value = '蚝油';
  h.page.onSearchKeydownEnter({
    target: searchEl,
    isComposing: false,
    keyCode: 13,
    preventDefault() { enterPrevented = true; },
  });
  assert.equal(enterPrevented, true);
  assert.equal(h.requests.length, baseReqCount + 1);
  const searchUrl = new URL(h.requests.at(-1).url, 'https://shop.test');
  assert.equal(searchUrl.searchParams.get('keyword'), '蚝油');
  await h.finish(h.requests.length - 1, goodsResponse('OYSTER-1', false));
  assert.equal(h.page.searchKeyword.value, '蚝油');
  assert.equal(h.page.activeKeyword.value, '蚝油');
  assert.equal(searchEl.value, '蚝油');

  // 2. el.composing 卡死时直接点「搜索」按钮，仍能从真实 DOM 读取中文提交并清卡状态
  h.page.searchKeyword.value = '';
  searchEl.composing = true;
  searchEl.value = '海天薄盐上等蚝油';
  const btnSearchReq = h.page.onSearchGoods({ target: searchEl, type: 'click' });
  const btnUrl = new URL(h.requests.at(-1).url, 'https://shop.test');
  assert.equal(btnUrl.searchParams.get('keyword'), '海天薄盐上等蚝油');
  assert.equal(searchEl.composing, false);
  await h.finish(h.requests.length - 1, { status: 'success', data: [], has_more: false });
  await btnSearchReq;
  assert.equal(h.page.searchKeyword.value, '海天薄盐上等蚝油');
  assert.equal(searchEl.value, '海天薄盐上等蚝油');

  // 清空搜索同时重置 DOM 与 ref
  const clearReq = h.page.clearSearch();
  assert.equal(h.page.searchKeyword.value, '');
  assert.equal(searchEl.value, '');
  await h.finish(h.requests.length - 1, { status: 'success', data: [], has_more: false });
  await clearReq;

  // 3. 注册中文昵称时按回车选词不会误触提交注册
  h.page.isRegisterMode.value = true;
  h.page.formPhone.value = '13800138000';
  h.page.formPassword.value = 'secret123';
  const nickEl = { value: 'sheng qian', composing: true };
  const beforeAuthReqs = h.requests.length;
  h.page.onAuthInputEnter('nickname', { target: nickEl, isComposing: true, keyCode: 229 });
  assert.equal(h.requests.length, beforeAuthReqs, 'IME Enter on nickname does not submit registration prematurely');
  h.page.dispose();
});

test('group_help Chinese IME guard, slow boot draft preservation, and uniform asset/icon versions', async () => {
  // 1. 多人团互助搜索框：中文组词按回车不抢跑，上屏后按回车精准携带中文关键词
  const hGh = harness({ url: 'https://shop.test/group_help' });
  hGh.load('group_help');
  hGh.mounted[0]();
  await flush();
  await hGh.finish(0, {
    status: 'success',
    data: { items: [], total: 0, has_more: false, pending_count: 0 },
  });

  const ghInput = { value: 'wei da', composing: true };
  hGh.page.searchInputRef.value = ghInput;
  const reqBefore = hGh.requests.length;

  hGh.page.onSearchKeydownEnter({ target: ghInput, isComposing: true, keyCode: 229 });
  hGh.page.onSearchKeydownEnter({ target: ghInput, isComposing: false, keyCode: 229 });
  assert.equal(hGh.requests.length, reqBefore, 'group_help IME composition Enter does not trigger empty search');

  ghInput.composing = false;
  ghInput.value = '维达抽纸';
  hGh.page.onSearchKeydownEnter({ target: ghInput, isComposing: false, keyCode: 13, preventDefault() {} });
  assert.equal(hGh.requests.length, reqBefore + 1);
  assert.equal(new URL(hGh.requests.at(-1).url, 'https://shop.test').searchParams.get('keyword'), '维达抽纸');
  await hGh.finish(hGh.requests.length - 1, {
    status: 'success',
    data: { items: [], total: 0, has_more: false, pending_count: 0 },
  });
  assert.equal(hGh.page.keyword.value, '维达抽纸');
  assert.equal(hGh.page.activeKeyword.value, '维达抽纸');

  // 2. 首屏慢接口返回前用户已在搜索框输入中文草稿时，initialize 绝不将草稿覆盖为空字符串
  const hSlow = harness({ url: 'https://shop.test/' });
  const feed = hSlow.makeFeeds();
  const initPromise = feed.initialize(new URLSearchParams(''));
  feed.searchKeyword.value = '蚝油';
  await hSlow.finish(0, { status: 'success', data: platformFixtures });
  await hSlow.finish(1, goodsResponse('RECOMMEND-1'));
  await initPromise;
  assert.equal(feed.searchKeyword.value, '蚝油', 'slow initial feed boot preserves user-typed Chinese draft');

  // 3. 静态模板 JS/CSS 版本与图标版本全站 100% 统一（含 detail.css 与 manifest.json）
  const versions = new Set();
  const iconVersions = new Set();
  for (const pageName of ['index.html', 'detail.html', 'group_help.html', 'favorites.html']) {
    const html = fs.readFileSync(path.join(root, 'static', pageName), 'utf8');
    const urls = [...html.matchAll(/(?:src|href)="(\/static\/(?:js|css)\/[^"]+)"/g)].map(m => new URL(m[1], 'https://offline.test'));
    assert.ok(urls.length >= 2, `${pageName} has static js/css urls`);
    for (const u of urls) versions.add(u.searchParams.get('v'));
    const icons = [...html.matchAll(/(?:src|href)="(\/static\/icons\/[^"]+)"/g)].map(m => new URL(m[1], 'https://offline.test'));
    for (const ic of icons) iconVersions.add(ic.searchParams.get('v'));
  }
  const manifest = JSON.parse(fs.readFileSync(path.join(root, 'static', 'manifest.json'), 'utf8'));
  for (const ic of manifest.icons || []) {
    iconVersions.add(new URL(ic.src, 'https://offline.test').searchParams.get('v'));
  }
  assert.equal(versions.size, 1, `expected uniform asset version across all pages, got: ${[...versions].join(', ')}`);
  assert.ok([...versions][0], 'asset version query parameter must be non-empty');
  assert.equal(iconVersions.size, 1, `expected uniform icon version across all pages and manifest, got: ${[...iconVersions].join(', ')}`);

  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  assert.equal(indexHtml.includes('@keyup.enter="onSearchGoods"'), false);
  assert.equal(indexHtml.includes('@keyup.enter="onSearchBoom"'), false);
  assert.equal(groupHelpHtml.includes('@keyup.enter="onSearch"'), false);
  assert.ok(indexHtml.includes('@keydown.enter="onSearchKeydownEnter($event)"'));
  assert.ok(groupHelpHtml.includes('@keydown.enter="onSearchKeydownEnter($event)"'));
});

test('stability guards: Private Mode storage fallback, HTML 413/502 error handling, safe jump URLs, detail identity retry, and local-only group_help polling', async () => {
  // 1. session.js: throwing localStorage (iOS Private Mode / WebView quota) falls back to memory cleanly
  const hPriv = harness();
  hPriv.context.localStorage = {
    getItem() { throw new Error('QuotaExceededError'); },
    setItem() { throw new Error('QuotaExceededError'); },
    removeItem() { throw new Error('QuotaExceededError'); },
  };
  const privSession = hPriv.context.EasyShop.createSessionStore(hPriv.context.localStorage);
  privSession.saveUser({ ...user('U-PRIV', 'tok-priv'), invite_code: 'INV_999' });
  assert.equal(privSession.token(), 'tok-priv');
  assert.equal(privSession.myInviteCode(), 'INV_999');
  assert.notEqual(privSession.scope(), 'guest');
  privSession.clear();
  assert.equal(privSession.token(), '');
  assert.equal(privSession.scope(), 'guest');

  // 2. api.js: non-JSON gateway response (413/502 HTML) resolves cleanly instead of throwing SyntaxError
  const hApi = harness();
  const req413 = hApi.api.post('/api/group_help/upload', { test: 1 });
  hApi.requests[0].resolve({
    ok: false,
    status: 413,
    json: async () => { throw new SyntaxError('Unexpected token < in JSON'); },
  });
  await flush();
  const res413 = await req413;
  assert.equal(res413.ok, false);
  assert.equal(res413.status, 413);
  assert.ok(res413.data.error_msg.includes('上传内容过大'));

  // 3. browser.js: unsafe javascript:/data: schemes blocked; hidden tab after app wake skips H5 fallback redirect
  const hJump = harness({ url: 'https://shop.test/detail' });
  const browser = hJump.context.EasyShop.createBrowserTools({ ref: hJump.context.Vue.ref });
  browser.jumpToLink({ schema_url: 'javascript:alert(1)', final_link: 'javascript:alert(2)' }, 'data:text/html,hi');
  const unsafeTimer = [...hJump.timers.values()].find(t => t.delay === 400);
  if (unsafeTimer) unsafeTimer.callback();
  assert.equal(hJump.context.location.href, 'https://shop.test/detail');

  hJump.timers.clear();
  browser.jumpToLink({ schema_url: 'pinduoduo://com.xunmeng.pinduoduo/item', final_link: 'https://mobile.yangkeduo.com/goods.html?goods_id=1' });
  const launchTimer = [...hJump.timers.values()].find(t => t.delay === 400);
  assert.ok(launchTimer, '400ms launch timer scheduled');
  launchTimer.callback();
  assert.equal(hJump.context.location.href, 'pinduoduo://com.xunmeng.pinduoduo/item');
  assert.equal([...hJump.timers.values()].some(t => t.delay === 800), false, 'does not schedule 800ms race timer that kills iOS app-open prompt');

  // 4. detail.js: transient /api/user/info network failure resets identityRestore so subsequent buy click retries and succeeds
  const hDet = harness({ url: 'https://shop.test/detail?item=p1_G1', saved: { easy_shop_token: 'token-A' } });
  hDet.load('detail');
  const initDet = hDet.mounted[0]();
  hDet.requests[0].reject(new Error('network blip'));
  await hDet.finish(1, { status: 'success', data: { item_code: 'p1_G1', platform: 'pdd' } });
  await initDet;
  assert.equal(hDet.page.isLoggedIn.value, false);

  const buyRetry = hDet.page.handleJumpToBuy();
  await flush();
  assert.ok(hDet.requests[2].url.includes('/api/user/info'), 'subsequent action retries /api/user/info');
  await hDet.finish(2, { status: 'success', user: user('A', 'token-A') });
  await flush();
  assert.equal(hDet.page.isLoggedIn.value, true);
  await hDet.finish(3, { status: 'success', final_link: 'https://mobile.yangkeduo.com/goods.html?goods_id=G1' });
  await buyRetry;

  // 5. group_help.js: global pending_count > 0 does NOT cause idle visitors to poll when hasLocalPending() is false
  const hIdle = harness({ url: 'https://shop.test/group_help' });
  const intervals = [];
  hIdle.context.setInterval = (cb, ms) => { const id = intervals.length + 1; intervals.push({ id, cb, ms, active: true }); return id; };
  hIdle.context.clearInterval = id => { const item = intervals.find(x => x.id === id); if (item) item.active = false; };
  hIdle.load('group_help');
  hIdle.mounted[0]();
  await flush();
  await hIdle.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, pending_count: 5 } });
  const activePollTimers = intervals.filter(x => x.ms === 3500 && x.active);
  assert.equal(activePollTimers.length, 0, 'idle visitor without local pending uploads never polls /api/group_help/list every 3.5s');

  // 6. session.js: /api/user/info HTTP 404 (deleted user after DB reset) clears zombie token so /api/promote/convert runs cleanly as guest
  const hDead = harness({ url: 'https://shop.test/detail?item=p1_G2', saved: { easy_shop_token: 'zombie-token' } });
  hDead.load('detail');
  const initDead = hDead.mounted[0]();
  await hDead.finish(0, { detail: '用户不存在' }, { status: 404 });
  await hDead.finish(1, { status: 'success', data: { item_code: 'p1_G2', platform: 'jd' } });
  await initDead;
  assert.equal(hDead.session.token(), '', '404 user not found purges zombie token from localStorage');
  const buyClean = hDead.page.handleJumpToBuy();
  await flush();
  const convertReq = hDead.requests.find(r => r.url === '/api/promote/convert');
  assert.ok(convertReq, 'convert request dispatched directly without re-querying /api/user/info');
  assert.equal(convertReq.options.headers.Authorization, undefined, 'zombie Authorization header is NOT sent');
  await hDead.finish(hDead.requests.indexOf(convertReq), { status: 'success', final_link: 'https://u.jd.com/clean123' });
  await buyClean;
});

test('simplified search routing, goHome reset, single detail retry, honest degraded conversion & sync cooldown toast', async () => {
  const hFmt = harness();
  hFmt.load('app');
  const { detectLinkOrToken } = hFmt.context.EasyShop;
  for (const kw of ['(iPhone15Pro)', '!RTX4060Ti!', 'CZ1234', '/2025新款/', 'jd.com', 'AbCdEfGhIjKlMnOpQrStUvWxYz12']) {
    assert.equal(detectLinkOrToken(kw).isLinkOrToken, false, `keyword ${kw} never false-positives as token`);
  }
  assert.equal(detectLinkOrToken('https://u.jd.com/abc123').isLinkOrToken, true);
  assert.equal(detectLinkOrToken('https://u.jd.com/abc123').platform, 'jd');
  assert.equal(detectLinkOrToken('【淘宝】https://e.tb.cn/h.123 「纸巾抽纸」').isEtbShareWithTitle, true);

  // goHome reset=1 clears stale saved boom tab & old home search keyword
  const hDet = harness({ url: 'https://shop.test/detail?goods_id=G1&platform=pdd' });
  hDet.load('detail');
  hDet.page.goHome();
  assert.equal(hDet.context.location.href, '/?tab=home&reset=1');

  const hApp = harness({
    url: 'https://shop.test/?tab=home&reset=1',
    sessionSaved: {
      'easy_shop_last_active_tab:guest': 'boom',
      'easy_shop_search_keyword:guest': JSON.stringify('旧搜索词'),
    },
  });
  hApp.load('app');
  const boot = hApp.mounted[0]();
  await flush();
  await hApp.finish(0, { status: 'success', data: platformFixtures });
  await hApp.finish(1, goodsResponse('FRESH-HOME', false));
  await boot;
  assert.equal(hApp.page.currentTab.value, 'home');
  assert.equal(hApp.page.searchKeyword.value, '');
  assert.ok(hApp.requests[1].url.startsWith('/api/goods/list?'));

  // INVALID_ARGUMENT guidance renders clean message without fake error retry
  hApp.page.searchKeyword.value = '纸巾';
  const shortSearch = hApp.page.onSearchGoods();
  await hApp.finish(hApp.requests.length - 1, {
    status: 'error',
    error_code: 'INVALID_ARGUMENT',
    error_msg: '京东搜索关键词至少需要4个字符（可加品牌或品类词，如「维达抽纸」）',
  });
  await shortSearch;
  assert.equal(hApp.page.error.value, false);
  assert.equal(hApp.page.hasMore.value, false);
  assert.ok(hApp.page.emptyMessage.value.includes('4个字符'));

  // Degraded universal conversion shows honest toast instead of success toast
  hApp.page.universalInput.value = 'https://u.jd.com/deg1';
  const degP = hApp.page.handleUniversalConvert();
  await hApp.finish(hApp.requests.length - 1, {
    status: 'success',
    resolution_kind: 'degraded_product',
    detail_lookup_failed: true,
    final_link: 'https://u.jd.com/deg1',
  });
  await degP;
  assert.ok(hApp.page.toastMessage.value.includes('限流'));

  // Order sync within 180s cooldown surfaces countdown toast
  hApp.page.isLoggedIn.value = true;
  hApp.page.uid.value = 'u_1';
  hApp.session.saveUser(user('u_1', 'tok_1'));
  const syncP = hApp.page.syncAndQueryOrders(true);
  await hApp.finish(hApp.requests.length - 1, {
    status: 'success',
    data: { orders: [], sync_status: 'success', sync_cooldown_remaining: 118 },
  });
  await syncP;
  assert.equal(hApp.page.toastMessage.value, '已刷新本地订单，118秒后可再次向平台同步');

  // HTML templates preserve single detail retry guard & degraded banner
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(detailHtml.includes('v-if="!detailError"'));
  assert.ok(indexHtml.includes("universalResult.resolution_kind === 'degraded_product'"));
  assert.ok(indexHtml.includes('universal-degraded-tip'));
});

test('mobile search IME resilience: native form submit support, zero el.composing tampering, and stable cross-platform typing', async () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');

  // 1. 标准语义化移动端搜索表单：使用 <form action="javascript:void(0);"> 包裹，软键盘“搜索”按键 100% 触发且不刷新
  assert.ok(indexHtml.includes('<form action="javascript:void(0);" class="search-box" @submit.prevent="onSearchGoods($event)">'));
  assert.ok(groupHelpHtml.includes('<form action="javascript:void(0);" class="gh-search-row" v-if="filterMode !== \'mine\'" @submit.prevent="onSearch($event)">'));

  // 2. 彻底移除破坏 Vue 3 原生 vModelText 的多余监听器，将文字输入与选词上屏 100% 交由浏览器和 Vue 3 处理
  assert.equal(indexHtml.includes('@compositionstart="onImeCompositionStart(\'home\''), false);
  assert.equal(indexHtml.includes('@input="onImeInput(\'home\''), false);
  assert.equal(indexHtml.includes('@compositionstart="onImeCompositionStart(\'boom\''), false);
  assert.equal(indexHtml.includes('@compositionstart="onImeCompositionStart(\'universal\''), false);
  assert.equal(indexHtml.includes('@compositionstart="onImeCompositionStart(\'nickname\''), false);

  // 3. 运行态验证：虚拟键盘 Enter 在非合成期（如 Android 键盘 keyCode=229 且无合成标志）正常触发搜索，绝不被误判为 composing 丢弃
  const h = harness({ url: 'https://shop.test/' });
  h.load('app');
  const boot = h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: platformFixtures });
  await h.finish(1, goodsResponse('INIT-IME'));
  await boot;

  let blurred = false;
  const mockSearchEl = {
    value: '充电宝',
    composing: false,
    blur() { blurred = true; },
  };
  h.page.searchInputRef.value = mockSearchEl;
  h.page.searchKeyword.value = '充电宝';

  const reqCountBefore = h.requests.length;
  // 模拟 Android 软键盘点击搜索键（keyCode 229 但不在合成态）
  let prevented = false;
  h.page.onSearchKeydownEnter({
    target: mockSearchEl,
    isComposing: false,
    keyCode: 229,
    which: 229,
    preventDefault() { prevented = true; },
  });

  assert.equal(prevented, true, 'Android soft keyboard search key triggers submit prevention');
  assert.equal(h.requests.length, reqCountBefore + 1, 'triggers keyword search immediately');
  assert.equal(blurred, true, 'blurs input to smoothly dismiss mobile virtual keyboard');
  const searchUrl = new URL(h.requests.at(-1).url, 'https://shop.test');
  assert.equal(searchUrl.searchParams.get('keyword'), '充电宝');
  h.page.dispose();
});

test('Wave 4B frontend fixes: poster_url badge & CSS, cross-origin tok_ routing, listGeneration concurrency, no base64 localStorage, textSubmitModal popstate, HTML 502 & CSS extraction', async () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const groupHelpCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  const styleCss = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');

  // 1. poster_url (never poster_path) & simplified detail CSS classes
  assert.equal(groupHelpHtml.includes('poster_path'), false);
  assert.ok(groupHelpHtml.includes('selectedGroup.poster_url'));
  for (const cls of ['.gh-detail-summary {', '.gh-token-box {', '.gh-btn-app-jump {']) {
    assert.ok(groupHelpCss.includes(cls), `group_help.css defines ${cls}`);
  }

  // 2. index.html empty vs error mutually exclusive; detail.html uses external detail.css
  assert.ok(indexHtml.includes('v-if="!loading && error && goodsList.length === 0"'));
  assert.equal(detailHtml.includes('<style>'), false);
  assert.ok(detailHtml.includes('/static/css/detail.css?v='));
  assert.ok(fs.existsSync(path.join(root, 'static', 'css', 'detail.css')));

  // 3. cross-origin tok_ share route
  const hFmt = harness();
  assert.equal(
    hFmt.context.EasyShop.extractInternalShareRoute('https://other.test/group_help?gid=tok_AbC12345', 'https://shop.test'),
    '/group_help?gid=tok_AbC12345'
  );

  // 4. group_help listGeneration race guard + non-JSON 502 handling + popstate textSubmitModal + no base64 in localStorage
  const hGh = harness({ url: 'https://shop.test/group_help' });
  hGh.load('group_help');
  hGh.mounted[0]();
  await flush();
  // Leave request 0 ('active') unresolved, then switch to 'almost' (fires request 1)
  hGh.page.switchFilter('almost');
  await flush();
  assert.equal(hGh.requests.length, 2, 'switching tab while initial request in flight still fires request for almost');
  await hGh.finish(1, {
    status: 'success',
    data: { items: [{ group_order_id: '3495229659187399002', goods_name: 'Almost Group' }], total: 1, has_more: false },
  });
  await hGh.finish(0, {
    status: 'success',
    data: { items: [{ group_order_id: '3495229659187399001', goods_name: 'Stale Active Group' }], total: 1, has_more: false },
  });
  assert.deepEqual(hGh.page.items.value.map(it => it.group_order_id), ['3495229659187399002']);

  // Non-JSON HTML 502 on list fetch resolves via api.js without throwing SyntaxError
  const p502 = hGh.page.fetchGroups(true);
  hGh.requests.at(-1).resolve({
    ok: false,
    status: 502,
    json: async () => { throw new SyntaxError('Unexpected token <'); },
  });
  await flush();
  await p502;
  assert.equal(hGh.page.toastMsg.value, '服务繁忙，请稍后重试');

  // popstate does not bypass mandatory onboarding (z-index 298); once completed, popstate closes textSubmitModal
  hGh.page.openTextSubmitModal();
  assert.equal(hGh.page.textSubmitModal.value.visible, true);
  hGh.fire('popstate', {});
  assert.equal(hGh.page.textSubmitModal.value.visible, true, 'mandatory onboarding blocks popstate from closing lower modals');
  hGh.page.completeOnboardingGuide();
  hGh.fire('popstate', {});
  assert.equal(hGh.page.textSubmitModal.value.visible, false);

  // saveMyGroupsToStorage strips data:image/ base64 thumbnails from localStorage
  hGh.page.myGroups.value = [
    { group_order_id: '3495229659187399100', local_thumb: 'data:image/jpeg;base64,AAA', poster_url: 'data:image/png;base64,BBB' },
    { local_id: 'drop_me', goods_name: 'temp' },
  ];
  hGh.page.removeMyGroup({ local_id: 'drop_me' });
  const persisted = JSON.parse(hGh.context.localStorage.getItem('pdd_gh_my_groups_v1'));
  assert.equal(persisted.length, 1);
  assert.equal('local_thumb' in persisted[0], false);
  assert.equal('poster_url' in persisted[0], false);
});

test('converged QA fixes: logout cleanup, missing detail guard, group_help token strip & invalid gid, tab URL hygiene, and layout contracts', async () => {
  // 1. account.js: handleLogout clears universalResult/error/input and auth form state, while guest boot handleLogout(false) keeps invite prefill
  const hAcc = harness({ url: 'https://shop.test/?tab=user&invite_code=INV_999' });
  hAcc.load('app');
  const accBoot = hAcc.mounted[0]();
  await flush();
  await hAcc.finish(0, { status: 'success', data: platformFixtures });
  await hAcc.finish(1, goodsResponse('H1', false));
  await accBoot;
  assert.equal(hAcc.page.formInviteCode.value, 'INV_999');
  assert.equal(hAcc.page.isRegisterMode.value, true);

  hAcc.page.isLoggedIn.value = true;
  hAcc.page.universalInput.value = 'https://u.jd.com/abc';
  hAcc.page.universalResult.value = { status: 'success', final_link: 'https://u.jd.com/out', attribution_status: 'verified' };
  hAcc.page.universalError.value = 'old err';
  hAcc.page.formPassword.value = 'secret123';
  hAcc.page.formNickname.value = 'nick';
  hAcc.page.handleLogout();
  assert.equal(hAcc.page.universalInput.value, '');
  assert.equal(hAcc.page.universalResult.value, null);
  assert.equal(hAcc.page.universalError.value, '');
  assert.equal(hAcc.page.formPassword.value, '');
  assert.equal(hAcc.page.formNickname.value, '');
  assert.equal(hAcc.page.formInviteCode.value, '');
  assert.equal(hAcc.page.isRegisterMode.value, false);

  // 2. detail.js: missing goods_id & goods_sign skips /api/home/detail, disables CTAs, and shows detailErrorMsg
  const hDetEmpty = harness({ url: 'https://shop.test/detail' });
  hDetEmpty.load('detail');
  await hDetEmpty.mounted[0]();
  assert.equal(hDetEmpty.requests.some(r => r.url.includes('/api/home/detail')), false);
  assert.equal(hDetEmpty.page.isDeepLoading.value, false);
  assert.equal(hDetEmpty.page.detailError.value, true);
  assert.equal(hDetEmpty.page.isOffPromotion.value, true);
  assert.equal(hDetEmpty.page.canOperateDetail.value, false);
  assert.ok(hDetEmpty.page.detailErrorMsg.value.includes('缺少商品参数'));

  // 3. group_help.js: smartParsePddShareText strips trailing 3人团/口令码, clears stale errorMsg, and invalid ?gid= cleans URL
  const ghReplacedUrls = [];
  const hGh = harness({ url: 'https://shop.test/group_help?gid=bad_id' });
  hGh.context.history.replaceState = (_s, _t, nextUrl) => {
    ghReplacedUrls.push(nextUrl);
    hGh.context.location.href = new URL(nextUrl, 'https://shop.test').toString();
    hGh.context.location.search = new URL(nextUrl, 'https://shop.test').search;
  };
  hGh.load('group_help');
  hGh.mounted[0]();
  await flush();
  await hGh.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });
  assert.ok(ghReplacedUrls.includes('/group_help'));
  assert.ok(hGh.page.toastMsg.value.includes('格式无效'));

  hGh.page.openTextSubmitModal();
  hGh.page.textSubmitModal.value.errorMsg = '请先粘贴含 ⇥...⇤ 的拼多多口令或官方拼团链接';
  hGh.page.textSubmitModal.value.share_text = '【拼多多】29.9元拼团购买维达抽纸整箱24包，仅剩2个名额，3人团 ⇥AbCdEf12345⇤';
  hGh.page.onTextShareInput();
  assert.equal(hGh.page.textSubmitModal.value.errorMsg, '');
  assert.equal(hGh.page.textSubmitModal.value.goods_name, '维达抽纸整箱24包');
  assert.equal(hGh.page.textSubmitModal.value.group_price, '29.9');
  assert.equal(hGh.page.textSubmitModal.value.remain_people, 2);
  assert.equal(hGh.page.textSubmitModal.value.total_people, 3);

  // 4. app.js: tab switch clears stale keyword from URL and onClickHomeTab clears search when already on home
  const appReplaced = [];
  const hApp = harness({ url: 'https://shop.test/?platform=pdd&keyword=%E7%89%9B%E5%A5%B6' });
  hApp.context.history.replaceState = (_s, _t, nextUrl) => {
    appReplaced.push(nextUrl);
    const parsed = new URL(nextUrl, 'https://shop.test');
    hApp.context.location.href = parsed.toString();
    hApp.context.location.search = parsed.search;
  };
  hApp.load('app');
  const bootApp = hApp.mounted[0]();
  await flush();
  await hApp.finish(0, { status: 'success', data: platformFixtures });
  await hApp.finish(1, goodsResponse('MILK-1', false));
  await bootApp;
  assert.equal(hApp.page.activeKeyword.value, '牛奶');

  hApp.page.currentTab.value = 'user';
  await flush();
  assert.equal(new URL(hApp.context.location.href).searchParams.get('tab'), 'user');
  assert.equal(new URL(hApp.context.location.href).searchParams.get('keyword'), null);

  hApp.page.onClickHomeTab();
  await flush();
  assert.equal(hApp.page.currentTab.value, 'home');
  assert.equal(new URL(hApp.context.location.href).searchParams.get('keyword'), '牛奶');

  // Clicking deal tab again while searching clears search and reloads default score feed
  hApp.page.onClickHomeTab();
  await flush();
  await hApp.finish(hApp.requests.length - 1, goodsResponse('HOT-1', false));
  assert.equal(hApp.page.activeKeyword.value, '');
  assert.equal(new URL(hApp.context.location.href).searchParams.get('keyword'), null);

  // 5. Static HTML & CSS contracts for overlays, scroll sheets, stats-card spacing, and group_help navigation
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const styleCss = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  const detailCss = fs.readFileSync(path.join(root, 'static', 'css', 'detail.css'), 'utf8');

  assert.ok(indexHtml.indexOf('class="a2hs-banner"') < indexHtml.indexOf('class="back-to-top-btn"'));
  assert.ok(indexHtml.includes('@click="onClickHomeTab"'));
  assert.ok(indexHtml.includes('sheet-scroll-body'));
  assert.ok(detailHtml.includes('sheet-scroll-body'));
  assert.ok(groupHelpHtml.includes('href="/?tab=home&reset=1"'));
  assert.ok(styleCss.includes('.a2hs-banner ~ .back-to-top-btn'));
  assert.equal(styleCss.includes('margin: -24px 12px 12px;'), false);
});

test('detail hasDealGuide reflects tutorial_steps only, removes redundant 怎么买, supports swipeable lightbox and full-bleed gallery', async () => {
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const detailCss = fs.readFileSync(path.join(root, 'static', 'css', 'detail.css'), 'utf8');
  assert.equal(detailHtml.includes('deal-logic-text'), false, 'detail.html removes redundant price_logic block');
  assert.equal(detailHtml.includes('怎么买'), false, 'detail.html removes redundant 怎么买 copy');
  assert.ok(detailHtml.includes('class="deal-lightbox-track" ref="previewTrackRef" @scroll="onPreviewScroll"'));
  assert.ok(detailCss.includes('.deal-lightbox-track') && detailCss.includes('scroll-snap-type: x mandatory;'));
  assert.match(detailCss, /\.detail-gallery-flow\s*\{[^}]*margin:\s*8px 0 0;[^}]*padding:\s*0;[^}]*border-radius:\s*0;/);
  assert.match(detailCss, /\.detail-img-full\s*\{[^}]*width:\s*100%;[^}]*display:\s*block;[^}]*margin-bottom:\s*0;[^}]*border-radius:\s*0;/);

  const hOnlyPriceLogic = harness({ url: 'https://shop.test/detail?item=p1_D_GUIDE_1', useRealVue: true });
  hOnlyPriceLogic.load('detail');
  const init1 = hOnlyPriceLogic.mounted[0]();
  await hOnlyPriceLogic.finish(0, {
    status: 'success',
    data: {
      item_code: 'p1_D_GUIDE_1',
      platform: 'taobao',
      name: '测试线报商品1',
      price: 19.9,
      deal_tip: {
        price_logic: '领5元券后19.9元',
        tutorial_steps: [],
        original_copywriting: '原始线报长文案1',
      },
    },
  });
  await init1;
  assert.equal(hOnlyPriceLogic.page.hasDealGuide.value, false, 'unrendered price_logic alone never collapses copywriting');
  hOnlyPriceLogic.page.copyDealCopywriting();
  await flush();
  assert.equal(hOnlyPriceLogic.copied.at(-1), '原始线报长文案1');
  hOnlyPriceLogic.page.dispose();

  const hWithSteps = harness({ url: 'https://shop.test/detail?item=p1_D_GUIDE_2', useRealVue: true });
  hWithSteps.load('detail');
  const init2 = hWithSteps.mounted[0]();
  await hWithSteps.finish(0, {
    status: 'success',
    data: {
      item_code: 'p1_D_GUIDE_2',
      platform: 'pdd',
      name: '测试线报商品2',
      price: 29.9,
      deal_tip: {
        price_logic: '有教程时折叠原文',
        tutorial_steps: ['1. 先领券下单'],
        original_copywriting: '原始线报长文案2',
        share_images: ['https://img.test/s1.jpg', 'https://img.test/s2.jpg', 'https://img.test/s3.jpg'],
      },
    },
  });
  await init2;
  assert.equal(hWithSteps.page.hasDealGuide.value, true);
  assert.equal(hWithSteps.page.isCopywritingExpanded.value, false);
  hWithSteps.page.toggleCopywritingExpand();
  assert.equal(hWithSteps.page.isCopywritingExpanded.value, true);

  // Swipeable deal lightbox opens at clicked index, updates on horizontal scroll, and resets cleanly on close
  hWithSteps.page.previewTrackRef.value = { clientWidth: 390, scrollLeft: 0 };
  hWithSteps.page.openImagePreview('https://img.test/s2.jpg');
  assert.deepEqual([...hWithSteps.page.previewImages.value], ['https://img.test/s1.jpg', 'https://img.test/s2.jpg', 'https://img.test/s3.jpg']);
  assert.equal(hWithSteps.page.previewIndex.value, 1);
  assert.equal(hWithSteps.page.previewImageUrl.value, 'https://img.test/s2.jpg');
  const scrollTimer = [...hWithSteps.timers.values()].find(t => t.delay === 0);
  assert.ok(scrollTimer);
  scrollTimer.callback();
  assert.equal(hWithSteps.page.previewTrackRef.value.scrollLeft, 390);

  hWithSteps.page.previewTrackRef.value.scrollLeft = 780;
  hWithSteps.page.onPreviewScroll();
  assert.equal(hWithSteps.page.previewIndex.value, 2);
  assert.equal(hWithSteps.page.previewImageUrl.value, 'https://img.test/s3.jpg');

  hWithSteps.page.closeImagePreview();
  assert.equal(hWithSteps.page.previewIndex.value, 0);
  assert.equal(hWithSteps.page.previewImageUrl.value, '');
  assert.deepEqual([...hWithSteps.page.previewImages.value], []);
  hWithSteps.page.dispose();

  const hOnlyCopy = harness({ url: 'https://shop.test/detail?item=p1_D_ONLY_COPY', useRealVue: true });
  hOnlyCopy.load('detail');
  const init3 = hOnlyCopy.mounted[0]();
  await hOnlyCopy.finish(0, {
    status: 'success',
    data: {
      item_code: 'p1_D_ONLY_COPY',
      platform: 'jd',
      name: '仅原文线报商品',
      price: 39.9,
      deal_tip: {
        price_logic: '',
        tutorial_steps: [],
        original_copywriting: '唯一保留的线报话术内容',
      },
    },
  });
  await init3;
  assert.equal(hOnlyCopy.page.hasDealGuide.value, false);
  hOnlyCopy.page.dispose();
});

test('QA surgical fixes: group_help copyShareText/firstPosterExampleUrl/smartParse, app tab scroll reset, and UI label contracts', async () => {
  // 1. group_help.js: copyShareText exported, firstPosterExampleUrl picks first item with poster, smartParse ignores 【角标】 and repaste updates untouched auto-fields
  const hGh = harness({ url: 'https://shop.test/group_help' });
  hGh.load('group_help');
  hGh.mounted[0]();
  await flush();
  await hGh.finish(0, {
    status: 'success',
    data: {
      items: [
        { group_order_id: 'tok_NoImg1111', goods_name: '纯口令团', group_price: 9.9, remain_people: 1, poster_url: '' },
        { group_order_id: '3495229659187000222', goods_name: '海报团示例', group_price: 19.9, remain_people: 1, poster_url: '/api/group_help/poster/3495229659187000222' },
      ],
      total: 2,
      has_more: false,
    },
  });

  assert.equal(typeof hGh.page.copyShareText, 'function');
  hGh.page.copyShareText('拼单完整文案', '已复制完整拼单文案！');
  await flush();
  assert.equal(hGh.copied.at(-1), '拼单完整文案');
  assert.equal(hGh.page.toastMsg.value, '已复制完整拼单文案！');

  assert.equal(hGh.page.firstPosterExampleUrl.value, '/api/group_help/poster/3495229659187000222');
  hGh.page.openHelpGuide();
  assert.equal(hGh.page.helpModal.value.visible, true);
  hGh.page.goSeeOthersExample();
  assert.equal(hGh.page.helpModal.value.visible, false);
  assert.equal(hGh.page.fullPosterUrl.value, '/api/group_help/poster/3495229659187000222');

  // 【好物精选】/【还差1人】不再误填商品名，且重贴新文案刷新未手改的自动字段、保留已手改字段
  hGh.page.openTextSubmitModal();
  hGh.page.textSubmitModal.value.share_text = '【好物精选】29.9元 ⇥AbCdEf123456⇤';
  hGh.page.onTextShareInput();
  assert.equal(hGh.page.textSubmitModal.value.goods_name, '');
  assert.equal(hGh.page.textSubmitModal.value.group_price, '29.9');

  hGh.page.textSubmitModal.value.share_text = '19.9元拼团购买维达超韧抽纸24包，仅剩2个名额 ⇥ZzYyXx112233⇤';
  hGh.page.onTextShareInput();
  assert.equal(hGh.page.textSubmitModal.value.goods_name, '维达超韧抽纸24包');
  assert.equal(hGh.page.textSubmitModal.value.group_price, '19.9');

  hGh.page.textSubmitModal.value.share_text = '49.9元拼团购买清风原木卷纸27卷，仅剩1个名额 ⇥MmNnOo445566⇤';
  hGh.page.onTextShareInput();
  assert.equal(hGh.page.textSubmitModal.value.goods_name, '清风原木卷纸27卷');
  assert.equal(hGh.page.textSubmitModal.value.group_price, '49.9');

  // 换贴新口令一律重置为新口令解析结果（彻底消除旧商品名与新口令混搭串单），用户可在确认/补充步骤再微调
  hGh.page.textSubmitModal.value.goods_name = '用户自定义商品名';
  hGh.page.textSubmitModal.value.share_text = '39.9元拼团购买蓝月亮洗衣液，仅剩1个名额 ⇥PpQqRr778899⇤';
  hGh.page.onTextShareInput();
  assert.equal(hGh.page.textSubmitModal.value.goods_name, '蓝月亮洗衣液');
  assert.equal(hGh.page.textSubmitModal.value.group_price, '39.9');

  // 2. app.js: tab switch scrolls back to top (0, 0)
  const hApp = harness({ url: 'https://shop.test/' });
  hApp.load('app');
  const bootApp = hApp.mounted[0]();
  await flush();
  await hApp.finish(0, { status: 'success', data: platformFixtures });
  await hApp.finish(1, goodsResponse('H-1', false));
  await bootApp;
  hApp.scrolled.length = 0;
  hApp.page.currentTab.value = 'user';
  await flush();
  assert.ok(hApp.scrolled.some(([x, y]) => x === 0 && y === 0));

  // 3. Static HTML & CSS contracts
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const styleCss = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  const groupHelpCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  assert.ok(indexHtml.includes('<span class="price-label">{{ item.price_label'));
  assert.ok(!indexHtml.includes('单件券后'));
  assert.ok(indexHtml.includes('openCommissionHelp'));
  assert.ok(indexHtml.includes('平台已结算佣金不代表可提现余额，本页面不提供提现或资金账本。'));
  assert.ok(detailHtml.includes('openCommissionHelp'));
  assert.ok(detailHtml.includes('佣金结算与常见问题'));
  assert.ok(styleCss.includes('.faq-section'));
  assert.ok(detailHtml.includes('券减 ¥{{ formatMoney(goods.coupon_amount) }}'));
  assert.ok(groupHelpHtml.includes('firstPosterExampleUrl'));
  assert.ok(groupHelpHtml.includes('aria-label="关闭"'));
  assert.ok(groupHelpCss.includes('text-overflow: ellipsis;'));
});

test('detail price feedback, share tracking, and single-list favorites UI contracts', async () => {
  const h = harness({
    url: 'https://shop.test/detail?item=p1_1001',
    saved: { easy_shop_token: 'tok-fav-1', easy_shop_uid: 'u_11112222' },
  });
  h.load('detail');
  const initPromise = h.mounted[0]();
  await flush();
  // request[0]: /api/user/info, request[1]: /api/home/detail
  await h.finish(0, { status: 'success', user: { uid: 'u_11112222', phone: '13800138000', invite_code: 'INV_1' } });
  await h.finish(1, {
    status: 'success',
    data: { item_code: 'p1_1001', platform: 'pdd', name: '收藏测试商品', price: 19.9, image_url: 'https://img.test/1.jpg', is_favorited: false },
  });
  await initPromise;
  assert.equal(h.page.isFavorited.value, false);

  // 点击收藏 -> POST /api/favorites/add
  const togglePromise = h.page.handleToggleFavorite();
  await flush();
  const addBody = JSON.parse(h.requests[2].options.body);
  assert.equal(addBody.item_code, 'p1_1001');
  assert.equal(addBody.name, '收藏测试商品');
  assert.equal(addBody.goods_id, undefined);
  assert.equal(addBody.product_id, undefined);
  assert.equal(addBody.platform, undefined);
  await h.finish(2, { status: 'success', data: { is_favorited: true, already_exists: false } });
  await togglePromise;
  assert.equal(h.page.isFavorited.value, true);

  // 点击能买到 -> 本地防重 + POST /api/goods/action
  h.page.submitPriceFeedback('buyable');
  await flush();
  assert.equal(h.page.priceFeedbackChoice.value, 'buyable');
  assert.ok(h.requests[3].url.includes('/api/goods/action'));
  assert.deepEqual(JSON.parse(h.requests[3].options.body), { item_code: 'p1_1001', action: 'buyable' });
  await h.finish(3, { status: 'success' });

  // 24小时内再次点买不到被本地拦截
  h.page.submitPriceFeedback('unbuyable');
  assert.equal(h.page.priceFeedbackChoice.value, 'buyable');
  assert.equal(h.requests.length, 4);

  // 点击分享 -> 上报 share
  h.page.handleShareDetail();
  await flush();
  assert.ok(h.requests[4].url.includes('/api/goods/action'));
  assert.deepEqual(JSON.parse(h.requests[4].options.body), { item_code: 'p1_1001', action: 'share' });
  await h.finish(4, { status: 'success' });
  h.page.dispose();

  // 独立收藏页控制器 & 静态合规校验
  const hFav = harness({
    url: 'https://shop.test/favorites',
    saved: { easy_shop_token: 'tok-fav-1', easy_shop_uid: 'u_11112222' },
  });
  hFav.load('favorites');
  const favCtrl = hFav.context.EasyShop.createFavoritesController({
    ref: hFav.context.Vue.ref,
    api: hFav.api,
    session: hFav.session,
    browser: hFav.context.EasyShop.createBrowserTools({ ref: hFav.context.Vue.ref }),
  });
  const favInit = favCtrl.initialize();
  await flush();
  await hFav.finish(0, { status: 'success', user: { uid: 'u_11112222', phone: '13800138000' } });
  await hFav.finish(1, {
    status: 'success',
    data: {
      items: [{ item_code: 'p1_1001', platform: 'pdd', collected_price: 25.0, current_price: 19.9, price_diff: -5.1, live_status: 'online', is_off_promotion: false, product: { item_code: 'p1_1001', name: '收藏商品A' } }],
      total: 1, page: 1, page_size: 20, has_more: false,
    },
  });
  await favInit;
  assert.equal(favCtrl.items.value.length, 1);
  const remPromise = favCtrl.removeItem(favCtrl.items.value[0]);
  await flush();
  assert.deepEqual(JSON.parse(hFav.requests[2].options.body), { item_code: 'p1_1001' });
  await hFav.finish(2, { status: 'success', data: { is_favorited: false, removed: true } });
  await remPromise;
  assert.equal(favCtrl.items.value.length, 0);
  favCtrl.dispose();

  const favHtml = fs.readFileSync(path.join(root, 'static', 'favorites.html'), 'utf8');
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(favHtml.includes('蜀ICP备2026073570号-1'));
  assert.ok(favHtml.includes('https://beian.miit.gov.cn/'));
  assert.ok(indexHtml.includes('/favorites'));
});

test('detail goToSubmitDeal and standalone submit_deal controller + HTML contracts', async () => {
  // 1. 详情页仅增加克制的触发入口，我的页挂上「我的爆料」查看入口
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const submitHtml = fs.readFileSync(path.join(root, 'static', 'submit_deal.html'), 'utf8');
  assert.ok(indexHtml.includes("window.location.href='/submit_deal'"));
  assert.ok(detailHtml.includes('goToSubmitDeal'));
  assert.ok(detailHtml.includes('我要爆料') && detailHtml.includes('更新报价'));
  assert.ok(detailHtml.includes('佣金'));
  assert.ok(!detailHtml.includes('补充更低价'));
  assert.ok(submitHtml.includes('onSelectImages'));
  assert.ok(submitHtml.includes('我的爆料记录'));
  assert.ok(submitHtml.includes('人工审查'));
  assert.ok(submitHtml.includes('佣金'));
  assert.ok(submitHtml.includes('submit-commission-pill'));
  assert.ok(submitHtml.includes('爆料佣金'));
  assert.ok(!submitHtml.includes('预估佣金'));
  assert.ok(submitHtml.includes('openCommissionHelp'));
  assert.ok(submitHtml.includes('isCommissionHelpOpen'));
  assert.ok(submitHtml.includes('toggleRecordOrders'));
  assert.ok(submitHtml.includes('隐私'));
  assert.ok(submitHtml.includes('最终打款'));
  assert.ok(submitHtml.includes('历史爆料与替换'));
  assert.ok(submitHtml.includes('quotaNotice'));
  assert.ok(submitHtml.includes('去完成授权'));

  // 持久佣金说明弹窗交互：点开常驻不自动消失，仅手动关闭
  const bTools = harness().context.EasyShop.createBrowserTools({ ref: v => ({ value: v }) });
  assert.equal(bTools.isCommissionHelpOpen.value, false);
  bTools.openCommissionHelp();
  assert.equal(bTools.isCommissionHelpOpen.value, true);
  assert.ok(Array.isArray(bTools.commissionFaqSections) && bTools.commissionFaqSections.length >= 3);
  assert.ok(bTools.commissionFaqSections.some(sec => sec.items.some(item => item.includes('人工核验'))));
  bTools.closeCommissionHelp();
  assert.equal(bTools.isCommissionHelpOpen.value, false);
  assert.ok(submitHtml.includes('必填，1~3 张'));
  assert.ok(submitHtml.includes('无需真实付款'));
  assert.ok(submitHtml.includes('蜀ICP备2026073570号-1'));
  assert.ok(submitHtml.includes('https://beian.miit.gov.cn/'));

  const hDetail = harness({
    url: 'https://shop.test/detail?item=p1_1001001',
    saved: { easy_shop_token: 'tok-sub-1', easy_shop_uid: 'u_sub_1' },
  });
  hDetail.load('detail');
  const dInit = hDetail.mounted[0]();
  await flush();
  await hDetail.finish(0, { status: 'success', user: { uid: 'u_sub_1', phone: '13800138000' } });
  await hDetail.finish(1, {
    status: 'success',
    data: { item_code: 'p1_1001001', platform: 'jd', name: '抽纸', price: 59.9 },
  });
  await dInit;
  await hDetail.page.goToSubmitDeal();
  assert.ok(hDetail.context.location.href.startsWith('/submit_deal?'));
  assert.ok(hDetail.context.location.href.includes('item=p1_1001001'));
  assert.equal(hDetail.context.location.href.includes('goods_id='), false);
  hDetail.page.dispose();

  // 2. submit_deal 控制器校验、图片列表删除、投稿提交与状态回流
  const hSub = harness({
    url: 'https://shop.test/submit_deal?item=p1_1001001',
    saved: { easy_shop_token: 'tok-sub-1', easy_shop_uid: 'u_sub_1' },
  });
  hSub.load('submit_deal');
  const subCtrl = hSub.context.EasyShop.createSubmitDealController({
    ref: hSub.context.Vue.ref,
    computed: hSub.context.Vue.computed,
    api: hSub.api,
    session: hSub.session,
    browser: hSub.context.EasyShop.createBrowserTools({ ref: hSub.context.Vue.ref }),
  });
  const subInit = subCtrl.initialize();
  await flush();
  await hSub.finish(0, { status: 'success', user: { uid: 'u_sub_1', phone: '13800138000' } });
  await flush();
  assert.equal(new URL(hSub.requests[1].url, 'https://shop.test').searchParams.get('item_code'), 'p1_1001001');
  await hSub.finish(1, { status: 'success', data: { item_code: 'p1_1001001', platform: 'jd', name: '维达抽纸', price: 59.9 } });
  await hSub.finish(2, { status: 'success', data: { items: [], can_submit: true, strikes: 0 } });
  await subInit;

  assert.equal(subCtrl.hasAnchorParams.value, true);
  assert.equal(subCtrl.goods.value.name, '维达抽纸');
  // 客户端基础必填校验（价格 <= 0 或文案为空不发请求）
  subCtrl.dealPrice.value = '0';
  subCtrl.tutorialText.value = '购买步骤';
  await subCtrl.handleSubmit();
  assert.equal(hSub.requests.length, 3);

  subCtrl.dealPrice.value = '29.9';
  subCtrl.tutorialText.value = '   ';
  await subCtrl.handleSubmit();
  assert.equal(hSub.requests.length, 3);

  // 未上传至少 1 张截图时被客户端拦截，不发送提交请求
  subCtrl.tutorialText.value = '先在详情页领券再拍下实付29.9元';
  await subCtrl.handleSubmit();
  assert.equal(hSub.requests.length, 3);

  // 模拟选择截图并移除其中一张后携带剩余截图提交
  subCtrl.selectedImages.value = [
    { id: 'img_1', preview: 'data:image/jpeg;base64,AAA=', base64: 'data:image/jpeg;base64,AAA=' },
    { id: 'img_2', preview: 'data:image/jpeg;base64,BBB=', base64: 'data:image/jpeg;base64,BBB=' },
  ];
  subCtrl.removeImage(0);
  assert.equal(subCtrl.selectedImages.value.length, 1);

  subCtrl.tutorialText.value = '先在详情页领满50减20补贴券，配合红包拍下实付29.9元';
  const submitP = subCtrl.handleSubmit();
  await flush();
  assert.equal(hSub.requests[3].url, '/api/deals/submit');
  const subBody = JSON.parse(hSub.requests[3].options.body);
  assert.equal(subBody.item_code, 'p1_1001001');
  assert.equal(subBody.goods_id, undefined);
  assert.equal(subBody.product_id, undefined);
  assert.deepEqual(subBody.images_base64, ['data:image/jpeg;base64,BBB=']);
  await hSub.finish(3, { status: 'success', data: { tip_id: 'us_123', state: 'pending', message: '提交成功' } });
  await flush();
  assert.ok(hSub.requests[4].url.startsWith('/api/deals/my_submissions?limit=30'));
  await hSub.finish(4, {
    status: 'success',
    data: {
      summary: {
        displayed_count: 1,
        active_count: 1,
        valid_order_count: 2,
        settled_order_count: 1,
        excluded_refund_invalid_count: 1,
        excluded_channel_count: 1,
        estimated_commission_yuan: 4.98,
        settled_commission_yuan: 2.49,
        after_sale_order_count: 0,
      },
      items: [{
        tip_id: 'us_123',
        title: '维达抽纸',
        deal_price: 29.9,
        image_count: 1,
        state: 'published',
        state_label: '已收录上架',
        reason: '已上架',
        platform: 'jd',
        item_code: 'p1_1001001',
        display_started_at: '2026-11-26T00:00:00+00:00',
        display_status: 'active',
        display_duration_text: '3小时',
        commission_stats: {
          valid_order_count: 2,
          estimated_commission_yuan: 4.98,
          settled_commission_yuan: 2.49,
          recent_orders: [{ order_sn: '2026****0001', order_time_str: '11-26 08:10', commission_yuan: 2.49, order_status_desc: '已结算', bucket: 'settled' }],
        },
      }],
      can_submit: true,
    },
  });
  await submitP;
  assert.equal(subCtrl.dealPrice.value, '');
  assert.equal(subCtrl.selectedImages.value.length, 0);
  assert.equal(subCtrl.submissions.value.length, 1);
  assert.equal(subCtrl.dealSummary.value.estimated_commission_yuan, 4.98);
  assert.equal(subCtrl.dealSummary.value.valid_order_count, 2);
  subCtrl.toggleRecordOrders('us_123');
  assert.equal(subCtrl.expandedOrdersMap.value.us_123, true);

  subCtrl.openSubmittedDetail(subCtrl.submissions.value[0]);
  assert.ok(hSub.context.location.href.startsWith('/detail?'));
  assert.ok(hSub.context.location.href.includes('item=p1_1001001'));
  assert.equal(hSub.context.location.href.includes('goods_id='), false);

  // 2b. 未授权触发 2条/日 上限时展示 quotaNotice 并引导跳转授权
  subCtrl.dealPrice.value = '29.9';
  subCtrl.tutorialText.value = '领券实付29.9';
  subCtrl.selectedImages.value = [{ id: 'img_q', preview: 'data:image/jpeg;base64,BBB=', base64: 'data:image/jpeg;base64,BBB=' }];
  const quotaP = subCtrl.handleSubmit();
  await flush();
  await hSub.finish(5, {
    status: 'error',
    error_code: 'submit_daily_limit_unauth',
    error_msg: '未授权账号每日最多提交 2 条爆料，完成淘宝或拼多多授权后可提升至每日 20 条，或明天再来',
  }, { status: 429 });
  await quotaP;
  assert.equal(subCtrl.quotaNotice.value.needAuth, true);
  assert.ok(subCtrl.quotaNotice.value.message.includes('每日最多提交 2 条'));
  subCtrl.goToAuth();
  assert.ok(hSub.context.location.href.includes('tab=user'));
  subCtrl.dispose();

  // 3. 从「我的 -> 我的爆料」无锚点打开 /submit_deal 查看全部个人投稿记录
  const hMyList = harness({
    url: 'https://shop.test/submit_deal',
    saved: { easy_shop_token: 'tok-sub-1', easy_shop_uid: 'u_sub_1' },
  });
  hMyList.load('submit_deal');
  const listCtrl = hMyList.context.EasyShop.createSubmitDealController({
    ref: hMyList.context.Vue.ref,
    computed: hMyList.context.Vue.computed,
    api: hMyList.api,
    session: hMyList.session,
    browser: hMyList.context.EasyShop.createBrowserTools({ ref: hMyList.context.Vue.ref }),
  });
  const listInit = listCtrl.initialize();
  await flush();
  await hMyList.finish(0, { status: 'success', user: { uid: 'u_sub_1', phone: '13800138000' } });
  await flush();
  assert.equal(hMyList.requests.length, 2);
  await hMyList.finish(1, { status: 'success', data: { items: [{ tip_id: 'us_x', title: '记录A', state: 'rejected', state_label: '未通过', reason: '依据不足' }] } });
  await listInit;
  assert.equal(listCtrl.hasAnchorParams.value, false);
  assert.equal(listCtrl.submissions.value.length, 1);
  listCtrl.dispose();
});

test('E2E audit fixes: safe return redirect, detail error layout, PDD sign-only submit_deal, group_help title parse, desktop jump, clean root reload & nginx contracts', async () => {
  // 1. format.js: sanitizeReturnPath blocks open redirects / unknown routes and buildUserTabUrl preserves safe return context
  const hFmt = harness({ url: 'https://shop.test/' });
  hFmt.load('format');
  const { sanitizeReturnPath, buildUserTabUrl } = hFmt.context.EasyShop;
  assert.equal(sanitizeReturnPath('//evil.com/phish'), '');
  assert.equal(sanitizeReturnPath('/\\evil.com'), '');
  assert.equal(sanitizeReturnPath('https://evil.com/detail?goods_id=1'), '');
  assert.equal(sanitizeReturnPath('javascript:alert(1)'), '');
  assert.equal(sanitizeReturnPath('/admin/secret'), '');
  assert.equal(sanitizeReturnPath('/detail?item=p1_1'), '/detail?item=p1_1');
  assert.equal(sanitizeReturnPath('/favorites'), '/favorites');
  assert.equal(sanitizeReturnPath('/submit_deal?item=p1_10'), '/submit_deal?item=p1_10');

  const userTabUrl = buildUserTabUrl({ redirect: '/detail?item=p1_100', inviteCode: 'INV_1', platform: 'jd' });
  const parsedUserTab = new URL(userTabUrl, 'https://shop.test');
  assert.equal(parsedUserTab.searchParams.get('tab'), 'user');
  assert.equal(parsedUserTab.searchParams.get('invite_code'), 'INV_1');
  assert.equal(parsedUserTab.searchParams.get('platform'), 'jd');
  assert.equal(parsedUserTab.searchParams.get('redirect'), '/detail?item=p1_100');
  assert.equal(buildUserTabUrl({ redirect: '//evil.com' }), '/?tab=user');

  // 2. app.js + account.js: login and target platform authorization return cleanly to safe redirect path; invalid redirect ignored
  let replacedTarget = '';
  const hAppLogin = harness({ url: 'https://shop.test/?tab=user&redirect=%2Fdetail%3Fitem%3Dp1_99' });
  hAppLogin.context.location.replace = url => { replacedTarget = url; };
  hAppLogin.load('app');
  const bootLogin = hAppLogin.mounted[0]();
  await flush();
  await hAppLogin.finish(0, { status: 'success', data: platformFixtures });
  await hAppLogin.finish(1, goodsResponse('H1', false));
  await bootLogin;

  hAppLogin.page.formPhone.value = '13800138000';
  hAppLogin.page.formPassword.value = 'secret123';
  const loginReq = hAppLogin.page.handleRegisterOrLogin();
  await flush();
  await hAppLogin.finish(2, { status: 'success', user: user('A', 'tok-ret') });
  await loginReq;
  const retTimer = [...hAppLogin.timers.values()].find(t => t.delay === 350);
  assert.ok(retTimer, 'login schedules return redirect timer');
  retTimer.callback();
  assert.equal(replacedTarget, '/detail?item=p1_99');

  // 3. submit_deal.js: PDD encrypted item_code goods match summary cache and send only item_code
  const pddCode = 'p1_PDD_SIGN_ONLY_ITEM';
  const hSignSub = harness({
    url: `https://shop.test/submit_deal?item=${pddCode}`,
    saved: { easy_shop_token: 'tok-sign-1', easy_shop_uid: 'u_sign_1' },
  });
  hSignSub.context.sessionStorage.setItem(
    hSignSub.summaryKey({ item_code: pddCode }),
    JSON.stringify({
      item_code: pddCode, platform: 'pdd', name: '纯Sign测试品', price: 9.9,
    })
  );
  hSignSub.load('submit_deal');
  const signCtrl = hSignSub.context.EasyShop.createSubmitDealController({
    ref: hSignSub.context.Vue.ref,
    computed: hSignSub.context.Vue.computed,
    api: hSignSub.api,
    session: hSignSub.session,
    browser: hSignSub.context.EasyShop.createBrowserTools({ ref: hSignSub.context.Vue.ref }),
  });
  const signInit = signCtrl.initialize();
  await flush();
  await hSignSub.finish(0, { status: 'success', user: { uid: 'u_sign_1', phone: '13800138000' } });
  await flush();
  assert.equal(signCtrl.goods.value.name, '纯Sign测试品', 'PDD sign-only goods hits session summary cache');
  const detailReqUrl = hSignSub.requests.find(r => r.url.includes('/api/home/detail')).url;
  const detailParams = new URL(detailReqUrl, 'https://shop.test').searchParams;
  assert.equal(detailParams.get('item_code'), pddCode);
  assert.equal(detailParams.get('goods_sign'), null);
  assert.equal(detailParams.get('goods_id'), null);
  await hSignSub.finish(1, { status: 'success', data: { item_code: pddCode, platform: 'pdd', name: '纯Sign测试品', price: 9.9 } });
  await hSignSub.finish(2, { status: 'success', data: { items: [{ tip_id: 't1', platform: 'pdd', item_code: pddCode, title: '纯Sign测试品' }] } });
  await signInit;
  signCtrl.openSubmittedDetail(signCtrl.submissions.value[0]);
  const openedParams = new URL(hSignSub.context.location.href, 'https://shop.test').searchParams;
  assert.equal(openedParams.get('item'), pddCode);
  assert.equal(openedParams.get('goods_sign'), null);
  assert.equal(openedParams.get('goods_id'), null);
  signCtrl.dispose();

  // 4. group_help.js: smartParsePddShareText stops title before ",¥price" suffix while keeping product numbers like 500ml
  const hGh = harness({ url: 'https://shop.test/group_help' });
  hGh.load('group_help');
  hGh.page.openTextSubmitModal();
  hGh.page.textSubmitModal.value.share_text = '拼团购买测试蓝牙耳机，¥19.9，仅剩1个名额，2人团，⇥AbCd1234⇤';
  hGh.page.onTextShareInput();
  assert.equal(hGh.page.textSubmitModal.value.goods_name, '测试蓝牙耳机');
  assert.equal(hGh.page.textSubmitModal.value.group_price, '19.9');
  assert.equal(hGh.page.textSubmitModal.value.remain_people, 1);
  assert.equal(hGh.page.textSubmitModal.value.total_people, 2);

  hGh.page.openTextSubmitModal();
  hGh.page.textSubmitModal.value.share_text = '拼团购买可口可乐500ml*5瓶，¥6.99，还差2人';
  hGh.page.onTextShareInput();
  assert.equal(hGh.page.textSubmitModal.value.goods_name, '可口可乐500ml*5瓶');

  // 5. browser.js: unified current-tab jump regardless of non-mobile UA or schema_url (no desktop-only popup branch)
  const hDesk = harness({ url: 'https://shop.test/detail?platform=jd&goods_id=100' });
  hDesk.context.navigator.userAgent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36';
  const deskOpened = [];
  hDesk.context.open = (...args) => { deskOpened.push(args); return null; };
  const deskBrowser = hDesk.context.EasyShop.createBrowserTools({ ref: hDesk.context.Vue.ref });
  deskBrowser.jumpToLink({
    final_link: 'https://mobile.yangkeduo.com/duo_coupon_landing.html?goods_id=100',
    schema_url: 'pinduoduo://com.xunmeng.pinduoduo/duo_coupon_landing.html',
  });
  const jumpTimer = [...hDesk.timers.values()].find(t => t.delay === 400);
  assert.ok(jumpTimer);
  jumpTimer.callback();
  assert.equal(deskOpened.length, 0);
  assert.equal(hDesk.context.location.href, 'https://mobile.yangkeduo.com/duo_coupon_landing.html?goods_id=100');

  // 6. feeds.js: non-back-forward visit to clean "/" drops stale search_keyword and loads curated score feed; legacy ?tab=boom resolves to main home tab
  const hCleanHome = harness({
    url: 'https://shop.test/?tab=boom',
    sessionSaved: { 'easy_shop_search_keyword:guest': JSON.stringify('耳机') },
  });
  hCleanHome.load('app');
  const bootClean = hCleanHome.mounted[0]();
  await flush();
  await hCleanHome.finish(0, { status: 'success', data: platformFixtures });
  await hCleanHome.finish(1, goodsResponse('CURATED-1', false));
  await bootClean;
  assert.equal(hCleanHome.page.currentTab.value, 'home');
  assert.equal(hCleanHome.page.searchKeyword.value, '');
  assert.ok(hCleanHome.requests[1].url.startsWith('/api/goods/list?'));
  assert.equal(new URL(hCleanHome.requests[1].url, 'https://shop.test').searchParams.get('sort_by'), 'score');

  // 7. HTML / CSS / Nginx contracts
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  assert.ok(detailHtml.includes('v-if="goods || (!detailError && isDeepLoading)"'));
  assert.ok(detailHtml.includes('v-if="canOperateDetail"'));
  assert.ok(detailHtml.includes('is-standalone-error'));

  const styleCss = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  const detailCss = fs.readFileSync(path.join(root, 'static', 'css', 'detail.css'), 'utf8');
  const groupHelpCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  assert.ok(styleCss.includes('var(--safe-bottom) + 84px'));
  assert.equal(styleCss.includes('@media (min-width:'), false, 'style.css keeps single mobile-first layout without desktop breakpoints');
  assert.equal(detailCss.includes('@media (min-width:'), false, 'detail.css keeps single mobile-first layout without desktop breakpoints');
  assert.equal(groupHelpCss.includes('@media (min-width:'), false, 'group_help.css keeps single mobile-first layout without desktop breakpoints');
  assert.ok(groupHelpCss.includes('@media (max-width: 390px)'), 'group_help.css retains narrow-phone adaptation');

  const nginxConf = fs.readFileSync(path.join(root, 'deploy', 'mobile_web.nginx.conf'), 'utf8');
  assert.ok(nginxConf.includes('deals/submit'));
  assert.ok(nginxConf.includes('location ~ ^/api/(deals/image/dsi_[0-9a-f]+|group_help/poster/[A-Za-z0-9_-]+)$'));

  for (const htmlName of ['index.html', 'detail.html', 'favorites.html', 'submit_deal.html', 'group_help.html']) {
    const content = fs.readFileSync(path.join(root, 'static', htmlName), 'utf8');
    assert.ok(content.includes('?v=ux-20261220-2'), `${htmlName} bumped asset version`);
    assert.ok(!content.includes('?v=ux-20261216-3'), `${htmlName} has no stale asset version`);
  }
});

test('detail page removes fragile external back-trap so browser back works naturally without hijacking same-origin search', async () => {
  const createStatefulBrowser = (h, initialEntries, initialIndex, { ua = 'Android', referrer = '' } = {}) => {
    const stack = initialEntries.map(e => ({ ...e }));
    let index = initialIndex;
    const replacedUrls = [];
    h.context.document.referrer = referrer;
    h.context.navigator.userAgent = ua;
    h.context.location.replace = nextUrl => {
      replacedUrls.push(nextUrl);
      stack[index] = { url: nextUrl, state: null };
      h.context.location.href = nextUrl;
    };
    h.context.history = {
      get length() { return stack.length; },
      get state() { return stack[index]?.state ?? null; },
      replaceState(state, _title, nextUrl) {
        stack[index] = { url: nextUrl || stack[index].url, state };
      },
      pushState(state, _title, nextUrl) {
        stack.splice(index + 1, stack.length - index - 1, { url: nextUrl || stack[index].url, state });
        index = stack.length - 1;
      },
      back() {
        if (index <= 0) return;
        index -= 1;
        const target = stack[index];
        h.context.location.href = target.url;
        h.fire('popstate', { state: target.state });
      },
    };
    return { stack, getIndex: () => index, replacedUrls };
  };

  // 1. Even when referrer is stripped, detail never injects synthetic history trap entries and history.back() returns to caller cleanly
  const hNoRef = harness({ url: 'https://shop.test/detail?item=p1_EXT1' });
  const bNoRef = createStatefulBrowser(
    hNoRef,
    [{ url: 'https://shop.test/?keyword=paper', state: { tab: 'home' } }, { url: 'https://shop.test/detail?item=p1_EXT1', state: null }],
    1,
    { ua: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)', referrer: '' },
  );
  hNoRef.load('detail');
  const initNoRef = hNoRef.mounted[0]();
  await hNoRef.finish(0, { status: 'success', data: { item_code: 'p1_EXT1', platform: 'pdd', name: 'Item' } });
  await initNoRef;
  assert.equal(bNoRef.stack.length, 2, 'no synthetic trap entry pushed');
  hNoRef.page.goBack();
  assert.equal(bNoRef.replacedUrls.length, 0);
  assert.equal(bNoRef.getIndex(), 0);
  assert.equal(hNoRef.context.location.href, 'https://shop.test/?keyword=paper');
  hNoRef.page.dispose();

  // 2. Single-entry landing (history.length === 1) still routes goBack cleanly to homepage
  const hSingle = harness({ url: 'https://shop.test/detail?item=p1_EXT2' });
  createStatefulBrowser(
    hSingle,
    [{ url: 'https://shop.test/detail?item=p1_EXT2', state: null }],
    0,
    { ua: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)', referrer: '' },
  );
  hSingle.load('detail');
  const initSingle = hSingle.mounted[0]();
  await hSingle.finish(0, { status: 'success', data: { item_code: 'p1_EXT2', platform: 'jd' } });
  await initSingle;
  hSingle.page.goBack();
  assert.equal(hSingle.context.location.href, '/?platform=jd');
  hSingle.page.dispose();
});

test('promoter_mode opt-in gates card commissions, channel authorization prompts, and preserves always-visible deal submit rewards', async () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const submitHtml = fs.readFileSync(path.join(root, 'static', 'submit_deal.html'), 'utf8');

  // 1. 缩略图佣金、收益统计、推广订单、渠道备案卡片均仅在主动开启推手模式后渲染
  assert.ok(indexHtml.includes('class="promoter-mode-card" :class="{ \'is-active\': isPromoterMode }" v-if="isLoggedIn && hasPhone"'));
  assert.ok(indexHtml.includes('<template v-if="isLoggedIn && isPromoterMode">'));
  assert.equal((indexHtml.match(/v-if="isLoggedIn && isPromoterMode && Number\(item\.commission_amount\) > 0" class="card-commission-pill"/g) || []).length, 2);
  assert.ok(detailHtml.includes('class="commission-pill-detail" v-if="isLoggedIn && isPromoterMode && Number(goods.commission_amount) > 0"'));

  // 2. 爆料佣金奖励入口始终对所有人展示（不要求开启推手模式）
  assert.ok(detailHtml.includes('<div class="detail-submit-row" v-if="!dealTip && canOperateDetail" @click="goToSubmitDeal">'));
  assert.ok(detailHtml.includes('<div class="detail-submit-row" v-if="canOperateDetail" @click="goToSubmitDeal">'));
  assert.ok(submitHtml.includes('submit-commission-pill'));
  assert.ok(submitHtml.includes('爆料采纳赚高额佣金'));

  // 3. 默认买家模式登录后：详情页不发送个人 uid、不弹出备案弹窗；开启推手模式后才切换为个人归因
  const hDet = harness({ url: 'https://shop.test/detail?item=p1_TB_BUYER', saved: { easy_shop_token: 'tok-buyer' } });
  hDet.load('detail');
  const initDet = hDet.mounted[0]();
  await hDet.finish(0, { status: 'success', user: { ...user('u_buyer', 'tok-buyer'), promoter_mode: false } });
  await hDet.finish(1, { status: 'success', data: { item_code: 'p1_TB_BUYER', platform: 'taobao', platform_name: '淘宝', name: '买家测试商品', price: 19.9 } });
  await initDet;
  assert.equal(hDet.page.isPromoterMode.value, false);
  assert.equal(hDet.session.promoterMode(), false);
  const buyP = hDet.page.handleJumpToBuy();
  await flush();
  const convReq = hDet.requests[2];
  assert.equal(convReq.url, '/api/promote/convert');
  assert.equal(convReq.options.headers.Authorization, 'Bearer tok-buyer');
  assert.equal(JSON.parse(convReq.options.body).uid, null, 'buyer mode never passes personal promo uid');
  await hDet.finish(2, { status: 'success', final_link: 'https://buy.test/public-tb', command_text: 'public-cmd', need_auth: false });
  await buyP;
  assert.equal(hDet.page.authModal.value.visible, false);

  // 4. 我的页面：未开启推手模式登录不主动拉取推广订单，万能查券不传个人 uid；开启推手模式后同步后端状态与会话缓存
  const hAcc = harness();
  const acc = hAcc.makeAccount();
  acc.formPhone.value = '13800138000';
  acc.formPassword.value = 'secret123';
  const loginP = acc.handleRegisterOrLogin();
  await hAcc.finish(0, { status: 'success', user: { ...user('u_buyer', 'tok-buyer'), promoter_mode: false } });
  await loginP;
  assert.equal(acc.isPromoterMode.value, false);
  assert.equal(hAcc.requests.length, 1, 'buyer login skips auto promoter order sync');

  acc.universalInput.value = 'https://m.tb.cn/h.buyer1';
  const uniBuyerP = acc.handleUniversalConvert();
  assert.equal(JSON.parse(hAcc.requests[1].options.body).uid, null);
  await hAcc.finish(1, { status: 'success', final_link: 'https://s.click.taobao.com/public', command_text: 'pub' });
  await uniBuyerP;

  const toggleOnP = acc.togglePromoterMode();
  assert.equal(hAcc.requests[2].url, '/api/user/promoter_mode');
  assert.equal(JSON.parse(hAcc.requests[2].options.body).enabled, true);
  await hAcc.finish(2, { status: 'success', promoter_mode: true });
  assert.equal(acc.isPromoterMode.value, true);
  assert.equal(hAcc.session.promoterMode(), true);
  assert.equal(hAcc.requests.length, 4, 'enabling promoter mode starts order sync');
  await hAcc.finish(3, { status: 'success', data: { order_list: [] } });
  await toggleOnP;

  acc.universalInput.value = 'https://m.tb.cn/h.promoter1';
  const uniPromoterP = acc.handleUniversalConvert();
  assert.equal(JSON.parse(hAcc.requests[4].options.body).uid, 'u_buyer');
  await hAcc.finish(4, { status: 'success', final_link: 'https://s.click.taobao.com/personal', need_auth: true, auth_platform: 'taobao', auth_msg: '请先备案' });
  await uniPromoterP;

  // 若用户在账号页切回买家模式，详情页 pageshow/focus 同步立即切回 false
  const toggleOffP = acc.togglePromoterMode();
  await hAcc.finish(5, { status: 'success', promoter_mode: false });
  await toggleOffP;
  assert.equal(acc.isPromoterMode.value, false);
  assert.equal(hAcc.session.promoterMode(), false);

  // 同会话切到推手模式后，详情页响应 session 缓存更新
  hDet.session.setPromoterMode(true);
  hDet.fire('pageshow', {});
  assert.equal(hDet.page.isPromoterMode.value, true);
  hDet.page.dispose();
});

test('non-promoter buyer UX lowers cognitive burden, fixes 375px layout overflow guards, and removes suspicious jargon', () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const submitHtml = fs.readFileSync(path.join(root, 'static', 'submit_deal.html'), 'utf8');
  const styleCss = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  const detailCss = fs.readFileSync(path.join(root, 'static', 'css', 'detail.css'), 'utf8');

  // 1. 买家界面清除“实名/话术/转专属口令/推广短链/立即开通”等制造风险焦虑的措辞
  assert.equal(submitHtml.includes('已实名锁定主商品'), false);
  assert.ok(submitHtml.includes('已锁定当前商品'));
  assert.equal(detailHtml.includes('复制话术'), false);
  assert.ok(detailHtml.includes('复制原文'));
  assert.equal(indexHtml.includes('转专属口令'), false);
  assert.equal(indexHtml.includes('推广短链'), false);
  assert.equal(indexHtml.includes('立即开通并登录'), false);
  assert.ok(indexHtml.includes('立即注册并登录'));

  // 2. 非推手买家不看到 UID / 邀请码徽章及“公共领券通道”割裂提示，且注册邀请码仅在有需要时展示
  assert.ok(indexHtml.includes('<div class="badges-wrap" v-if="isPromoterMode">'));
  assert.ok(indexHtml.includes('<span v-else class="universal-attr-tag public">✓ 直连官方平台</span>'));
  assert.ok(indexHtml.includes('v-if="isRegisterMode && (formInviteCode || showInviteField)"'));

  // 3. 详情页明确解释直接领券价与攻略实付价的差额，弹窗同步提醒且保留“不加价”声明与爆料佣金激励
  assert.ok(detailHtml.includes('deal-price-explain'));
  assert.ok(detailHtml.includes('平台推广分成，不加价'));

  // 4. 375px 移动端防重叠与防裁切布局守卫
  assert.match(styleCss, /\.goods-footer\s*\{[^}]*flex-wrap:\s*wrap;/);
  assert.match(styleCss, /\.goods-price-box\s*\{[^}]*min-width:\s*max-content;/);
  assert.match(styleCss, /\.detail-nav-actions\s*\{[^}]*min-width:\s*0;/);
  assert.match(detailCss, /\.deal-tip-badge\s*\{[^}]*white-space:\s*nowrap;/);

  // 5. 使用说明弹窗标题与底部声明按推手模式分流，非推手买手零风险表述一致
  const modalTernary = "isPromoterMode ? '佣金结算与常见问题' : '使用说明与奖励规则'";
  assert.ok(indexHtml.includes(modalTernary) && detailHtml.includes(modalTernary));
  assert.ok(indexHtml.includes('平台不加价也不扣费') && detailHtml.includes('平台不加价也不扣费'));
  assert.ok(submitHtml.includes('<span>使用说明与奖励规则</span>'));
});

test('detail minimal novice-clarity HTML/CSS contracts preserve all deal-submit UX and remove confusing jargon', async () => {
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const detailCss = fs.readFileSync(path.join(root, 'static', 'css', 'detail.css'), 'utf8');
  const detailJs = fs.readFileSync(path.join(scripts, 'detail.js'), 'utf8');

  assert.ok(detailHtml.includes('<span>我的</span>') && !detailHtml.includes('<span>账户</span>'));
  assert.ok(!detailHtml.includes('👛'));
  assert.equal(detailHtml.includes('btn-copy-command'), false);
  assert.equal(detailHtml.includes('deal-tip-submit-link'), false);
  assert.ok(detailHtml.includes('✍️ 我要爆料 ›'));
  assert.equal(detailHtml.includes('想买到攻略里的'), false);
  assert.ok(detailHtml.includes('<span>去{{ platformName }}领券买</span>'));
  assert.ok(detailHtml.includes('>复制去领</button>') && detailHtml.includes('去领券 ›'));
  assert.equal(detailHtml.includes('不用手动粘贴搜索'), false, 'removes misleading iOS anti-fallback copy');
  assert.ok(detailHtml.includes('顶部搜索框搜一下'), 'provides explicit search-box fallback guidance');
  assert.equal(detailHtml.includes('写入剪贴板'), false);
  assert.equal(detailHtml.includes('浏览器拦截'), false);
  assert.equal(detailHtml.includes('淘宝网页'), false);
  assert.match(detailCss, /\.deal-aux-title\s*\{[^}]*-webkit-line-clamp:\s*2;/);
  assert.equal(/\.deal-step-item\s*\{[^}]*word-break:\s*all\s*;/.test(detailCss), false);
  assert.ok(detailJs.includes('正在打开${platformName.value}...'));
  assert.ok(detailJs.includes('已复制，打开${platformName.value} App 即可购买'));
  assert.equal(detailJs.includes('领券口令与链接'), false);

  // Single-button buy flow: auto-opens copy modal after 1800ms if jump did not hide page
  const hStay = harness({ url: 'https://shop.test/detail?item=p1_STAY' });
  hStay.load('detail');
  const initStay = hStay.mounted[0]();
  await hStay.finish(0, { status: 'success', data: { item_code: 'p1_STAY', platform: 'taobao', platform_name: '淘宝', name: 'Test', price: 19.9 } });
  await initStay;
  const buyStay = hStay.page.handleJumpToBuy();
  await flush();
  await hStay.finish(1, { status: 'success', final_link: 'https://buy.test/tb', promotion_token: '￥STAY￥', command_text: '￥STAY￥' });
  await buyStay;
  assert.equal(hStay.page.commandModal.value.visible, false);
  const fallbackModalTimer = [...hStay.timers.values()].find(t => t.delay === 1800);
  assert.ok(fallbackModalTimer, 'schedules 1800ms fallback copy modal on jump');
  fallbackModalTimer.callback();
  assert.equal(hStay.page.commandModal.value.visible, true);
  assert.equal(hStay.page.commandModal.value.wechatGuide, false);
  assert.equal(hStay.page.commandModal.value.text, '￥STAY￥');
  assert.equal(hStay.copied.at(-1), '￥STAY￥');
  hStay.page.dispose();

  // If App wakes and hides page before 1800ms, cancel fallback copy modal
  const hLeft = harness({ url: 'https://shop.test/detail?item=p1_LEFT' });
  hLeft.load('detail');
  const initLeft = hLeft.mounted[0]();
  await hLeft.finish(0, { status: 'success', data: { item_code: 'p1_LEFT', platform: 'taobao', platform_name: '淘宝', name: 'Test', price: 19.9 } });
  await initLeft;
  const buyLeft = hLeft.page.handleJumpToBuy();
  await flush();
  await hLeft.finish(1, { status: 'success', final_link: 'https://buy.test/tb', promotion_token: '￥LEFT￥', command_text: '￥LEFT￥' });
  await buyLeft;
  hLeft.context.document.hidden = true;
  hLeft.fire('visibilitychange');
  assert.equal([...hLeft.timers.values()].some(t => t.delay === 1800), false, 'clears fallback modal timer once page hides');
  assert.equal(hLeft.page.commandModal.value.visible, false);
  hLeft.page.dispose();
});

test('group_help simplified buyer UX focuses detail on copying token and opening Pinduoduo without clutter', async () => {
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const groupHelpCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. 移除冗余信息卡片、技术提示、标签堆砌与吓人规则脚注，仅保留核心商品信息、口令复制/参团按钮及轻量反馈
  for (const removed of [
    'gh-full-desc-card',
    'gh-detail-keywords',
    'gh-ellipsis-tip',
    'gh-detail-entry-tag',
    'gh-onboard-card',
    'gh-text-card-thumb',
    '完整拼单分享文案',
    '拼多多官方复制口令时已截断长标题',
    '下架权限',
    '网页打开',
    '唤醒拼多多 App',
  ]) {
    assert.equal(groupHelpHtml.includes(removed), false, `group_help.html removes clutter: ${removed}`);
  }
  for (const deadCss of ['.gh-full-desc-card', '.gh-detail-keywords', '.gh-ellipsis-tip', '.gh-onboard-card', '.gh-text-card-thumb', '.gh-credit-footnote']) {
    assert.equal(groupHelpCss.includes(deadCss), false, `group_help.css removes unused style: ${deadCss}`);
  }

  assert.equal(groupHelpHtml.includes('gh-onboard-strip'), false, 'removes faint onboard strip');
  assert.equal(groupHelpCss.includes('.gh-onboard-strip'), false, 'removes faint onboard strip style');
  assert.equal(groupHelpHtml.includes('<span>传海报</span>'), false, 'removes cryptic standalone poster label');
  assert.equal(groupHelpHtml.includes('<span>发口令</span>'), false, 'removes cryptic standalone token label');
  assert.equal(groupHelpCss.includes('.gh-upload-outline-btn'), false, 'removes unused outline header button style');
  assert.equal(groupHelpCss.includes('.gh-help-icon-btn'), false, 'removes cryptic ? icon button style');
  assert.ok(groupHelpHtml.includes('+ 发团凑人'));
  assert.ok(groupHelpHtml.includes('怎么用'));
  assert.ok(groupHelpHtml.includes('openPublishEntry'));
  assert.ok(groupHelpHtml.includes('publishChoiceVisible'));
  assert.ok(groupHelpHtml.includes('posterUploadEnabled'));
  assert.ok(groupHelpHtml.includes('贴口令 / 链接发团'));
  assert.ok(groupHelpHtml.includes('传分享海报图发团'));
  assert.ok(groupHelpHtml.includes('多人团怎么用？'));
  assert.ok(groupHelpHtml.includes('gh-search-first-banner'));
  assert.ok(groupHelpHtml.includes('帮拼存次'));
  assert.ok(groupHelpHtml.includes('你帮别人拼 1 单存 1 张卡，自己发团必有人帮你拼成'));
  assert.ok(groupHelpHtml.includes('怎么用'));
  assert.ok(groupHelpHtml.includes('openHelpGuide(null)'));
  assert.ok(groupHelpHtml.includes('gh-token-box'));
  assert.ok(groupHelpHtml.includes('复制口令，打开拼多多'));
  assert.ok(groupHelpHtml.includes('复制拼团口令'));
  assert.ok(groupHelpHtml.includes('复制链接喊人凑团'));
  assert.ok(groupHelpHtml.includes('查看口令'));
  assert.ok(groupHelpHtml.includes('搜商品找现成团'));
  assert.equal(groupHelpHtml.includes('实际还差2人?'), false);
  assert.equal(groupHelpHtml.includes('gh-text-search-foot'), false);
  assert.equal(groupHelpHtml.includes('goods.html'), false);
  assert.ok(groupHelpCss.includes('.gh-help-text-btn'));
  assert.ok(groupHelpCss.includes('.gh-publish-option'));
  assert.ok(groupHelpCss.includes('.gh-guide-steps'));
  assert.ok(groupHelpCss.includes('.gh-search-first-banner'));
  assert.ok(groupHelpCss.includes('.gh-submit-search-hint'));
  assert.ok(groupHelpCss.includes('.gh-submit-search-cta'));
  assert.ok(groupHelpCss.includes('.gh-owner-bar'));
  assert.equal(groupHelpCss.includes('.gh-calibrate-link'), false);
  assert.equal(groupHelpCss.includes('.gh-text-search-foot'), false);

  // 2. 运行态：微信内复制口令更新 copiedGroupId，切换或关闭详情自动复位
  const tokenItemA = {
    group_order_id: 'tok_SimpleA11',
    entry_type: 'token',
    goods_name: '维达超韧抽纸整箱24包',
    group_price: 26.9,
    remain_people: 1,
    total_people: 3,
    remaining_seconds: 18000,
    share_text: '26.9元拼团购买维达超韧抽纸整箱24包，仅剩1个名额 ⇥SimpleA11⇤',
    share_code: 'SimpleA11',
  };
  const tokenItemB = {
    group_order_id: 'tok_SimpleB22',
    entry_type: 'token',
    goods_name: '农夫山泉矿泉水24瓶',
    group_price: 19.9,
    remain_people: 1,
    total_people: 2,
    remaining_seconds: 18000,
    share_text: '19.9元拼团购买农夫山泉矿泉水24瓶 ⇥SimpleB22⇤',
    share_code: 'SimpleB22',
  };

  const hWx = harness({ url: 'https://shop.test/group_help' });
  hWx.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) MicroMessenger/8.0.50';
  hWx.load('group_help');
  hWx.mounted[0]();
  await flush();
  await hWx.finish(0, { status: 'success', data: { items: [tokenItemA, tokenItemB], total: 2, has_more: false } });

  hWx.page.openDetail(tokenItemA);
  assert.equal(hWx.page.copiedGroupId.value, '');
  assert.equal(hWx.page.showRawToken.value, false, 'raw token box collapsed by default');
  hWx.page.toggleRawToken();
  assert.equal(hWx.page.showRawToken.value, true);
  await hWx.page.copyGroupToken(tokenItemA);
  assert.equal(hWx.copied.at(-1), tokenItemA.share_text);
  assert.equal(hWx.page.copiedGroupId.value, 'tok_SimpleA11');
  assert.equal(hWx.requests.at(-1).url, '/api/group_help/click/tok_SimpleA11');

  hWx.page.openDetail(tokenItemB);
  assert.equal(hWx.page.copiedGroupId.value, '', 'switching detail resets copiedGroupId');
  assert.equal(hWx.page.showRawToken.value, false, 'switching detail resets showRawToken');
  // 复制失败时自动展开原始口令框，且诚实不伪造已复制状态/不误记点击
  hWx.context.navigator.clipboard = { writeText: async () => { throw new Error('denied'); } };
  hWx.context.document.execCommand = () => false;
  const copyOk = await hWx.page.copyGroupToken(tokenItemB);
  assert.equal(copyOk, false, 'copyGroupToken returns false on clipboard failure');
  assert.equal(hWx.page.showRawToken.value, true, 'reveals raw token box on copy failure');
  assert.equal(hWx.page.copiedGroupId.value, '', 'does not falsely mark copied on clipboard failure');
  assert.equal(hWx.page.hasClickedGroup('tok_SimpleB22'), false, 'does not record click on clipboard failure');
  hWx.page.closeDetail();
  assert.equal(hWx.page.copiedGroupId.value, '', 'closing detail resets copiedGroupId');
  assert.equal(hWx.page.showRawToken.value, false, 'closing detail resets showRawToken');

  // 3. 手机系统浏览器：openPddHomeApp 复制口令、记录返回恢复快照并在剪贴板完成后拉起拼多多 App
  const hMob = harness({ url: 'https://shop.test/group_help' });
  hMob.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) Version/17.0 Mobile/15E148 Safari/604.1';
  hMob.load('group_help');
  assert.equal(hMob.page.canWakeNativeApp.value, true);
  hMob.page.openDetail(tokenItemA);
  hMob.page.openPddHomeApp(tokenItemA);
  await flush();
  assert.equal(hMob.copied.at(-1), tokenItemA.share_text);
  assert.equal(hMob.page.copiedGroupId.value, 'tok_SimpleA11');
  assert.equal(hMob.context.location.href, 'pinduoduo://com.xunmeng.pinduoduo/index.html');
  assert.ok(hMob.context.sessionStorage.getItem('pdd_gh_return_group_v1'), 'remembers return group before waking Pinduoduo');

  // 4. 大厅高亮横幅点击 focusHallSearch 与发口令前「先去搜同款」均切回大厅并聚焦搜索框
  let focusedSearch = false;
  hWx.page.searchInputRef.value = { focus() { focusedSearch = true; } };
  hWx.page.filterMode.value = 'mine';
  const reqCountBeforeFocus = hWx.requests.length;
  hWx.page.focusHallSearch();
  assert.equal(hWx.page.filterMode.value, 'active');
  assert.equal(hWx.requests.length, reqCountBeforeFocus + 1);
  assert.ok(hWx.requests.at(-1).url.startsWith('/api/group_help/list'));
  const directFocusTimer = [...hWx.timers.values()].find(t => t.delay === 50);
  assert.ok(directFocusTimer, 'focusHallSearch schedules 50ms search input focus timer');
  directFocusTimer.callback();
  assert.equal(focusedSearch, true);

  focusedSearch = false;
  hWx.timers.clear();
  hWx.page.filterMode.value = 'mine';
  hWx.page.openPublishChoiceModal();
  assert.equal(hWx.page.publishChoiceVisible.value, true);
  const reqCountBeforeSearchJump = hWx.requests.length;
  hWx.page.goSearchFromPublishChoice();
  assert.equal(hWx.page.publishChoiceVisible.value, false);
  assert.equal(hWx.page.filterMode.value, 'active');
  assert.equal(hWx.requests.length, reqCountBeforeSearchJump + 1);
  assert.ok(hWx.requests.at(-1).url.startsWith('/api/group_help/list'));
  const focusTimer = [...hWx.timers.values()].find(t => t.delay === 50);
  assert.ok(focusTimer, 'schedules 50ms search input focus timer');
  focusTimer.callback();
  assert.equal(focusedSearch, true);

  // 5. 海报发团开关默认隐藏：点「+ 发团凑人」(openPublishEntry) 直达口令框；翻开开关即可一键恢复选择抽屉
  const hPub = harness({ url: 'https://shop.test/group_help', saved: { pdd_gh_onboarding_v1: '20261209-v4' } });
  hPub.load('group_help');
  hPub.mounted[0]();
  await flush();
  await hPub.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  assert.equal(hPub.page.posterUploadEnabled.value, false);
  hPub.page.openPublishEntry();
  assert.equal(hPub.page.publishChoiceVisible.value, false);
  assert.equal(hPub.page.textSubmitModal.value.visible, true);
  hPub.page.closeTextSubmitModal();

  hPub.page.posterUploadEnabled.value = true;
  hPub.page.openPublishEntry();
  assert.equal(hPub.page.publishChoiceVisible.value, true);
  hPub.page.closePublishChoiceModal();

  let pickedFileClicks = 0;
  hPub.page.fileInputRef.value = { value: 'dummy', click: () => { pickedFileClicks += 1; } };
  hPub.page.openPublishChoiceModal();
  assert.equal(hPub.page.publishChoiceVisible.value, true);
  hPub.fire('keydown', { key: 'Escape' });
  assert.equal(hPub.page.publishChoiceVisible.value, false);

  hPub.page.openPublishChoiceModal();
  hPub.page.choosePublishByText();
  assert.equal(hPub.page.publishChoiceVisible.value, false);
  assert.equal(hPub.page.textSubmitModal.value.visible, true);
  hPub.page.closeTextSubmitModal();

  hPub.page.openPublishChoiceModal();
  hPub.page.choosePublishByPoster();
  assert.equal(hPub.page.publishChoiceVisible.value, false);
  assert.equal(pickedFileClicks, 1);

  hPub.page.openPublishChoiceModal();
  hPub.page.openPosterGuideFromPublish();
  assert.equal(hPub.page.publishChoiceVisible.value, false);
  assert.equal(hPub.page.helpModal.value.visible, true);
  hPub.page.closeHelpGuide();

  let pubFocusedSearch = false;
  hPub.page.searchInputRef.value = { focus() { pubFocusedSearch = true; } };
  hPub.timers.clear();
  hPub.page.filterMode.value = 'mine';
  hPub.page.openPublishChoiceModal();
  hPub.page.goSearchFromPublishChoice();
  assert.equal(hPub.page.publishChoiceVisible.value, false);
  assert.equal(hPub.page.filterMode.value, 'active');
  const pubFocusTimer = [...hPub.timers.values()].find(t => t.delay === 50);
  assert.ok(pubFocusTimer, 'goSearchFromPublishChoice schedules 50ms search input focus timer');
  pubFocusTimer.callback();
  assert.equal(pubFocusedSearch, true);
});

test('group_help progressive novice guidance stays clean by default and expands detailed examples on errors', async () => {
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const groupHelpCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. HTML / CSS contracts
  assert.ok(groupHelpHtml.includes('不会复制？看示例'));
  assert.ok(groupHelpHtml.includes('gh-text-guide-panel'));
  assert.ok(groupHelpHtml.includes('gh-inline-warn-box'));
  assert.ok(groupHelpHtml.includes('switchTextModalToPoster'));
  assert.ok(groupHelpHtml.includes('switchHelpModalToText'));
  assert.ok(groupHelpHtml.includes('openTextGuideFromPublish'));
  assert.ok(groupHelpCss.includes('max-height: 88vh'));
  assert.ok(groupHelpCss.includes('.gh-text-guide-panel'));
  assert.equal(groupHelpCss.includes('@media (min-width:'), false);

  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  // 2. 默认打开贴口令弹窗：收起大段教学，零打扰熟手
  h.page.openTextSubmitModal();
  assert.equal(h.page.textSubmitModal.value.visible, true);
  assert.equal(h.page.textSubmitModal.value.showGuide, false);
  assert.equal(h.page.textSubmitModal.value.errorCode, '');
  assert.equal(h.page.textSubmitModal.value.warningMsg, '');

  // 3. 粘贴拼多多普通商品链接时，实时轻量提示但不强弹大图例；换贴合法口令后自动消除警告
  h.page.textSubmitModal.value.share_text = 'https://mobile.yangkeduo.com/goods.html?goods_id=123456';
  h.page.onTextShareInput();
  assert.ok(h.page.textSubmitModal.value.warningMsg.includes('普通商品链接'));
  assert.equal(h.page.textSubmitModal.value.showGuide, false);

  h.page.textSubmitModal.value.share_text = 'H:/⇥GoodTok888⇤ 复制并打开拼多多APP，19.9元拼团购买旺仔牛奶18盒，仅剩1个名额';
  h.page.onTextShareInput();
  assert.equal(h.page.textSubmitModal.value.warningMsg, '');
  assert.equal(h.page.textSubmitModal.value.goods_name, '旺仔牛奶18盒');
  assert.equal(h.page.textSubmitModal.value.group_price, '19.9');

  // 4. 仅字段校验缺漏（口令为空除外）不强弹复制教学面板
  h.page.textSubmitModal.value.group_price = '';
  await h.page.submitTextGroupForm();
  assert.equal(h.page.textSubmitModal.value.errorCode, 'invalid_field');
  assert.equal(h.page.textSubmitModal.value.showGuide, false);

  // 5. 空口令直接提交 -> 自动展开引导
  h.page.openTextSubmitModal();
  await h.page.submitTextGroupForm();
  assert.equal(h.page.textSubmitModal.value.errorCode, 'client_missing_share');
  assert.equal(h.page.textSubmitModal.value.showGuide, true);
  assert.ok(h.page.textGuideTitle.value.includes('缺少'));

  // 6. 后端返回 product_link_not_group / unresolved_group_link 400 -> 自动展开防错引导面板及针对性标题
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'https://mobile.yangkeduo.com/goods.html?goods_id=999';
  h.page.textSubmitModal.value.goods_name = '旺仔牛奶';
  h.page.textSubmitModal.value.group_price = '29.0';
  h.page.textSubmitModal.value.remain_people = 1;
  const reqIdx = h.requests.length;
  const submitP = h.page.submitTextGroupForm();
  await flush();
  await h.finish(
    reqIdx,
    {
      status: 'error',
      error_code: 'product_link_not_group',
      error_msg: '您粘贴的是拼多多普通商品链接（还没开团，别人点了拼不了）',
    },
    { status: 400 },
  );
  await submitP;
  assert.equal(h.page.textSubmitModal.value.errorCode, 'product_link_not_group');
  assert.equal(h.page.textSubmitModal.value.showGuide, true);
  assert.ok(h.page.textGuideTitle.value.includes('普通商品链接'));

  // 7. 一键补救路径：口令失败改传海报、发团抽屉直达示例、海报引导改贴口令
  let picked = 0;
  h.page.fileInputRef.value = { value: 'x', click: () => { picked += 1; } };
  h.page.switchTextModalToPoster();
  assert.equal(h.page.textSubmitModal.value.visible, false);
  assert.equal(picked, 1);

  h.page.openPublishChoiceModal();
  h.page.openTextGuideFromPublish();
  assert.equal(h.page.publishChoiceVisible.value, false);
  assert.equal(h.page.textSubmitModal.value.visible, true);
  assert.equal(h.page.textSubmitModal.value.showGuide, true);
  h.page.closeTextSubmitModal();

  h.page.openHelpGuide({ parse_error: '未在图片中识别到二维码' });
  assert.equal(h.page.helpModal.value.visible, true);
  h.page.switchHelpModalToText();
  assert.equal(h.page.helpModal.value.visible, false);
  assert.equal(h.page.textSubmitModal.value.visible, true);
  assert.equal(h.page.textSubmitModal.value.showGuide, false);
  h.page.closeTextSubmitModal();

  // 8. 海报上传同步返回 400（例如非海报图）-> 自动弹出图文海报引导并附带具体失败原因
  const origFileReader = h.context.FileReader;
  const origImage = h.context.Image;
  h.context.FileReader = class {
    readAsDataURL() {
      Promise.resolve().then(() => {
        this.result = 'data:image/jpeg;base64,ZmFrZQ==';
        if (this.onload) this.onload();
      });
    }
  };
  h.context.Image = class {
    set src(_v) {
      this.naturalWidth = 100;
      this.naturalHeight = 100;
      Promise.resolve().then(() => { if (this.onload) this.onload(); });
    }
  };
  const uploadReqIdx = h.requests.length;
  await h.page.onFileSelected({ target: { files: [{ size: 1200 }] } });
  await flush();
  await h.finish(
    uploadReqIdx,
    { status: 'error', error_code: 'qr_not_found', error_msg: '未在图片中识别到二维码' },
    { status: 400 },
  );
  await flush();
  assert.equal(h.page.helpModal.value.visible, true);
  assert.equal(h.page.helpModal.value.failedItem.parse_error, '未在图片中识别到二维码');
  h.context.FileReader = origFileReader;
  h.context.Image = origImage;
});

test('group_help renders subtle local user badge only for real platform uploads without insider jargon', async () => {
  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('group_help');
  const boot = h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', items: [] });
  await boot;

  assert.equal(h.page.isLocalUserGroup({ is_local_user: true, source: 'acdog' }), true);
  assert.equal(h.page.isLocalUserGroup({ is_local_user: false, source: 'user_upload' }), false);
  assert.equal(h.page.isLocalUserGroup({ source: 'user_upload' }), true);
  assert.equal(h.page.isLocalUserGroup({ source: 'user_text' }), true);
  assert.equal(h.page.isLocalUserGroup({ source: 'acdog' }), false);
  assert.equal(h.page.isLocalUserGroup({ source: 'miaozhuli' }), false);
  assert.equal(h.page.isLocalUserGroup({}), false);
  assert.equal(h.page.isLocalUserGroup(null), false);

  const root = path.join(__dirname, '..');
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  assert.equal((html.match(/gh-mark-dot/g) || []).length, 0, 'mystery orange dot removed from templates');
  assert.ok(!html.includes('本站团友') && !html.includes('采集') && !html.includes('真人') && !html.includes('外部源') && !html.includes('本地源'));
  assert.ok(css.includes('.gh-status-left') && !css.includes('.gh-local-user-badge'));
});

test('group_help triggers sincere ecosystem share modal only on subsequent successful publish >= 1 hour after first publish', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. HTML / CSS 结构与敏感词红线
  assert.ok(html.includes('ecoShareModal.visible'));
  assert.ok(html.includes('好价商品') && html.includes('老朋友，能顺手帮个小忙吗'));
  assert.ok(html.includes('微信搜公众号「好价商品」'));
  assert.ok(html.includes('copyEcoShareInvite') && html.includes('viewGroupFromEcoShareModal'));
  assert.ok(html.includes('isWeChatEnv'));
  assert.ok(css.includes('.gh-eco-dialog') && css.includes('.gh-eco-letter') && css.includes('.gh-eco-share-btn.is-copied'));
  assert.equal(css.includes('@media (min-width:'), false);
  const forbidden = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现|采集|本地源|本站团友|真人|下架权限/;
  assert.equal(forbidden.test(html), false);
  assert.equal(forbidden.test(js), false);

  const installClock = (h, initialNowSec) => {
    let nowMs = initialNowSec * 1000;
    const RealDate = Date;
    class FakeDate extends RealDate {
      constructor(...args) {
        super(...(args.length ? args : [nowMs]));
      }
      static now() { return nowMs; }
    }
    h.context.Date = FakeDate;
    return { advanceSec: sec => { nowMs += sec * 1000; } };
  };

  // 2. 口令发团全生命周期：首次不弹 -> 30分钟后不弹且保留首次时间戳 -> >=1小时后弹出 -> 复制文案/查看详情 -> 后续不重复打扰
  const t0 = 1770000000;
  const h = harness({ url: 'https://shop.test/group_help' });
  h.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) MicroMessenger/8.0.50';
  h.context.history.back = () => h.fire('popstate', {});
  const clock = installClock(h, t0);
  h.load('group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });
  assert.equal(h.page.isWeChatEnv.value, true);

  const submitText = async (gid, name, price) => {
    h.page.openTextSubmitModal();
    h.page.textSubmitModal.value.share_text = `H:/⇥${gid.replace('tok_', '')}⇤ ${price}元拼团购买${name}`;
    h.page.textSubmitModal.value.goods_name = name;
    h.page.textSubmitModal.value.group_price = String(price);
    h.page.textSubmitModal.value.remain_people = 1;
    const reqIdx = h.requests.length;
    const p = h.page.submitTextGroupForm();
    await flush();
    await h.finish(reqIdx, {
      status: 'success',
      is_new: true,
      owner_token: `own_${gid}`,
      data: {
        group_order_id: gid,
        entry_type: 'token',
        parse_status: 'parsed',
        group_status: 'active',
        goods_name: name,
        group_price: price,
        remain_people: 1,
        remaining_seconds: 86400,
        created_at: Math.floor(h.context.Date.now() / 1000),
      },
    });
    await p;
    const lastUrl = h.requests.at(-1)?.url || '';
    if (lastUrl.startsWith('/api/group_help/list')) {
      await h.finish(h.requests.length - 1, { status: 'success', data: { items: [], total: 0, has_more: false } });
    }
  };

  // 第 1 次发团 (t = t0)
  await submitText('tok_EcoFirst01', '维达抽纸24包', 19.9);
  assert.equal(h.page.ecoShareModal.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_EcoFirst01');
  h.page.closeDetail();
  assert.deepEqual(JSON.parse(h.context.localStorage.getItem('pdd_gh_eco_share_v1')), {
    firstAt: t0,
    firstGid: 'tok_EcoFirst01',
    shown: false,
  });

  // 第 2 次发团 (t = t0 + 30分钟)：不满 1 小时，不弹窗且保留首次时间 t0
  clock.advanceSec(1800);
  await submitText('tok_EcoShort02', '清风抽纸30包', 25.9);
  assert.equal(h.page.ecoShareModal.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_EcoShort02');
  h.page.closeDetail();
  assert.deepEqual(JSON.parse(h.context.localStorage.getItem('pdd_gh_eco_share_v1')), {
    firstAt: t0,
    firstGid: 'tok_EcoFirst01',
    shown: false,
  });

  // 第 3 次发团 (t = t0 + 65分钟)：满足 >= 1 小时，成功上架后弹出真诚分享弹窗（不提前打开详情叠加）
  clock.advanceSec(2100);
  await submitText('tok_EcoAppeal03', '蒙牛纯牛奶16盒', 32.9);
  assert.equal(h.page.ecoShareModal.value.visible, true);
  assert.equal(h.page.ecoShareModal.value.publishedGroup.group_order_id, 'tok_EcoAppeal03');
  assert.equal(h.page.selectedGroup.value, null);
  assert.equal(JSON.parse(h.context.localStorage.getItem('pdd_gh_eco_share_v1')).shown, true);

  // 点击分享按钮 -> 复制自然分享文本、切换已复制态
  h.session.saveUser({ uid: 'u1', phone: '13800001111', auth_token: 'tok-u1', invite_code: 'INV99' });
  await h.page.copyEcoShareInvite();
  assert.equal(h.page.ecoShareModal.value.copied, true);
  assert.ok(h.copied.at(-1).includes('https://shop.test/group_help?invite_code=INV99'));
  assert.ok(h.copied.at(-1).includes('公众号「好价商品」'));
  assert.ok(h.page.toastMsg.value.includes('感谢'));

  // 点击「查看我刚发的团」-> 关闭生态引导窗并展示详情
  h.page.viewGroupFromEcoShareModal();
  assert.equal(h.page.ecoShareModal.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_EcoAppeal03');
  h.page.closeDetail();

  // 第 4 次发团 (t = t0 + 120分钟)：已引导过不再重复弹出
  clock.advanceSec(3300);
  await submitText('tok_EcoFourth04', '蓝月亮洗衣液', 39.9);
  assert.equal(h.page.ecoShareModal.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_EcoFourth04');

  // popstate 可关闭手动打开的 ecoShareModal（新手强制引导已确认后）
  h.page.completeOnboardingGuide();
  h.page.openEcoShareModal({ group_order_id: 'tok_EcoFourth04', goods_name: '蓝月亮洗衣液' });
  assert.equal(h.page.ecoShareModal.value.visible, true);
  h.fire('popstate', {});
  assert.equal(h.page.ecoShareModal.value.visible, false);

  // 3. 海报识图轮询 (refreshMyGroups) + 老用户历史回溯（删记录仍保留）
  const hLegacy = harness({
    url: 'https://shop.test/group_help',
    saved: {
      pdd_gh_onboarding_v1: '20261209-v4',
      pdd_gh_my_groups_v1: JSON.stringify([
        {
          group_order_id: '3495229659187000111',
          parse_status: 'parsed',
          group_status: 'expired',
          goods_name: '历史老用户第一团',
          created_at: t0 - 7200,
          expires_at: t0 - 100,
          remaining_seconds: 0,
        },
        {
          local_id: 'loc_pending_poster',
          group_order_id: '3495229659187000222',
          parse_status: 'pending',
          group_status: 'active',
          goods_name: '正在识别商品名称...',
          created_at: t0,
        },
      ]),
    },
  });
  hLegacy.context.navigator.userAgent = 'Mozilla/5.0 (Linux; Android 14) Chrome/120.0.0.0 Mobile Safari/537.36';
  installClock(hLegacy, t0);
  hLegacy.load('group_help');
  assert.equal(hLegacy.page.isWeChatEnv.value, false);
  hLegacy.mounted[0]();
  await flush();
  await hLegacy.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  hLegacy.page.removeMyGroup(hLegacy.page.myGroups.value[0]);
  assert.deepEqual(JSON.parse(hLegacy.context.localStorage.getItem('pdd_gh_eco_share_v1')), {
    firstAt: t0 - 7200,
    firstGid: '3495229659187000111',
    shown: false,
  });

  const d1 = hLegacy.requests.findIndex(r => r.url === '/api/group_help/detail/3495229659187000111');
  const d2 = hLegacy.requests.findIndex(r => r.url === '/api/group_help/detail/3495229659187000222');
  if (d1 >= 0) {
    await hLegacy.finish(d1, { status: 'success', data: { group_order_id: '3495229659187000111', parse_status: 'parsed', group_status: 'expired', remaining_seconds: 0 } });
  }
  await hLegacy.finish(d2, {
    status: 'success',
    data: {
      group_order_id: '3495229659187000222',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '海报识图新商品',
      group_price: 29.9,
      remain_people: 1,
      remaining_seconds: 72000,
      created_at: t0,
    },
  });
  assert.equal(hLegacy.page.ecoShareModal.value.visible, true);
  assert.equal(hLegacy.page.uploadResultModal.value.visible, false);

  // 4. 同款待确认 (pending_confirm) 提交时不弹，点「仍发我的团」确认上架后弹出
  const hMatch = harness({
    url: 'https://shop.test/group_help',
    saved: {
      pdd_gh_eco_share_v1: JSON.stringify({ firstAt: t0 - 4000, firstGid: 'tok_OldFirst1', shown: false }),
    },
  });
  installClock(hMatch, t0);
  hMatch.load('group_help');
  hMatch.mounted[0]();
  await flush();
  await hMatch.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  hMatch.page.openTextSubmitModal();
  hMatch.page.textSubmitModal.value.share_text = 'H:/⇥MatchOwn99⇤ 19.9元拼团购买维达抽纸';
  hMatch.page.textSubmitModal.value.goods_name = '维达抽纸';
  hMatch.page.textSubmitModal.value.group_price = '19.9';
  hMatch.page.textSubmitModal.value.remain_people = 1;
  const matchIdx = hMatch.requests.length;
  const matchP = hMatch.page.submitTextGroupForm();
  await flush();
  await hMatch.finish(matchIdx, {
    status: 'success',
    owner_token: 'own_match_99',
    data: {
      group_order_id: 'tok_MatchOwn99',
      parse_status: 'parsed',
      group_status: 'pending_confirm',
      goods_name: '维达抽纸',
      group_price: 19.9,
      remain_people: 1,
      remaining_seconds: 86400,
      matched_group: { group_order_id: 'tok_Other1', goods_name: '维达抽纸', group_price: 19.9, remain_people: 1, remaining_seconds: 80000 },
    },
  });
  await matchP;
  assert.equal(hMatch.page.uploadResultModal.value.visible, true);
  assert.equal(hMatch.page.uploadResultModal.value.mode, 'matched');
  assert.equal(hMatch.page.ecoShareModal.value.visible, false);

  const confIdx = hMatch.requests.length;
  const confP = hMatch.page.choosePublishOwnGroup();
  await flush();
  await hMatch.finish(confIdx, {
    status: 'success',
    data: {
      group_order_id: 'tok_MatchOwn99',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '维达抽纸',
      group_price: 19.9,
      remain_people: 1,
      remaining_seconds: 86400,
      created_at: t0,
    },
  });
  await confP;
  assert.equal(hMatch.page.uploadResultModal.value.visible, false);
  assert.equal(hMatch.page.ecoShareModal.value.visible, true);
  assert.equal(hMatch.page.ecoShareModal.value.publishedGroup.group_order_id, 'tok_MatchOwn99');
});

test('group_help search loads clearly-labeled curated home deals below results with fault isolation and zero noise on tokens', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. HTML / CSS 契约：引入共享 format.js 与独立推荐模块 group_help_recs.js、清晰标注「站内推荐」与「非拼团」
  assert.ok(html.includes('/static/js/format.js?v=ux-20261220-2'));
  assert.ok(html.includes('/static/js/group_help_recs.js?v=ux-20261220-2'));
  assert.ok(html.includes('站内推荐') && html.includes('相关单买优惠推荐') && html.includes('非拼团'));
  assert.ok(html.includes('openRecommendedDeal') && html.includes('buildHomeSearchUrl'));
  assert.ok(css.includes('.gh-rec-section') && css.includes('.gh-rec-grid') && css.includes('.gh-rec-card'));
  assert.equal(css.includes('@media (min-width:'), false);

  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('format', 'group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });
  // 首屏空搜索不触发 /api/goods/list
  assert.equal(h.requests.filter(r => r.url.startsWith('/api/goods/list')).length, 0);
  assert.equal(h.page.recommendedDeals.value.length, 0);

  // 2. 搜索商品词：先加载拼团列表，再触发站内好价库搜索并展示推荐卡片
  h.page.keyword.value = '维达抽纸';
  h.page.onSearch();
  assert.equal(h.requests.length, 2);
  assert.ok(h.requests[1].url.startsWith('/api/group_help/list'));
  await h.finish(1, { status: 'success', data: { items: [], total: 0, has_more: false } });

  const goodsReqIdx = h.requests.findIndex(r => r.url.startsWith('/api/goods/list'));
  assert.ok(goodsReqIdx >= 2, 'triggers /api/goods/list after group_help search settles');
  const goodsParams = new URL(h.requests[goodsReqIdx].url, 'https://shop.test').searchParams;
  assert.equal(goodsParams.get('platform'), 'all');
  assert.equal(goodsParams.get('keyword'), '维达抽纸');
  assert.equal(goodsParams.get('sort_by'), 'cost_performance');
  assert.equal(goodsParams.get('page'), '1');
  assert.equal(goodsParams.get('page_size'), '12');

  const dealSample = {
    item_code: 'p1_REC_VIDA_1',
    platform: 'pdd',
    platform_name: '拼多多',
    has_super_rp: true,
    name: '维达超韧抽纸3层130抽24包整箱装',
    price: 26.9,
    compare_price: 39.9,
    has_coupon: true,
    coupon_amount: 10,
    deal_highlight: '折合1.12元/包',
    image_url: '/test-product.svg',
  };
  const taobaoDealSample = {
    item_code: 'p1_REC_VIDA_TB',
    platform: 'taobao',
    platform_name: '淘宝',
    name: '维达抽纸24包淘宝直购',
    price: 28.9,
    image_url: '/test-product.svg',
  };
  await h.finish(goodsReqIdx, {
    status: 'success',
    data: [
      dealSample,
      { item_code: 'p1_PDD_FALSE', platform: 'pdd', has_super_rp: false, name: '维达抽纸疑似多人团' },
      { item_code: 'p1_PDD_UNVERIFIED', platform: 'pdd', name: '维达抽纸未标注超红' },
      taobaoDealSample,
      { platform: 'pdd', name: '缺少item_code的非法项' },
    ],
  });
  assert.equal(h.page.recommendedDeals.value.length, 2);
  assert.equal(h.page.recommendedDeals.value[0].item_code, 'p1_REC_VIDA_1');
  assert.equal(h.page.recommendedDeals.value[1].item_code, 'p1_REC_VIDA_TB');
  assert.equal(h.page.buildHomeSearchUrl('维达抽纸'), '/?tab=home&keyword=%E7%BB%B4%E8%BE%BE%E6%8A%BD%E7%BA%B8');

  // 3. 点击推荐单买商品：写入摘要缓存并跳转 /detail?item=...
  h.page.openRecommendedDeal(dealSample);
  const summaryRaw = h.context.sessionStorage.getItem(h.summaryKey({ item_code: 'p1_REC_VIDA_1' }));
  assert.equal(JSON.parse(summaryRaw).name, '维达超韧抽纸3层130抽24包整箱装');
  assert.equal(h.context.location.href, '/detail?item=p1_REC_VIDA_1');

  // 4. 切换仅差1人（同关键词）复用已缓存推荐，不重复请求；搜索拼团口令/链接/团单号不查好价库
  const countBeforeFilter = h.requests.length;
  h.page.switchFilter('almost');
  await h.finish(h.requests.length - 1, { status: 'success', data: { items: [], total: 0, has_more: false } });
  assert.equal(h.requests.length, countBeforeFilter + 1, 'switching filter with same keyword reuses cached recommendations');

  for (const groupToken of ['⇥TokAbc888⇤', '3495229659187101111', 'https://file-link.pinduoduo.com/xyz']) {
    h.page.keyword.value = groupToken;
    h.page.onSearch();
    await h.finish(h.requests.length - 1, { status: 'success', data: { items: [], total: 0, has_more: false } });
    assert.equal(h.page.recommendedDeals.value.length, 0);
  }
  assert.equal(h.requests.filter(r => r.url.startsWith('/api/goods/list')).length, 1, 'never queries goods library for group tokens or URLs');

  // 5. 清空搜索立即清空推荐且丢弃过期慢响应；/api/goods/list 异常静默降级不弹报错 Toast
  h.page.keyword.value = '蓝牙耳机';
  h.page.onSearch();
  await h.finish(h.requests.length - 1, { status: 'success', data: { items: [], total: 0, has_more: false } });
  const staleIdx = h.requests.length - 1;
  assert.ok(h.requests[staleIdx].url.startsWith('/api/goods/list'));

  h.page.clearSearch();
  assert.equal(h.page.recommendedDeals.value.length, 0);
  await h.finish(staleIdx, { status: 'success', data: [{ item_code: 'p1_STALE', name: '过期响应' }] });
  assert.equal(h.page.recommendedDeals.value.length, 0, 'ignores stale goods response after clearSearch');
  await h.finish(h.requests.length - 1, { status: 'success', data: { items: [], total: 0, has_more: false } });

  const toastBeforeErr = h.page.toastMsg.value;
  h.page.keyword.value = '洗衣液';
  h.page.onSearch();
  await h.finish(h.requests.length - 1, { status: 'success', data: { items: [], total: 0, has_more: false } });
  await h.finish(h.requests.length - 1, { status: 'error', error_msg: 'server busy' }, { status: 500 });
  assert.equal(h.page.recommendedDeals.value.length, 0);
  assert.equal(h.page.toastMsg.value, toastBeforeErr, 'goods recommendation error degrades silently without toast noise');
});

test('group_help unifies deal-library same-product lookup across hall openDetail, deep links, and group publish with bounded caching', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const recsJs = fs.readFileSync(path.join(root, 'static', 'js', 'group_help_recs.js'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. HTML / CSS 契约：详情抽屉与上传结果弹窗均挂载 .gh-similar-box、动态绑定诚实提示文案、无禁词与桌面断点
  assert.equal((html.match(/class="gh-similar-box"/g) || []).length, 2);
  assert.ok(
    html.includes('similarDealsBanner.badge') &&
      html.includes('similarDealsBanner.title') &&
      html.includes('similarDealsBanner.sub') &&
      html.includes('gh-similar-sub-em'),
  );
  assert.ok(html.includes('deal.has_super_rp') && html.includes('gh-similar-tag is-rp') && html.includes('领隐藏红包 · 实付更低'));
  assert.ok(
    recsJs.includes('隐藏红包') &&
      recsJs.includes('同款不用拼') &&
      recsJs.includes('站内有同款商品，不用拼团') &&
      recsJs.includes('拼多多有同款，不用拼团') &&
      recsJs.includes('拼多多同款，不用拼团') &&
      recsJs.includes('拼多多单买，不用拼团') &&
      recsJs.includes('实付比标价更低') &&
      recsJs.includes('拼多多相关单买，不用拼团'),
  );
  assert.ok(
    css.includes('.gh-similar-box') &&
      css.includes('.gh-similar-sub-em') &&
      css.includes('.gh-similar-tag.is-rp') &&
      css.includes('.gh-similar-badge.is-rp'),
  );
  assert.equal(css.includes('@media (min-width:'), false);
  const forbidden = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现|采集|本地源|本站团友|真人|下架权限|佣金|推手/;
  assert.equal(forbidden.test(html), false);
  assert.equal(forbidden.test(recsJs), false);
  assert.equal(forbidden.test(js), false);

  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('format', 'group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  const findLastGoodsReqIdx = (startIdx = 0) => {
    for (let i = h.requests.length - 1; i >= startIdx; i -= 1) {
      if (h.requests[i].url.startsWith('/api/goods/list')) return i;
    }
    return -1;
  };
  const findLastListReqIdx = (startIdx = 0) => {
    for (let i = h.requests.length - 1; i >= startIdx; i -= 1) {
      if (h.requests[i].url.startsWith('/api/group_help/list')) return i;
    }
    return -1;
  };

  // 1B. 点开任意大厅拼团卡片（别人发的团，甚至省略 parse_status）也统一查询好价库并展示同款单买
  const hallStart = h.requests.length;
  h.page.openDetail({
    group_order_id: '3495229659187555111',
    source: 'acdog',
    goods_name: '蓝月亮深层洁净洗衣液3kg整箱',
    group_price: 29.9,
    remain_people: 1,
    remaining_seconds: 50000,
  });
  const hallGoodsIdx = findLastGoodsReqIdx(hallStart);
  assert.ok(hallGoodsIdx >= hallStart, 'openDetail on any hall card queries /api/goods/list');
  assert.equal(new URL(h.requests[hallGoodsIdx].url, 'https://shop.test').searchParams.get('keyword'), '蓝月亮深层洁净洗衣液3kg');
  await h.finish(hallGoodsIdx, {
    status: 'success',
    data: [
      { item_code: 'p1_HALL_LMY', platform: 'jd', platform_name: '京东', name: '蓝月亮深层洁净洗衣液3kg单买装', price: 31.9 },
      { item_code: 'p1_HALL_NOISE', platform: 'pdd', name: '立白洗衣粉' },
    ],
  });
  await flush();
  assert.equal(h.page.similarDealsGroupId.value, '3495229659187555111');
  assert.equal(h.page.similarDeals.value.length, 1);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_HALL_LMY');
  h.page.closeDetail();

  // 1C. 有界缓存命中：重开同团或打开另一条同款商品团，零重复请求即刻展示
  const countBeforeCache = h.requests.length;
  h.page.openDetail({
    group_order_id: '3495229659187555111',
    goods_name: '蓝月亮深层洁净洗衣液3kg整箱',
  });
  assert.equal(h.requests.filter((r, i) => i >= countBeforeCache && r.url.startsWith('/api/goods/list')).length, 0);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_HALL_LMY');
  h.page.closeDetail();

  h.page.openDetail({
    group_order_id: '3495229659187555222',
    goods_name: '【拼多多】蓝月亮深层洁净洗衣液3kg家庭装',
  });
  assert.equal(h.requests.filter((r, i) => i >= countBeforeCache && r.url.startsWith('/api/goods/list')).length, 0);
  assert.equal(h.page.similarDealsGroupId.value, '3495229659187555222');
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_HALL_LMY');
  h.page.closeDetail();

  // 2. 口令发团：自动用清洗后的商品名检索好价库，严格过滤跨品类/不同品牌噪音，点击直达详情
  const reqStart2 = h.requests.length;
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'H:/⇥TxtSim01⇤ 19.9元拼团购买维达超韧抽纸3层130抽24包';
  h.page.textSubmitModal.value.goods_name = '【百亿补贴】维达超韧抽纸3层130抽24包';
  h.page.textSubmitModal.value.group_price = '19.9';
  h.page.textSubmitModal.value.remain_people = 1;
  const submitP = h.page.submitTextGroupForm();
  await flush();
  await h.finish(reqStart2, {
    status: 'success',
    owner_token: 'own_sim_01',
    data: {
      group_order_id: 'tok_TxtSim01',
      entry_type: 'token',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '【百亿补贴】维达超韧抽纸3层130抽24包',
      group_price: 19.9,
      remain_people: 1,
      remaining_seconds: 86400,
    },
  });
  await submitP;
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_TxtSim01');

  const listIdx2 = findLastListReqIdx(reqStart2);
  if (listIdx2 >= 0) {
    await h.finish(listIdx2, { status: 'success', data: { items: [], total: 0, has_more: false } });
  }
  assert.equal(findLastGoodsReqIdx(reqStart2), -1, 'own group detail omits wasted /api/goods/list lookup');

  // 切换到大厅里的他人同款团打开详情时，正常触发 /api/goods/list 并展示「站内有同款商品」
  const reqStartHall2 = h.requests.length;
  h.page.openDetail({
    group_order_id: 'tok_HallVida01',
    entry_type: 'token',
    parse_status: 'parsed',
    group_status: 'active',
    goods_name: '【百亿补贴】维达超韧抽纸3层130抽24包',
    group_price: 19.9,
    remain_people: 1,
    remaining_seconds: 86400,
  });
  const goodsIdx2 = findLastGoodsReqIdx(reqStartHall2);
  assert.ok(goodsIdx2 >= reqStartHall2, 'non-owner openDetail triggers /api/goods/list lookup');
  const q2 = new URL(h.requests[goodsIdx2].url, 'https://shop.test').searchParams.get('keyword');
  assert.equal(q2, '维达超韧抽纸');

  const vidaMatch = {
    item_code: 'p1_SIM_VIDA_1',
    platform: 'pdd',
    platform_name: '拼多多',
    has_super_rp: true,
    name: '维达超韧抽纸3层130抽24包整箱装',
    price: 25.9,
    compare_price: 38.9,
    has_coupon: true,
    coupon_amount: 8,
    deal_highlight: '拍1箱单买好价',
    image_url: '/test-product.svg',
  };
  await h.finish(goodsIdx2, {
    status: 'success',
    data: [
      { item_code: 'p1_PDD_LOCAL_FALSE', platform: 'pdd', has_super_rp: false, name: '维达超韧抽纸3层130抽24包整箱装' },
      { item_code: 'p1_PDD_LOCAL_NONE', platform: 'pdd', name: '维达超韧抽纸3层130抽24包家庭装' },
      vidaMatch,
      { item_code: 'p1_NOISE_1', platform: 'jd', name: '苹果快充数据线2米' },
      { item_code: 'p1_NOISE_2', platform: 'pdd', has_super_rp: true, name: '清风抽纸24包整箱' },
    ],
  });
  assert.equal(h.page.similarDealsGroupId.value, 'tok_HallVida01');
  assert.equal(h.page.similarDeals.value.length, 1);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_SIM_VIDA_1');

  h.page.openRecommendedDeal(h.page.similarDeals.value[0]);
  assert.equal(
    JSON.parse(h.context.sessionStorage.getItem(h.summaryKey({ item_code: 'p1_SIM_VIDA_1' }))).name,
    '维达超韧抽纸3层130抽24包整箱装',
  );
  assert.equal(h.context.location.href, '/detail?item=p1_SIM_VIDA_1');
  h.context.location.href = 'https://shop.test/group_help';
  h.page.closeDetail();

  // 3. 精简兜底重试：首词 "维达抽纸24包" 无同款命中时，自动去规格退回 "维达抽纸"（最多 2 次）
  const reqStart3 = h.requests.length;
  const fallbackP = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_Fallback02',
    parse_status: 'parsed',
    group_status: 'active',
    goods_name: '维达抽纸24包',
  });
  await flush();
  const firstCandIdx = findLastGoodsReqIdx(reqStart3);
  assert.equal(new URL(h.requests[firstCandIdx].url, 'https://shop.test').searchParams.get('keyword'), '维达抽纸24包');
  await h.finish(firstCandIdx, { status: 'success', data: [{ item_code: 'p1_WRONG', name: '洁柔抽纸18包' }] });
  await flush();

  const secondCandIdx = findLastGoodsReqIdx(firstCandIdx + 1);
  assert.ok(secondCandIdx > firstCandIdx, 'retries once with stripped-spec query when first candidate finds no match');
  assert.equal(new URL(h.requests[secondCandIdx].url, 'https://shop.test').searchParams.get('keyword'), '维达抽纸');
  await h.finish(secondCandIdx, {
    status: 'success',
    data: [{ item_code: 'p1_VIDA_FALLBACK', platform: 'taobao', name: '维达抽纸18包整箱', price: 21.9 }],
  });
  await fallbackP;
  assert.equal(h.page.similarDeals.value.length, 1);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_VIDA_FALLBACK');

  // 4. 海报异步识图 (refreshMyGroups pending -> parsed)：优先使用 AI 提取的 keywords，弹窗与详情无重复请求
  h.page.myGroups.value = [
    {
      local_id: 'loc_poster_sim',
      group_order_id: '3495229659187900123',
      parse_status: 'pending',
      group_status: 'active',
      goods_name: '正在识别商品名称...',
    },
  ];
  const reqStart4 = h.requests.length;
  const pollP = h.page.refreshMyGroups(false, true);
  await flush();
  const detailReqIdx = h.requests.findIndex((r, idx) => idx >= reqStart4 && r.url === '/api/group_help/detail/3495229659187900123');
  await h.finish(detailReqIdx, {
    status: 'success',
    data: {
      group_order_id: '3495229659187900123',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '维达超韧抽纸整箱实惠装24包',
      keywords: ['维达', '抽纸', '24包'],
      group_price: 22.9,
      remain_people: 1,
      remaining_seconds: 80000,
    },
  });
  await pollP;
  assert.equal(h.page.uploadResultModal.value.visible, true);
  assert.equal(h.page.uploadResultModal.value.mode, 'published');
  const posterGoodsIdx = findLastGoodsReqIdx(reqStart4);
  assert.equal(new URL(h.requests[posterGoodsIdx].url, 'https://shop.test').searchParams.get('keyword'), '维达 抽纸');
  await h.finish(posterGoodsIdx, {
    status: 'success',
    data: [{ item_code: 'p1_POSTER_MATCH', platform: 'pdd', has_super_rp: true, name: '维达抽纸整箱', price: 24.5 }],
  });
  await flush();
  assert.equal(h.page.similarDealsGroupId.value, '3495229659187900123');
  assert.equal(h.page.similarDeals.value.length, 1);

  const countBeforeView = h.requests.length;
  h.page.viewPublishedOwnGroup();
  assert.equal(h.page.uploadResultModal.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, '3495229659187900123');
  assert.equal(h.requests.filter((r, i) => i >= countBeforeView && r.url.startsWith('/api/goods/list')).length, 0);
  h.page.closeDetail();

  // 5. 同款待确认 (pending_confirm -> confirm_publish) 依赖有界缓存只查一次
  const reqStart5 = h.requests.length;
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'H:/⇥DupSim05⇤ 15.9元拼团购买洁柔抽纸';
  h.page.textSubmitModal.value.goods_name = '洁柔抽纸';
  h.page.textSubmitModal.value.group_price = '15.9';
  h.page.textSubmitModal.value.remain_people = 1;
  const dupSubmitP = h.page.submitTextGroupForm();
  await flush();
  await h.finish(reqStart5, {
    status: 'success',
    owner_token: 'own_dup_sim_05',
    data: {
      group_order_id: 'tok_DupSim05',
      parse_status: 'parsed',
      group_status: 'pending_confirm',
      goods_name: '洁柔抽纸',
      group_price: 15.9,
      remain_people: 1,
      remaining_seconds: 86400,
      matched_group: { group_order_id: 'tok_Exist05', goods_name: '洁柔抽纸', group_price: 15.9, remain_people: 1, remaining_seconds: 70000 },
    },
  });
  await dupSubmitP;
  const dupGoodsIdx = findLastGoodsReqIdx(reqStart5);
  assert.ok(dupGoodsIdx > reqStart5);
  await h.finish(dupGoodsIdx, {
    status: 'success',
    data: [{ item_code: 'p1_JIEROU', platform: 'pdd', has_super_rp: true, name: '洁柔抽纸整箱', price: 18.9 }],
  });
  await flush();
  assert.equal(h.page.similarDeals.value.length, 1);

  const countBeforeConfirm = h.requests.length;
  const confP = h.page.choosePublishOwnGroup();
  await flush();
  const confPostIdx = h.requests.findIndex((r, i) => i >= countBeforeConfirm && r.url.includes('tok_DupSim05'));
  await h.finish(confPostIdx, {
    status: 'success',
    data: {
      group_order_id: 'tok_DupSim05',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '洁柔抽纸',
      group_price: 15.9,
      remain_people: 1,
      remaining_seconds: 86400,
    },
  });
  await confP;
  assert.equal(
    h.requests.filter((r, i) => i >= countBeforeConfirm && r.url.startsWith('/api/goods/list')).length,
    0,
    'uses bounded cache when same group confirms publish and opens detail',
  );
  h.page.closeDetail();

  // 5B. 深链 ?gid=... (含历史栈状态恢复) 直接进入拼团详情同样自动查询同款单买
  const hDeep = harness({ url: 'https://shop.test/group_help?gid=3495229659187888999' });
  hDeep.context.history.state = { ghModal: true, gid: '3495229659187888999' };
  hDeep.load('format', 'group_help');
  hDeep.mounted[0]();
  await flush();
  await hDeep.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });
  const deepDetailIdx = hDeep.requests.findIndex(r => r.url === '/api/group_help/detail/3495229659187888999');
  await hDeep.finish(deepDetailIdx, {
    status: 'success',
    data: {
      group_order_id: '3495229659187888999',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '三只松鼠每日坚果750g',
      group_price: 49.9,
      remain_people: 1,
      remaining_seconds: 60000,
    },
  });
  await flush();
  const deepGoodsIdx = hDeep.requests.findIndex(r => r.url.startsWith('/api/goods/list'));
  assert.ok(deepGoodsIdx >= 0, 'deep-linked group detail automatically triggers /api/goods/list');
  await hDeep.finish(deepGoodsIdx, {
    status: 'success',
    data: [{ item_code: 'p1_NUTS', platform: 'tb', name: '三只松鼠每日坚果750g礼盒装', price: 52.0 }],
  });
  await flush();
  assert.equal(hDeep.page.selectedGroup.value.group_order_id, '3495229659187888999');
  assert.equal(hDeep.page.similarDeals.value.length, 1);
  assert.equal(hDeep.page.similarDeals.value[0].item_code, 'p1_NUTS');

  // 6. 占位商品名或未解析团不触发请求；过期响应丢弃 + 500 异常静默降级且不写入缓存
  const goodsCountBeforeInvalid = h.requests.filter(r => r.url.startsWith('/api/goods/list')).length;
  await h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_Placeholder06',
    parse_status: 'parsed',
    goods_name: '正在识别商品名称...',
  });
  await h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_Pending06',
    parse_status: 'pending',
    goods_name: '维达抽纸',
  });
  assert.equal(h.requests.filter(r => r.url.startsWith('/api/goods/list')).length, goodsCountBeforeInvalid);

  const staleReqStart = h.requests.length;
  const pSlowA = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_SlowA',
    parse_status: 'parsed',
    goods_name: '欧莱雅玻尿酸洗发水',
  });
  const slowAIdx = findLastGoodsReqIdx(staleReqStart);
  const pFastB = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_FastB',
    parse_status: 'parsed',
    goods_name: '立白天然洗衣皂',
  });
  const fastBIdx = findLastGoodsReqIdx(slowAIdx + 1);
  const toastBeforeErr = h.page.toastMsg.value;
  await h.finish(fastBIdx, { status: 'error', error_msg: 'boom' }, { status: 500 });
  await pFastB;
  await h.finish(slowAIdx, {
    status: 'success',
    data: [{ item_code: 'p1_STALE_OLAY', name: '欧莱雅玻尿酸洗发水', price: 39.9 }],
  });
  await pSlowA;
  assert.equal(h.page.similarDealsGroupId.value, 'tok_FastB');
  assert.equal(h.page.similarDeals.value.length, 0, 'discards stale response from previous group');
  assert.equal(h.page.toastMsg.value, toastBeforeErr, 'never shows toast on deal-library error');
  assert.equal(
    h.requests.filter((r, i) => i >= fastBIdx && r.url.startsWith('/api/home/search')).length,
    0,
    'never cascades to PDD official search when /api/goods/list returned HTTP 500',
  );

  // 500 失败不缓存：再次点开相同商品名会重新查询并在恢复时正常展示
  const retryStart = h.requests.length;
  const retryP = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_FastB_Retry',
    parse_status: 'parsed',
    goods_name: '立白天然洗衣皂',
  });
  const retryIdx = findLastGoodsReqIdx(retryStart);
  assert.ok(retryIdx >= retryStart, 'transient 500 error is not cached');
  await h.finish(retryIdx, {
    status: 'success',
    data: [{ item_code: 'p1_LIBAI_OK', name: '立白天然洗衣皂10块装', price: 19.9 }],
  });
  await retryP;
  assert.equal(h.page.similarDeals.value.length, 1);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_LIBAI_OK');
  assert.equal(h.page.similarDealsBanner.value.badge, '同款不用拼');
  assert.equal(h.page.similarDealsBanner.value.title, '站内有同款商品，不用拼团');

  const findLastPddSearchIdx = (startIdx = 0) => {
    for (let i = h.requests.length - 1; i >= startIdx; i -= 1) {
      if (h.requests[i].url.startsWith('/api/home/search')) return i;
    }
    return -1;
  };
  const findConvertReqs = (startIdx = 0) =>
    h.requests
      .map((r, idx) => ({ r, idx }))
      .filter(({ r, idx }) => idx >= startIdx && r.url === '/api/promote/convert');
  const findLastConvertIdx = (startIdx = 0) => (findConvertReqs(startIdx).at(-1) || { idx: -1 }).idx;

  // 7. 爆料库未匹配时回退拼多多官方全网搜索，5 条以内并发竞速：谁先命中「官方超级红包」即刻采用（不等慢请求）
  const reqStart7 = h.requests.length;
  const pddExactP = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_PddExact07',
    parse_status: 'parsed',
    goods_name: '德佑湿厕纸80抽',
  });
  const localExact1 = findLastGoodsReqIdx(reqStart7);
  await h.finish(localExact1, { status: 'success', data: [] });
  await flush();
  const localExact2 = findLastGoodsReqIdx(localExact1 + 1);
  assert.ok(localExact2 > localExact1);
  await h.finish(localExact2, { status: 'success', data: [] });
  await flush();

  const pddSearchIdx7 = findLastPddSearchIdx(reqStart7);
  assert.ok(pddSearchIdx7 > localExact2, 'falls back to single /api/home/search call when local deal library has 0 matches');
  const pddParams7 = new URL(h.requests[pddSearchIdx7].url, 'https://shop.test').searchParams;
  assert.equal(pddParams7.get('platform'), 'pdd');
  assert.equal(pddParams7.get('keyword'), '德佑湿厕纸80抽');
  assert.equal(pddParams7.get('page'), '1');
  assert.equal(pddParams7.get('page_size'), '10');
  await h.finish(pddSearchIdx7, {
    status: 'success',
    data: [
      { item_code: 'p1_PDD_EXACT_1', platform: 'pdd', platform_name: '拼多多', name: '德佑湿厕纸80抽官方单包', price: 9.9 },
      { item_code: 'p1_PDD_EXACT_2', platform: 'pdd', platform_name: '拼多多', name: '德佑湿厕纸80抽5包家庭装', price: 29.9 },
      { item_code: 'p1_PDD_NOISE', platform: 'pdd', platform_name: '拼多多', name: '普通卫生湿巾便携装', price: 6.9 },
    ],
  });
  await flush();

  // 3 条候选同时并发转链（精确同款在前）
  const convReqs7 = findConvertReqs(reqStart7);
  assert.equal(convReqs7.length, 3, 'dispatches all up-to-5 candidates concurrently');
  assert.deepEqual(convReqs7.map(x => JSON.parse(x.r.options.body).item_code), [
    'p1_PDD_EXACT_1',
    'p1_PDD_EXACT_2',
    'p1_PDD_NOISE',
  ]);
  assert.equal(convReqs7[0].r.options.headers.Authorization, undefined, 'uses public stationmaster channel without uid/token');

  // 第 2 条最先返回「官方超级红包」-> 无需等 #1 和 #3，立刻结算并选中 #2，同时标出隐藏红包引导文案
  await h.finish(convReqs7[1].idx, { status: 'success', link_type: '官方超级红包', final_link: 'https://p.pinduoduo.com/rp2' });
  await pddExactP;
  assert.equal(h.page.similarDeals.value.length, 1);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_PDD_EXACT_2');
  assert.equal(h.page.similarDeals.value[0].has_super_rp, true);
  assert.equal(h.page.similarDealsBanner.value.badge, '隐藏红包');
  assert.equal(h.page.similarDealsBanner.value.title, '拼多多同款，不用拼团');
  assert.equal(h.page.similarDealsBanner.value.subHighlight, '实付比标价更低');
  assert.equal(h.page.similarDealsBanner.value.isRp, true);

  // 更慢的 #1 稍后才返回「官方超级红包」也不得覆盖已抢先胜出的 #2
  await h.finish(convReqs7[0].idx, { status: 'success', link_type: '官方超级红包', final_link: 'https://p.pinduoduo.com/rp1_late' });
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_PDD_EXACT_2');

  // 缓存命中：同款团再打开不再重复打本地、拼多多搜索与转链探测接口，保留隐藏红包提示
  const countBeforePddCache = h.requests.length;
  h.page.openDetail({ group_order_id: 'tok_PddExact07_B', goods_name: '【拼多多】德佑湿厕纸80抽' });
  assert.equal(
    h.requests.slice(countBeforePddCache).filter(r => r.url.startsWith('/api/goods/list') || r.url.startsWith('/api/promote/convert')).length,
    0,
  );
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_PDD_EXACT_2');
  assert.equal(h.page.similarDeals.value[0].has_super_rp, true);
  assert.equal(h.page.similarDealsBanner.value.badge, '隐藏红包');
  assert.equal(h.page.similarDealsBanner.value.subHighlight, '实付比标价更低');
  h.page.closeDetail();

  // 8. 并发上限严格为 5 条 + 全非超红（常规推广/下架）严格宁缺毋滥不展示并缓存空结果（以及站内仅非超红PDD品时自动透传至全网超红探测）
  const reqStart8Local = h.requests.length;
  const pLocalRejectP = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_LocalNoRp8',
    parse_status: 'parsed',
    goods_name: '蓝罐黄油曲奇饼干',
  });
  await h.finish(findLastGoodsReqIdx(reqStart8Local), {
    status: 'success',
    data: [
      { item_code: 'p1_COOKIES_LOCAL_NO_RP', platform: 'pdd', has_super_rp: false, name: '蓝罐黄油曲奇饼干礼盒', price: 39.9 },
    ],
  });
  await flush();
  const pddSearchLocalRej = findLastPddSearchIdx(reqStart8Local);
  assert.ok(pddSearchLocalRej > reqStart8Local, 'falls through to PDD super-RP search when local PDD matches all lack has_super_rp');
  await h.finish(pddSearchLocalRej, {
    status: 'success',
    data: [{ item_code: 'p1_COOKIES_NET_RP', platform: 'pdd', name: '蓝罐黄油曲奇饼干礼盒官方', price: 38.9 }],
  });
  await flush();
  await h.finish(findLastConvertIdx(reqStart8Local), { status: 'success', link_type: '官方超级红包', final_link: 'https://p.pinduoduo.com/cookies_rp' });
  await pLocalRejectP;
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_COOKIES_NET_RP');

  const reqStart8 = h.requests.length;
  const pddTopP = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_PddTop08',
    parse_status: 'parsed',
    goods_name: '小众手工编织收纳篮',
  });
  const localTopIdx = findLastGoodsReqIdx(reqStart8);
  await h.finish(localTopIdx, { status: 'success', data: [] });
  await flush();
  const pddSearchIdx8 = findLastPddSearchIdx(reqStart8);
  await h.finish(pddSearchIdx8, {
    status: 'success',
    data: [1, 2, 3, 4, 5, 6, 7].map(n => ({
      item_code: `p1_PDD_TOP_${n}`,
      platform: 'pdd',
      platform_name: '拼多多',
      name: `北欧风桌面储物筐${n}号`,
      price: 10 + n,
    })),
  });
  await flush();

  const convReqs8 = findConvertReqs(reqStart8);
  assert.equal(convReqs8.length, 5, 'caps concurrent PDD convert probes at 5');
  assert.deepEqual(convReqs8.map(x => JSON.parse(x.r.options.body).item_code), [
    'p1_PDD_TOP_1',
    'p1_PDD_TOP_2',
    'p1_PDD_TOP_3',
    'p1_PDD_TOP_4',
    'p1_PDD_TOP_5',
  ]);
  // 模拟乱序完成：#4 先回常规，#1 下架，#5、#2、#3 依次回常规 -> 跳过 #1 并按排序优先级取首个可转链的 #2，且诚实标为单买推荐并缓存
  await h.finish(convReqs8[3].idx, { status: 'success', link_type: '常规推广', final_link: 'https://p.pinduoduo.com/ok4' });
  await h.finish(convReqs8[0].idx, { status: 'error', error_code: 'PRODUCT_OFF_PROMOTION' }, { status: 400 });
  await h.finish(convReqs8[4].idx, { status: 'success', link_type: '常规推广', final_link: 'https://p.pinduoduo.com/ok5' });
  await h.finish(convReqs8[1].idx, { status: 'success', link_type: '常规推广', final_link: 'https://p.pinduoduo.com/ok2' });
  await h.finish(convReqs8[2].idx, { status: 'success', link_type: '常规推广', final_link: 'https://p.pinduoduo.com/ok3' });
  await pddTopP;
  assert.equal(h.page.similarDeals.value.length, 1);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_PDD_TOP_2', 'skips off-promotion #1 and preserves top-ranked convertible #2 even under out-of-order responses');
  assert.equal(Boolean(h.page.similarDeals.value[0].has_super_rp), false, 'never mentions hidden red packet when fallback item is normal link_type');
  assert.equal(h.page.similarDealsBanner.value.badge, '单买推荐');
  assert.equal(h.page.similarDealsBanner.value.title, '拼多多相关单买，不用拼团');
  assert.equal(h.page.similarDealsBanner.value.subHighlight, '');
  assert.equal(h.page.similarDealsBanner.value.isRp, false);
  h.page.openRecommendedDeal(h.page.similarDeals.value[0]);
  assert.equal(h.context.location.href, '/detail?item=p1_PDD_TOP_2');
  h.context.location.href = 'https://shop.test/group_help';

  const countBeforeCachedFallback8 = h.requests.length;
  await h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_PddTop08_Reopen',
    parse_status: 'parsed',
    goods_name: '小众手工编织收纳篮',
  });
  assert.equal(h.requests.length, countBeforeCachedFallback8, 'caches deterministic normal-promo fallback result to avoid repeat probes');
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_PDD_TOP_2');

  // 8B. 探测途中切走看别的团：立即中止剩余探测并丢弃过期超红响应；探测全部 500 仍安全退回首条不报错，但不写入缓存（恢复后可重试拿超红）
  const reqStart8b = h.requests.length;
  const pProbeSlow = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_ProbeSlow8b',
    parse_status: 'parsed',
    goods_name: '实木桌面书架',
  });
  await h.finish(findLastGoodsReqIdx(reqStart8b), { status: 'success', data: [] });
  await flush();
  await h.finish(findLastPddSearchIdx(reqStart8b), {
    status: 'success',
    data: [{ item_code: 'p1_BOOK_OLD', platform: 'pdd', name: '实木桌面书架多层', price: 39.0 }],
  });
  await flush();
  const slowConvertIdx = findLastConvertIdx(reqStart8b);

  const pProbeFast = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_ProbeFast8b',
    parse_status: 'parsed',
    goods_name: '亚克力展示盒',
  });
  await h.finish(findLastGoodsReqIdx(slowConvertIdx + 1), { status: 'success', data: [] });
  await flush();
  await h.finish(findLastPddSearchIdx(slowConvertIdx + 1), {
    status: 'success',
    data: [{ item_code: 'p1_BOX_ERR500', platform: 'pdd', name: '亚克力手办防尘盒', price: 18.0 }],
  });
  await flush();
  await h.finish(findLastConvertIdx(slowConvertIdx + 1), { status: 'error', error_msg: 'convert busy' }, { status: 500 });
  await pProbeFast;
  await h.finish(slowConvertIdx, { status: 'success', link_type: '官方超级红包', final_link: 'https://p.pinduoduo.com/stale' });
  await pProbeSlow;
  assert.equal(h.page.similarDealsGroupId.value, 'tok_ProbeFast8b');
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_BOX_ERR500');
  assert.equal(h.page.toastMsg.value, toastBeforeErr);

  const retry8bStart = h.requests.length;
  const pRetry8b = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_ProbeFast8b_Retry',
    parse_status: 'parsed',
    goods_name: '亚克力展示盒',
  });
  const retry8bGoodsIdx = findLastGoodsReqIdx(retry8bStart);
  assert.ok(retry8bGoodsIdx >= retry8bStart, 'transient 500 convert probe error is not cached');
  await h.finish(retry8bGoodsIdx, { status: 'success', data: [] });
  await flush();
  await h.finish(findLastPddSearchIdx(retry8bStart), {
    status: 'success',
    data: [{ item_code: 'p1_BOX_RECOVERED', platform: 'pdd', name: '亚克力手办防尘盒', price: 18.0 }],
  });
  await flush();
  await h.finish(findLastConvertIdx(retry8bStart), { status: 'success', link_type: '官方超级红包', final_link: 'https://p.pinduoduo.com/box_ok' });
  await pRetry8b;
  assert.equal(h.page.similarDeals.value.length, 1);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_BOX_RECOVERED');

  // 9. 拼多多搜索兜底返回 500：静默降级且不缓存，下次重开可重试恢复
  const reqStart9 = h.requests.length;
  const pddErrP = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_PddErr09',
    parse_status: 'parsed',
    goods_name: '复古台灯卧室',
  });
  await h.finish(findLastGoodsReqIdx(reqStart9), { status: 'success', data: [] });
  await flush();
  await h.finish(findLastPddSearchIdx(reqStart9), { status: 'error', error_msg: 'pdd busy' }, { status: 500 });
  await pddErrP;
  assert.equal(h.page.similarDeals.value.length, 0);
  assert.equal(h.page.toastMsg.value, toastBeforeErr);

  const reqRetry9 = h.requests.length;
  const pddRetryP = h.page.matchSimilarDealsForGroup({
    group_order_id: 'tok_PddErr09_Retry',
    parse_status: 'parsed',
    goods_name: '复古台灯卧室',
  });
  await h.finish(findLastGoodsReqIdx(reqRetry9), { status: 'success', data: [] });
  await flush();
  await h.finish(findLastPddSearchIdx(reqRetry9), {
    status: 'success',
    data: [{ item_code: 'p1_LAMP_OK', platform: 'pdd', name: '暖光氛围小夜灯', price: 28.0 }],
  });
  await flush();
  await h.finish(findLastConvertIdx(reqRetry9), { status: 'success', link_type: '官方超级红包', final_link: 'https://p.pinduoduo.com/lamp' });
  await pddRetryP;
  assert.equal(h.page.similarDeals.value.length, 1);
  assert.equal(h.page.similarDeals.value[0].item_code, 'p1_LAMP_OK');
  assert.equal(h.page.similarDeals.value[0].has_super_rp, true);
  assert.equal(h.page.similarDealsBanner.value.badge, '隐藏红包');
  assert.equal(h.page.similarDealsBanner.value.title, '拼多多单买，不用拼团');
  assert.equal(h.page.similarDealsBanner.value.subHighlight, '实付比标价更低');
  assert.equal(h.page.similarDealsBanner.value.isRp, true);
});

test('group_help text submit uses progressive 2-step paste flow (single box first, auto-confirm or supplement on missing fields)', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. HTML / CSS / JS 契约：渐进两步结构与移动端样式完整、无桌面断点、无无效剪贴板读取按钮
  assert.ok(html.includes('confirmTextShareStep') && html.includes('backToTextShareInput') && html.includes('toggleEditTextFields'));
  assert.ok(html.includes('gh-parsed-preview-card') && html.includes('gh-supplement-box') && html.includes('gh-form-row-2'));
  assert.equal(html.includes('gh-form-row-3'), false);
  assert.equal(html.includes('一键粘贴'), false);
  assert.equal(html.includes('pasteClipboardInto'), false);
  assert.ok(css.includes('.gh-parsed-preview-card') && css.includes('.gh-supplement-box') && css.includes('.gh-form-row-2'));
  assert.equal(css.includes('.gh-form-row-3'), false);
  assert.equal(css.includes('.gh-paste-quick-btn'), false);
  assert.equal(css.includes('@media (min-width:'), false);
  assert.equal(fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8').includes('clipboard.readText'), false);

  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  // 2. 初始打开：仅停留在单框粘贴步，不显示表单杂项
  h.page.openTextSubmitModal();
  assert.equal(h.page.textSubmitModal.value.step, 'input');
  assert.equal(h.page.textSubmitModal.value.editingFields, false);
  assert.equal(h.page.textSubmitModal.value.supplementTip, '');

  // 3. 新手在第一步直接贴错（普通商品链 / 纯商品名 / 外站链接）立刻拦截并展开示例，不弹无意义的补充框也不发无效请求
  const reqBeforeBad = h.requests.length;
  h.page.textSubmitModal.value.share_text = 'https://mobile.yangkeduo.com/goods.html?goods_id=888999';
  assert.equal(h.page.confirmTextShareStep(), false);
  assert.equal(h.page.textSubmitModal.value.step, 'input');
  assert.equal(h.page.textSubmitModal.value.errorCode, 'product_link_not_group');
  assert.equal(h.page.textSubmitModal.value.showGuide, true);

  h.page.textSubmitModal.value.share_text = '维达抽纸24包';
  assert.equal(h.page.confirmTextShareStep(), false);
  assert.equal(h.page.textSubmitModal.value.step, 'input');
  assert.equal(h.page.textSubmitModal.value.errorCode, 'missing_token_or_link');
  assert.equal(h.page.textSubmitModal.value.showGuide, true);

  h.page.textSubmitModal.value.share_text = 'https://item.jd.com/12345.html';
  assert.equal(h.page.confirmTextShareStep(), false);
  assert.equal(h.page.textSubmitModal.value.step, 'input');
  assert.equal(h.page.textSubmitModal.value.errorCode, 'non_pdd_link');
  assert.equal(h.page.textSubmitModal.value.showGuide, true);
  assert.equal(h.requests.length, reqBeforeBad);

  // 4. 贴入完整拼团口令点「确定」：识别齐全 -> 直接进入只读确认卡，也可点「修改」再收起
  h.page.textSubmitModal.value.share_text = 'H:/⇥StepTok123⇤ 24.9元拼团购买洁柔可湿水面巾20包，仅剩2个名额，3人团';
  assert.equal(h.page.confirmTextShareStep(), true);
  assert.equal(h.page.textSubmitModal.value.step, 'confirm');
  assert.equal(h.page.textSubmitModal.value.editingFields, false);
  assert.equal(h.page.textSubmitModal.value.showGuide, false);
  assert.equal(h.page.textSubmitModal.value.goods_name, '洁柔可湿水面巾20包');
  assert.equal(h.page.textSubmitModal.value.group_price, '24.9');
  assert.equal(h.page.textSubmitModal.value.remain_people, 2);

  h.page.toggleEditTextFields();
  assert.equal(h.page.textSubmitModal.value.editingFields, true);
  h.page.toggleEditTextFields();
  assert.equal(h.page.textSubmitModal.value.editingFields, false);

  // 清空重来：彻底退回干净初始单框态
  h.page.clearTextShareInput();
  assert.equal(h.page.textSubmitModal.value.step, 'input');
  assert.equal(h.page.textSubmitModal.value.editingFields, false);
  assert.equal(h.page.textSubmitModal.value.goods_name, '');
  assert.equal(h.page.textSubmitModal.value.group_price, '');

  // 5. 贴入纯邀请短链（不含商品名/价格）点「确定」：平滑进入补充模式（零报错红字）-> 支持「重贴口令」返回 -> 补齐后直接提交成功
  h.page.textSubmitModal.value.share_text = 'https://file-link.pinduoduo.com/invite9988';
  assert.equal(h.page.confirmTextShareStep(), true);
  assert.equal(h.page.textSubmitModal.value.step, 'supplement');
  assert.equal(h.page.textSubmitModal.value.editingFields, true);
  assert.equal(h.page.textSubmitModal.value.errorMsg, '');
  assert.equal(h.page.textSubmitModal.value.showGuide, false);
  assert.ok(h.page.textSubmitModal.value.supplementTip.includes('补填'));

  h.page.backToTextShareInput();
  assert.equal(h.page.textSubmitModal.value.step, 'input');
  assert.equal(h.page.textSubmitModal.value.editingFields, false);
  assert.equal(h.page.textSubmitModal.value.share_text, 'https://file-link.pinduoduo.com/invite9988');
  assert.equal(h.page.confirmTextShareStep(), true);
  assert.equal(h.page.textSubmitModal.value.step, 'supplement');

  h.page.textSubmitModal.value.goods_name = '清风抽纸24包';
  h.page.textSubmitModal.value.group_price = '21.9';
  h.page.textSubmitModal.value.remain_people = 1;
  const reqSubmit5 = h.requests.length;
  const subP5 = h.page.submitTextGroupForm();
  await flush();
  await h.finish(reqSubmit5, {
    status: 'success',
    owner_token: 'own_step5',
    data: {
      group_order_id: '3495229659187654321',
      entry_type: 'link',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '清风抽纸24包',
      group_price: 21.9,
      remain_people: 1,
      remaining_seconds: 86400,
    },
  });
  await subP5;
  assert.equal(h.page.textSubmitModal.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, '3495229659187654321');
  h.page.closeDetail();

  // 6. 移除无效一键粘贴按钮后，手动长按粘贴（@paste）仍预解析字段，点「确定」推进到 confirm
  assert.equal(h.page.pasteClipboardIntoTextModal, undefined);
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'H:/⇥ClipTok77⇤ 18.8元拼团购买心相印卷纸27卷，仅剩1个名额';
  h.page.onTextSharePaste();
  const pasteTimer = [...h.timers.values()].at(-1);
  assert.ok(pasteTimer && typeof pasteTimer.callback === 'function');
  pasteTimer.callback();
  assert.equal(h.page.textSubmitModal.value.step, 'input');
  assert.equal(h.page.textSubmitModal.value.goods_name, '心相印卷纸27卷');
  assert.equal(h.page.textSubmitModal.value.group_price, '18.8');
  assert.equal(h.page.confirmTextShareStep(), true);
  assert.equal(h.page.textSubmitModal.value.step, 'confirm');

  // 7. 从 confirm 提交时若后端判定口令/链接无效，自动退回单框输入态并展开示例引导
  const reqErrConfirm = h.requests.length;
  const errConfirmP = h.page.submitTextGroupForm();
  await flush();
  await h.finish(
    reqErrConfirm,
    { status: 'error', error_code: 'product_link_not_group', error_msg: '请贴开团后的邀请口令' },
    { status: 400 }
  );
  await errConfirmP;
  assert.equal(h.page.textSubmitModal.value.step, 'input');
  assert.equal(h.page.textSubmitModal.value.showGuide, true);
});

test('group_help token-first confirm card offers collapsed optional link boost without blocking publish', async () => {
  const groupHelpHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const groupHelpJs = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const groupHelpCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  assert.ok(groupHelpHtml.includes('gh-boost-card'));
  assert.ok(groupHelpHtml.includes('gh-boost-trigger'));
  assert.ok(groupHelpHtml.includes('gh-boost-panel'));
  assert.ok(groupHelpHtml.includes('canOfferBoostLink'));
  assert.ok(groupHelpCss.includes('.gh-boost-trigger') && groupHelpCss.includes('.gh-boost-panel'));
  assert.equal(groupHelpCss.includes('@media (min-width:'), false);
  const forbidden = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现|采集|本地源|本站团友|真人|下架权限|佣金|推手/;
  assert.equal(forbidden.test(groupHelpHtml), false);
  assert.equal(forbidden.test(groupHelpJs), false);

  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  // 1. 纯口令进入 confirm：默认展示选填加速条且处于收起态，不触碰时按原口令提交
  const tokShare = 'H:/⇥BoostTok01⇤ 19.9元拼团购买维达超韧抽纸24包，仅剩1个名额';
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = tokShare;
  assert.equal(h.page.confirmTextShareStep(), true);
  assert.equal(h.page.textSubmitModal.value.step, 'confirm');
  assert.equal(h.page.canOfferBoostLink.value, true);
  assert.equal(h.page.textSubmitModal.value.boostExpanded, false);

  const reqPlain = h.requests.length;
  const pPlain = h.page.submitTextGroupForm();
  await flush();
  assert.equal(JSON.parse(h.requests[reqPlain].options.body).share_text, tokShare);
  await h.finish(reqPlain, {
    status: 'success',
    owner_token: 'own_b1',
    data: { group_order_id: 'tok_BoostTok01', entry_type: 'token', parse_status: 'parsed', group_status: 'active', goods_name: '维达超韧抽纸24包', group_price: 19.9, remain_people: 1, remaining_seconds: 86400 },
  });
  await pPlain;
  h.page.closeDetail();

  // 2. 展开附带链接面板并贴入混合文案短链 -> 提取干净短链合并提交
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = tokShare;
  assert.equal(h.page.confirmTextShareStep(), true);
  h.page.toggleBoostLinkPanel();
  assert.equal(h.page.textSubmitModal.value.boostExpanded, true);
  h.page.textSubmitModal.value.extra_link = '快来拼 https://file-link.pinduoduo.com/boost9988，差1人！';
  h.page.onExtraLinkInput();
  assert.equal(h.page.textSubmitModal.value.extraLinkStatus, 'ok');
  assert.ok(h.page.textSubmitModal.value.extraLinkHint.includes('一键参团'));

  const reqBoost = h.requests.length;
  const pBoost = h.page.submitTextGroupForm();
  await flush();
  assert.equal(
    JSON.parse(h.requests[reqBoost].options.body).share_text,
    `${tokShare}\nhttps://file-link.pinduoduo.com/boost9988`,
  );
  await h.finish(reqBoost, {
    status: 'success',
    owner_token: 'own_b2',
    data: { group_order_id: '3521243867391989988', entry_type: 'link', share_code: 'BoostTok01', h5_join_url: 'https://mobile.yangkeduo.com/group7.html?group_order_id=3521243867391989988', parse_status: 'parsed', group_status: 'active', goods_name: '维达超韧抽纸24包', group_price: 19.9, remain_people: 1, remaining_seconds: 86400 },
  });
  await pBoost;
  h.page.closeDetail();

  // 3. 超长带追踪参数的 group_order_id 长链自动精简，避免突破 500 字符上限
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = tokShare;
  h.page.confirmTextShareStep();
  const junkTail = '&extra=' + 'x'.repeat(280);
  h.page.textSubmitModal.value.extra_link = `https://mobile.yangkeduo.com/group7.html?group_order_id=3521243867391987777&refer_share_channel=wx${junkTail}`;
  h.page.onExtraLinkInput();
  assert.equal(h.page.textSubmitModal.value.extraLinkStatus, 'ok');
  const reqCompact = h.requests.length;
  const pCompact = h.page.submitTextGroupForm();
  await flush();
  const compactPayload = JSON.parse(h.requests[reqCompact].options.body).share_text;
  assert.ok(compactPayload.length <= 500);
  assert.ok(compactPayload.includes('group_order_id=3521243867391987777'));
  assert.ok(compactPayload.includes('refer_share_channel=wx'));
  assert.equal(compactPayload.includes('xxxxxx'), false);
  await h.finish(reqCompact, {
    status: 'success',
    owner_token: 'own_b3',
    data: { group_order_id: '3521243867391987777', entry_type: 'link', share_code: 'BoostTok01', parse_status: 'parsed', group_status: 'active', goods_name: '维达超韧抽纸24包', group_price: 19.9, remain_people: 1, remaining_seconds: 86400 },
  });
  await pCompact;
  h.page.closeDetail();

  // 4. 选填区贴了普通商品链接或外站无效链接 -> 仅温和提示不影响发布，提交时自动忽略无效链接
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = tokShare;
  h.page.confirmTextShareStep();
  h.page.textSubmitModal.value.extra_link = 'https://mobile.yangkeduo.com/goods.html?goods_id=123456';
  h.page.onExtraLinkInput();
  assert.equal(h.page.textSubmitModal.value.extraLinkStatus, 'product_link');
  assert.ok(h.page.textSubmitModal.value.extraLinkHint.includes('不影响发团'));

  h.page.textSubmitModal.value.extra_link = 'https://item.jd.com/123456.html';
  h.page.onExtraLinkInput();
  assert.equal(h.page.textSubmitModal.value.extraLinkStatus, 'invalid');

  const reqBadExtra = h.requests.length;
  const pBadExtra = h.page.submitTextGroupForm();
  await flush();
  assert.equal(JSON.parse(h.requests[reqBadExtra].options.body).share_text, tokShare);
  await h.finish(reqBadExtra, {
    status: 'success',
    owner_token: 'own_b4',
    data: { group_order_id: 'tok_BoostTok01', entry_type: 'token', parse_status: 'parsed', group_status: 'active', goods_name: '维达超韧抽纸24包', group_price: 19.9, remain_people: 1, remaining_seconds: 86400 },
  });
  await pBadExtra;
  h.page.closeDetail();

  // 5. 已移除无效的剪贴板读取按钮（仅保留输入框直接粘贴）
  assert.equal(h.page.pasteClipboardIntoExtraLink, undefined);
  assert.equal(groupHelpHtml.includes('pasteClipboardIntoExtraLink'), false);

  // 6. 原文已同时含口令与邀请链接 -> 不再重复显示可选加速条；纯邀请链接仍兼容进入 supplement
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = `${tokShare} https://file-link.pinduoduo.com/alreadyHas1`;
  h.page.confirmTextShareStep();
  assert.equal(h.page.textSubmitModal.value.step, 'confirm');
  assert.equal(h.page.canOfferBoostLink.value, false);

  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'https://file-link.pinduoduo.com/bareCompat1';
  h.page.confirmTextShareStep();
  assert.equal(h.page.textSubmitModal.value.step, 'supplement');
  assert.equal(h.page.canOfferBoostLink.value, false);
});

test('group_help help-card closed loop: badges, claim-auth-nick flow, my-center tiers, red-dot owner confirm/reject, and first-publish free intro', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. HTML / CSS / JS 静态契约与红线检查：纯正参团主按钮文案 + 置顶待核对收件箱 + 去拼多多核对快捷入口
  assert.ok(html.includes('gh-red-dot-badge') && html.includes('pendingOwnerClaimsCount'));
  assert.ok(html.includes('gh-my-profile-card') && html.includes('gh-pending-inbox') && html.includes('gh-ho-boost-btn'));
  assert.ok(html.includes('openGroupInPddToVerify') && html.includes('去拼多多核对 ↗'));
  assert.ok(html.includes('claimModal.visible') && html.includes('nickModal.visible'));
  assert.equal(html.includes('helpCardIntroModal'), false, 'dead helpCardIntroModal removed');
  assert.equal(html.includes('authModal'), false, 'dead authModal removed');
  assert.ok(html.includes('rewardConfirmModal.visible') && html.includes('resolveClaimModal.visible'));
  assert.ok(html.includes('② 拼完领 ') && html.includes('拼成得 '));
  assert.equal(html.includes('复制拼团口令 · 得'), false);
  assert.equal(html.includes('去拼多多参团 · 得'), false);
  assert.ok(html.includes('/static/js/group_help.js?v=ux-20261220-2') && html.includes('/static/css/group_help.css?v=ux-20261220-2'));
  assert.equal(css.includes('@media (min-width:'), false);
  const forbidden = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现|采集|本地源|本站团友|真人|下架权限|佣金|推手/;
  assert.equal(forbidden.test(html), false);
  assert.equal(forbidden.test(js), false);

  // 2. 帮拼人完整流：未点击先领卡提示 -> 复制口令记录点击 -> 未登录弹领卡理由登录窗 -> 登录后自动拉起填昵称弹窗 -> 提交领卡成功
  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('format', 'group_help');
  h.mounted[0]();
  await flush();

  const localGroup = {
    group_order_id: 'tok_HelpCard101',
    entry_type: 'token',
    source: 'user_text',
    is_local_user: true,
    goods_name: '清风抽纸24包',
    group_price: 19.9,
    remain_people: 2,
    total_people: 3,
    remaining_seconds: 80000,
    group_status: 'active',
    parse_status: 'parsed',
    share_code: 'HelpCard101',
    share_text: 'H:/⇥HelpCard101⇤ 19.9元拼团购买清风抽纸24包',
    help_reward_cards: 2,
    has_custom_reward: true,
    reward_per_helper: 2,
    escrow_cards: 4,
    confirmed_helpers: [],
  };

  await h.finish(0, {
    status: 'success',
    data: {
      items: [localGroup],
      total: 1,
      has_more: false,
      pending_count: 0,
      viewer_guard: { logged_in: false, help_card_balance: 0, help_card_frozen: 0, pdd_nick: '', pending_owner_claims_count: 0 },
    },
  });

  h.page.openDetail(localGroup);
  assert.equal(h.page.hasClickedGroup('tok_HelpCard101'), false);
  h.page.requestClaimHelpCard(localGroup);
  assert.ok(h.page.toastMsg.value.includes('去拼多多参团'));
  assert.equal(h.page.claimModal.value.visible, false);

  // 复制口令触发点击记录
  const clickIdx = h.requests.length;
  h.page.copyGroupToken(localGroup);
  await flush();
  assert.equal(h.page.hasClickedGroup('tok_HelpCard101'), true);
  assert.equal(h.requests[clickIdx].url, '/api/group_help/click/tok_HelpCard101');
  await h.finish(clickIdx, { status: 'success', data: { ...localGroup, click_count: 1 } });

  // 免登录点「我已拼单 · 领 2 张卡」 -> 不弹登录弹窗，直接拉起填拼多多名字弹窗，提交后静默保存游客令牌
  h.page.requestClaimHelpCard(localGroup);
  assert.equal(h.page.claimModal.value.visible, true);
  h.page.claimModal.value.pdd_nick = '小美拼单';
  const claimIdx = h.requests.length;
  const claimP = h.page.submitClaimHelpCard();
  await flush();
  assert.equal(h.requests[claimIdx].url, '/api/group_help/claims/tok_HelpCard101');
  assert.equal(JSON.parse(h.requests[claimIdx].options.body).pdd_nick, '小美拼单');
  await h.finish(claimIdx, {
    status: 'success',
    auth_token: 'tok_hc_helper',
    claim: { claim_id: 'ghc_fe_1', group_order_id: 'tok_HelpCard101', goods_name: '清风抽纸24包', helper_pdd_nick: '小美拼单', reward_cards: 2, status: 'pending' },
    data: { ...localGroup, pending_claim_count: 1 },
    viewer_guard: { logged_in: true, uid: 'u_hc_helper', help_card_balance: 3, help_card_frozen: 0, has_used_help_card: false, pdd_nick: '小美拼单', pending_owner_claims_count: 0 },
  });
  await claimP;

  assert.equal(h.page.claimModal.value.visible, false);
  assert.equal(h.context.localStorage.getItem('easy_shop_token'), 'tok_hc_helper');
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'claim_success');
  assert.ok(h.page.actionDialog.value.body.includes('2 张'));
  h.page.closeActionDialog();
  assert.equal(h.page.actionDialog.value.visible, false);
  assert.equal(h.page.hasClaimedGroup('tok_HelpCard101'), true);
  assert.equal(h.page.viewerGuard.value.pdd_nick, '小美拼单');
  assert.equal(h.page.mySubmittedClaims.value[0].claim_id, 'ghc_fe_1');
  h.page.closeDetail();

  // 3. 新人首次发团直接复用必成卡确认弹窗（rewardConfirmModal，首单仅需 1 张）
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'H:/⇥MyOwnGroup202⇤ 29.9元拼团购买洁柔卷纸，仅剩2个名额';
  h.page.confirmTextShareStep();
  const pubIdx = h.requests.length;
  const pubP = h.page.submitTextGroupForm();
  await flush();
  const myOwnGroup = {
    group_order_id: 'tok_MyOwnGroup202',
    entry_type: 'token',
    source: 'user_text',
    is_local_user: true,
    goods_name: '洁柔卷纸',
    group_price: 29.9,
    remain_people: 2,
    total_people: 3,
    remaining_seconds: 86400,
    group_status: 'active',
    parse_status: 'parsed',
    share_code: 'MyOwnGroup202',
    share_text: 'H:/⇥MyOwnGroup202⇤ 29.9元拼团购买洁柔卷纸',
    reward_per_helper: 0,
    escrow_cards: 0,
    help_reward_cards: 0,
    has_custom_reward: false,
    confirmed_helpers: [],
  };
  await h.finish(pubIdx, {
    status: 'success',
    is_new: true,
    owner_token: 'own_my202',
    data: myOwnGroup,
  });
  await pubP;
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.fromPublish, true);
  assert.equal(h.page.rewardConfirmModal.value.needCards, 2);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_MyOwnGroup202');
  h.page.closeRewardConfirmModal();

  // 切去「我的」拉取 my_center（模拟老用户已用过卡状态校验多档位公式）
  h.page.goToMineFromDetailBoost();
  await flush();
  assert.equal(h.page.selectedGroup.value, null);
  assert.equal(h.page.filterMode.value, 'mine');

  const mineCenterIdx = h.requests.findLastIndex(r => r.url === '/api/group_help/my_center');
  assert.ok(mineCenterIdx >= 0);
  const pendingClaim = {
    claim_id: 'ghc_owner_p1',
    group_order_id: 'tok_MyOwnGroup202',
    goods_name: '洁柔卷纸',
    helper_pdd_nick: '热心邻居家宝妈',
    reward_cards: 1,
    status: 'pending',
    created_at: 1770000100,
  };
  await h.finish(mineCenterIdx, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'g_hc_helper', help_card_balance: 3, help_card_frozen: 0, has_used_help_card: true, pdd_nick: '小美拼单', pending_owner_claims_count: 1 },
      owner_groups: [myOwnGroup],
      pending_claims_by_group: { tok_MyOwnGroup202: [pendingClaim] },
      my_submitted_claims: h.page.mySubmittedClaims.value,
    },
  });
  assert.equal(h.page.pendingOwnerClaimsCount.value, 1);
  assert.equal(h.page.pendingOwnerClaimsList.value.length, 1);
  assert.equal(h.page.pendingOwnerClaimsList.value[0].claim_id, 'ghc_owner_p1');

  // 团长在置顶收件箱或核对弹窗一键「去拼多多核对 ↗」：口令团复制本团口令而不计入买家 click_count；链接团直接跳转
  const reqCountBeforeVerify = h.requests.length;
  h.page.openGroupInPddToVerify(h.page.pendingOwnerClaimsList.value[0]);
  await flush();
  assert.equal(h.requests.length, reqCountBeforeVerify, 'owner verify shortcut must not log buyer /click');
  assert.equal(h.copied.at(-1), 'H:/⇥MyOwnGroup202⇤ 29.9元拼团购买洁柔卷纸');
  assert.equal(h.page.hasClickedGroup('tok_MyOwnGroup202'), false);

  h.page.openGroupInPddToVerify({ group_order_id: '3521243867391990001', h5_join_url: 'https://mobile.yangkeduo.com/group7.html?group_order_id=3521243867391990001' });
  assert.equal(h.context.location.href, 'pinduoduo://com.xunmeng.pinduoduo/group7.html?group_order_id=3521243867391990001');
  const origUa = h.context.navigator.userAgent;
  h.context.navigator.userAgent = 'Mozilla/5.0 MicroMessenger/8.0';
  h.page.openGroupInPddToVerify({ group_order_id: '3521243867391990001', h5_join_url: 'https://mobile.yangkeduo.com/group7.html?group_order_id=3521243867391990001' });
  assert.equal(h.context.location.href, 'https://mobile.yangkeduo.com/group7.html?group_order_id=3521243867391990001');
  h.context.navigator.userAgent = origUa;

  // 余额为 3、团差 2 人：每人1张需2张，每人2张需4张，每人3张需6张
  assert.equal(h.page.needCardsForTier(myOwnGroup, 1), 2);
  assert.equal(h.page.needCardsForTier(myOwnGroup, 2), 4);
  assert.equal(h.page.needCardsForTier(myOwnGroup, 3), 6);

  // 点击每人 2 张按钮 -> 先弹确认弹窗许诺 100% 成团，点确认后因余额 3 < 需 4 张再弹 actionDialog（insufficient_cards）
  h.page.requestSetGroupReward(myOwnGroup, 2);
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.needCards, 4);
  await h.page.confirmSetGroupReward();
  assert.equal(h.page.rewardConfirmModal.value.visible, false);
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'insufficient_cards');
  assert.equal(h.page.actionDialog.value.payload.needCards, 4);
  assert.equal(h.page.actionDialog.value.payload.currentBalance, 3);
  h.page.closeActionDialog();
  assert.equal(h.page.actionDialog.value.visible, false);

  // 改拼多多昵称
  h.page.openNickModal();
  assert.equal(h.page.nickModal.value.visible, true);
  h.page.nickModal.value.pdd_nick = '改名大姐';
  const nickIdx = h.requests.length;
  const nickP = h.page.submitNickModal();
  await flush();
  await h.finish(nickIdx, {
    status: 'success',
    viewer_guard: { logged_in: true, uid: 'u_hc_helper', help_card_balance: 3, help_card_frozen: 0, pdd_nick: '改名大姐', pending_owner_claims_count: 1 },
  });
  await nickP;
  assert.equal(h.page.nickModal.value.visible, false);
  assert.equal(h.page.viewerGuard.value.pdd_nick, '改名大姐');

  // 团长点击每人 1 张放卡置顶
  h.page.requestSetGroupReward(myOwnGroup, 1);
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.needCards, 2);
  const rewIdx = h.requests.length;
  const rewP = h.page.confirmSetGroupReward();
  await flush();
  assert.equal(h.requests[rewIdx].url, '/api/group_help/reward/tok_MyOwnGroup202');
  assert.deepEqual(JSON.parse(h.requests[rewIdx].options.body), { reward_per_helper: 1, owner_token: 'own_my202' });
  const escrowedGroup = { ...myOwnGroup, reward_per_helper: 1, escrow_cards: 2, help_reward_cards: 1, has_custom_reward: true };
  await h.finish(rewIdx, {
    status: 'success',
    data: escrowedGroup,
    viewer_guard: { logged_in: true, uid: 'u_hc_helper', help_card_balance: 1, help_card_frozen: 2, pdd_nick: '改名大姐', pending_owner_claims_count: 1 },
  });
  await rewP;
  assert.equal(h.page.rewardConfirmModal.value.visible, false);
  assert.equal(h.page.viewerGuard.value.help_card_balance, 1);
  assert.equal(h.page.viewerGuard.value.help_card_frozen, 2);
  // 此时当前 1 张/人，追 2 张/人需补差 2*2 - 2 = 2 张
  assert.equal(h.page.needCardsForTier(escrowedGroup, 2), 2);

  // 团长确认「确认已拼」-> 写入 confirmed_helpers、清除红点待确认项
  h.page.requestResolveClaim(pendingClaim, 'confirm');
  assert.equal(h.page.resolveClaimModal.value.visible, true);
  assert.equal(h.page.resolveClaimModal.value.decision, 'confirm');
  const resIdx = h.requests.length;
  const resP = h.page.confirmResolveClaim();
  await flush();
  assert.equal(h.requests[resIdx].url, '/api/group_help/claims/ghc_owner_p1/resolve');
  await h.finish(resIdx, {
    status: 'success',
    granted_cards: 1,
    data: { ...escrowedGroup, remain_people: 1, escrow_cards: 1, confirmed_helpers: [{ pdd_nick: '热心邻居家宝妈', source: 'owner_confirm', confirmed_at: 1770000120 }] },
    viewer_guard: { logged_in: true, uid: 'u_hc_helper', help_card_balance: 1, help_card_frozen: 1, pdd_nick: '改名大姐', pending_owner_claims_count: 0 },
  });
  await resP;
  assert.equal(h.page.resolveClaimModal.value.visible, false);
  assert.equal(h.page.pendingOwnerClaimsCount.value, 0);
  assert.equal(h.page.pendingOwnerClaimsList.value.length, 0);
  assert.equal(h.page.myGroups.value.find(g => g.group_order_id === 'tok_MyOwnGroup202').confirmed_helpers[0].pdd_nick, '热心邻居家宝妈');

  // 团长驳回「没帮我拼」-> 同样清掉待确认红点、不发卡、不写入 confirmed_helpers
  const rejectClaim = {
    claim_id: 'ghc_owner_p2',
    group_order_id: 'tok_MyOwnGroup202',
    helper_pdd_nick: '没拼单路人',
    reward_cards: 1,
    status: 'pending',
    created_at: 1770000130,
  };
  h.page.pendingClaimsByGroup.value = { tok_MyOwnGroup202: [rejectClaim] };
  assert.equal(h.page.pendingOwnerClaimsList.value.length, 1);
  h.page.requestResolveClaim(rejectClaim, 'reject');
  assert.equal(h.page.resolveClaimModal.value.visible, true);
  assert.equal(h.page.resolveClaimModal.value.decision, 'reject');
  const rejIdx = h.requests.length;
  const rejP = h.page.confirmResolveClaim();
  await flush();
  assert.equal(h.requests[rejIdx].url, '/api/group_help/claims/ghc_owner_p2/resolve');
  assert.deepEqual(JSON.parse(h.requests[rejIdx].options.body), { decision: 'reject', owner_token: 'own_my202' });
  await h.finish(rejIdx, {
    status: 'success',
    granted_cards: 0,
    data: { ...escrowedGroup, remain_people: 1, escrow_cards: 1, confirmed_helpers: [{ pdd_nick: '热心邻居家宝妈', source: 'owner_confirm', confirmed_at: 1770000120 }] },
    viewer_guard: { logged_in: true, uid: 'u_hc_helper', help_card_balance: 1, help_card_frozen: 1, pdd_nick: '改名大姐', pending_owner_claims_count: 0 },
  });
  await rejP;
  assert.equal(h.page.resolveClaimModal.value.visible, false);
  assert.equal(h.page.pendingOwnerClaimsList.value.length, 0);

  // 全站统一单一凭证：初始账号自动写入 easy_shop_token，不再存在平行的 pdd_gh_account_token_v1
  const activeScope = h.context.EasyShop.createSessionStore(h.context.localStorage).scope();
  assert.ok(activeScope.startsWith('session-'));
  assert.equal(h.context.localStorage.getItem('easy_shop_token'), 'tok_hc_helper');
  assert.equal(h.context.localStorage.getItem('pdd_gh_account_token_v1'), null);

  // 团长在【我的团】点「已满」-> viewer_guard 立即刷新退回的帮拼卡，提示自动退卡
  const tdIdx = h.requests.length;
  const tdP = h.page.quickMyGroupTakedown({ ...escrowedGroup, remain_people: 1, escrow_cards: 1 });
  await flush();
  await h.finish(tdIdx, {
    status: 'success',
    data: { ...escrowedGroup, group_status: 'full', remain_people: 0, escrow_cards: 0, reward_per_helper: 0, has_custom_reward: false },
    viewer_guard: { logged_in: true, uid: 'u_hc_helper', help_card_balance: 2, help_card_frozen: 0, pdd_nick: '改名大姐', pending_owner_claims_count: 0 },
  });
  await tdP;
  assert.equal(h.page.viewerGuard.value.help_card_balance, 2);
  assert.equal(h.page.viewerGuard.value.help_card_frozen, 0);
  assert.ok(h.page.toastMsg.value.includes('自动退回'));

  // 点击「去大厅赚卡」从我的团切回大厅并刷新
  const hallBefore = h.requests.length;
  h.page.goToHallForCards();
  assert.equal(h.page.filterMode.value, 'active');
  assert.ok(h.requests.slice(hallBefore).some(r => r.url.startsWith('/api/group_help/list')));
  await h.finish(h.requests.length - 1, { status: 'success', data: { items: [], total: 0, has_more: false } });
});

test('group_help round-2 overhaul: scoped isolation, 4-state claim & appeal, 5s smart polling, pending block, pre_takedown_remain, layout/copy invariants', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. HTML / CSS 结构与文案红线校验
  assert.equal((html.match(/class="gh-mark-dot"/g) || []).length, 0, 'mystery orange dots removed');
  assert.equal((html.match(/class="gh-similar-box"/g) || []).length, 2, 'keep exact 2 similar-deal boxes');
  const detailHtml = html.slice(html.indexOf('v-if="selectedGroup"'), html.indexOf('弹窗 1B'));
  assert.ok(detailHtml.indexOf('class="gh-feedback-bar"') < detailHtml.indexOf('class="gh-similar-box"'), 'detail similar box moved below feedback bar');
  assert.equal(html.includes('authModal'), false, 'dead auth modal removed');
  assert.ok(html.includes('@error="onDealImageError($event)"'), 'deal thumbnails handle broken images gracefully');
  assert.ok(html.includes('清空搜索，看全部拼团'), 'empty search offers clear-search button');
  assert.ok(html.includes('requestMyGroupTakedown(item)') && (html.includes('easyeverything98') === false || js.includes('easyeverything98')));
  assert.ok(html.includes('gh-owner-home-link') && html.includes('gh-live-banner') && html.includes('actionDialog.visible'));
  assert.equal((html.match(/class="gh-owner-home-link"/g) || []).length, 1, 'owner homepage bar mounted only in detail drawer');
  assert.equal(html.includes('v-if="deal.image_url"'), false, 'all deal imgs use DEAL_FALLBACK_IMG fallback');
  assert.ok(html.includes('!isMyOwnGroup(selectedGroup.group_order_id)'));
  assert.ok(!html.includes('外部源'));
  const forbiddenRe = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现|采集|本地源|本站团友|真人|下架权限|佣金|推手/;
  assert.equal(forbiddenRe.test(html), false, 'group_help.html contains zero forbidden terms');
  assert.equal(forbiddenRe.test(js), false, 'group_help.js contains zero forbidden terms');
  const toastCss = css.slice(css.indexOf('.gh-toast {'), css.indexOf('}', css.indexOf('.gh-toast {')) + 1);
  assert.ok(toastCss.includes('top:') && toastCss.includes('pointer-events: none'), '.gh-toast sits cleanly in top safe area above iOS soft keyboard');
  assert.equal(/@media\s*\(\s*min-width:/i.test(css), false, 'mobile CSS avoids desktop min-width overrides');

  // 2. 运行时交互、单一定时器智能轮询、跨账号隔离、4态领卡+客服申诉、下架确认、pre_takedown_remain、popstate & Escape
  const h = harness({ url: 'https://shop.test/group_help', saved: { pdd_gh_onboarding_v1: '20261209-v4' } });
  h.load('session', 'format', 'group_help');
  assert.ok(h.page.DEAL_FALLBACK_IMG.includes(encodeURIComponent('好价商品')) && !h.page.DEAL_FALLBACK_IMG.includes(encodeURIComponent('好价拼团')));
  h.mounted[0]();
  await flush();
  assert.ok(h.requests[0].url.startsWith('/api/group_help/list'), 'initial unauth request stays /list');
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: false } } });

  // cancel_match 提交待确认草稿取消
  h.page.uploadResultModal.value = {
    visible: true,
    mode: 'matched',
    ownGroup: { group_order_id: 'tok_DraftX', owner_token: 'ot_dx' },
    matchedGroup: { group_order_id: 'tok_Real1', goods_name: '维达抽纸' },
  };
  h.page.chooseJoinMatchedGroup();
  const cmReq = h.requests.find(r => r.url === '/api/group_help/feedback/tok_DraftX');
  assert.ok(cmReq && JSON.parse(cmReq.options.body).action === 'cancel_match');

  // 持有账号凭证后同步有卡活跃团 + 待核对红点
  h.session.saveUser({ uid: 'u_owner_r2', phone: '138****0001', auth_token: 'tok_owner_r2' });
  const centerInitP = h.page.refreshMyCenter(false);
  await flush();
  const activeRewardedGroup = {
    group_order_id: 'tok_OwnRew1',
    goods_name: '高性价比洗衣液',
    group_status: 'active',
    parse_status: 'parsed',
    remain_people: 2,
    remaining_seconds: 50000,
    reward_per_helper: 1,
    escrow_cards: 2,
    is_owner: true,
  };
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_owner_r2', help_card_balance: 3, pdd_nick: '团长小王', pending_owner_claims_count: 1 },
      owner_groups: [activeRewardedGroup],
      pending_claims_by_group: {
        tok_OwnRew1: [{ claim_id: 'cl_init_1', group_order_id: 'tok_OwnRew1', helper_pdd_nick: '旧拼友', reward_cards: 1, status: 'pending' }],
      },
      my_submitted_claims: [
        { claim_id: 'my_cl_rej1', group_order_id: 'tok_OtherG1', goods_name: '可重交纸巾', helper_pdd_nick: '错字昵称', reward_cards: 1, status: 'rejected', can_resubmit: true, needs_support: false, resubmit_count: 0 },
        { claim_id: 'my_cl_rej2', group_order_id: 'tok_OtherG2', goods_name: '申诉零食', helper_pdd_nick: '真实昵称', reward_cards: 2, status: 'rejected', can_resubmit: false, needs_support: true, resubmit_count: 1 },
        { claim_id: 'my_cl_pend1', group_order_id: 'tok_OtherG3', goods_name: '等待核对纸', helper_pdd_nick: '团长小王', reward_cards: 1, status: 'pending', can_resubmit: false, needs_support: false },
      ],
    },
  });
  await centerInitP;

  // 有待核对申请 -> 点发团触发 actionDialog (pending_block)，Escape 可关闭
  h.page.openPublishEntry();
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'pending_block');
  h.fire('keydown', { key: 'Escape' });
  assert.equal(h.page.actionDialog.value.visible, false);

  // 4 态帮拼记录按钮：可重交 vs 客服申诉（含 easyeverything98）与自动审核状态文案
  assert.equal(h.page.claimStatusText(h.page.mySubmittedClaims.value[0]), '未核对到 · 可改昵称重交');
  assert.equal(h.page.claimStatusText({ status: 'confirmed', auto_verified: true }), '已自动审核 · 已到账');
  assert.equal(h.page.formatConfirmedHelperLabel({ pdd_nick: '实名好友', source: 'pdd_auto_verify' }), '实名好友（已自动审核）');
  h.page.resubmitRejectedClaimFromCenter(h.page.mySubmittedClaims.value[0]);
  assert.equal(h.page.claimModal.value.visible, true);
  assert.equal(h.page.claimModal.value.isResubmit, true);
  h.page.closeClaimModal();

  h.page.resubmitRejectedClaimFromCenter(h.page.mySubmittedClaims.value[1]);
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'support_appeal');
  assert.equal(h.page.actionDialog.value.copyValue, 'easyeverything98');
  h.page.copyActionDialogValue();
  assert.equal(h.copied.at(-1), 'easyeverything98');
  h.fire('keydown', { key: 'Escape' });
  assert.equal(h.page.actionDialog.value.visible, false);

  // 单一自适应 12 秒轮询已自动启动，新来单触发非阻塞顶部横幅 liveClaimBanner，帮拼者自动审核通过触发到账 toast
  const poll12s = [...h.timers.values()].find(t => t.delay === 12000);
  assert.ok(poll12s, '12000ms unified foreground poller starts when active watches exist');
  const pollP = h.page.refreshMyCenter(true);
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_owner_r2', help_card_balance: 3, pdd_nick: '团长小王', pending_owner_claims_count: 2 },
      owner_groups: [activeRewardedGroup],
      pending_claims_by_group: {
        tok_OwnRew1: [
          { claim_id: 'cl_init_1', group_order_id: 'tok_OwnRew1', helper_pdd_nick: '旧拼友', reward_cards: 1, status: 'pending' },
          { claim_id: 'cl_new_2', group_order_id: 'tok_OwnRew1', helper_pdd_nick: '刚来拼友', reward_cards: 1, status: 'pending' },
        ],
      },
      my_submitted_claims: [
        { claim_id: 'my_cl_pend1', group_order_id: 'tok_OtherG3', goods_name: '等待核对纸', helper_pdd_nick: '团长小王', reward_cards: 1, status: 'confirmed', auto_settled: false, auto_verified: true },
      ],
    },
  });
  await pollP;
  assert.ok(h.page.liveClaimBanner.value && h.page.liveClaimBanner.value.claim_id === 'cl_new_2');
  assert.ok(h.page.toastMsg.value.includes('已自动审核'));
  h.page.dismissLiveClaimBanner();
  assert.equal(h.page.liveClaimBanner.value, null);

  // 我的团「已满」弹 actionDialog (takedown_confirm) + 恢复时优先用 pre_takedown_remain
  h.page.requestMyGroupTakedown(activeRewardedGroup);
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'takedown_confirm');
  const tdConfirmP = h.page.confirmActionDialog();
  await flush();
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: { ...activeRewardedGroup, group_status: 'full', remain_people: 0, pre_takedown_remain: 2, escrow_cards: 2 },
    viewer_guard: { logged_in: true, uid: 'u_owner_r2', help_card_balance: 3 },
  });
  await tdConfirmP;
  assert.equal(h.page.actionDialog.value.visible, false);

  h.page.quickMyGroupRelist({ ...activeRewardedGroup, group_status: 'full', remain_people: 0, pre_takedown_remain: 2 });
  assert.equal(JSON.parse(h.requests.at(-1).options.body).remain_people, 2);

  // 退出/失效清空内存态，恢复隔离存储（不泄漏上一账号 myGroups）
  assert.ok(h.page.myGroups.value.some(g => g.group_order_id === 'tok_OwnRew1'));
  const expFetchP = h.page.fetchGroups(true);
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: { items: [], total: 0, has_more: false, viewer_guard: { token_expired: true, logged_in: false } },
  });
  await expFetchP;
  assert.equal(h.page.myGroups.value.length, 0);
  assert.equal(h.page.mySubmittedClaims.value.length, 0);
});

test('group_help fixes guest publish->login transfer, guest owner view, full-state my_center echo, deep-link owner relist, and clean URL switch', async () => {
  const h = harness({ url: 'https://shop.test/group_help?gid=tok_OwnFull1' });
  h.load('session', 'format', 'group_help');
  assert.ok(h.page.DEAL_FALLBACK_IMG.includes(encodeURIComponent('好价商品')) && !h.page.DEAL_FALLBACK_IMG.includes(encodeURIComponent('好价拼团')));

  // 预置游客发团本地记录（含 owner_token）
  h.context.localStorage.setItem(
    'pdd_gh_my_groups_v1',
    JSON.stringify([
      {
        group_order_id: 'tok_GuestPub1',
        owner_token: 'ot_guest_1',
        parse_status: 'parsed',
        group_status: 'active',
        remain_people: 2,
        remaining_seconds: 50000,
        expires_at: Math.floor(Date.now() / 1000) + 50000,
      },
    ])
  );

  h.mounted[0]();
  await flush();
  // init: [0] /list, [1] /detail/tok_OwnFull1, [2] /my_groups
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: false } } });
  await h.finish(1, { status: 'success', data: { group_order_id: 'tok_OwnFull1', parse_status: 'parsed', group_status: 'full', remain_people: 0, remaining_seconds: 30000, is_owner: false } });
  if (h.requests[2] && h.requests[2].url.startsWith('/api/group_help/my_groups')) {
    await h.finish(2, { status: 'success', data: { items: [{ group_order_id: 'tok_GuestPub1', parse_status: 'parsed', group_status: 'active', remain_people: 2, remaining_seconds: 50000, is_owner: false }] } });
  }

  // 未登录游客视角也应凭本地 owner_token 认出自己的团（不被服务端未带uid返回的 is_owner:false 否定）
  assert.equal(h.page.isMyOwnGroup('tok_GuestPub1', { group_order_id: 'tok_GuestPub1', is_owner: false }), true);

  // 持有主站/初始账号后，my_center 必须携带本地 owner_tokens 里的 ot_guest_1，且返回全量 owner_groups 含已满团 tok_OwnFull1
  h.session.saveUser({ uid: 'u_guest_new', phone: '138****0099', auth_token: 'tok_guest_new' });
  const mcP = h.page.refreshMyCenter(false);
  await flush();
  const mcReq = h.requests.at(-1);
  assert.equal(mcReq.url, '/api/group_help/my_center');
  assert.equal(JSON.parse(mcReq.options.body).owner_tokens.tok_GuestPub1, 'ot_guest_1');
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_guest_new', help_card_balance: 4 },
      owner_groups: [
        { group_order_id: 'tok_GuestPub1', parse_status: 'parsed', group_status: 'active', remain_people: 2, remaining_seconds: 49900, is_owner: true },
        { group_order_id: 'tok_OwnFull1', parse_status: 'parsed', group_status: 'full', remain_people: 0, remaining_seconds: 30000, is_owner: true, pre_takedown_remain: 1 },
      ],
      pending_claims_by_group: {},
      my_submitted_claims: [],
    },
  });
  await mcP;
  assert.ok(h.page.myGroups.value.some(g => g.group_order_id === 'tok_GuestPub1' && g.owner_token === 'ot_guest_1'));
  assert.ok(h.page.myGroups.value.some(g => g.group_order_id === 'tok_OwnFull1' && g.group_status === 'full'));

  // 已登录团长通过 ?gid= 深链打开自己已满24h内团可正常打开恢复，切走 tab 清空 ?gid=
  h.context.location.search = '?gid=tok_OwnFull1';
  h.context.location.href = 'https://shop.test/group_help?gid=tok_OwnFull1';
  let lastReplaceUrl = '';
  h.context.history.replaceState = (_s, _t, u) => { lastReplaceUrl = String(u || ''); };
  const dlP = h.page.refreshMyCenter(false); // sanity before deep link
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_guest_new', help_card_balance: 4 },
      owner_groups: [
        { group_order_id: 'tok_OwnFull1', parse_status: 'parsed', group_status: 'full', remain_people: 0, remaining_seconds: 30000, is_owner: true, pre_takedown_remain: 1 },
      ],
      pending_claims_by_group: {},
      my_submitted_claims: [],
    },
  });
  await dlP;

  // 切到我的团时应清理残留 ?gid= URL 参数
  h.page.switchFilter('mine');
  assert.equal(lastReplaceUrl, '/group_help');

  // 已登录用户从未点开「我的团」直接在详情里申请领卡，下一次12秒轻轮询拿到自动审核结果应立即弹到账庆祝提示
  const hToast = harness({ url: 'https://shop.test/group_help' });
  hToast.context.localStorage.setItem('easy_shop_token', 'tok_fast_toast');
  hToast.context.localStorage.setItem('easy_shop_uid', 'u_fast_helper');
  hToast.load('session', 'format', 'group_help');
  hToast.mounted[0]();
  await flush();
  await hToast.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: true, uid: 'u_fast_helper', help_card_balance: 4 } } });
  const targetFastGroup = { group_order_id: 'tok_FastVerify1', goods_name: '极速审卡纸', share_code: 'FASTV1', share_text: '1:/⇥FASTV1⇤ 极速审卡纸', help_reward_cards: 2, reward_per_helper: 2, escrow_cards: 2, remain_people: 1, remaining_seconds: 36000, group_status: 'active', parse_status: 'parsed' };
  hToast.page.openDetail(targetFastGroup);
  await hToast.page.copyGroupToken(targetFastGroup);
  hToast.page.requestClaimHelpCard(targetFastGroup);
  hToast.page.claimModal.value.pdd_nick = '极速帮拼侠';
  const subIdx = hToast.requests.length;
  const subP = hToast.page.submitClaimHelpCard();
  await flush();
  await hToast.finish(subIdx, {
    status: 'success',
    claim: { claim_id: 'cl_fast_1', group_order_id: 'tok_FastVerify1', goods_name: '极速审卡纸', helper_pdd_nick: '极速帮拼侠', reward_cards: 2, status: 'pending' },
    data: { ...targetFastGroup, pending_claim_count: 1 },
    viewer_guard: { logged_in: true, uid: 'u_fast_helper', help_card_balance: 4, pdd_nick: '极速帮拼侠' },
  });
  await subP;
  const fastPollP = hToast.page.refreshMyCenter(true);
  await hToast.finish(hToast.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_fast_helper', help_card_balance: 6, pdd_nick: '极速帮拼侠' },
      owner_groups: [],
      pending_claims_by_group: {},
      my_submitted_claims: [
        { claim_id: 'cl_fast_1', group_order_id: 'tok_FastVerify1', goods_name: '极速审卡纸', helper_pdd_nick: '极速帮拼侠', reward_cards: 2, status: 'confirmed', auto_verified: true, auto_settled: false },
      ],
    },
  });
  await fastPollP;
  assert.ok(hToast.page.toastMsg.value.includes('已自动审核通过') && hToast.page.toastMsg.value.includes('+2'));
});

test('group_help bicheng card cold-start, inline owner boost flow, contextual takedown/claim copy, and user_repo redline', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  const userRepoPy = fs.readFileSync(path.join(root, 'repositories', 'user_repo.py'), 'utf8');

  // 1. 静态契约：真置顶印记仅绑定 has_custom_reward、新人首单条、精简放卡区、删掉旧大看板与「帮拼卡」旧词、全端无敏感词
  assert.ok(html.includes(":class=\"{ 'is-boosted': item.has_custom_reward }\""));
  assert.ok(html.includes('gh-starter-unlock-bar') && html.includes('gh-detail-boost-card is-compact') && html.includes('gh-ho-boost-btn'));
  assert.ok(html.includes('该团无「必成卡」标志'));
  assert.equal(html.includes('starter_card_claimed'), false);
  assert.equal(html.includes('starter_card_eligible'), false);
  assert.equal(js.includes('starter_card_claimed'), false);
  assert.equal(js.includes('starter_card_eligible'), false);
  assert.equal(html.includes('gh-submit-card-teaser'), false);
  assert.equal(html.includes('当前普通排序'), false);
  assert.equal(html.includes('容易沉底'), false);
  assert.equal(html.includes('帮拼卡'), false);
  assert.equal(js.includes('帮拼卡'), false);
  assert.equal(html.includes('已超'), false);
  assert.equal(html.includes('团中{{'), false);
  assert.equal(html.includes('自动结转补发'), false);
  assert.equal(js.includes('自动结转补发'), false);
  assert.equal(html.includes('差额自动 -1'), false);
  assert.ok(css.includes('.gh-card.is-boosted') && css.includes('.gh-detail-boost-card.is-compact') && css.includes('.gh-starter-unlock-bar'));
  assert.equal(/@media\s*\(\s*min-width:/i.test(css), false);
  const mineSection = html.slice(html.indexOf('视图 A：我的团'), html.indexOf('视图 B：大厅拼团列表'));
  assert.equal(mineSection.includes('清空搜索，看全部拼团'), false, 'mine empty state removes invalid clearSearch button');
  assert.ok(html.slice(html.indexOf('视图 B：大厅拼团列表')).includes('清空搜索，看全部拼团'), 'hall empty state keeps clearSearch button');
  const forbiddenRe = /返利|返现|打钱|提现红包|购物补贴|折合到手|自动存入钱包|随时提现|采集|本地源|本站团友|真人|下架权限|佣金|推手/;
  assert.equal(forbiddenRe.test(html), false);
  assert.equal(forbiddenRe.test(js), false);
  const groupHelpModelPy = fs.readFileSync(path.join(root, 'models', 'group_help.py'), 'utf8');
  const guardModelPy = groupHelpModelPy.slice(
    groupHelpModelPy.indexOf('def format_viewer_guard'),
    groupHelpModelPy.indexOf('def format_group_doc')
  );
  assert.equal(forbiddenRe.test(guardModelPy), false);
  assert.equal(guardModelPy.includes('多人差额拼团'), false);

  // 2. 游客发团(0卡) -> 引导弹窗主按钮直去大厅帮拼赚首张必成卡 -> 登录/得卡后回到原地放卡置顶
  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();
  const starterGroup = {
    group_order_id: 'tok_OtherPlain1',
    goods_name: '别人普通商品',
    group_status: 'active',
    remain_people: 1,
    remaining_seconds: 50000,
    share_code: 'OtherPlain1',
    share_text: 'H:/⇥OtherPlain1⇤ 19.9元拼团购买别人普通商品',
    help_reward_cards: 1,
    has_custom_reward: false,
    is_starter_reward: true,
  };
  await h.finish(0, {
    status: 'success',
    data: {
      items: [
        { group_order_id: 'tok_OtherBoost1', goods_name: '别人置顶商品', group_status: 'active', remain_people: 1, remaining_seconds: 50000, help_reward_cards: 2, has_custom_reward: true, is_starter_reward: false },
        starterGroup,
      ],
      total: 2,
      has_more: false,
      viewer_guard: { logged_in: false, help_card_balance: 0, has_used_help_card: false },
    },
  });

  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'H:/⇥GuestBoost01⇤ 19.9元拼团购买维达抽纸24包，仅剩1个名额';
  h.page.confirmTextShareStep();
  const pubIdx = h.requests.length;
  const pubP = h.page.submitTextGroupForm();
  await flush();
  const guestOwnGroup = {
    group_order_id: 'tok_GuestBoost01',
    goods_name: '维达抽纸24包',
    group_price: 19.9,
    remain_people: 1,
    total_people: 2,
    remaining_seconds: 86400,
    group_status: 'active',
    parse_status: 'parsed',
    share_code: 'GuestBoost01',
    share_text: 'H:/⇥GuestBoost01⇤ 19.9元拼团购买维达抽纸24包',
    reward_per_helper: 0,
    escrow_cards: 0,
    help_reward_cards: 0,
    has_custom_reward: false,
    is_starter_reward: false,
  };
  await h.finish(pubIdx, { status: 'success', owner_token: 'ot_gb1', data: guestOwnGroup });
  const hallRefIdx = h.requests.findIndex((r, i) => i > pubIdx && r.url.startsWith('/api/group_help/list'));
  if (hallRefIdx >= 0) {
    await h.finish(hallRefIdx, { status: 'success', data: { items: [], total: 0, has_more: false } });
  }
  await pubP;
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.fromPublish, true);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_GuestBoost01');

  // 0卡状态点击「使用 1 张必成卡」 -> 免登录直接弹还差 1 张卡提示，点去大厅帮拼赚卡直达大厅
  await h.page.confirmSetGroupReward();
  assert.equal(h.page.rewardConfirmModal.value.visible, false);
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'insufficient_cards');
  const goHallStart = h.requests.length;
  await h.page.confirmActionDialog();
  assert.equal(h.page.actionDialog.value.visible, false);
  assert.equal(h.page.selectedGroup.value, null);
  assert.equal(h.page.filterMode.value, 'active');
  assert.ok(h.requests.slice(goHallStart).some(r => r.url.startsWith('/api/group_help/list')));
  await h.finish(h.requests.length - 1, { status: 'success', data: { items: [starterGroup], total: 1, has_more: false } });

  // 3. 免登录在带新人必成卡标志的团点领卡 -> 不弹登录弹窗，直接拉起填拼多多名字弹窗
  h.page.openDetail(starterGroup);
  const stClickIdx = h.requests.length;
  h.page.copyGroupToken(starterGroup);
  await flush();
  await h.finish(stClickIdx, { status: 'success', data: { ...starterGroup, click_count: 1 } });
  h.page.requestClaimHelpCard(starterGroup);
  assert.equal(h.page.claimModal.value.visible, true);
  h.page.closeClaimModal();

  // 4. 有 1 张必成卡后打开自己的团点「用卡必成置顶」原地放卡 -> 详情变成已置顶且触发大厅刷新排到最前
  h.session.saveUser({ uid: 'u_gb1', phone: '139****2233', auth_token: 'tok_gb1' });
  h.page.viewerGuard.value = { logged_in: true, uid: 'u_gb1', help_card_balance: 1, help_card_frozen: 0, pdd_nick: '', has_used_help_card: true };
  h.page.openDetail({ ...guestOwnGroup, is_owner: true });
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_GuestBoost01');

  h.page.requestSetGroupReward(h.page.selectedGroup.value, 1);
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  const rewIdx = h.requests.length;
  const rewP = h.page.confirmSetGroupReward();
  await flush();
  await h.finish(rewIdx, {
    status: 'success',
    message: '已用必成卡置顶排最前！每人拼成得 1 张卡',
    data: { ...guestOwnGroup, is_owner: true, reward_per_helper: 1, escrow_cards: 1, help_reward_cards: 1, has_custom_reward: true },
    viewer_guard: { logged_in: true, uid: 'u_gb1', help_card_balance: 0, help_card_frozen: 1, has_used_help_card: true },
  });
  await flush();
  const hallBoostRefreshIdx = h.requests.findIndex((r, i) => i > rewIdx && r.url.startsWith('/api/group_help/list'));
  assert.ok(hallBoostRefreshIdx >= 0, 'refreshes hall list after inline boost so group jumps to top');
  await h.finish(hallBoostRefreshIdx, { status: 'success', data: { items: [], total: 0, has_more: false } });
  await rewP;
  assert.equal(h.page.selectedGroup.value.has_custom_reward, true);
  assert.equal(h.page.viewerGuard.value.help_card_balance, 0);

  // 5. 上下文精准下架弹窗：无卡团不提退卡；有卡团提示退回；在详情页确认下架自动关闭详情
  h.page.requestMyGroupTakedown({ group_order_id: 'tok_NoCard', escrow_cards: 0, remaining_seconds: 1000 });
  assert.equal(h.page.actionDialog.value.body.includes('退回'), false);
  h.page.closeActionDialog();

  h.page.openDetail({ ...guestOwnGroup, is_owner: true, escrow_cards: 1 });
  h.page.requestMyGroupTakedown({ ...guestOwnGroup, is_owner: true, escrow_cards: 1 });
  assert.equal(h.page.actionDialog.value.body.includes('退回'), true);
  const tdP = h.page.confirmActionDialog();
  await flush();
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: { ...guestOwnGroup, is_owner: true, group_status: 'full', remain_people: 0, escrow_cards: 0 },
    viewer_guard: { logged_in: true, uid: 'u_gb1', help_card_balance: 1, help_card_frozen: 0, has_used_help_card: true },
  });
  await tdP;
  assert.equal(h.page.selectedGroup.value, null, 'takedown from detail drawer closes detail drawer cleanly');
});

test('group_help mandatory 1-page concept onboarding teaches mutual-help and bicheng card loop without skip-bypass', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. 静态文案与样式契约：温和可信互助说明公告 + 红点/双按钮/禁词与样式变量契约
  for (const phrase of [
    '🤝 互助拼团说明',
    '你帮别人拼 1 单，就换 1 个人帮你拼成',
    '① 帮人拼 · 存机会',
    '② 用卡发团 · 必有人帮',
    '不用到处求人，24 小时内必定成团',
    '拼成得 1 张必成卡',
    '🛡️ 必成卡不卖不充，纯靠大家互助攒',
    '明白了，进入大厅',
    '① 去拼多多参团',
    '② 拼完领 ',
    'gh-ob-compare',
    'gh-ob-demo-card',
    'gh-ob-enter-btn',
    'gh-btn-claim-primary',
    'gh-bottom-two-steps',
  ]) {
    assert.ok(html.includes(phrase), `HTML contains onboarding/UX phrase/class: ${phrase}`);
  }
  const obBlock = html.slice(html.indexOf('默认 1 页温和可信理念公告'), html.indexOf('弹窗 3：首次下架确认提醒'));
  for (const removedOb of ['差1人', '没拼成自动退卡', '已有卡 / 直接发团']) {
    assert.equal(obBlock.includes(removedOb), false, `onboarding omits distracting phrase: ${removedOb}`);
  }
  for (const bannedTone of ['发多人团需要几张卡', '免费领', '有多爽', '全额退', '零风险', '① 互助原理 · 先帮后得']) {
    assert.equal(html.includes(bannedTone), false, `HTML avoids removed/misleading phrase: ${bannedTone}`);
  }
  assert.ok(html.includes('helpModal.failedItem || (posterUploadEnabled && !helpModal.mandatory)'), 'mandatory onboarding never gets trapped in posterUploadEnabled branch');
  assert.ok(css.includes('.gh-ob-compare') && css.includes('.gh-btn-claim-primary') && css.includes('.gh-result-hero'));
  assert.equal(/@media\s*\(\s*min-width:/i.test(css), false);

  // 1.1 自动化防回归守卫：group_help.css 中引用的所有 CSS 变量必须在 :root 中真实定义，禁止白底白字等静默失效
  const rootMatch = css.match(/:root\s*\{([\s\S]*?)\}/);
  assert.ok(rootMatch, ':root block exists in group_help.css');
  const definedVars = new Set([...rootMatch[1].matchAll(/(--[a-z0-9-]+)\s*:/gi)].map(m => m[1]));
  const usedVars = [...css.matchAll(/var\(\s*(--[a-z0-9-]+)/gi)].map(m => m[1]);
  const undefinedVars = [...new Set(usedVars.filter(v => !definedVars.has(v)))];
  assert.deepEqual(undefinedVars, [], `all var(--*) in group_help.css are defined in :root: ${undefinedVars.join(', ')}`);

  // 2. 首次访问 /group_help（空 localStorage）：自动弹出强制 1 页理念公告且不可跳过/ESC/返回关闭
  const h = harness({ url: 'https://shop.test/group_help' });
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: false, help_card_balance: 0 } } });

  assert.equal(h.page.helpModal.value.visible, true);
  assert.equal(h.page.helpModal.value.mandatory, true);
  assert.equal(h.page.helpModal.value.step, 0);
  assert.equal(h.page.ONBOARDING_TOTAL_STEPS, 1);

  h.page.closeHelpGuide();
  h.fire('keydown', { key: 'Escape' });
  h.fire('popstate', {});
  assert.equal(h.page.helpModal.value.visible, true);
  assert.equal(h.page.helpModal.value.step, 0);

  // 唯一关闭出口：点「明白了，进入大厅」写入当前版本已读标记
  h.page.completeOnboardingGuide();
  assert.equal(h.page.helpModal.value.visible, false);
  assert.equal(h.page.helpModal.value.mandatory, false);
  assert.equal(h.context.localStorage.getItem('pdd_gh_onboarding_v1'), h.page.ONBOARDING_ACK_VERSION);

  // 2.1 老用户旧版本已读标记 '20261209-v3'：因公告已升级版本，重新打开仍必须弹出一次更新后的理念公告
  const hOld = harness({ url: 'https://shop.test/group_help' });
  hOld.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v3');
  hOld.load('session', 'format', 'group_help');
  hOld.mounted[0]();
  await flush();
  await hOld.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });
  assert.equal(hOld.page.helpModal.value.visible, true);
  assert.equal(hOld.page.helpModal.value.mandatory, true);
  hOld.page.completeOnboardingGuide();
  assert.equal(hOld.context.localStorage.getItem('pdd_gh_onboarding_v1'), hOld.page.ONBOARDING_ACK_VERSION);

  // 3. 已完成当前版本引导的二次访问不强弹；手动点「怎么用」可非强制查看且 ESC 可关
  const h2 = harness({ url: 'https://shop.test/group_help' });
  h2.context.localStorage.setItem('pdd_gh_onboarding_v1', h.page.ONBOARDING_ACK_VERSION);
  h2.load('session', 'format', 'group_help');
  h2.mounted[0]();
  await flush();
  await h2.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });
  assert.equal(h2.page.helpModal.value.visible, false);

  h2.page.openHelpGuide(null);
  assert.equal(h2.page.helpModal.value.visible, true);
  assert.equal(h2.page.helpModal.value.mandatory, false);
  assert.equal(h2.page.helpModal.value.step, 0);
  h2.fire('keydown', { key: 'Escape' });
  assert.equal(h2.page.helpModal.value.visible, false);

  // 4. 分享深链 ?gid= 首次直达不强抢目标团详情
  const hDeep = harness({ url: 'https://shop.test/group_help?gid=tok_ShareDeep1' });
  hDeep.load('session', 'format', 'group_help');
  hDeep.mounted[0]();
  await flush();
  await hDeep.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });
  await hDeep.finish(1, {
    status: 'success',
    data: { group_order_id: 'tok_ShareDeep1', parse_status: 'parsed', group_status: 'active', remain_people: 1, remaining_seconds: 50000, goods_name: '分享直达测试商品' },
  });
  assert.equal(hDeep.page.helpModal.value.visible, false);
  assert.equal(hDeep.page.selectedGroup.value.group_order_id, 'tok_ShareDeep1');
});

test('177. group_help auto_rejected status text and live poll transition toast differentiate system unverified from owner rejection', async () => {
  const h = harness({ url: 'https://shop.test/group_help' });
  h.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  // 1. auto_rejected 状态标签与非自动驳回区分
  assert.equal(h.page.claimStatusText({ status: 'rejected', auto_rejected: true, can_resubmit: true }), '名单未查到 · 可改昵称重交');
  assert.equal(h.page.claimStatusText({ status: 'rejected', auto_rejected: true, can_resubmit: false }), '名单未查到 · 可联系客服');
  assert.equal(h.page.claimStatusText({ status: 'rejected', auto_rejected: false, can_resubmit: true }), '未核对到 · 可改昵称重交');

  // 2. 初始 pending，随后 refreshMyCenter 轮询变为 auto_rejected=true 触发精准系统驳回 Toast
  h.session.saveUser({ uid: 'u_autorej_1', phone: '138****7701', auth_token: 'tok_autorej_1' });
  const initMcP = h.page.refreshMyCenter(false);
  await flush();
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_autorej_1', help_card_balance: 0, pdd_nick: '假号测试' },
      owner_groups: [],
      pending_claims_by_group: {},
      my_submitted_claims: [
        {
          claim_id: 'cl_auto_rej_1',
          group_order_id: 'tok_StAutoRej1',
          goods_name: '自动驳回测试商品',
          helper_pdd_nick: '假号测试',
          reward_cards: 1,
          status: 'pending',
          auto_rejected: false,
          can_resubmit: false,
          needs_support: false,
        },
      ],
    },
  });
  await initMcP;

  const pollP = h.page.refreshMyCenter(true);
  await flush();
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_autorej_1', help_card_balance: 0, pdd_nick: '假号测试' },
      owner_groups: [],
      pending_claims_by_group: {},
      my_submitted_claims: [
        {
          claim_id: 'cl_auto_rej_1',
          group_order_id: 'tok_StAutoRej1',
          goods_name: '自动驳回测试商品',
          helper_pdd_nick: '假号测试',
          reward_cards: 1,
          status: 'rejected',
          auto_rejected: true,
          can_resubmit: true,
          needs_support: false,
        },
      ],
    },
  });
  await pollP;
  assert.ok(
    String(h.page.toastMsg.value || '').includes('拼多多真实名单暂未核对到你的参团'),
    `expected auto-reject toast, got: ${JSON.stringify(h.page.toastMsg.value)}`
  );
  assert.equal(h.page.claimStatusText(h.page.mySubmittedClaims.value[0]), '名单未查到 · 可改昵称重交');
});

test('178. group_help closed-loop UX covers return modal, nick double-confirm, pending nick edit, blocking result modal, and appeal summary', async () => {
  let fakeNow = 1797100000000;
  const h = harness({ url: 'https://shop.test/group_help' });
  const vmDate = vm.runInContext('Date', h.context);
  const realVmDateNow = vmDate.now;
  vmDate.now = () => fakeNow;
  try {
    h.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
    h.load('session', 'format', 'group_help');
    h.mounted[0]();
    await flush();

    const rewardGroup = {
      group_order_id: 'tok_UxLoop1',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '抽纸整箱24包',
      group_price: 19.9,
      remain_people: 1,
      remaining_seconds: 3600,
      help_reward_cards: 2,
      reward_per_helper: 2,
      has_custom_reward: true,
      owner_uid: 'u_owner_ux',
      share_code: 'UXLOOP11',
      share_text: '7:/⇥UXLOOP11⇤ 抽纸整箱24包',
    };
    await h.finish(0, {
      status: 'success',
      data: {
        items: [rewardGroup],
        total: 1,
        has_more: false,
        viewer_guard: { logged_in: true, uid: 'u_helper_ux', help_card_balance: 1 },
      },
    });
    h.session.saveUser(user('u_helper_ux', 'tok_helper_ux'));
    const initCenterP = h.page.refreshMyCenter(false);
    await flush();
    await h.finish(h.requests.length - 1, {
      status: 'success',
      data: {
        viewer_guard: { logged_in: true, uid: 'u_helper_ux', help_card_balance: 1, pdd_nick: '' },
        owner_groups: [],
        pending_claims_by_group: {},
        my_submitted_claims: [],
      },
    });
    await initCenterP;

    // 1. 复制口令去微信/拼多多后切回 (>=8s)：弹出 returnClaimModal，取消不残留顶部橙色横幅且详情保留双按钮能力
    h.page.openDetail(rewardGroup);
    const copyIdx = h.requests.length;
    await h.page.copyGroupToken(rewardGroup);
    await h.finish(copyIdx, { status: 'success' });
    assert.equal(h.page.hasClickedGroup('tok_UxLoop1'), true);

    h.context.document.hidden = true;
    h.fire('visibilitychange');
    fakeNow += 9000;
    h.context.document.hidden = false;
    const visCenterIdx = h.requests.length;
    h.fire('visibilitychange');
    await flush();
    if (h.requests[visCenterIdx]) {
      await h.finish(visCenterIdx, {
        status: 'success',
        data: {
          viewer_guard: { logged_in: true, uid: 'u_helper_ux', help_card_balance: 1, pdd_nick: '' },
          owner_groups: [],
          pending_claims_by_group: {},
          my_submitted_claims: [],
        },
      });
    }
    assert.equal(h.page.returnClaimModal.value.visible, true);
    assert.equal(h.page.returnClaimModal.value.group.group_order_id, 'tok_UxLoop1');
    h.page.closeReturnClaimModal();
    assert.equal(h.page.returnClaimModal.value.visible, false);
    assert.equal(h.page.hasClickedGroup('tok_UxLoop1'), true);

    // 2. 昵称结构拦错（空值/网址/误贴口令）+ 后端占位词拦错回退 + 大字二次核对 + 提交后启动单一自适应快轮询
    h.page.requestClaimHelpCard(rewardGroup);
    assert.equal(h.page.claimModal.value.visible, true);
    assert.equal(h.page.claimModal.value.step, 'input');

    for (const badNick of ['', 'https://pinduoduo.com/abc', '1:/⇥UXLOOP11⇤ 拼团购买 仅剩1人']) {
      h.page.claimModal.value.pdd_nick = badNick;
      h.page.proceedClaimConfirmStep();
      assert.equal(h.page.claimModal.value.step, 'input', `bad nick stays in input: ${badNick}`);
      assert.ok(h.page.claimModal.value.errorMsg.length > 0);
    }

    h.page.claimModal.value.pdd_nick = '187****4039';
    h.page.proceedClaimConfirmStep();
    assert.equal(h.page.claimModal.value.step, 'confirm');
    h.page.backToClaimInputStep();
    assert.equal(h.page.claimModal.value.step, 'input');
    h.page.proceedClaimConfirmStep();
    assert.equal(h.page.claimModal.value.step, 'confirm');

    const submitIdx = h.requests.length;
    const subP = h.page.submitClaimHelpCard();
    await flush();
    const pendingClaim = {
      claim_id: 'ghc_ux1',
      group_order_id: 'tok_UxLoop1',
      goods_name: '抽纸整箱24包',
      helper_pdd_nick: '187****4039',
      reward_cards: 2,
      status: 'pending',
      nick_edit_count: 0,
      can_edit_nick: true,
      auto_check_hint: '',
      auto_checked_at: 0,
      can_resubmit: false,
      needs_support: false,
    };
    await h.finish(submitIdx, {
      status: 'success',
      claim: pendingClaim,
      data: rewardGroup,
      viewer_guard: { logged_in: true, uid: 'u_helper_ux', help_card_balance: 1, pdd_nick: '187****4039' },
    });
    await subP;
    assert.equal(h.page.claimModal.value.visible, false);
    assert.equal(h.page.actionDialog.value.visible, true);
    assert.equal(h.page.actionDialog.value.kind, 'claim_success');
    const burstDelays = [...h.timers.values()].map(t => t.delay);
    assert.ok(burstDelays.includes(8000), `expected single adaptive fast verify burst timer (8000ms), got ${burstDelays}`);

    // 点「去「我的」看进度」自动切换到我的-领卡记录
    h.page.confirmActionDialog();
    assert.equal(h.page.filterMode.value, 'mine');
    assert.equal(h.page.mineSubTab.value, 'claims');

    // 3. 帮拼人主动待审改名流程：改名字后调用 /update_nick 更新待核对昵称，不再存在冗余 hint_not_found 中间态弹窗
    h.page.openPendingNickEditModal(pendingClaim);
    assert.equal(h.page.claimModal.value.visible, true);
    assert.equal(h.page.claimModal.value.mode, 'edit_pending');
    h.page.claimModal.value.pdd_nick = '真拼友昵称';
    h.page.proceedClaimConfirmStep();
    assert.equal(h.page.claimModal.value.step, 'confirm');

    const editIdx = h.requests.length;
    const editP = h.page.submitClaimHelpCard();
    await flush();
    assert.ok(h.requests[editIdx].url.includes('/api/group_help/claims/ghc_ux1/update_nick'));
    await h.finish(editIdx, {
      status: 'success',
      claim: { ...pendingClaim, helper_pdd_nick: '真拼友昵称', nick_edit_count: 1 },
      viewer_guard: { logged_in: true, uid: 'u_helper_ux', help_card_balance: 1, pdd_nick: '真拼友昵称' },
    });
    await editP;
    assert.equal(h.page.mySubmittedClaims.value[0].helper_pdd_nick, '真拼友昵称');
    h.page.closeActionDialog();

    // 4. 在线变更为 confirmed -> 阻塞到账弹窗（不可被 ESC/popstate 误关），点我知道了写入已读标记不重弹
    const pollOkP = h.page.refreshMyCenter(true);
    await flush();
    await h.finish(h.requests.length - 1, {
      status: 'success',
      data: {
        viewer_guard: { logged_in: true, uid: 'u_helper_ux', help_card_balance: 3, pdd_nick: '真拼友昵称' },
        owner_groups: [],
        pending_claims_by_group: {},
        my_submitted_claims: [{
          ...pendingClaim,
          helper_pdd_nick: '真拼友昵称',
          nick_edit_count: 1,
          status: 'confirmed',
          resolved_at: Math.floor(fakeNow / 1000),
          auto_verified: true,
        }],
      },
    });
    await pollOkP;
    assert.equal(h.page.claimResultModal.value.visible, true);
    h.fire('keydown', { key: 'Escape' });
    h.fire('popstate', {});
    assert.equal(h.page.claimResultModal.value.visible, true, 'blocking result modal cannot be dismissed by Escape/popstate');
    assert.equal(h.page.claimResultModal.value.visible, true);
    assert.equal(h.page.claimResultModal.value.kind, 'confirmed');
    h.page.acknowledgeClaimResultModal();
    assert.equal(h.page.claimResultModal.value.visible, false);

    // 5. 申诉免打字一键复制信息
    const rejectedNoRetry = {
      ...pendingClaim,
      claim_id: 'ghc_ux_rej',
      status: 'rejected',
      can_resubmit: false,
      needs_support: true,
    };
    h.page.openSupportAppealModal(rejectedNoRetry);
    assert.equal(h.page.actionDialog.value.visible, true);
    assert.equal(h.page.actionDialog.value.kind, 'support_appeal');
    assert.ok(h.page.actionDialog.value.appealSummary.includes('tok_UxLoop1'));
    assert.ok(h.page.actionDialog.value.appealSummary.includes('187****4039'));
    assert.ok(h.page.actionDialog.value.appealSummary.includes('抽纸整箱24包'));
    h.page.copyAppealSummary();
    await flush();
    assert.ok(h.copied.some(txt => txt.includes('tok_UxLoop1')));

    // 6. 冷启动离线出结果（未点过确认且在 7 天内已核定）：同样主动阻塞弹窗
    const hCold = harness({ url: 'https://shop.test/group_help' });
    const coldVmDate = vm.runInContext('Date', hCold.context);
    const realColdNow = coldVmDate.now;
    coldVmDate.now = () => fakeNow;
    try {
      hCold.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
      hCold.session.saveUser(user('u_cold_ux', 'tok_cold_ux'));
      hCold.load('session', 'format', 'group_help');
      hCold.mounted[0]();
      await flush();
      await hCold.finish(0, {
        status: 'success',
        data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: true, uid: 'u_cold_ux', help_card_balance: 2 } },
      });
      await flush();
      await hCold.finish(1, {
        status: 'success',
        data: {
          viewer_guard: { logged_in: true, uid: 'u_cold_ux', help_card_balance: 2, pdd_nick: '离线拼友' },
          owner_groups: [],
          pending_claims_by_group: {},
          my_submitted_claims: [{
            claim_id: 'ghc_cold_1',
            group_order_id: 'tok_Cold1',
            goods_name: '离线出结果洗衣液',
            helper_pdd_nick: '离线拼友',
            reward_cards: 2,
            status: 'confirmed',
            resolved_at: Math.floor(fakeNow / 1000) - 60,
            auto_verified: true,
          }],
        },
      });
      assert.equal(hCold.page.claimResultModal.value.visible, true);
      assert.equal(hCold.page.claimResultModal.value.kind, 'confirmed');
      assert.equal(hCold.page.claimResultModal.value.claim.claim_id, 'ghc_cold_1');
    } finally {
      coldVmDate.now = realColdNow;
    }
  } finally {
    vmDate.now = realVmDateNow;
  }
});

test('179. group_help supports dismissed rejected alerts, prominent claim status hero, pinned hallOwnGroups, and boost-or-earn CTAs', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. 静态页面契约：去除了仅自己可见/真实排序/去下面等干扰或误导表达，且全端统一极简必成卡视觉卡片
  for (const phrase of [
    '一定要填【拼多多】里的名字',
    '一定要一模一样，填错审核不通过',
    'gh-mc-status-hero',
    'gh-hall-own-section',
    'gh-hall-section-bar',
    'gh-hall-self-tag',
    '大家的拼团',
    '暂不处理',
    '暂不处理，先关闭',
    'gh-boost-hero',
    'gh-action-hero',
    'gh-trust-pill',
    'gh-boost-perks',
  ]) {
    assert.ok(html.includes(phrase), `HTML contains phrase/class: ${phrase}`);
  }
  for (const removedPhrase of ['仅自己可见', '真实排序', '去下面']) {
    assert.equal(html.includes(removedPhrase), false, `HTML removes confusing phrase: ${removedPhrase}`);
    assert.equal(js.includes(removedPhrase), false, `JS removes confusing phrase: ${removedPhrase}`);
  }
  assert.equal((html.match(/class="gh-mark-dot"/g) || []).length, 0, 'mystery orange dots removed');
  assert.equal((html.match(/class="gh-owner-home-link"/g) || []).length, 1, 'exact 1 owner home link preserved');
  assert.ok(
    css.includes('.gh-mc-status-hero') &&
      css.includes('.gh-hall-own-section') &&
      css.includes('.gh-nick-confirm-red') &&
      css.includes('.gh-boost-hero') &&
      css.includes('.gh-action-hero')
  );

  // 2. 驳回提醒支持「我没拼，忽略」：立刻消掉红点与异常区、写入作用域持久化，但保留「领卡记录」历史
  const savedStorage = {};
  const h = harness({ url: 'https://shop.test/group_help', saved: savedStorage });
  h.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
  h.session.saveUser(user('u_ux5', 'tok_ux5'));
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();

  const ownPlainGroup = {
    group_order_id: 'tok_OwnPlain1',
    parse_status: 'parsed',
    group_status: 'active',
    goods_name: '自己发的普通团纸巾',
    group_price: 12.9,
    remain_people: 2,
    remaining_seconds: 3600,
    has_custom_reward: false,
    reward_per_helper: 0,
    escrow_cards: 0,
    is_owner: true,
    owner_uid: 'u_ux5',
  };
  const otherGroup = {
    group_order_id: 'tok_OtherHall1',
    parse_status: 'parsed',
    group_status: 'active',
    goods_name: '别人发的必成卡团',
    group_price: 9.9,
    remain_people: 1,
    remaining_seconds: 3600,
    help_reward_cards: 1,
    has_custom_reward: true,
    reward_per_helper: 1,
    owner_uid: 'u_other',
  };

  await h.finish(0, {
    status: 'success',
    data: {
      items: [otherGroup, ownPlainGroup],
      total: 2,
      has_more: false,
      viewer_guard: { logged_in: true, uid: 'u_ux5', help_card_balance: 0, pdd_nick: '测试拼友' },
    },
  });
  await flush();
  const rejectedClaim = {
    claim_id: 'ghc_rej_dismiss1',
    group_order_id: 'tok_OtherHall1',
    goods_name: '误点没拼的团',
    helper_pdd_nick: '测试拼友',
    reward_cards: 1,
    status: 'rejected',
    resubmit_count: 0,
    can_resubmit: true,
    needs_support: false,
    resolved_at: Math.floor(Date.now() / 1000) - 60,
  };
  await h.finish(1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_ux5', help_card_balance: 0, pdd_nick: '测试拼友' },
      owner_groups: [ownPlainGroup],
      pending_claims_by_group: {},
      my_submitted_claims: [rejectedClaim],
    },
  });

  // 刚冷启动时：异常红点计数为 1，且阻断弹窗弹出 rejected
  assert.equal(h.page.myActionableRejectedClaimsList.value.length, 1);
  assert.equal(h.page.claimResultModal.value.visible, true);
  assert.equal(h.page.claimResultModal.value.kind, 'rejected');

  // 点「我没拼过，忽略提醒」：立刻关闭弹窗并清空红点/异常列表，历史仍留着
  h.page.dismissClaimFromResultModal();
  assert.equal(h.page.claimResultModal.value.visible, false);
  assert.equal(h.page.myActionableRejectedClaimsList.value.length, 0);
  assert.equal(h.page.mySubmittedClaims.value.length, 1);
  assert.equal(h.page.isRejectedClaimDismissed(rejectedClaim), true);

  // 重载页面后仍保持忽略状态（不再重弹也不冒红点）
  const sc = h.session.scope();
  const reloadSeed = {
    pdd_gh_onboarding_v1: '20261209-v4',
    [`pdd_gh_dismissed_claims_v1::${sc}`]: h.context.localStorage.getItem(`pdd_gh_dismissed_claims_v1::${sc}`),
    [`pdd_gh_ack_claims_v1::${sc}`]: h.context.localStorage.getItem(`pdd_gh_ack_claims_v1::${sc}`),
  };
  const hReload = harness({ url: 'https://shop.test/group_help', saved: reloadSeed });
  hReload.session.saveUser(user('u_ux5', 'tok_ux5'));
  hReload.load('session', 'format', 'group_help');
  hReload.mounted[0]();
  await flush();
  await hReload.finish(0, {
    status: 'success',
    data: { items: [otherGroup, ownPlainGroup], total: 2, has_more: false, viewer_guard: { logged_in: true, uid: 'u_ux5', help_card_balance: 2 } },
  });
  await flush();
  await hReload.finish(1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_ux5', help_card_balance: 2, pdd_nick: '测试拼友' },
      owner_groups: [ownPlainGroup],
      pending_claims_by_group: {},
      my_submitted_claims: [rejectedClaim],
    },
  });
  assert.equal(hReload.page.myActionableRejectedClaimsList.value.length, 0);
  assert.equal(hReload.page.claimResultModal.value.visible, false);

  // 2.1 已处理/已忽略/已到账记录应降权退居次位，未处理记录保持高亮，纯CSS呼吸动画规则存在
  assert.equal(h.page.isClaimSettledForView({ status: 'confirmed' }), true);
  assert.equal(h.page.isClaimSettledForView({ status: 'closed' }), true);
  assert.equal(h.page.isClaimSettledForView({ status: 'pending' }), false);
  assert.equal(h.page.isClaimSettledForView(rejectedClaim), true);
  assert.equal(h.page.isClaimSettledForView({ ...rejectedClaim, claim_id: 'ghc_unacked' }), false);
  assert.ok(css.includes('@keyframes ghBreathe') && css.includes('.gh-mc-card.is-settled'));

  // 3. 大厅置顶「我的拼团」与下方「大家的拼团」并存：无论余额够不够，先弹确认100%成团，不够再引导下面免费攒卡；余额充足确认后弹24h必成+超时退卡说明
  assert.equal(h.page.hallOwnGroups.value.length, 1);
  assert.equal(h.page.hallOwnGroups.value[0].group_order_id, 'tok_OwnPlain1');
  assert.equal(h.page.items.value.length, 2, 'own group stays in real hall items list below');

  // 0 张卡点击使用必成卡 -> 先弹高吸引确认卡（100% 成团）-> 点确认后弹窗说明必成卡免费纯靠帮拼获得，点按钮去大厅
  h.page.requestSetGroupReward(ownPlainGroup, 1);
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.remainPeople, 2);
  await h.page.confirmSetGroupReward();
  assert.equal(h.page.rewardConfirmModal.value.visible, false);
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'insufficient_cards');
  assert.ok(h.page.actionDialog.value.note.includes('去大厅'));
  assert.ok(h.page.actionDialog.value.confirmText.includes('去大厅'));
  h.page.confirmActionDialog();
  assert.ok(String(h.page.toastMsg.value || '').includes('帮拼 1 单即可赚卡'));

  // 拥有 2 张卡后点确认 -> 调接口成功 -> 弹出 boost_success 告知 24 小时内 100% 成团（非秒成）及未成退卡承诺
  h.page.viewerGuard.value.help_card_balance = 2;
  h.page.requestSetGroupReward(ownPlainGroup, 1);
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  const boostReqIdx = h.requests.length;
  const boostP = h.page.confirmSetGroupReward();
  await flush();
  await h.finish(boostReqIdx, {
    status: 'success',
    data: { ...ownPlainGroup, has_custom_reward: true, reward_per_helper: 1, escrow_cards: 2 },
    viewer_guard: { logged_in: true, uid: 'u_ux5', help_card_balance: 0, help_card_frozen: 2 },
  });
  await flush();
  const hallRefreshIdx = h.requests.length - 1;
  assert.ok(h.requests[hallRefreshIdx].url.includes('/api/group_help/list'));
  await h.finish(hallRefreshIdx, {
    status: 'success',
    data: {
      items: [{ ...ownPlainGroup, has_custom_reward: true, reward_per_helper: 1 }, otherGroup],
      total: 2,
      has_more: false,
    },
  });
  await boostP;
  assert.equal(h.page.items.value[0].group_order_id, 'tok_OwnPlain1');
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'boost_success');
  assert.ok(h.page.actionDialog.value.body.includes('24 小时内 100% 成团'));
  assert.ok(h.page.actionDialog.value.note.includes('自动退回'));
  h.page.confirmActionDialog();
  assert.equal(h.page.actionDialog.value.visible, false);

  // 3.1 SSOT 阶梯加速文案与追加加卡流程（tier 1 -> 2 -> 3，全端三处保持一致）
  assert.equal((html.match(/gh-ho-upgrade-btn/g) || []).length, 3, 'all 3 own-group views expose unified speed-upgrade CTA');
  assert.equal(h.page.nextBoostTier({ reward_per_helper: 0 }), 1);
  assert.equal(h.page.nextBoostTier({ reward_per_helper: 1 }), 2);
  assert.equal(h.page.nextBoostTier({ reward_per_helper: 2 }), 3);
  assert.equal(h.page.nextBoostTier({ reward_per_helper: 3 }), 0);
  const boostedTier1 = { ...ownPlainGroup, has_custom_reward: true, reward_per_helper: 1, escrow_cards: 2 };
  assert.ok(h.page.boostActionMeta(boostedTier1).main.includes('极速成团'));
  assert.ok(h.page.boostStatusText(boostedTier1).includes('24小时必成'));
  h.page.viewerGuard.value.help_card_balance = 2;
  h.page.requestSetGroupReward(boostedTier1, 2);
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.tier, 2);
  assert.equal(h.page.rewardConfirmModal.value.needCards, 2);
  const upgReqIdx = h.requests.length;
  const upgP = h.page.confirmSetGroupReward();
  await flush();
  await h.finish(upgReqIdx, {
    status: 'success',
    data: { ...boostedTier1, reward_per_helper: 2, escrow_cards: 4 },
    viewer_guard: { logged_in: true, uid: 'u_ux5', help_card_balance: 0, help_card_frozen: 4 },
  });
  await flush();
  await h.finish(h.requests.length - 1, { status: 'success', data: { items: [], total: 0, has_more: false } });
  await upgP;
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'boost_success');
  assert.ok(h.page.actionDialog.value.title.includes('极速成团'));
  assert.ok(h.page.actionDialog.value.body.includes('抢着优先帮你拼'));
  h.page.confirmActionDialog();

  // 放卡前确认弹窗（弹窗 10）只能展示正向承诺，绝不能提前露出不成团退卡/退回话术
  const boostConfirmHtml = html.slice(html.indexOf('弹窗 10：'), html.indexOf('弹窗 11：'));
  assert.ok(boostConfirmHtml.includes('24 小时内 100% 拼成'));
  assert.equal(boostConfirmHtml.includes('没成团'), false);
  assert.equal(boostConfirmHtml.includes('退回'), false);
  assert.equal(boostConfirmHtml.includes('退卡'), false);

  // 4. 点置顶区「管理 ›」直达 我的 -> 我发的团；在「我的」里 0 卡点用必成卡同样能从去大厅按钮回到首页大厅
  h.page.openMyGroupsFromHall();
  assert.equal(h.page.filterMode.value, 'mine');
  assert.equal(h.page.mineSubTab.value, 'groups');
  h.page.requestSetGroupReward({ ...ownPlainGroup, group_order_id: 'tok_OwnInMine', has_custom_reward: false, escrow_cards: 0, remain_people: 1 }, 1);
  await h.page.confirmSetGroupReward();
  assert.equal(h.page.actionDialog.value.kind, 'insufficient_cards');
  const goHallIdx = h.requests.length;
  h.page.confirmActionDialog();
  assert.equal(h.page.filterMode.value, 'active');
  assert.ok(h.requests[goHallIdx] && h.requests[goHallIdx].url.includes('/api/group_help/list'));
});

test('180. group_help full-screen detail page, body scroll lock, boostActionMeta/hallCardCtaText SSOT, and 1-tap boost entry', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. 全屏原生详情页、顶栏返回、底部固定参团栏、主图展示、奖励激励条、大厅卡片档位视觉与非截断说明条
  for (const token of [
    'gh-detail-page',
    'gh-detail-nav',
    'gh-detail-back-btn',
    'gh-detail-scroll',
    'gh-detail-bottom-bar',
    'gh-detail-hero-box',
    'gh-detail-reward-strip',
    'gh-poster-close-btn',
    'data-boost-tier',
    'gh-ho-goods-row',
    'boostPublishedOwnGroup',
  ]) {
    assert.ok(html.includes(token), `group_help.html contains ${token}`);
  }
  assert.equal(html.includes('一键粘贴'), false);
  assert.equal(js.includes('clipboard.readText'), false);
  assert.ok(css.includes('.gh-detail-page') && css.includes('.gh-detail-nav') && css.includes('.gh-detail-bottom-bar'));
  assert.ok(css.includes('position: sticky;') && css.includes('.gh-filter-bar'));
  assert.ok(css.includes('white-space: normal;'));
  assert.ok(css.includes('.gh-card.is-boosted[data-boost-tier="2"]'));
  assert.ok(css.includes('@keyframes ghWarmGlow'));
  assert.equal(/@media\s*\(\s*min-width:/i.test(css), false);

  const rootMatch = css.match(/:root\s*\{([\s\S]*?)\}/);
  assert.ok(rootMatch, ':root exists');
  const definedVars = new Set([...rootMatch[1].matchAll(/(--[a-z0-9-]+)\s*:/gi)].map(m => m[1]));
  const undefinedVars = [...new Set([...css.matchAll(/var\(\s*(--[a-z0-9-]+)/gi)].map(m => m[1]).filter(v => !definedVars.has(v)))];
  assert.deepEqual(undefinedVars, []);

  // 2. 运行态：openDetail 锁定 body 滚动，closeDetail / popstate / goToHallForCards / unmount 均正确恢复
  const h = harness({ url: 'https://shop.test/group_help', saved: { pdd_gh_onboarding_v1: '20261209-v4' } });
  h.context.document.body.style = {};
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: true, uid: 'u_180', help_card_balance: 3 } } });

  const otherGroup = {
    group_order_id: 'tok_Other180',
    goods_name: '维达抽纸',
    group_price: '19.9',
    remain_people: 1,
    remaining_seconds: 1800,
    group_status: 'active',
    share_code: 'code180',
    has_custom_reward: true,
    reward_per_helper: 2,
    help_reward_cards: 2,
  };
  const ownPlainGroup = {
    group_order_id: 'tok_Own180',
    goods_name: '蓝月亮洗衣液',
    group_price: '29.9',
    remain_people: 2,
    remaining_seconds: 3600,
    group_status: 'active',
    parse_status: 'parsed',
    is_owner: true,
    has_custom_reward: false,
    reward_per_helper: 0,
    help_reward_cards: 0,
  };

  h.page.openDetail(otherGroup);
  assert.equal(h.context.document.body.style.overflow, 'hidden');
  h.page.closeDetail();
  assert.equal(h.context.document.body.style.overflow, '');

  // popstate 返回键关闭详情并解除滚动锁定
  h.page.openDetail(otherGroup);
  assert.equal(h.context.document.body.style.overflow, 'hidden');
  h.fire('popstate', {});
  assert.equal(h.page.selectedGroup.value, null);
  assert.equal(h.context.document.body.style.overflow, '');

  // 3. SSOT 分档文案与大厅按钮激励文案（新人 0~1 张卡对差 2~5 人团首单只需 1 张，系统补齐最多 4 张；已有足额卡或老用户按差几人×档位）
  h.page.viewerGuard.value = { ...h.page.viewerGuard.value, help_card_balance: 1, has_used_help_card: false, first_card_boost_eligible: true };
  assert.deepEqual({ ...h.page.boostActionMeta({ remain_people: 2, reward_per_helper: 0 }) }, {
    tier: 1,
    need: 1,
    main: '⚡ 用必成卡 · 24小时必成',
    pill: '首单用1张 ›',
  });
  assert.deepEqual({ ...h.page.boostActionMeta({ remain_people: 5, reward_per_helper: 0 }) }, {
    tier: 1,
    need: 1,
    main: '⚡ 用必成卡 · 24小时必成',
    pill: '首单用1张 ›',
  });
  assert.deepEqual({ ...h.page.boostActionMeta({ remain_people: 6, reward_per_helper: 0 }) }, {
    tier: 1,
    need: 2,
    main: '⚡ 用必成卡 · 24小时必成',
    pill: '首单用2张 ›',
  });
  h.page.viewerGuard.value = { ...h.page.viewerGuard.value, has_used_help_card: true, first_card_boost_eligible: false };
  assert.deepEqual({ ...h.page.boostActionMeta({ remain_people: 2, reward_per_helper: 0 }) }, {
    tier: 1,
    need: 2,
    main: '⚡ 用必成卡 · 24小时必成',
    pill: '用2张 ›',
  });
  assert.deepEqual({ ...h.page.boostActionMeta({ remain_people: 2, reward_per_helper: 1, escrow_cards: 2 }) }, {
    tier: 2,
    need: 2,
    main: '🚀 极速成团 · 抢着帮你拼',
    pill: '再加2张 ›',
  });
  assert.deepEqual({ ...h.page.boostActionMeta({ remain_people: 2, reward_per_helper: 2, escrow_cards: 4 }) }, {
    tier: 3,
    need: 2,
    main: '👑 最高加速 · 全场最快抢拼',
    pill: '再加2张 ›',
  });
  assert.equal(h.page.boostActionMeta({ remain_people: 2, reward_per_helper: 3 }), null);

  assert.equal(h.page.hallCardCtaText({ group_order_id: 'tok_P1', help_reward_cards: 0 }), '复制口令');
  assert.equal(h.page.hallCardCtaText({ group_order_id: 'tok_P2', h5_join_url: 'https://mobile.yangkeduo.com/a', help_reward_cards: 0 }), '去参团');
  assert.equal(h.page.hallCardCtaText({ group_order_id: 'tok_C1', help_reward_cards: 1 }), '帮拼领卡');
  assert.equal(h.page.hallCardCtaText({ group_order_id: 'tok_C2', help_reward_cards: 2 }), '抢拼得2张卡');
  assert.equal(h.page.hallCardCtaText({ group_order_id: 'tok_Own180', help_reward_cards: 2, is_owner: true }), '复制口令');

  // 4. 发团完成弹窗一键用卡（boostPublishedOwnGroup）直接拉起确认用卡弹窗
  h.page.openUploadResultModal(ownPlainGroup);
  assert.equal(h.page.uploadResultModal.value.visible, true);
  h.page.boostPublishedOwnGroup();
  assert.equal(h.page.uploadResultModal.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_Own180');
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.tier, 1);
  h.page.closeRewardConfirmModal();

  // goToHallForCards 与卸载时均恢复 body 滚动锁定
  h.page.openDetail(ownPlainGroup);
  assert.equal(h.context.document.body.style.overflow, 'hidden');
  h.page.goToHallForCards();
  assert.equal(h.context.document.body.style.overflow, '');

  h.page.openDetail(ownPlainGroup);
  assert.equal(h.context.document.body.style.overflow, 'hidden');
  h.unmounted[0]();
  assert.equal(h.context.document.body.style.overflow, '');
});

test('181. group_help fixes scroll-lock leaks, owner quota bleed, guest/auth continuity, popstate stack, single-btn layout, and grace claim', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');

  // 1. 静态回归契约：废弃 preview 删除、版本号全升、单按钮样式、我的页防双红框、Toast 防重叠、查看详情恢复
  assert.equal(fs.existsSync(path.resolve(root, '..', 'onboarding_preview', 'index.html')), false);
  assert.ok(html.includes('v-if="myActionableRejectedClaimsList.length > 0 && mineSubTab !== \'claims\'"'));
  assert.ok(html.includes('v-if="toastMsg && !claimResultModal.visible"'));
  assert.ok(html.includes(':class="{ \'is-single\': !actionDialog.cancelText }"'));
  assert.ok(html.includes('<button class="gh-btn-secondary" @click="viewPublishedOwnGroup">查看详情</button>'));
  assert.ok(html.includes('effectiveClaimRewardCards(selectedGroup) > 0'));
  assert.ok(css.includes('.gh-dialog-actions.is-single'));

  // 2. 滚动锁多路关闭零泄漏 + 继续逛大厅回大厅 + 清除搜索词 + 团长看自己团不烧推荐配额 + 单买备选分层
  const h = harness({ url: 'https://shop.test/group_help' });
  h.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
  h.context.document.documentElement.style = {};
  h.context.document.body.style = {};
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: false, help_card_balance: 0 } } });

  const guestOwn = {
    group_order_id: 'tok_GuestOwn181',
    goods_name: '维达抽纸24包',
    group_price: 19.9,
    remain_people: 2,
    remaining_seconds: 3600,
    group_status: 'active',
    parse_status: 'parsed',
    is_owner: false,
    owner_token: 'ot_guest181',
    has_custom_reward: false,
  };
  h.page.myGroups.value = [guestOwn];
  assert.equal(h.page.hallOwnGroups.value.length, 1, 'guest owner with owner_token appears in hallOwnGroups');
  h.page.filterMode.value = 'almost';
  assert.equal(h.page.hallOwnGroups.value.length, 0, 'almost tab omits remain_people > 1 own groups');
  h.page.filterMode.value = 'active';

  // 团长打开自己的团不发 /api/goods/list 或 /api/home/search
  const ownOpenReqStart = h.requests.length;
  h.page.openDetail(guestOwn);
  await flush();
  assert.equal(h.requests.slice(ownOpenReqStart).filter(r => r.url.startsWith('/api/goods/list') || r.url.startsWith('/api/home/search')).length, 0);
  assert.equal(h.context.document.documentElement.style.overflow, 'hidden');
  assert.equal(h.context.document.body.style.overflow, 'hidden');

  // 免登录 0 卡用户点确认使用必成卡 -> 不弹登录窗，直接弹还差 1 张卡提示去大厅帮拼赚卡
  h.page.requestSetGroupReward(guestOwn, 1);
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.needCards, 1);
  await h.page.confirmSetGroupReward();
  assert.equal(h.page.rewardConfirmModal.value.visible, false);
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'insufficient_cards');

  // popstate 弹出详情唯一的 ?gid= 历史槽位时，同步关闭叠开的本地弹窗与详情并释放滚动锁，避免 URL 退回 /group_help 后详情层残留失步
  h.fire('popstate', {});
  assert.equal(h.page.actionDialog.value.visible, false);
  assert.equal(h.page.selectedGroup.value, null);
  assert.equal(h.context.document.documentElement.style.overflow, '');
  assert.equal(h.context.document.body.style.overflow, '');

  // 买家打开高溢价同款团 (>1.15x) -> 诚实提示「单买备选」
  const buyerGroup = {
    group_order_id: 'tok_Buyer181',
    goods_name: '贝贝南瓜5斤',
    group_price: 4.72,
    remain_people: 1,
    remaining_seconds: 1800,
    group_status: 'active',
    parse_status: 'parsed',
    help_reward_cards: 1,
    share_code: 'CODE181',
  };
  const buyerReqStart = h.requests.length;
  h.page.openDetail(buyerGroup);
  await flush();
  const goodsReqIdx = h.requests.findIndex((r, i) => i >= buyerReqStart && r.url.startsWith('/api/goods/list'));
  assert.ok(goodsReqIdx >= buyerReqStart);
  await h.finish(goodsReqIdx, {
    status: 'success',
    data: [{ item_code: 'p1_NANGUA', name: '贝贝南瓜5斤装新鲜板栗味', price: 6.8 }],
  });
  assert.equal(h.page.similarDealsBanner.value.badge, '单买备选');
  assert.ok(h.page.similarDealsBanner.value.title.includes('可直接领券单买'));

  // 游客点击参团并从 returnClaimModal 点领卡 -> 免登录直达该团领卡框
  h.page.copyGroupToken(buyerGroup);
  await flush();
  h.page.returnClaimModal.value = { visible: true, group: { ...buyerGroup } };
  h.page.confirmReturnClaimModal();
  assert.equal(h.page.claimModal.value.visible, true);
  assert.equal(h.page.claimModal.value.group.group_order_id, 'tok_Buyer181');
  h.page.closeClaimModal();
  h.page.closeDetail();

  // 打开详情 -> 弹出 claim_success -> 点遮罩(closeActionDialog(false))原地关闭不踢页，点「继续逛大厅」(closeActionDialog(true))才关闭详情回大厅
  h.page.openDetail(buyerGroup);
  h.page.openActionDialog({ kind: 'claim_success', title: '✅ 已提交核对', cancelText: '继续逛大厅', confirmText: '去「我的拼团」看进度' });
  h.page.closeActionDialog(false);
  assert.equal(h.page.actionDialog.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_Buyer181');
  h.page.openActionDialog({ kind: 'claim_success', title: '✅ 已提交核对', cancelText: '继续逛大厅', confirmText: '去「我的拼团」看进度' });
  h.page.closeActionDialog(true);
  assert.equal(h.page.selectedGroup.value, null);
  assert.equal(h.page.filterMode.value, 'active');
  assert.equal(h.context.document.body.style.overflow, '');

  h.page.openDetail(buyerGroup);
  h.page.openActionDialog({ kind: 'claim_success', title: '✅ 已提交核对', cancelText: '继续逛大厅', confirmText: '去「我的」看进度' });
  await h.page.confirmActionDialog();
  assert.equal(h.page.selectedGroup.value, null);
  assert.equal(h.page.filterMode.value, 'mine');
  assert.equal(h.context.document.body.style.overflow, '');

  // 搜索空结果状态点 goToHallForCards 会清空旧关键词
  h.page.keyword.value = '不存在的词';
  h.page.activeKeyword.value = '不存在的词';
  h.page.goToHallForCards();
  assert.equal(h.page.keyword.value, '');
  assert.equal(h.page.activeKeyword.value, '');

  // 满员 30 分钟宽限期补卡检测（仅对曾点击过的买家生效）
  const graceFullGroup = {
    group_order_id: 'tok_Buyer181',
    goods_name: '贝贝南瓜5斤',
    group_status: 'full',
    remain_people: 0,
    remaining_seconds: 1800,
    help_reward_cards: 0,
    grace_reward_cards: 2,
    full_claim_grace_active: true,
  };
  assert.equal(h.page.effectiveClaimRewardCards(graceFullGroup), 2);
  assert.equal(h.page.effectiveClaimRewardCards({ ...graceFullGroup, group_order_id: 'tok_NeverClicked181' }), 0);

  // 放大看海报时即使底层有 claimResultModal，ESC 仍优先关闭海报大图
  h.page.claimResultModal.value = { visible: true, kind: 'confirmed', claim: { claim_id: 'c181', reward_cards: 1 } };
  h.page.openFullPoster('https://img.test/p.png');
  h.fire('keydown', { key: 'Escape' });
  assert.equal(h.page.fullPosterUrl.value, '');

  // 3. Chromium History Manipulation Intervention 防误退测试（popstate 内绝不再 pushState，连按两次返回留在 /group_help）
  const hHist = harness({ url: 'https://shop.test/group_help' });
  hHist.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
  const histStack = [{ url: '/?tab=user', skippable: false }, { url: '/group_help', skippable: false }];
  let histIdx = 1;
  let inPopstate = false;
  let pushInPopstateCount = 0;
  hHist.context.history = {
    get length() { return histStack.length; },
    pushState(_state, _title, nextUrl) {
      if (inPopstate) pushInPopstateCount += 1;
      histStack.splice(histIdx + 1);
      histStack.push({ url: nextUrl || histStack[histIdx].url, skippable: inPopstate });
      histIdx = histStack.length - 1;
    },
    replaceState(_state, _title, nextUrl) {
      histStack[histIdx] = { url: nextUrl || histStack[histIdx].url, skippable: false };
    },
    back() {
      do { histIdx -= 1; } while (histIdx > 0 && histStack[histIdx].skippable);
      inPopstate = true;
      try { hHist.fire('popstate', {}); } finally { inPopstate = false; }
    },
  };
  hHist.load('session', 'format', 'group_help');
  hHist.mounted[0]();
  await flush();
  await hHist.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  const histGroup = {
    group_order_id: 'tok_Hist181',
    goods_name: '测试维达抽纸',
    group_price: 9.9,
    remain_people: 1,
    remaining_seconds: 1800,
    group_status: 'active',
    parse_status: 'parsed',
    help_reward_cards: 1,
  };
  hHist.page.openDetail(histGroup);
  hHist.page.openClaimModal(histGroup);
  hHist.context.history.back();
  assert.equal(hHist.page.claimModal.value.visible, false);
  assert.equal(hHist.page.selectedGroup.value.group_order_id, 'tok_Hist181');
  assert.equal(pushInPopstateCount, 0, 'never calls pushState inside popstate handler');
  hHist.context.history.back();
  assert.equal(hHist.page.selectedGroup.value, null);
  assert.equal(histStack[histIdx].url, '/group_help', 'second back lands cleanly on /group_help instead of escaping');

  // 主动关闭 claimModal 后再按返回同样干净落回 /group_help
  hHist.page.openDetail(histGroup);
  hHist.page.openClaimModal(histGroup);
  hHist.page.closeClaimModal();
  assert.equal(hHist.page.claimModal.value.visible, false);
  hHist.context.history.back();
  assert.equal(hHist.page.selectedGroup.value, null);
  assert.equal(histStack[histIdx].url, '/group_help');

  // 4. openDeepLinkedGroup 放行已点击用户的满员 30 分钟宽限期补卡 & 已有 my_claim 回显，同时拦截未点击游客
  const hDeepGrace = harness({
    url: 'https://shop.test/group_help?gid=tok_GraceDeep181',
    saved: {
      pdd_gh_onboarding_v1: '20261209-v4',
      pdd_gh_clicked_gids_v1: JSON.stringify({ tok_GraceDeep181: Math.floor(Date.now() / 1000) }),
    },
  });
  hDeepGrace.load('session', 'format', 'group_help');
  hDeepGrace.mounted[0]();
  await flush();
  const deepListIdx1 = hDeepGrace.requests.findIndex(r => r.url.startsWith('/api/group_help/list'));
  const deepDetIdx1 = hDeepGrace.requests.findIndex(r => r.url.includes('/api/group_help/detail/tok_GraceDeep181'));
  assert.ok(deepDetIdx1 >= 0);
  await hDeepGrace.finish(deepListIdx1, { status: 'success', data: { items: [], total: 0, has_more: false } });
  await hDeepGrace.finish(deepDetIdx1, {
    status: 'success',
    data: {
      group_order_id: 'tok_GraceDeep181',
      goods_name: '宽限期满员维达纸',
      group_status: 'full',
      remain_people: 0,
      remaining_seconds: 1800,
      parse_status: 'parsed',
      help_reward_cards: 0,
      full_claim_grace_active: true,
      grace_reward_cards: 1,
    },
    my_claim: null,
  });
  assert.equal(hDeepGrace.page.selectedGroup.value.group_order_id, 'tok_GraceDeep181');
  assert.equal(hDeepGrace.page.effectiveClaimRewardCards(hDeepGrace.page.selectedGroup.value), 1);

  const hDeepUnclicked = harness({
    url: 'https://shop.test/group_help?gid=tok_GraceDeep181',
    saved: { pdd_gh_onboarding_v1: '20261209-v4' },
  });
  hDeepUnclicked.load('session', 'format', 'group_help');
  hDeepUnclicked.mounted[0]();
  await flush();
  await hDeepUnclicked.finish(
    hDeepUnclicked.requests.findIndex(r => r.url.startsWith('/api/group_help/list')),
    { status: 'success', data: { items: [], total: 0, has_more: false } }
  );
  await hDeepUnclicked.finish(
    hDeepUnclicked.requests.findIndex(r => r.url.includes('/api/group_help/detail/tok_GraceDeep181')),
    {
      status: 'success',
      data: {
        group_order_id: 'tok_GraceDeep181',
        goods_name: '宽限期满员维达纸',
        group_status: 'full',
        remain_people: 0,
        remaining_seconds: 1800,
        parse_status: 'parsed',
        help_reward_cards: 0,
        full_claim_grace_active: true,
        grace_reward_cards: 1,
      },
      my_claim: null,
    }
  );
  assert.equal(hDeepUnclicked.page.selectedGroup.value, null);
  assert.ok(hDeepUnclicked.page.toastMsg.value.includes('拼满或已结束'));

  const hDeepMyClaim = harness({
    url: 'https://shop.test/group_help?gid=tok_MyClaimDeep181',
    saved: { pdd_gh_onboarding_v1: '20261209-v4' },
  });
  hDeepMyClaim.load('session', 'format', 'group_help');
  hDeepMyClaim.mounted[0]();
  await flush();
  await hDeepMyClaim.finish(
    hDeepMyClaim.requests.findIndex(r => r.url.startsWith('/api/group_help/list')),
    { status: 'success', data: { items: [], total: 0, has_more: false } }
  );
  await hDeepMyClaim.finish(
    hDeepMyClaim.requests.findIndex(r => r.url.includes('/api/group_help/detail/tok_MyClaimDeep181')),
    {
      status: 'success',
      data: {
        group_order_id: 'tok_MyClaimDeep181',
        goods_name: '已交领卡的满员团',
        group_status: 'full',
        remain_people: 0,
        remaining_seconds: 1800,
        parse_status: 'parsed',
        help_reward_cards: 0,
        full_claim_grace_active: false,
        grace_reward_cards: 0,
      },
      my_claim: { claim_id: 'cl_deep181', group_order_id: 'tok_MyClaimDeep181', status: 'pending', helper_pdd_nick: '测试拼友' },
    }
  );
  assert.equal(hDeepMyClaim.page.selectedGroup.value.group_order_id, 'tok_MyClaimDeep181');
  assert.equal(hDeepMyClaim.page.mySubmittedClaims.value[0].claim_id, 'cl_deep181');

  // 5. 免登录 0 卡团长点用卡 -> 不弹登录弹窗，直接引导去大厅帮拼 1 单赚卡
  const hBoost = harness({ url: 'https://shop.test/group_help' });
  hBoost.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
  hBoost.load('session', 'format', 'group_help');
  hBoost.mounted[0]();
  await flush();
  await hBoost.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: false, help_card_balance: 0 } } });
  const ownerPlain = {
    group_order_id: 'tok_BoostCont181',
    goods_name: '续接测试纸巾',
    group_price: 12.9,
    remain_people: 2,
    remaining_seconds: 3600,
    group_status: 'active',
    parse_status: 'parsed',
    owner_token: 'ot_boost181',
    reward_per_helper: 0,
    has_custom_reward: false,
  };
  hBoost.page.myGroups.value = [ownerPlain];
  hBoost.page.requestSetGroupReward(ownerPlain, 1);
  assert.equal(hBoost.page.rewardConfirmModal.value.needCards, 1);
  await hBoost.page.confirmSetGroupReward();
  assert.equal(hBoost.page.actionDialog.value.visible, true);
  assert.equal(hBoost.page.actionDialog.value.kind, 'insufficient_cards');
});

test('detail snapshot sync preserves and resets card display_price on expiration or upstream price drift', async () => {
  const dumpSession = storageObj => {
    const out = {};
    for (const k of [
      'easy_shop_return_state:guest',
      'easy_shop_search_state:guest',
      'easy_shop_bfcache_sync:guest',
      'current_goods_summary:guest:p1_DP_1',
    ]) {
      const v = storageObj.getItem(k);
      if (v !== null) out[k] = v;
    }
    return out;
  };

  // 1. 首页卡片展示攻略价 display_price=9.9，官方价 price=19.9
  const hApp = harness({ url: 'https://shop.test/' });
  hApp.load('app');
  const boot = hApp.mounted[0]();
  await flush();
  await hApp.finish(0, { status: 'success', data: platformFixtures });
  await hApp.finish(1, {
    status: 'success',
    data: [{
      item_code: 'p1_DP_1',
      platform: 'pdd',
      name: '测试抽纸',
      price: 19.9,
      display_price: 9.9,
      price_label: '攻略价',
      compare_price: 19.9,
      original_price: 25.9,
      coupon_amount: 0,
      has_coupon: false,
      image_url: 'https://img.test/dp1.jpg',
    }],
    has_more: false,
  });
  await boot;

  hApp.page.openGoodsDetail(hApp.page.goodsList.value[0]);
  const shared1 = dumpSession(hApp.context.sessionStorage);

  // 2A. 数据库详情返回线报已失效 (display_price 恢复为 19.9，price_label='特惠') -> 同步回外层列表
  const hDetailExp = harness({ url: 'https://shop.test/detail?item=p1_DP_1', sessionSaved: shared1 });
  hDetailExp.load('detail');
  const initExp = hDetailExp.mounted[0]();
  await hDetailExp.finish(0, {
    status: 'success',
    data: {
      item_code: 'p1_DP_1',
      platform: 'pdd',
      name: '测试抽纸',
      price: 19.9,
      display_price: 19.9,
      price_label: '特惠',
      compare_price: 0,
      original_price: 19.9,
      coupon_amount: 0,
      has_coupon: false,
      image_url: 'https://img.test/dp1.jpg',
      carousel_images: ['https://img.test/dp1.jpg'],
      deal_tip: { is_deal_tip: false, deal_price: 9.9 },
    },
  });
  await initExp;
  assert.equal(hDetailExp.page.goods.value.price, 19.9);
  assert.equal(hDetailExp.page.goods.value.display_price, 19.9);

  hApp.context.sessionStorage.setItem('easy_shop_bfcache_sync:guest', hDetailExp.context.sessionStorage.getItem('easy_shop_bfcache_sync:guest'));
  hApp.fire('pageshow', { persisted: true });
  assert.equal(hApp.page.goodsList.value[0].display_price, 19.9);
  assert.equal(hApp.page.goodsList.value[0].price_label, '特惠');
  assert.equal(hApp.page.goodsList.value[0].compare_price, 0);

  // 2B. 上游实时详情返回涨价 29.9（不含 display_price 字段）-> Fail-Closed 重置外层卡片为 29.9 / '特惠'
  const hDetailLive = harness({ url: 'https://shop.test/detail?item=p1_DP_1', sessionSaved: shared1 });
  hDetailLive.load('detail');
  const initLive = hDetailLive.mounted[0]();
  await hDetailLive.finish(0, {
    status: 'success',
    data: {
      item_code: 'p1_DP_1',
      platform: 'pdd',
      name: '测试抽纸',
      price: 29.9,
      original_price: 29.9,
      coupon_amount: 0,
      has_coupon: false,
      image_url: 'https://img.test/dp1.jpg',
      carousel_images: ['https://img.test/dp1.jpg'],
    },
  });
  await initLive;
  assert.equal(hDetailLive.page.goods.value.price, 29.9);
  assert.equal(hDetailLive.page.goods.value.display_price, 29.9);
  assert.equal(hDetailLive.page.goods.value.price_label, '特惠');

  hApp.context.sessionStorage.setItem('easy_shop_bfcache_sync:guest', hDetailLive.context.sessionStorage.getItem('easy_shop_bfcache_sync:guest'));
  hApp.fire('pageshow', { persisted: true });
  assert.equal(hApp.page.goodsList.value[0].price, 29.9);
  assert.equal(hApp.page.goodsList.value[0].display_price, 29.9);
  assert.equal(hApp.page.goodsList.value[0].price_label, '特惠');
  assert.equal(hApp.page.goodsList.value[0].compare_price, 0);
});

test('group_help fixes refreshMyGroups auth header, account-token expiry reset, modal history hygiene, and remain regex parity', async () => {
  const pushCalls = [];
  const replaceCalls = [];
  let backCalls = 0;
  const h = harness({
    url: 'https://shop.test/group_help',
    saved: {
      pdd_gh_onboarding_v1: '20261209-v4',
      pdd_gh_account_token_v1: 'tok_init_183',
      pdd_gh_my_groups_v1: JSON.stringify([
        {
          group_order_id: 'tok_Pending183',
          goods_name: '待识别海报团',
          parse_status: 'pending',
          group_status: 'active',
          remaining_seconds: 80000,
        },
        {
          group_order_id: 'tok_Parsed183',
          goods_name: '已解析拼团',
          parse_status: 'parsed',
          group_status: 'active',
          remaining_seconds: 80000,
          expires_at: Math.floor(Date.now() / 1000) + 80000,
        },
      ]),
    },
  });
  h.context.history.pushState = (s, t, u) => pushCalls.push(u);
  h.context.history.replaceState = (s, t, u) => replaceCalls.push(u);
  h.context.history.back = () => { backCalls += 1; };
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();

  // 1. onMounted 只对 pending 团发 /detail（不触发已解析团 N+1 风暴），且携带 Bearer token 保留 is_owner
  const detailReqs = h.requests.filter(r => r.url.startsWith('/api/group_help/detail/'));
  assert.equal(detailReqs.length, 1);
  assert.equal(detailReqs[0].url, '/api/group_help/detail/tok_Pending183');
  assert.equal(detailReqs[0].options.headers.Authorization, 'Bearer tok_init_183');
  const centerReqs = h.requests.filter(r => r.url === '/api/group_help/my_center');
  assert.equal(centerReqs.length, 1);

  // 2. smartParsePddShareText 与后端正则对齐，支持「差2人」简写
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'H:/⇥Parity183⇤ 12.8元拼团购买维达抽纸，差2人';
  h.page.onTextShareInput();
  assert.equal(h.page.textSubmitModal.value.remain_people, 2);
  assert.equal(h.page.textSubmitModal.value.group_price, '12.8');
  assert.equal(pushCalls.length, 1);

  // 3. 发布成功直接进详情复用当前 history 槽位（replaceState），不泄漏 pushState 层数
  h.page.confirmTextShareStep();
  const subIdx = h.requests.length;
  const subP = h.page.submitTextGroupForm();
  await flush();
  await h.finish(subIdx, {
    status: 'success',
    is_new: true,
    data: {
      group_order_id: 'tok_Parity183',
      goods_name: '维达抽纸',
      group_price: 12.8,
      remain_people: 2,
      remaining_seconds: 86400,
      group_status: 'active',
      parse_status: 'parsed',
      is_owner: true,
    },
  });
  await subP;
  assert.equal(pushCalls.length, 1, 'openDetail after submit reuses modal history slot without leaking');
  assert.ok(replaceCalls.some(u => u === '/group_help?gid=tok_Parity183'));
  h.page.closeDetail();
  assert.equal(backCalls, 1);

  // 4. 初始账号 token 失效时，clearExpiredAuth 同步清空内存态 mySubmittedClaims/pendingClaimsByGroup
  h.page.mySubmittedClaims.value = [{ claim_id: 'c_old', group_order_id: 'tok_Old', status: 'pending' }];
  h.page.pendingClaimsByGroup.value = { tok_Parity183: [{ claim_id: 'c_own' }] };
  const expIdx = h.requests.length;
  const expP = h.page.fetchGroups(true);
  await flush();
  await h.finish(expIdx, {
    status: 'success',
    data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: false, token_expired: true } },
  });
  await expP;
  assert.equal(h.context.localStorage.getItem('pdd_gh_account_token_v1'), null);
  assert.equal(h.page.mySubmittedClaims.value.length, 0);
  assert.equal(Object.keys(h.page.pendingClaimsByGroup.value).length, 0);
});

test('184. group_help zero-login end-to-end newbie flow: publish->1-card boost modal->earn->claim without login->1-tap boost 3-seat group', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  assert.equal(html.includes('登录后保存必成卡'), false, 'mine card removes login wall');
  assert.ok(html.includes('24小时内 100% 必成'));
  assert.ok(html.includes('首单用 ') && html.includes('系统补齐'));

  const h = harness({ url: 'https://shop.test/group_help' });
  h.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();
  const hallStarterGroup = {
    group_order_id: 'tok_HallEarn184',
    goods_name: '维达抽纸18包',
    group_price: 15.9,
    remain_people: 1,
    total_people: 2,
    remaining_seconds: 50000,
    group_status: 'active',
    parse_status: 'parsed',
    share_code: 'HallEarn184',
    share_text: 'H:/⇥HallEarn184⇤ 15.9元拼团购买维达抽纸18包',
    help_reward_cards: 1,
    is_starter_reward: true,
    has_custom_reward: false,
  };
  await h.finish(0, {
    status: 'success',
    data: { items: [hallStarterGroup], total: 1, has_more: false, viewer_guard: { logged_in: false, help_card_balance: 0, has_used_help_card: false, first_card_boost_eligible: true } },
  });

  // 1. 新人免登录发一个差 3 人的团 -> 静默保存游客令牌（不污染主站 easy_shop_token），并立刻弹出「用 1 张必成卡 · 24小时内 100% 必成」弹窗
  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'H:/⇥OwnNew184⇤ 29.9元拼团购买德佑湿厕纸8包，仅剩3个名额';
  h.page.confirmTextShareStep();
  const pubIdx = h.requests.length;
  const pubP = h.page.submitTextGroupForm();
  await flush();
  const ownGroup = {
    group_order_id: 'tok_OwnNew184',
    goods_name: '德佑湿厕纸8包',
    group_price: 29.9,
    remain_people: 3,
    total_people: 4,
    remaining_seconds: 86400,
    group_status: 'active',
    parse_status: 'parsed',
    is_owner: true,
    reward_per_helper: 0,
    escrow_cards: 0,
    has_custom_reward: false,
  };
  await h.finish(pubIdx, {
    status: 'success',
    is_new: true,
    owner_token: 'ot_184',
    auth_token: 'u_tok_184',
    viewer_guard: { logged_in: true, uid: 'u_new184', help_card_balance: 0, has_used_help_card: false, first_card_boost_eligible: true },
    data: ownGroup,
  });
  const listAfterPub = h.requests.findIndex((r, i) => i > pubIdx && r.url.startsWith('/api/group_help/list'));
  if (listAfterPub >= 0) await h.finish(listAfterPub, { status: 'success', data: { items: [hallStarterGroup], total: 1, has_more: false } });
  await pubP;

  assert.equal(h.context.localStorage.getItem('easy_shop_token'), 'u_tok_184');
  assert.equal(h.context.localStorage.getItem('pdd_gh_account_token_v1'), null, 'unified single sitewide token replaces legacy parallel guest token');
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.fromPublish, true);
  assert.equal(h.page.rewardConfirmModal.value.isFirstBoost, true);
  assert.equal(h.page.rewardConfirmModal.value.needCards, 1);

  // 2. 新人点击使用必成卡（当前 0 张） -> 不弹登录，直接复用「还差 1 张必成卡」弹窗并引导去大厅帮拼
  await h.page.confirmSetGroupReward();
  assert.equal(h.page.actionDialog.value.visible, true);
  assert.equal(h.page.actionDialog.value.kind, 'insufficient_cards');
  await h.page.confirmActionDialog();
  assert.equal(h.page.selectedGroup.value, null);
  assert.equal(h.page.filterMode.value, 'active');
  await h.finish(h.requests.length - 1, { status: 'success', data: { items: [hallStarterGroup], total: 1, has_more: false } });

  // 3. 大厅去帮别人拼 1 单 -> 回来直接免登录填拼多多名字提交领卡
  h.page.openDetail(hallStarterGroup);
  const cIdx = h.requests.length;
  h.page.copyGroupToken(hallStarterGroup);
  await flush();
  await h.finish(cIdx, { status: 'success', data: { ...hallStarterGroup, click_count: 1 } });
  h.page.requestClaimHelpCard(hallStarterGroup);
  assert.equal(h.page.claimModal.value.visible, true);
  h.page.claimModal.value.pdd_nick = '小美拼单184';
  const clIdx = h.requests.length;
  const clP = h.page.submitClaimHelpCard();
  await flush();
  assert.equal(h.requests[clIdx].options.headers.Authorization, 'Bearer u_tok_184');
  await h.finish(clIdx, {
    status: 'success',
    claim: { claim_id: 'ghc_184', group_order_id: 'tok_HallEarn184', goods_name: '维达抽纸18包', helper_pdd_nick: '小美拼单184', reward_cards: 1, status: 'pending' },
    data: { ...hallStarterGroup, pending_claim_count: 1 },
    viewer_guard: { logged_in: true, uid: 'u_new184', help_card_balance: 0, has_used_help_card: false, first_card_boost_eligible: true, pdd_nick: '小美拼单184' },
  });
  await clP;
  h.page.closeActionDialog();
  const hallBack = h.requests.findLastIndex(r => r.url.startsWith('/api/group_help/list'));
  if (hallBack >= 0 && !h.requests[hallBack].settled) {
    await h.finish(hallBack, { status: 'success', data: { items: [hallStarterGroup], total: 1, has_more: false } });
  }

  // 4. 自动审核通过到账 +1 张卡 -> 到账弹窗点「用必成卡」一步拉起自己差 3 人团的 1 卡确认窗 -> 扣 1 张全团必成
  h.page.viewerGuard.value = { ...h.page.viewerGuard.value, help_card_balance: 1 };
  h.page.claimResultModal.value = {
    visible: true,
    kind: 'confirmed',
    claim: { claim_id: 'ghc_184', goods_name: '维达抽纸18包', reward_cards: 1, status: 'confirmed' },
  };
  h.page.goBoostOwnGroupFromResult();
  assert.equal(h.page.claimResultModal.value.visible, false);
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_OwnNew184');
  assert.equal(h.page.rewardConfirmModal.value.visible, true);
  assert.equal(h.page.rewardConfirmModal.value.needCards, 1);

  const rewIdx = h.requests.length;
  const rewP = h.page.confirmSetGroupReward();
  await flush();
  assert.equal(h.requests[rewIdx].url, '/api/group_help/reward/tok_OwnNew184');
  assert.equal(h.requests[rewIdx].options.headers.Authorization, 'Bearer u_tok_184');
  await h.finish(rewIdx, {
    status: 'success',
    frozen_delta: 1,
    data: { ...ownGroup, reward_per_helper: 1, escrow_cards: 3, help_reward_cards: 1, has_custom_reward: true },
    viewer_guard: { logged_in: true, uid: 'u_new184', help_card_balance: 0, help_card_frozen: 1, has_used_help_card: true, first_card_boost_eligible: false },
  });
  const listAfterRew = h.requests.findIndex((r, i) => i > rewIdx && r.url.startsWith('/api/group_help/list'));
  if (listAfterRew >= 0) await h.finish(listAfterRew, { status: 'success', data: { items: [], total: 0, has_more: false } });
  await rewP;
  assert.equal(h.page.selectedGroup.value.has_custom_reward, true);
  assert.equal(h.page.actionDialog.value.kind, 'boost_success');
  assert.equal(h.page.viewerGuard.value.has_used_help_card, true);
});

test('185. sitewide unified account token migration, phone bind/merge bearer pass-through, and main site group_help entry', async () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  assert.ok(indexHtml.includes('/group_help?tab=mine'), 'main site My tab links directly to /group_help?tab=mine');
  assert.ok(indexHtml.includes('我的多人团'), 'main site My tab renders group_help entry');
  assert.ok(indexHtml.includes('userProfile.help_card_balance'), 'main site My tab shows live help_card_balance');
  assert.ok(indexHtml.includes('!isLoggedIn || !hasPhone'), 'unbound initial account can bind/merge phone in main site');

  // 1. session.js transparently migrates legacy pdd_gh_account_token_v1 -> easy_shop_token
  const hMig = harness({
    url: 'https://shop.test/',
    saved: { pdd_gh_account_token_v1: 'tok_legacy_mig_185' },
  });
  assert.equal(hMig.session.token(), 'tok_legacy_mig_185');
  assert.equal(hMig.context.localStorage.getItem('easy_shop_token'), 'tok_legacy_mig_185');
  assert.equal(hMig.context.localStorage.getItem('pdd_gh_account_token_v1'), null);

  // 2. account.js restores unbound initial account (hasPhone=false) and passes Bearer token during phone binding
  const acc = hMig.makeAccount();
  const restoreP = acc.fetchUserInfo();
  await flush();
  assert.equal(hMig.requests[0].url, '/api/user/info');
  assert.equal(hMig.requests[0].options.headers.Authorization, 'Bearer tok_legacy_mig_185');
  await hMig.finish(0, {
    status: 'success',
    user: { uid: 'u_init_185', phone: '', has_phone: false, help_card_balance: 3, nickname: '拼友_185', promoter_mode: false },
  });
  await restoreP;
  assert.equal(acc.isLoggedIn.value, true);
  assert.equal(acc.hasPhone.value, false);
  assert.equal(acc.userProfile.value.help_card_balance, 3);

  acc.isRegisterMode.value = true;
  acc.formPhone.value = '13800138185';
  acc.formPassword.value = 'secret185';
  const bindP = acc.handleRegisterOrLogin();
  await flush();
  assert.equal(hMig.requests[1].url, '/api/user/register_or_login');
  assert.equal(hMig.requests[1].options.headers.Authorization, 'Bearer tok_legacy_mig_185');
  await hMig.finish(1, {
    status: 'success',
    action: 'bound',
    user: { uid: 'u_init_185', phone: '138****8185', has_phone: true, help_card_balance: 3, auth_token: 'tok_bound_185', nickname: '好价买家_8185', promoter_mode: false },
  });
  await bindP;
  assert.equal(acc.hasPhone.value, true);
  assert.equal(hMig.context.localStorage.getItem('easy_shop_token'), 'tok_bound_185');
  assert.ok(hMig.toasts.at(-1).includes('绑定成功'));
});

test('186. group_help polish invariants: official thumbs, persistent local remove, honest listError, silent detail refresh, claim CTA, and layout/copy cleanup', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const guideHtml = fs.readFileSync(path.join(root, 'static', 'guide', 'pdd-duorentuan.html'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');

  // 1. 静态模板与文案核验
  assert.ok(html.includes('.gh-ssr-details{max-width:540px;'));
  assert.ok(html.includes('我的拼团<span'));
  assert.ok(html.includes('已用完 2 次修改机会，如仍未核对成功可联系客服处理'));
  assert.ok(html.includes('恢复上架（原差 {{ selectedGroup.pre_takedown_remain || 1 }} 人）'));
  assert.ok(html.includes('跳不开？可点此'));
  assert.ok(html.includes('加载拼团列表失败'));
  assert.ok(html.includes('resolveGroupThumbUrl'));
  assert.ok(html.includes("'到手价'"));
  assert.equal(html.includes('拼多多价'), false);
  assert.equal(html.includes('提速 3 倍'), false);
  assert.equal(js.includes('提速约 3 倍'), false);
  assert.equal(js.includes('查账'), false);
  assert.equal(guideHtml.includes('上传分享海报图'), false);
  assert.ok(html.indexOf('① 复制下方拼单信息') < html.indexOf('② 客服微信：'), 'support_appeal orders step 1 before step 2');

  // 2. ?tab=mine 深链直达「我的拼团」页签
  const hMine = harness({ url: 'https://shop.test/group_help?tab=mine', saved: { pdd_gh_onboarding_v1: '20261209-v4' } });
  hMine.load('session', 'format', 'group_help');
  hMine.mounted[0]();
  await flush();
  assert.equal(hMine.page.filterMode.value, 'mine');
  assert.equal(hMine.page.helpModal.value.visible, false);

  // 3. 官方缩略图解析与断图优雅降级
  assert.equal(hMine.page.resolveGroupThumbUrl({ poster_url: '/p/1.jpg', hd_thumb_url: 'https://img.pddpic.com/1.jpg' }), '/p/1.jpg');
  assert.equal(hMine.page.resolveGroupThumbUrl({ hd_thumb_url: 'https://img.pddpic.com/1.jpg' }), 'https://img.pddpic.com/1.jpg');
  hMine.page.onGroupThumbError('https://img.pddpic.com/1.jpg');
  assert.equal(hMine.page.resolveGroupThumbUrl({ hd_thumb_url: 'https://img.pddpic.com/1.jpg' }), '');

  // 4. 大厅按钮展示个人已领卡 / 待核对状态
  hMine.page.mySubmittedClaims.value = [
    { claim_id: 'c1', group_order_id: 'tok_Done186', status: 'confirmed' },
    { claim_id: 'c2', group_order_id: 'tok_Pend186', status: 'pending' },
  ];
  assert.equal(hMine.page.hallCardCtaText({ group_order_id: 'tok_Done186', help_reward_cards: 1 }), '已领卡');
  assert.equal(hMine.page.hallCardCtaText({ group_order_id: 'tok_Pend186', help_reward_cards: 1 }), '待核对');

  // 5. 搜索新关键词遇到网络失败：清空旧关键词残留 items 并诚实展示 listError（不伪装空列表）
  hMine.page.items.value = [{ group_order_id: 'tok_Old186', goods_name: '旧关键词商品' }];
  hMine.page.activeKeyword.value = '维达抽纸';
  const errIdx = hMine.requests.length;
  const errP = hMine.page.fetchGroups(true);
  await flush();
  await hMine.finish(errIdx, { status: 'error', error_msg: '服务暂时繁忙' }, 500);
  await errP;
  assert.equal(hMine.page.items.value.length, 0);
  assert.ok(hMine.page.listError.value.includes('繁忙') || hMine.page.listError.value.includes('失败'));

  // 6. 移除已结束的团持久化至 localStorage，刷新后不再复活
  const closedOwn = { group_order_id: 'tok_Rm186', goods_name: '旧已满团', group_status: 'full', parse_status: 'parsed', remaining_seconds: 0 };
  hMine.page.myGroups.value = [closedOwn];
  hMine.page.removeMyGroup(closedOwn);
  assert.equal(hMine.page.myGroups.value.length, 0);
  assert.ok(String(hMine.context.localStorage.getItem('pdd_gh_removed_gids_v1') || '').includes('tok_Rm186'));

  // 7. openDetail 后台静默拉取最新状态，且点「+ 发团凑人」有待核对申请时直接弹 pending_block 弹窗
  const detBefore = hMine.requests.length;
  hMine.page.openDetail({ group_order_id: 'tok_Silent186', goods_name: '静默刷新纸巾', parse_status: 'parsed', group_status: 'active', remain_people: 2, remaining_seconds: 30000 });
  const silentDetailReq = hMine.requests.slice(detBefore).find(r => r.url === '/api/group_help/detail/tok_Silent186');
  assert.ok(silentDetailReq, 'openDetail triggers silent detail refresh');
  hMine.page.closeDetail();

  hMine.page.pendingClaimsByGroup.value = { tok_OwnPend186: [{ claim_id: 'cp_1', helper_pdd_nick: '张三', status: 'pending' }] };
  hMine.page.openTextSubmitModal();
  assert.equal(hMine.page.textSubmitModal.value.visible, false);
  assert.equal(hMine.page.actionDialog.value.visible, true);
  assert.equal(hMine.page.actionDialog.value.kind, 'pending_block');

  // 8. supplement 步骤也允许展开附带拼团链接，support_appeal 点底部「我知道了」直接关闭
  hMine.page.pendingClaimsByGroup.value = {};
  hMine.page.closeActionDialog();
  hMine.page.openTextSubmitModal();
  hMine.page.textSubmitModal.value.step = 'supplement';
  hMine.page.textSubmitModal.value.share_text = 'H:/⇥NoLink186⇤';
  assert.equal(hMine.page.canOfferBoostLink.value, true);
  hMine.page.openSupportAppealModal({ group_order_id: 'tok_App186', goods_name: '申诉商品' });
  assert.equal(hMine.page.actionDialog.value.confirmText, '我知道了');
  await hMine.page.confirmActionDialog();
  assert.equal(hMine.page.actionDialog.value.visible, false);
});

test('187. round-2/3 fixes: stable uid scope, unconditional 2-click switch guard, BFCache/storage scope sync, pre-pay block reason, manual copy guard, and refreshCurrentView ?gid= retry', async () => {
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const ghHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  assert.ok(
    indexHtml.indexOf('我的多人团') < indexHtml.indexOf('universal-convert-card'),
    'main site My tab pins quick links above universal-convert-card'
  );
  assert.ok(
    indexHtml.indexOf('universal-convert-card') < indexHtml.indexOf('auth-reg-card'),
    'universal-convert-card stays above auth-reg-card'
  );
  assert.ok(ghHtml.includes('我已手动复制，去拼多多') && ghHtml.includes('confirmManualCopyAndGo'));
  assert.ok(ghHtml.includes('manualCopyPendingGid === selectedGroup.group_order_id ? null : copyGroupToken(selectedGroup)'));
  assert.ok(ghHtml.includes("'长按手动复制'"));
  assert.ok(ghHtml.includes('@click="refreshCurrentView"'));
  assert.ok(ghHtml.includes('selectedGroup.claim_block_reason'));
  assert.ok(ghHtml.includes('v-if="myClaimForGroup(selectedGroup.group_order_id)"'));
  assert.ok(ghHtml.includes('v-for="item in sortedMyGroups"'));

  // 1. session.scope() 基于稳定 uid，续签/原地绑定换新令牌后本地缓存域保持不变
  const hScope = harness({ url: 'https://shop.test/' });
  hScope.session.saveToken('u_stable99.0.sig_old');
  const scopeBefore = hScope.session.scope();
  assert.equal(scopeBefore, 'uid-u_stable99');
  hScope.session.saveToken('u_stable99.1899999999.sig_new');
  assert.equal(hScope.session.scope(), scopeBefore);

  // 2. account.js 只要是未绑手机号的本机账号（即使余额为 0，例如卡全在托管中或有待审申请），切去登录已有手机号一律二次确认防误丢资产，且绝不传旧 Bearer
  const hAcc = harness({ url: 'https://shop.test/', saved: { easy_shop_token: 'u_init187.0.sig187' } });
  const acc = hAcc.makeAccount();
  const rp = acc.fetchUserInfo();
  await flush();
  await hAcc.finish(0, {
    status: 'success',
    user: { uid: 'u_init187', phone: '', has_phone: false, help_card_balance: 0, nickname: '拼友_187', promoter_mode: false },
  });
  await rp;
  acc.isRegisterMode.value = false;
  acc.formPhone.value = '13900001870';
  acc.formPassword.value = 'pass1870';
  await acc.handleRegisterOrLogin();
  assert.equal(hAcc.requests.length, 1, '1st click always warns unbound initial account even when balance=0');
  assert.equal(acc.switchConfirmPending.value, true);
  assert.ok(hAcc.toasts.at(-1).includes('还没绑手机号') && hAcc.toasts.at(-1).includes('再次点击确认切换'));

  const swP = acc.handleRegisterOrLogin();
  await flush();
  assert.equal(hAcc.requests.length, 2);
  assert.equal(hAcc.requests[1].options.headers.Authorization, undefined, 'pure phone login never sends old Bearer token');
  await hAcc.finish(1, {
    status: 'success',
    action: 'logged_in',
    user: { uid: 'u_old187', phone: '139****1870', has_phone: true, help_card_balance: 5, auth_token: 'u_old187.1899999999.sigold', nickname: '老号', promoter_mode: false },
  });
  await swP;
  assert.equal(acc.switchConfirmPending.value, false);
  assert.equal(hAcc.toasts.at(-1), '已切换至该手机号账号！');

  // 3. 复制失败时不强拉拼多多 App、不埋返回领卡弹窗，展示「我已手动复制，去拼多多」闭环按钮
  const hCopy = harness({ url: 'https://shop.test/group_help', saved: { pdd_gh_onboarding_v1: '20261209-v4' } });
  hCopy.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1';
  hCopy.context.navigator.clipboard = { writeText: () => Promise.reject(new Error('denied')) };
  hCopy.context.document.execCommand = () => false;
  hCopy.load('format', 'group_help');
  hCopy.mounted[0]();
  await flush();
  await hCopy.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });

  const tokItem = {
    group_order_id: 'tok_CopyFail1',
    entry_type: 'token',
    parse_status: 'parsed',
    group_status: 'active',
    goods_name: '抽纸复制测试',
    group_price: 19.9,
    remain_people: 1,
    remaining_seconds: 36000,
    help_reward_cards: 1,
    share_text: 'H:/⇥CopyFail1⇤ 19.9元拼团购买抽纸复制测试，仅剩1个名额',
  };
  hCopy.page.openDetail(tokItem);
  await hCopy.page.openPddHomeApp(tokItem);
  assert.equal(hCopy.context.location.href, 'https://shop.test/group_help', 'copy failure must not wake pinduoduo://');
  assert.equal(hCopy.page.showRawToken.value, true);
  assert.equal(hCopy.page.manualCopyPendingGid.value, 'tok_CopyFail1');
  assert.equal(hCopy.page.hasClickedGroup('tok_CopyFail1'), false);
  assert.equal(hCopy.context.sessionStorage.getItem('pdd_gh_return_group_v1'), null);

  hCopy.page.confirmManualCopyAndGo(tokItem);
  assert.equal(hCopy.page.manualCopyPendingGid.value, '');
  assert.equal(hCopy.page.hasClickedGroup('tok_CopyFail1'), true);
  assert.ok(String(hCopy.context.sessionStorage.getItem('pdd_gh_return_group_v1') || '').includes('tok_CopyFail1'));
  assert.equal(hCopy.context.location.href, 'pinduoduo://com.xunmeng.pinduoduo/index.html');
  hCopy.page.closeDetail();

  // 4. 缺省还差人数不再瞎猜 1 人 -> 进入 supplement 补填；0.001 价格前端前置拦截
  hCopy.page.openTextSubmitModal();
  hCopy.page.textSubmitModal.value.share_text = 'H:/⇥NoRem187⇤ 19.9元拼团购买维达抽纸24包';
  assert.equal(hCopy.page.confirmTextShareStep(), true);
  assert.equal(hCopy.page.textSubmitModal.value.step, 'supplement');
  assert.equal(hCopy.page.textSubmitModal.value.remain_people, '');
  assert.ok(hCopy.page.textSubmitModal.value.supplementTip.includes('还差几人'));

  hCopy.page.textSubmitModal.value.remain_people = 2;
  hCopy.page.textSubmitModal.value.group_price = '0.001';
  const reqsBeforeTiny = hCopy.requests.length;
  await hCopy.page.submitTextGroupForm();
  assert.equal(hCopy.requests.length, reqsBeforeTiny, '0.001 price rejected before network request');
  assert.equal(hCopy.page.textSubmitModal.value.errorCode, 'invalid_field');

  // 5. sortedMyGroups 排序：待核对 > 进行中 > 已结束（同组按最新优先）
  hCopy.page.myGroups.value = [
    { group_order_id: 'tok_FullOld', parse_status: 'parsed', group_status: 'full', remain_people: 0, remaining_seconds: 1000, created_at: 300 },
    { group_order_id: 'tok_ActNew', parse_status: 'parsed', group_status: 'active', remain_people: 1, remaining_seconds: 5000, created_at: 200 },
    { group_order_id: 'tok_PendOld', parse_status: 'parsed', group_status: 'full', remain_people: 0, remaining_seconds: 1000, created_at: 100 },
  ];
  hCopy.page.pendingClaimsByGroup.value = { tok_PendOld: [{ claim_id: 'ghc_1', status: 'pending' }] };
  assert.deepEqual(
    hCopy.page.sortedMyGroups.value.map(g => g.group_order_id),
    ['tok_PendOld', 'tok_ActNew', 'tok_FullOld']
  );

  // 6. BFCache 返回（pageshow persisted=true）与跨标签页 storage 切号：立刻清空旧账号内存态，绝不把 A 号 owner_tokens 带进 B 号 /my_center
  const hBf = harness({
    url: 'https://shop.test/group_help',
    saved: {
      pdd_gh_onboarding_v1: '20261209-v4',
      easy_shop_token: 'u_acctA.0.sigA',
      'pdd_gh_my_groups_v1::uid-u_acctA': JSON.stringify([
        { group_order_id: 'tok_GroupA1', owner_token: 'own_secret_A', goods_name: 'A号团商品', parse_status: 'parsed', group_status: 'active', remain_people: 1, remaining_seconds: 50000 },
      ]),
    },
  });
  hBf.load('format', 'group_help');
  hBf.mounted[0]();
  await flush();
  assert.equal(hBf.page.myGroups.value.length, 1);
  assert.equal(hBf.page.myGroups.value[0].group_order_id, 'tok_GroupA1');
  hBf.page.openDetail(hBf.page.myGroups.value[0]);

  // 模拟用户在主站/其他页签切换到账号 B，随后浏览器后退触发 BFCache pageshow
  hBf.context.localStorage.setItem('easy_shop_token', 'u_acctB.0.sigB');
  const reqsBeforeBf = hBf.requests.length;
  hBf.fire('pageshow', { persisted: true });
  await flush();

  assert.equal(hBf.page.selectedGroup.value, null, 'BFCache scope switch closes stale detail');
  assert.equal(hBf.page.myGroups.value.length, 0, 'Account A myGroups wiped before Account B loads');
  const centerReqB = hBf.requests.slice(reqsBeforeBf).find(r => r.url === '/api/group_help/my_center');
  assert.ok(centerReqB, 'reloads /my_center for Account B');
  assert.equal(centerReqB.options.headers.Authorization, 'Bearer u_acctB.0.sigB');
  const centerBodyB = JSON.parse(centerReqB.options.body || '{}');
  assert.deepEqual(centerBodyB.owner_tokens || {}, {}, 'must NEVER send Account A owner_tokens under Account B token');

  // 跨标签页登出（storage 事件清空 easy_shop_token）也立即切回 guest 并清掉账号态
  hBf.context.localStorage.removeItem('easy_shop_token');
  hBf.fire('storage', { key: 'easy_shop_token', oldValue: 'u_acctB.0.sigB', newValue: null });
  await flush();
  assert.equal(hBf.page.viewerGuard.value.logged_in, false);

  // 7. 深链 ?gid= 遇到 503 网络波动时不擦除 URL、不误报已拼满；点顶部「↻ 刷新」(refreshCurrentView) 重新拉取该 ?gid= 详情
  const replaced = [];
  const hDeep = harness({ url: 'https://shop.test/group_help?gid=tok_Retry503', saved: { pdd_gh_onboarding_v1: '20261209-v4' } });
  hDeep.context.history.replaceState = (_s, _t, u) => { replaced.push(u); };
  hDeep.load('format', 'group_help');
  hDeep.mounted[0]();
  await flush();
  const deepDetIdx = hDeep.requests.findIndex(r => r.url === '/api/group_help/detail/tok_Retry503');
  assert.ok(deepDetIdx >= 0);
  await hDeep.finish(deepDetIdx, { status: 'error', error_msg: 'temporary unavailable' }, { status: 503 });
  assert.equal(replaced.length, 0, '503 must preserve ?gid= URL for refresh retry');
  assert.ok(hDeep.page.toastMsg.value.includes('刷新页面重试'));

  const reqsBeforeRetry = hDeep.requests.length;
  hDeep.page.refreshCurrentView();
  await flush();
  const retryDetIdx = hDeep.requests.findIndex((r, i) => i >= reqsBeforeRetry && r.url === '/api/group_help/detail/tok_Retry503');
  assert.ok(retryDetIdx >= 0, 'refreshCurrentView retries pending ?gid= deep link');
  await hDeep.finish(retryDetIdx, {
    status: 'success',
    data: {
      group_order_id: 'tok_Retry503',
      entry_type: 'token',
      parse_status: 'parsed',
      group_status: 'active',
      goods_name: '重试成功纸巾',
      group_price: 19.9,
      remain_people: 1,
      remaining_seconds: 36000,
      help_reward_cards: 0,
      claim_block_reason: '同一网络下普通团不发新人卡，可正常参团，领卡请选其他拼友的团',
    },
  });
  assert.equal(hDeep.page.selectedGroup.value.group_order_id, 'tok_Retry503');
  assert.equal(hDeep.page.selectedGroup.value.help_reward_cards, 0);
  assert.ok(hDeep.page.selectedGroup.value.claim_block_reason.includes('同一网络'));

  // 8. 多标签页并发切号闭环：
  //    (a) A 号开着发团弹窗 -> 另一标签切到 B 号 -> 点发布拦截并关弹窗；12s 轮询先触发也关掉详情与弹窗；
  //    (b) A 号点发布后响应飞在半路切到 B 号 -> 迟到响应丢弃，绝不污染 B 号本地缓存；
  //    (c) 主站游客页先打开 -> 另一标签自动建了未绑本机号 -> 回主站登录前自动探测并触发二次确认；且密码框改动重置确认态。
  assert.ok(indexHtml.includes('v-model="formPassword"\n          @input="switchConfirmPending = false"') || indexHtml.includes('v-model="formPassword"\r\n          @input="switchConfirmPending = false"'));
  assert.equal(ghHtml.includes('hint_not_found'), false);
  assert.equal(ghHtml.includes('auto_check_hint'), false);

  const hTab = harness({
    url: 'https://shop.test/group_help',
    saved: { pdd_gh_onboarding_v1: '20261209-v4', easy_shop_token: 'u_tabA.0.sigA' },
  });
  hTab.load('format', 'group_help');
  hTab.mounted[0]();
  await flush();
  hTab.page.openTextSubmitModal();
  hTab.page.textSubmitModal.value.share_text = 'H:/⇥DraftTabA1⇤ 29.9元拼团购买牛奶整箱，仅剩1个名额';
  hTab.page.confirmTextShareStep();
  assert.equal(hTab.page.textSubmitModal.value.visible, true);

  // 另一标签页切到账号 B -> 在 A 原页直接点发布 -> 立刻拦停、关弹窗、不发提交请求
  hTab.context.localStorage.setItem('easy_shop_token', 'u_tabB.0.sigB');
  const reqsBeforeBlockedPub = hTab.requests.length;
  await hTab.page.submitTextGroupForm();
  assert.equal(
    hTab.requests.slice(reqsBeforeBlockedPub).some(r => r.url === '/api/group_help/submit_text'),
    false,
    'must not submit Account A draft under Account B'
  );
  assert.equal(hTab.page.textSubmitModal.value.visible, false);
  assert.ok(hTab.page.toastMsg.value.includes('账号已切换'));

  // 请求飞在半路切号（B 发团响应回来前切到 C） -> 迟到响应直接丢弃，不写入 C 的 myGroups
  hTab.page.openTextSubmitModal();
  hTab.page.textSubmitModal.value.share_text = 'H:/⇥FlightB1⇤ 19.9元拼团购买纸巾整箱，仅剩1个名额';
  hTab.page.confirmTextShareStep();
  const flightIdx = hTab.requests.length;
  const flightP = hTab.page.submitTextGroupForm();
  await flush();
  assert.equal(hTab.requests[flightIdx].url, '/api/group_help/submit_text');
  hTab.context.localStorage.setItem('easy_shop_token', 'u_tabC.0.sigC');
  await hTab.finish(flightIdx, {
    status: 'success',
    owner_token: 'own_secret_B',
    data: { group_order_id: 'tok_FlightB1', goods_name: '纸巾整箱', parse_status: 'parsed', group_status: 'active', remain_people: 1, remaining_seconds: 50000 },
  });
  await flightP;
  assert.equal(hTab.page.myGroups.value.some(g => g.group_order_id === 'tok_FlightB1'), false, 'late response from Account B must never pollute Account C');

  // 主站先以游客打开 -> 另一标签创建未绑手机初始号 -> 回主站旧游客页点登录老号自动刷新并触发二次确认
  const hStaleGuest = harness({ url: 'https://shop.test/' });
  const staleAcc = hStaleGuest.makeAccount();
  assert.equal(staleAcc.isLoggedIn.value, false);
  hStaleGuest.context.localStorage.setItem('easy_shop_token', 'u_newTabInit.0.sigInit');
  staleAcc.isRegisterMode.value = false;
  staleAcc.formPhone.value = '13900008899';
  staleAcc.formPassword.value = 'secret8899';
  const staleLoginP = staleAcc.handleRegisterOrLogin();
  await flush();
  assert.equal(hStaleGuest.requests.length, 1);
  assert.equal(hStaleGuest.requests[0].url, '/api/user/info', 'detects new token created in another tab before login');
  await hStaleGuest.finish(0, {
    status: 'success',
    user: { uid: 'u_newTabInit', phone: '', has_phone: false, help_card_balance: 1, nickname: '拼友_new', promoter_mode: false },
  });
  await staleLoginP;
  assert.equal(hStaleGuest.requests.length, 1, 'stops at 2-click switch warning without sending /register_or_login');
  assert.equal(staleAcc.switchConfirmPending.value, true);
});

test('188. round-5 UX audit fixes: pending_confirm orphan modal, PDD URL whitelist, non-mandatory guide tab retention, SSR hide on mine, silent my_claim merge, and unbound bind-phone defaults', async () => {
  const ghHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const ghCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  const ghJs = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');
  const idxHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');

  // 1. HTML / CSS / JS 静态契约
  assert.ok(ghHtml.includes('gh-bind-phone-bar') && ghHtml.includes('去绑手机防丢'));
  assert.ok(ghHtml.includes('大厅已有同款团') && ghHtml.includes('去选拼哪个'));
  assert.ok(!ghHtml.includes('待你确认商品图') && !ghHtml.includes('去确认商品上架'));
  assert.ok(ghHtml.includes('closeActionDialog(false)') && ghHtml.includes('closeActionDialog(true)'));
  assert.ok(idxHtml.includes('pending_owner_claims_count') && idxHtml.includes('人待核对'));
  assert.ok(idxHtml.includes('不登录也能直接领券下单'));
  assert.ok(ghJs.includes('点顶部「我的拼团」') && ghJs.includes('去「我的拼团」看进度'));
  assert.ok(ghCss.includes('.gh-bind-phone-bar') && ghCss.includes('white-space: nowrap;'));
  assert.equal(ghCss.includes('opacity: 0.4;'), false, 'detail slide-in avoids semi-transparent ghosting');

  // 2. 运行态验证：#ghSsrSnapshot 切 mine 隐藏、pending_confirm 缺 matched_group 绝不伪装 published、URL 白名单、非强制引导不踢 Tab、30min 退卡提示与 BFCache my_claim 合并
  const ssrEl = { style: { display: '' } };
  const h = harness({ url: 'https://shop.test/group_help' });
  h.context.document.getElementById = id => (id === 'ghSsrSnapshot' ? ssrEl : null);
  h.context.localStorage.setItem('pdd_gh_onboarding_v1', '20261209-v4');
  h.context.localStorage.setItem('easy_shop_token', 'u_r5user.0.sigR5');
  h.load('format', 'group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false } });
  const mcIdx = h.requests.findIndex(r => r.url === '/api/group_help/my_center');
  if (mcIdx >= 0) {
    await h.finish(mcIdx, {
      status: 'success',
      data: {
        viewer_guard: { uid: 'u_r5user', has_phone: false, help_card_balance: 2, has_used_help_card: true },
        owner_groups: [],
        pending_claims_by_group: {},
        pending_total: 0,
        my_submitted_claims: [],
      },
    });
  }

  // (a) 切 mine 时自动隐藏 SSR 速览，切回 active 恢复显示
  assert.equal(ssrEl.style.display, '');
  h.page.switchFilter('mine');
  assert.equal(ssrEl.style.display, 'none');

  // (b) 在 mine 页点「怎么用」再点完成，绝不强行踢回 active
  h.page.openHelpGuide();
  assert.equal(h.page.helpModal.value.mandatory, false);
  h.page.completeOnboardingGuide();
  assert.equal(h.page.filterMode.value, 'mine');
  assert.equal(ssrEl.style.display, 'none');

  h.page.switchFilter('active');
  assert.equal(ssrEl.style.display, '');

  // (c) pending_confirm 草稿即便 matched_group 为 null，也必须进入 matched 决策模式而非 published
  const orphanDraft = {
    group_order_id: 'tok_OrphanDraft1',
    goods_name: '抽纸24包',
    group_price: 19.9,
    remain_people: 2,
    parse_status: 'parsed',
    group_status: 'pending_confirm',
    matched_group: null,
  };
  h.page.openUploadResultModal(orphanDraft);
  assert.equal(h.page.uploadResultModal.value.visible, true);
  assert.equal(h.page.uploadResultModal.value.mode, 'matched');
  assert.equal(h.page.uploadResultModal.value.matchedGroup, null);
  h.page.chooseJoinMatchedGroup();
  assert.equal(h.page.uploadResultModal.value.visible, false);

  // (d) 跳转拼多多链接严格白名单校验
  assert.equal(h.page.resolveH5JoinUrl({ h5_join_url: 'javascript:alert(1)' }), '');
  assert.equal(h.page.resolveH5JoinUrl({ h5_join_url: 'https://evil.example/group7.html' }), '');
  assert.equal(
    h.page.resolveH5JoinUrl({ h5_join_url: 'https://mobile.yangkeduo.com/group7.html?group_order_id=123' }),
    'https://mobile.yangkeduo.com/group7.html?group_order_id=123'
  );
  assert.equal(h.page.resolveAppWakeUrl({ app_wake_url: 'javascript:alert(1)' }), '');
  assert.equal(
    h.page.resolveAppWakeUrl({ app_wake_url: 'pinduoduo://com.xunmeng.pinduoduo/group7.html?group_order_id=123' }),
    'pinduoduo://com.xunmeng.pinduoduo/group7.html?group_order_id=123'
  );

  // (e) quickMyGroupTakedown 遇到 pending_refund_cards > 0 时如实提示 30 分钟补领期后自动退回
  const tdIdx = h.requests.length;
  const tdP = h.page.quickMyGroupTakedown({
    group_order_id: 'tok_DelayRef1',
    group_status: 'active',
    remaining_seconds: 5000,
    escrow_cards: 2,
  });
  await flush();
  await h.finish(tdIdx, {
    status: 'success',
    refunded_cards: 0,
    pending_refund_cards: 2,
    data: { group_order_id: 'tok_DelayRef1', group_status: 'full', remain_people: 0, escrow_cards: 2, remaining_seconds: 5000 },
  });
  await tdP;
  assert.ok(h.page.toastMsg.value.includes('30 分钟补领期后自动退回'));

  // (f) BFCache pageshow 触发 refreshSingleGroupSilently 时同步合并 json.my_claim
  h.page.openDetail({
    group_order_id: 'tok_SilentClaim1',
    goods_name: '静默刷新商品',
    group_price: 9.9,
    remain_people: 1,
    remaining_seconds: 3600,
    group_status: 'active',
    parse_status: 'parsed',
    help_reward_cards: 1,
  });
  await flush();
  const psStart = h.requests.length;
  h.fire('pageshow', { persisted: true });
  await flush();
  const detIdx = h.requests.findIndex((r, i) => i >= psStart && r.url === '/api/group_help/detail/tok_SilentClaim1');
  assert.ok(detIdx >= psStart);
  await h.finish(detIdx, {
    status: 'success',
    data: { group_order_id: 'tok_SilentClaim1', goods_name: '静默刷新商品', group_price: 9.9, remain_people: 1, remaining_seconds: 3500, group_status: 'active', parse_status: 'parsed', help_reward_cards: 1 },
    my_claim: { claim_id: 'cl_silent_1', group_order_id: 'tok_SilentClaim1', status: 'pending', helper_pdd_nick: '静默买家', reward_cards: 1 },
  });
  await flush();
  assert.equal(h.page.myClaimForGroup('tok_SilentClaim1').claim_id, 'cl_silent_1');

  // 3. 主站 account.js：未绑手机初始号恢复时默认展开「绑定新手机号」(isRegisterMode=true)，并同步 pending_owner_claims_count
  const hAcc = harness({ url: 'https://shop.test/?tab=user' });
  hAcc.context.localStorage.setItem('easy_shop_token', 'u_unbound9.0.sig9');
  const acc = hAcc.makeAccount();
  const restP = acc.fetchUserInfo();
  await flush();
  await hAcc.finish(0, {
    status: 'success',
    user: {
      uid: 'u_unbound9',
      phone: '',
      has_phone: false,
      nickname: '拼友_9',
      help_card_balance: 3,
      pending_owner_claims_count: 2,
      promoter_mode: false,
    },
  });
  await restP;
  assert.equal(acc.isRegisterMode.value, true, 'unbound initial account defaults to bind-new-phone tab');
  assert.equal(acc.userProfile.value.pending_owner_claims_count, 2);
});

test('189. round-6 audit fixes: expired-token capture, popstate detail sync, modal guard, centerError, initial liveBanner, poster zoom, copy guard, and confirmed-first queue', async () => {
  const html = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  const js = fs.readFileSync(path.join(root, 'static', 'js', 'group_help.js'), 'utf8');

  // 1. 静态契约：放开长辈双指缩放、窄屏单行不折行、修正导航/温和文案与真实付款提示
  assert.equal(html.includes('user-scalable=no'), false, 'viewport allows pinch-to-zoom');
  assert.equal(html.includes('maximum-scale=1.0'), false, 'viewport has no maximum-scale lock');
  assert.ok(html.includes('拼多多昵称：'));
  assert.ok(html.includes('真实付款参团'));
  assert.ok(html.includes('gh-center-err-bar'));
  assert.equal(js.includes('快去【我的】'), false, 'no ambiguous main-site tab phrasing in toasts');
  const chipCss = css.slice(css.indexOf('.gh-filter-chips {'), css.indexOf('}', css.indexOf('.gh-chip {')) + 1);
  assert.ok(chipCss.includes('flex-wrap: nowrap') && chipCss.includes('white-space: nowrap'));

  // 2. 过期旧 Token 仍留在本地时（尚未被 /list 清除），后端写接口签发的新 auth_token 必须覆盖保存，绝不静默丢弃
  const h = harness({ url: 'https://shop.test/group_help', saved: { pdd_gh_onboarding_v1: '20261209-v4' } });
  h.context.localStorage.setItem('easy_shop_token', 'u_expired_old.1.sigold');
  h.load('session', 'format', 'group_help');
  h.mounted[0]();
  await flush();
  await h.finish(0, { status: 'success', data: { items: [], total: 0, has_more: false, viewer_guard: { logged_in: false } } });
  if (h.requests[1] && h.requests[1].url === '/api/group_help/my_center') {
    await h.finish(1, { status: 'success', data: { viewer_guard: { logged_in: false }, owner_groups: [], pending_claims_by_group: {}, my_submitted_claims: [] } });
  }
  assert.equal(h.context.localStorage.getItem('easy_shop_token'), 'u_expired_old.1.sigold');

  h.page.openTextSubmitModal();
  h.page.textSubmitModal.value.share_text = 'H:/⇥R6TokNew1⇤ 19.9元拼团购买维达超韧抽纸24包，仅剩2个名额';
  assert.equal(h.page.confirmTextShareStep(), true);
  const pubIdx = h.requests.length;
  const pubP = h.page.submitTextGroupForm();
  await flush();
  await h.finish(pubIdx, {
    status: 'success',
    auth_token: 'u_fresh_new.0.signew',
    owner_token: 'ot_r6_1',
    data: {
      group_order_id: 'tok_R6TokNew1',
      goods_name: '维达超韧抽纸24包',
      group_price: 19.9,
      remain_people: 2,
      remaining_seconds: 80000,
      group_status: 'active',
      parse_status: 'parsed',
      is_owner: true,
    },
    viewer_guard: { logged_in: true, uid: 'u_fresh_new', help_card_balance: 0, has_used_help_card: false },
  });
  await pubP;
  assert.equal(h.context.localStorage.getItem('easy_shop_token'), 'u_fresh_new.0.signew', 'fresh backend auth_token overwrites expired local token');

  // 3. 详情页开内层非历史弹窗按手机返回键：不触发 popstate 内 pushState，同步关闭弹窗与详情层避免 URL/画面失步与滚动锁残留
  h.page.rewardConfirmModal.value.visible = false;
  let pushInPopstate = 0;
  let inPop = false;
  const origPush = h.context.history.pushState.bind(h.context.history);
  h.context.history.pushState = (...args) => {
    if (inPop) pushInPopstate += 1;
    return origPush(...args);
  };
  const gDemo = {
    group_order_id: 'tok_R6BackDemo',
    goods_name: '返回键测试商品',
    group_price: 12.9,
    remain_people: 1,
    remaining_seconds: 50000,
    group_status: 'active',
    parse_status: 'parsed',
    help_reward_cards: 1,
    poster_url: '/api/group_help/poster/tok_R6BackDemo',
  };
  h.page.openDetail(gDemo);
  h.page.rewardConfirmModal.value = { visible: true, group: gDemo, tier: 1, needCards: 1, remainPeople: 1, fromPublish: false, isFirstBoost: false, submitting: false };
  inPop = true;
  h.fire('popstate', {});
  inPop = false;
  assert.equal(pushInPopstate, 0, 'never calls pushState inside popstate handler');
  assert.equal(h.page.rewardConfirmModal.value.visible, false, 'Back closes inner modal');
  assert.equal(h.page.selectedGroup.value, null, 'Back also closes detail when its ?gid= history entry was popped, keeping URL and UI in sync');

  // 详情页开内层非历史弹窗按 Esc 仅关闭内层弹窗、保留详情页；轮询期间 hasBlockingModalOpen 拦截 rewardConfirmModal
  h.page.openDetail(gDemo);
  h.page.rewardConfirmModal.value = { visible: true, group: gDemo, tier: 1, needCards: 1, remainPeople: 1, fromPublish: false, isFirstBoost: false, submitting: false };
  const pollBlockedP = h.page.refreshMyCenter(false);
  await flush();
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_fresh_new', help_card_balance: 1, pending_owner_claims_count: 0 },
      owner_groups: [],
      pending_claims_by_group: {},
      my_submitted_claims: [
        { claim_id: 'cl_r6_block_test', group_order_id: 'tok_R6Block', goods_name: '拦截单', helper_pdd_nick: '买家', reward_cards: 1, status: 'confirmed', resolved_at: Math.floor(Date.now() / 1000) - 2 },
      ],
    },
  });
  await pollBlockedP;
  assert.equal(h.page.claimResultModal.value.visible, false, 'rewardConfirmModal blocks background claimResultModal interruption');
  h.fire('keydown', { key: 'Escape' });
  assert.equal(h.page.rewardConfirmModal.value.visible, false, 'Escape closes only inner modal');
  assert.equal(h.page.selectedGroup.value.group_order_id, 'tok_R6BackDemo', 'detail remains open on Escape');
  h.page.closeDetail();

  // 4. 点图放大不再误记点击/翻转领卡按钮
  h.page.openPosterAndRecord(gDemo);
  assert.equal(h.page.fullPosterUrl.value, '/api/group_help/poster/tok_R6BackDemo');
  assert.equal(h.page.hasClickedGroup('tok_R6BackDemo'), false, 'zooming poster does not falsely record join click');
  h.page.closeFullPoster();

  // 5. 30 分钟满员宽限期：即便本地无点击缓存，服务端返回 viewer_clicked=true 仍可计算补领卡数
  assert.equal(
    h.page.effectiveClaimRewardCards({
      group_order_id: 'tok_R6GraceServerClick',
      help_reward_cards: 0,
      full_claim_grace_active: true,
      grace_reward_cards: 2,
      viewer_clicked: true,
    }),
    2
  );

  // 6. refreshMyCenter 失败时显式展示 centerError，绝不静默伪装 0 张卡；成功时展示首屏待核对横幅且到账优先于驳回弹窗
  const errP = h.page.refreshMyCenter(false);
  await flush();
  await h.finish(h.requests.length - 1, { status: 'error', error_msg: '服务暂时不可用，请稍后重试' }, 503);
  const okErr = await errP;
  assert.equal(okErr, false);
  assert.ok(h.page.centerError.value.includes('服务暂时不可用'));

  const okP = h.page.refreshMyCenter(false);
  await flush();
  await h.finish(h.requests.length - 1, {
    status: 'success',
    data: {
      viewer_guard: { logged_in: true, uid: 'u_fresh_new', help_card_balance: 2, pending_owner_claims_count: 1 },
      owner_groups: [],
      pending_claims_by_group: {
        tok_R6TokNew1: [{ claim_id: 'cl_init_banner', group_order_id: 'tok_R6TokNew1', helper_pdd_nick: '首屏待审', reward_cards: 1, status: 'pending' }],
      },
      my_submitted_claims: [
        { claim_id: 'cl_r6_rej', group_order_id: 'tok_R6Other1', goods_name: '被拒单', helper_pdd_nick: '错字', reward_cards: 1, status: 'rejected', can_resubmit: true, resolved_at: Math.floor(Date.now() / 1000) - 10 },
        { claim_id: 'cl_r6_ok', group_order_id: 'tok_R6Other2', goods_name: '到账单', helper_pdd_nick: '对字', reward_cards: 2, status: 'confirmed', resolved_at: Math.floor(Date.now() / 1000) - 5 },
      ],
    },
  });
  const okRes = await okP;
  assert.equal(okRes, true);
  assert.equal(h.page.centerError.value, '');
  assert.ok(h.page.liveClaimBanner.value && h.page.liveClaimBanner.value.claim_id === 'cl_init_banner', 'initial load surfaces existing pending owner claim banner');
  assert.equal(h.page.claimResultModal.value.visible, true);
  assert.equal(h.page.claimResultModal.value.kind, 'confirmed', 'confirmed arrival pops before rejected claim');
});

test('190. fresh search and clearSearch reset single-platform filter to all, while single-platform empty state stays concise with one-tap all-platform switch', async () => {
  const h = harness(), feed = h.makeFeeds();
  // 1. 先切到单平台（淘宝），再输入新关键词搜索 -> 自动回到全部平台，避免被困在单平台漏搜其他平台商品
  const toTb = feed.switchPlatform('taobao');
  await h.finish(0, goodsResponse('tb-feed', false));
  await toTb;
  assert.equal(feed.platform.value, 'taobao');

  feed.searchKeyword.value = '当季新货生燕麦片';
  const freshSearch = feed.onSearch();
  const q1 = new URL(h.requests[1].url, 'https://shop.test').searchParams;
  assert.equal(feed.platform.value, 'all');
  assert.equal(q1.get('platform'), 'all');
  assert.equal(q1.get('keyword'), '当季新货生燕麦片');
  await h.finish(1, goodsResponse('pdd-oat', false));
  await freshSearch;

  // 2. 搜完后主动切单平台（淘宝）过滤 -> 保留关键词；再点「搜全部平台」一键切回全部并保留关键词
  const filterTb = feed.switchPlatform('taobao');
  const q2 = new URL(h.requests[2].url, 'https://shop.test').searchParams;
  assert.equal(q2.get('platform'), 'taobao');
  assert.equal(q2.get('keyword'), '当季新货生燕麦片');
  await h.finish(2, { status: 'success', data: [], has_more: false });
  await filterTb;
  assert.equal(feed.platform.value, 'taobao');
  assert.equal(feed.goodsList.value.length, 0);

  const backToAll = feed.switchPlatform('all');
  const q3 = new URL(h.requests[3].url, 'https://shop.test').searchParams;
  assert.equal(q3.get('platform'), 'all');
  assert.equal(q3.get('keyword'), '当季新货生燕麦片');
  await h.finish(3, goodsResponse('pdd-oat', false));
  await backToAll;

  // 3. 在单平台下点清空搜索 -> 同时清空关键词并重置回全部平台
  const filterTb2 = feed.switchPlatform('taobao');
  await h.finish(4, { status: 'success', data: [], has_more: false });
  await filterTb2;
  const cleared = feed.clearSearch();
  const q5 = new URL(h.requests[5].url, 'https://shop.test').searchParams;
  assert.equal(feed.platform.value, 'all');
  assert.equal(feed.activeKeyword.value, '');
  assert.equal(q5.get('platform'), 'all');
  assert.equal(q5.get('keyword'), '');
  await h.finish(5, goodsResponse('home-all', false));
  await cleared;

  // 4. 在 app 中已处于淘宝筛选时粘贴手淘分享标题短链 -> 显式保留淘宝筛选
  const hApp = harness({ url: 'https://shop.test/?platform=taobao' });
  hApp.load('app');
  const boot = hApp.mounted[0]();
  await flush();
  await hApp.finish(hApp.requests.findIndex(r => r.url === '/api/home/platforms'), { status: 'success', data: platformFixtures });
  await hApp.finish(hApp.requests.findIndex(r => r.url.startsWith('/api/goods/list')), goodsResponse('tb-init', false));
  await boot;
  assert.equal(hApp.page.platform.value, 'taobao');
  hApp.page.searchKeyword.value = '【淘宝】https://e.tb.cn/h.6AbCdEf 「心相印茶语抽纸整箱」点击链接直接打开';
  const etbSearch = hApp.page.onSearchGoods();
  const etbQuery = new URL(hApp.requests.at(-1).url, 'https://shop.test').searchParams;
  assert.equal(etbQuery.get('platform'), 'taobao');
  assert.equal(etbQuery.get('keyword'), '心相印茶语抽纸整箱');
  await hApp.finish(hApp.requests.length - 1, goodsResponse('tb-paper', false));
  await etbSearch;

  // 5. 首页空结果与展开区文案精简且如实标明平台，无误导性「立即全网深挖」
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  assert.ok(indexHtml.includes("platform !== 'all' ? platformName() + '暂未找到' : '暂未找到'"));
  assert.ok(indexHtml.includes('搜全部平台'));
  assert.ok(indexHtml.includes('看全部平台'));
  assert.equal(indexHtml.includes('立即全网深挖'), false);
  assert.equal(indexHtml.includes('未入日常榜单'), false);
  assert.equal(indexHtml.includes('已呈现相关实测爆料'), false);
  assert.equal(indexHtml.includes('network-empty-sub'), false);
  assert.equal(indexHtml.includes('network-expand-hint'), false);
  assert.equal(indexHtml.includes('network-section-tag'), false);
  assert.ok(css.includes('.network-empty-actions'));
  assert.equal(css.includes('.network-empty-sub'), false);
  assert.equal(css.includes('.network-section-tag'), false);
});

test('191. iOS + WeChat reliability overhaul: Taobao unified copy modal, WeChat schema skip, account current-window nav, group_help decoupled 2-step & return-claim preservation, and 16px keyboard-safe inputs', async () => {
  // 1. WeChat hides 45s A2HS banner, skips PDD schema jump, and blocks Taobao auth into copyable guidance
  const hWx = harness({ url: 'https://shop.test/' });
  hWx.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile/15E148 MicroMessenger/8.0.50';
  const wxBrowser = hWx.context.EasyShop.createBrowserTools({ ref: hWx.context.Vue.ref });
  assert.equal(wxBrowser.showDesktopBanner.value, false, 'WeChat suppresses 45s A2HS floating banner');
  assert.equal([...hWx.timers.values()].some(t => t.delay === 45000), false, 'WeChat schedules no 45s A2HS timer');
  const wxNav = wxBrowser.jumpToLink({ schema_url: 'pinduoduo://com.xunmeng.pinduoduo/item', final_link: 'https://mobile.yangkeduo.com/goods.html?goods_id=1' });
  assert.equal(wxNav.mode, 'web', 'WeChat jumps directly to official PDD H5 without attempting native schema');
  const wxTimer = [...hWx.timers.values()].find(t => t.delay === 400);
  wxTimer.callback();
  assert.equal(hWx.context.location.href, 'https://mobile.yangkeduo.com/goods.html?goods_id=1');
  wxBrowser.dispose();

  // 2. Account universal Taobao in WeChat opens unified copyable modal with full model+short_url; JD navigates current window
  const hAcc = harness({ url: 'https://shop.test/?tab=user', saved: { easy_shop_token: 'token-U1' } });
  hAcc.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile/15E148 MicroMessenger/8.0.50';
  const accBrowser = hAcc.context.EasyShop.createBrowserTools({ ref: hAcc.context.Vue.ref, enableDesktopBanner: false });
  const acc = hAcc.context.EasyShop.createAccount({
    ref: hAcc.context.Vue.ref,
    api: hAcc.api,
    session: hAcc.session,
    copyText: accBrowser.copyText,
    showToast: accBrowser.showToast,
    shouldBlockDirectJump: accBrowser.shouldBlockDirectJump,
    composeCopyContent: accBrowser.composeCopyContent,
    navigateCurrentWindow: accBrowser.navigateCurrentWindow,
  });
  acc.universalResult.value = {
    platform: 'taobao',
    platform_name: '淘宝',
    final_link: 'https://m.tb.cn/h.jDUgmKO',
    short_url: 'https://m.tb.cn/h.jDUgmKO',
    promotion_token: '28￥ MF287 bOom6L6tFt3￥ https://m.tb.cn/h.jDUgmKO 海天蚝油',
    command_text: '【好物精选】海天蚝油\n【平台口令】28￥ MF287 bOom6L6tFt3￥ https://m.tb.cn/h.jDUgmKO 海天蚝油',
  };
  acc.buyUniversalProduct();
  assert.equal(acc.universalGuideModal.value.visible, true, 'WeChat Taobao universal buy opens unified copy modal');
  assert.ok(acc.universalGuideModal.value.text.includes('https://m.tb.cn/h.jDUgmKO'), 'modal includes official m.tb.cn short URL');
  assert.equal(hAcc.context.location.href, 'https://shop.test/?tab=user', 'does not navigate to WeChat-blocked Taobao URL');
  acc.closeUniversalGuideModal();
  assert.equal(acc.universalGuideModal.value.visible, false);
  acc.dispose();
  accBrowser.dispose();

  // 3. group_help: openDeepLinkedGroup preserves returnClaimModal on iOS reload & IME guard guards claim/nick Enter
  const hGh = harness({
    url: 'https://shop.test/group_help?gid=3495229659187300199',
    sessionSaved: {
      pdd_gh_return_group_v1: JSON.stringify({
        gid: '3495229659187300199',
        ts: Date.now() - 15000,
        snapshot: { group_order_id: '3495229659187300199', goods_name: '海天蚝油', help_reward_cards: 1, group_status: 'active', remain_people: 1, remaining_seconds: 3600, parse_status: 'parsed' },
      }),
    },
  });
  hGh.load('group_help');
  hGh.mounted[0]();
  await flush();
  const detailReqIdx = hGh.requests.findIndex(r => r.url.includes('/api/group_help/detail/3495229659187300199'));
  assert.ok(detailReqIdx >= 0);
  await hGh.finish(detailReqIdx, {
    status: 'success',
    data: { group_order_id: '3495229659187300199', goods_name: '海天蚝油', help_reward_cards: 1, group_status: 'active', remain_people: 1, remaining_seconds: 3600, parse_status: 'parsed' },
  });
  await flush();
  assert.equal(hGh.page.returnClaimModal.value.visible, true, 'iOS reload onto ?gid= preserves and prompts return claim modal');
  // IME composing Enter does not submit claim nickname prematurely
  hGh.page.claimModal.value = { visible: true, step: 'input', pdd_nick: '小 明', errorMsg: '', submitting: false, group: { group_order_id: '3495229659187300199' } };
  const blocked = hGh.page.onClaimNickEnter({ isComposing: true, preventDefault() {} });
  assert.equal(blocked, false, 'IME composition Enter ignored on claim nickname input');
  assert.equal(hGh.page.claimModal.value.step, 'input');

  // 4. Static HTML/CSS contracts: >=16px inputs, top toast, no lightbox tap-close on img, 2000 maxlength, bind-phone redirect, WeChat A2HS phone warning
  const styleCss = fs.readFileSync(path.join(root, 'static', 'css', 'style.css'), 'utf8');
  const ghCss = fs.readFileSync(path.join(root, 'static', 'css', 'group_help.css'), 'utf8');
  const ghHtml = fs.readFileSync(path.join(root, 'static', 'group_help.html'), 'utf8');
  const detailHtml = fs.readFileSync(path.join(root, 'static', 'detail.html'), 'utf8');
  const indexHtml = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
  const submitHtml = fs.readFileSync(path.join(root, 'static', 'submit_deal.html'), 'utf8');
  assert.match(styleCss, /\.search-input\s*\{[^}]*font-size:\s*16px/);
  assert.match(styleCss, /\.form-input\s*\{[^}]*font-size:\s*16px/);
  assert.match(styleCss, /\.universal-textarea\s*\{[^}]*font-size:\s*16px/);
  assert.match(styleCss, /\.toast-box\s*\{[^}]*top:\s*calc\(/);
  assert.match(ghCss, /\.gh-search-input\s*\{[^}]*font-size:\s*16px/);
  assert.match(ghCss, /\.gh-auth-input\s*\{[^}]*font-size:\s*16px/);
  assert.match(ghCss, /\.gh-form-textarea\s*\{[^}]*font-size:\s*16px/);
  assert.match(ghCss, /\.gh-nick-large-input\s*\{[^}]*height:\s*auto/);
  assert.ok(submitHtml.includes('font-size: 16px'));
  assert.ok(ghHtml.includes('gh-modal-mask-input'));
  assert.ok(ghHtml.includes('maxlength="2000"'));
  assert.ok(ghHtml.includes('href="/?tab=user&redirect=%2Fgroup_help%3Ftab%3Dmine"'));
  assert.ok(ghHtml.includes('@click.stop') && detailHtml.includes('@click.stop'));
  assert.ok(indexHtml.includes('universalGuideModal') && indexHtml.includes('绑定手机号'));
  assert.equal(/\.gh-boost-input\s*\{[^}]*font-size:\s*12\.5px/.test(ghCss), false, '.gh-boost-input no longer overrides 16px input font-size');
  assert.ok(ghHtml.includes('jumpToGroupH5(selectedGroup)'), 'non-WeChat browser fallback uses tracked jumpToGroupH5');

  // 5. Return-group record is consumed immediately on non-reward / ended group / popstate swipe-back (never loops for 2 hours)
  const hNoCard = harness({
    url: 'https://shop.test/group_help',
    saved: {
      pdd_gh_return_group_v1: JSON.stringify({
        gid: '3495229659187300201',
        ts: Date.now() - 15000,
        snapshot: { group_order_id: '3495229659187300201', goods_name: '普通无卡团', help_reward_cards: 0, group_status: 'active', remain_people: 1, remaining_seconds: 3600, parse_status: 'parsed' },
      }),
    },
  });
  hNoCard.load('group_help');
  hNoCard.mounted[0]();
  await flush();
  for (let i = 0; i < hNoCard.requests.length; i += 1) {
    if (hNoCard.requests[i].url.includes('/api/group_help/detail/3495229659187300201')) {
      await hNoCard.finish(i, {
        status: 'success',
        data: { group_order_id: '3495229659187300201', goods_name: '普通无卡团', help_reward_cards: 0, group_status: 'active', remain_people: 1, remaining_seconds: 3600, parse_status: 'parsed' },
      });
    }
  }
  await flush();
  assert.equal(hNoCard.page.returnClaimModal.value.visible, false);
  assert.equal(hNoCard.context.localStorage.getItem('pdd_gh_return_group_v1'), null, 'non-reward group consumes return record immediately');

  // Swipe-back popstate closes detail and also clears any pending return record
  hNoCard.page.openDetail({ group_order_id: '3495229659187300202', goods_name: '右滑测试团', help_reward_cards: 1, group_status: 'active', remain_people: 1, remaining_seconds: 3600, parse_status: 'parsed', h5_join_url: 'https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187300202' });
  hNoCard.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile/15E148 Safari/604.1';
  const h5JumpP = hNoCard.page.jumpToGroupH5(hNoCard.page.selectedGroup.value);
  assert.ok(hNoCard.requests.at(-1).url.includes('/api/group_help/click/3495229659187300202'), 'jumpToGroupH5 records click');
  assert.ok(hNoCard.context.localStorage.getItem('pdd_gh_return_group_v1'), 'jumpToGroupH5 remembers return group');
  await hNoCard.finish(hNoCard.requests.length - 1, { status: 'success', data: hNoCard.page.selectedGroup.value });
  await h5JumpP;
  assert.equal(hNoCard.context.location.href, 'https://mobile.yangkeduo.com/group7.html?group_order_id=3495229659187300202');
  hNoCard.fire('popstate', {});
  assert.equal(hNoCard.page.selectedGroup.value, null);
  assert.equal(hNoCard.context.localStorage.getItem('pdd_gh_return_group_v1'), null, 'popstate detail close clears return record');

  // 6. Detail aux coupon non-WeChat jump copies full content and opens 1800ms fallback modal with directUrl
  const hAuxMob = harness({ url: 'https://shop.test/detail?item=p1_AUX1' });
  hAuxMob.context.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile/15E148 Safari/604.1';
  hAuxMob.load('detail');
  const initAuxMob = hAuxMob.mounted[0]();
  await hAuxMob.finish(0, { status: 'success', data: { item_code: 'p1_AUX1', platform: 'pdd', platform_name: '拼多多', name: 'Test', price: 9.9 } });
  await initAuxMob;
  const openAuxMobP = hAuxMob.page.openDealAuxItem({ coupon_code: 'c1_AUX99' });
  await flush();
  await hAuxMob.finish(hAuxMob.requests.length - 1, {
    status: 'success',
    url: 'https://mobile.yangkeduo.com/coupon.html?id=99',
    final_link: 'https://mobile.yangkeduo.com/coupon.html?id=99',
    promotion_token: '⇥AUX99⇤',
    command_text: '⇥AUX99⇤\nhttps://mobile.yangkeduo.com/coupon.html?id=99',
  });
  await openAuxMobP;
  assert.equal(hAuxMob.copied.at(-1), '⇥AUX99⇤\nhttps://mobile.yangkeduo.com/coupon.html?id=99', 'aux jump copies unified full content');
  const auxFallbackTimer = [...hAuxMob.timers.values()].find(t => t.delay === 1800);
  assert.ok(auxFallbackTimer, 'aux jump schedules 1800ms fallback modal');
  auxFallbackTimer.callback();
  assert.equal(hAuxMob.page.commandModal.value.visible, true);
  assert.equal(hAuxMob.page.commandModal.value.directUrl, 'https://mobile.yangkeduo.com/coupon.html?id=99');
  hAuxMob.page.dispose();
});










