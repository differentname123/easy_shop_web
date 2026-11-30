const { createApp, ref, reactive, computed, watch, nextTick, onMounted, onBeforeUnmount } = Vue;

createApp({
  setup() {
    const authed = ref(false);
    const activeTab = ref('todo');
    const toast = ref('');
    let toastTimer = null;

    const showToast = (msg, durationMs = 2600) => {
      toast.value = String(msg || '');
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(() => { toast.value = ''; }, Math.max(1500, Number(durationMs || 2600)));
    };

    const api = async (url, options = {}) => {
      const opts = {
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
        ...options,
      };
      const resp = await fetch(url, opts);
      if (resp.status === 401 && !url.includes('/api/auth/login')) {
        authed.value = false;
        throw new Error('请先登录工作台');
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.status === 'error') {
        throw new Error(data.detail || data.message || `请求失败 (${resp.status})`);
      }
      return data.data !== undefined ? data.data : data;
    };

    // Auth
    const loginForm = reactive({ username: '', password: '' });
    const loginLoading = ref(false);
    const me = reactive({ username: '', bound_shop_uid: '', copy_templates: [], default_template_ids: [] });
    const shopBindPhone = ref('');

    // Dashboard Overview
    const overview = reactive({
      channel: 'xianyu',
      account: { bound: false, online: false, nickname: '', im_state: 'stopped', im_message: '' },
      pdd_account: { bound: false, online: false, nickname: '', message: '' },
      active_jobs: [],
      counts: { alerts: 0, chats_attention: 0, fulfillment_todos: 0, order_reminders: 0, to_order_orders: 0, waiting_ship_orders: 0, active_orders: 0, republish_alerts: 0, online_posts: 0, sold_posts: 0, ready_listings: 0, draft_listings: 0 },
      alerts: [],
      inbox_chats: [],
      active_orders: [],
      fulfillment_todos: [],
      republish_alerts: [],
    });
    const pddSnInputs = reactive({});
    const orderNoInputs = reactive({});
    const fulfillBusyId = ref('');
    const orderRefreshing = ref(false);
    const syncing = ref(false);

    const todoTotalBadge = computed(() => (
      Number(overview.counts.alerts || 0)
      + Number(overview.counts.chats_attention || 0)
      + Number(overview.counts.order_reminders ?? overview.counts.fulfillment_todos ?? 0)
      + Number(overview.counts.republish_alerts || 0)
    ));

    // Listings & Pool
    const listingMode = ref('mine');
    const listingStatus = ref('active');
    const listingSortBy = ref('updated');
    const listingSearch = ref('');
    const listings = ref([]);
    const listingsPage = ref(1);
    const listingsHasMore = ref(false);
    const listingsLoading = ref(false);
    const listingCounts = reactive({ active: 0, ready: 0, draft: 0, dismissed: 0 });
    const filteredListings = computed(() => {
      const q = listingSearch.value.trim().toLowerCase();
      if (!q) return listings.value;
      return listings.value.filter((it) => [it.title, it.product_name, it.product_id, it.main_item_code, it.online_item_id, it.listing_id]
        .some((v) => String(v || '').toLowerCase().includes(q)));
    });
    const poolSource = ref('eval');
    const evalSourceType = ref('all');
    const evalSortBy = ref('want');
    const favSortBy = ref('recent');
    const poolIncludeAll = ref(true);
    const evalFilters = reactive({ minCommission: '', minCommissionRate: '', minRatio: '', minPrice: '', maxPrice: '' });
    const favFilters = reactive({ minCommission: '', minCommissionRate: '', minPrice: '', maxPrice: '' });
    const listingFilters = reactive({ minCommission: '', minCommissionRate: '', minPrice: '', maxPrice: '' });
    const candidates = ref([]);
    const candidatesPage = ref(1);
    const candidatesTotal = ref(0);
    const candidatesHasMore = ref(false);
    const candidatesLoading = ref(false);
    const favNeedsBinding = ref(false);
    const expandedReasons = reactive({});

    // Shop Posts & All Chats
    const postStatus = ref('online');
    const postSearch = ref('');
    const posts = ref([]);
    const shopChats = ref([]);
    const postsCounts = reactive({ online: 0, sold: 0, downshelf: 0, abnormal: 0 });
    const filteredPosts = computed(() => {
      const q = postSearch.value.trim().toLowerCase();
      if (!q) return posts.value;
      return posts.value.filter((p) => [
        p.title, p.external_item_id, p.listing_title, p.main_item_code,
        p.latest_order_id, p.latest_pdd_order_sn, p.latest_order_peer_nick, p.latest_pdd_tracking_number,
      ].some((v) => String(v || '').toLowerCase().includes(q)));
    });
    const filteredShopChats = computed(() => {
      const q = postSearch.value.trim().toLowerCase();
      if (!q) return shopChats.value;
      return shopChats.value.filter((c) => {
        const ord = c.order || {};
        return [
          c.peer_nick, c.item_title, c.last_message_preview, c.external_item_id,
          ord.order_id, ord.pdd_order_sn, ord.pdd_tracking_number,
        ].some((v) => String(v || '').toLowerCase().includes(q));
      });
    });

    // Mine Logs
    const logFilter = ref('all');
    const logs = ref([]);

    // Editor
    const editor = reactive({
      visible: false,
      listingId: '',
      item: {},
      generating: false,
      initialTitle: '',
      initialDescription: '',
      form: { title: '', description: '', template_ids: [], images: [], price: 0, auto_reply_enabled: true, auto_republish_enabled: true },
    });

    // Chat Drawer
    const chatBodyRef = ref(null);
    const chat = reactive({
      visible: false,
      externalItemId: '',
      activeCid: '',
      tab: 'chat',
      data: { conversations: [], related_posts: [], title: '', price: '', pic_url: '', listing_id: '', auto_reply_enabled: true },
      logs: [],
      replyText: '',
      sending: false,
    });
    const activeConv = computed(() => (chat.data.conversations || []).find((c) => c.cid === chat.activeCid) || null);

    // Modals
    const qrModal = reactive({ visible: false, sessionId: '', qrSrc: '', message: '等待扫码...' });
    const pddModal = reactive({ visible: false, sessionId: '', shotSrc: '', inputText: '' });
    const reconcileModal = reactive({
      visible: false,
      loading: false,
      data: { to_downshelf: [], to_publish: [], blocked_listings: [], external_protected_count: 0 },
      selectedDownshelf: [],
      selectedPublish: [],
    });
    const linkModal = reactive({ visible: false, search: '', post: {}, choices: [] });
    const filteredLinkChoices = computed(() => {
      const q = (linkModal.search || '').trim().toLowerCase();
      if (!q) return linkModal.choices;
      return linkModal.choices.filter((it) => [it.title, it.product_id, it.main_item_code, it.listing_id]
        .some((v) => String(v || '').toLowerCase().includes(q)));
    });
    const historyModal = reactive({ visible: false, data: {} });
    const zoomUrl = ref('');

    let mainPollTimer = null;
    let qrPollTimer = null;
    let pddPollTimer = null;
    let copyPollTimer = null;
    let tabHistory = ['todo'];
    let lastBackHintAt = 0;
    let allowExitNext = false;

    const ensureHistoryGuard = () => {
      try {
        const st = window.history.state;
        if (!st || st.xyGuard !== 'active') {
          if (!st || st.xyGuard !== 'exit') {
            window.history.replaceState({ xyGuard: 'exit' }, '');
          }
          window.history.pushState({ xyGuard: 'active' }, '');
        }
      } catch (_) {}
    };

    const openZoom = (url) => {
      if (!url) return;
      zoomUrl.value = url;
      ensureHistoryGuard();
    };

    const formatTime = (iso) => {
      if (!iso) return '';
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
    };

    const formatDateTimeSec = (iso) => {
      if (!iso) return '';
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
    };

    const formatTimeOnly = (iso) => {
      if (!iso) return '';
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
    };

    const formatMoney = (val) => {
      const n = Number(val);
      return (Number.isFinite(n) ? n : 0).toFixed(2);
    };

    const formatRate = (val) => {
      const n = Number(val);
      return Number.isFinite(n) && n > 0 ? n.toFixed(1).replace(/\.0$/, '') : '';
    };

    const hasCommission = (item) => Boolean(
      item && item.commission_amount !== null && item.commission_amount !== undefined
      && Number.isFinite(Number(item.commission_amount))
    );

    const toOptionalFilterParam = (raw) => {
      if (raw === '' || raw === null || raw === undefined) return '';
      const n = Number(raw);
      return Number.isFinite(n) && n >= 0 ? String(n) : '';
    };

    const hasActiveFilters = (filters) => Boolean(
      filters && Object.values(filters).some((v) => toOptionalFilterParam(v) !== '')
    );

    const buildFilterQuery = (filters, includeRatio = false) => {
      if (!filters) return '';
      const pairs = [
        ['min_commission', toOptionalFilterParam(filters.minCommission)],
        ['min_commission_rate', toOptionalFilterParam(filters.minCommissionRate)],
        ['min_price', toOptionalFilterParam(filters.minPrice)],
        ['max_price', toOptionalFilterParam(filters.maxPrice)],
      ];
      if (includeRatio) pairs.push(['min_ratio', toOptionalFilterParam(filters.minRatio)]);
      return pairs
        .filter(([, val]) => val !== '')
        .map(([k, val]) => `&${k}=${encodeURIComponent(val)}`)
        .join('');
    };

    const imStateText = (st) => ({
      online: '消息实时在线',
      recovering: '消息重连中',
      offline: '消息已掉线',
      paused_risk: '风控暂停',
      attention: '消息存在补齐',
    }[st] || '消息未启动');

    const fulfillStateText = (st) => ({
      needs_pdd_order: '待填PDD单号',
      waiting_pdd_ship: '盯物流中',
      shipping_xianyu: '提交闲鱼发货中',
      shipped: '已发货',
      paused_error: '异常暂停',
      ignored: '已忽略',
    }[st] || st);

    const fulfillBadgeClass = (st) => ({
      needs_pdd_order: 'pill-orange',
      waiting_pdd_ship: 'pill-blue',
      shipping_xianyu: 'pill-blue',
      shipped: 'pill-green',
      paused_error: 'pill-red',
    }[st] || 'pill-gray');

    const logKindText = (k) => ({ ai_reply: 'AI客服', publish: '上架', downshelf: '下架', republish: '自动补架', ship: '自动发货' }[k] || k);
    const logOutcomeText = (o) => ({ sent: '已发送', success: '成功', failed: '失败', blocked: '已拦截', skipped: '已跳过', uncertain: '待确认' }[o] || o);
    const postStatusText = (s) => ({ online: '在售', sold: '已售', downshelf: '已下架', abnormal: '异常' }[s] || s);
    const isListingPublishable = (it) => Boolean(
      it && String(it.title || '').trim() && String(it.description || '').trim()
      && Number(it.price || 0) > 0 && Array.isArray(it.images) && it.images.length > 0
    );

    const jobWatchTimers = new Set();
    const watchJobOutcome = (jobId, label = '') => {
      if (!jobId) return;
      let tries = 0;
      const timer = setInterval(async () => {
        tries += 1;
        if (tries > 60) {
          clearInterval(timer);
          jobWatchTimers.delete(timer);
          return;
        }
        try {
          const j = await api(`/api/channels/xianyu/jobs/${jobId}`);
          if (j.status === 'queued' || j.status === 'running') return;
          clearInterval(timer);
          jobWatchTimers.delete(timer);
          if (j.kind === 'sync') syncing.value = false;
          if (j.status === 'failed' || j.status === 'partial') {
            const firstErr = (j.failed && j.failed[0] && j.failed[0].message) || '';
            showToast(j.error || firstErr || `${label || '操作'}失败`, 5200);
          } else if (j.status === 'cancelled') {
            showToast(j.error || j.aborted_reason || `${label || '操作'}已取消`, 4500);
          } else if (j.status === 'completed') {
            showToast(`${label || j.label || '任务'}已完成`);
          }
          await refreshCurrentView();
        } catch (_) {}
      }, 1200);
      jobWatchTimers.add(timer);
    };

    const scrollToSection = (id) => {
      const el = document.getElementById(id);
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    };

    const loadOverview = async () => {
      const d = await api('/api/workbench/overview?channel=xianyu');
      Object.assign(overview, d);
      syncing.value = (d.active_jobs || []).some((j) => j.kind === 'sync');
      if (d.counts && listingCounts.active === 0 && listingCounts.dismissed === 0) {
        const readyCnt = Number(d.counts.ready_listings || 0);
        const draftCnt = Number(d.counts.draft_listings || 0);
        if (readyCnt || draftCnt) {
          listingCounts.ready = readyCnt;
          listingCounts.draft = draftCnt;
          listingCounts.active = readyCnt + draftCnt;
        }
      }
    };

    const loadListings = async (reset = true, opts = {}) => {
      if (listingsLoading.value && !reset) return;
      const keepPages = Boolean(opts && opts.keepPages);
      const targetPage = reset ? 1 : listingsPage.value + 1;
      const pageSize = reset && keepPages && listingsPage.value > 1 ? Math.min(100, listingsPage.value * 50) : 50;
      const qParam = listingSearch.value.trim();
      listingsLoading.value = true;
      try {
        const qSuffix = qParam ? `&q=${encodeURIComponent(qParam)}` : '';
        const filterSuffix = buildFilterQuery(listingFilters, false);
        const d = await api(`/api/items?status=${listingStatus.value}&sort_by=${encodeURIComponent(listingSortBy.value)}&page=${targetPage}&page_size=${pageSize}${qSuffix}${filterSuffix}`);
        const batch = d.items || [];
        listings.value = reset ? batch : listings.value.concat(batch);
        if (reset && keepPages && listingsPage.value > 1 && batch.length > 50) {
          listingsPage.value = Math.ceil(batch.length / 50);
        } else {
          listingsPage.value = Number(d.page || targetPage);
        }
        listingsHasMore.value = Boolean(d.has_more);
        if (d.item_counts) Object.assign(listingCounts, d.item_counts);
      } catch (e) {
        if (reset) showToast(e.message);
      } finally {
        listingsLoading.value = false;
      }
    };

    const platformLabel = (p) => ({ jd: '京东', taobao: '淘宝', tb: '淘宝', pdd: '拼多多' }[String(p || '').toLowerCase()] || String(p || '').toUpperCase());

    const isReasonExpanded = (c) => Boolean(c && expandedReasons[`${c.platform}:${c.product_id}`]);
    const toggleReason = (c) => {
      if (!c) return;
      const k = `${c.platform}:${c.product_id}`;
      expandedReasons[k] = !expandedReasons[k];
    };

    const loadCandidates = async (reset = true) => {
      if (candidatesLoading.value) return;
      const targetPage = reset ? 1 : candidatesPage.value + 1;
      candidatesLoading.value = true;
      try {
        const url = poolSource.value === 'fav'
          ? `/api/candidates/favorites?sort_by=${encodeURIComponent(favSortBy.value)}&page=${targetPage}&page_size=20${buildFilterQuery(favFilters, false)}`
          : `/api/candidates/evaluations?source_type=${encodeURIComponent(evalSourceType.value)}&sort_by=${encodeURIComponent(evalSortBy.value)}&include_all_winners=${poolIncludeAll.value}&page=${targetPage}&page_size=20${buildFilterQuery(evalFilters, true)}`;
        const d = await api(url);
        const batch = d.items || [];
        candidates.value = reset ? batch : candidates.value.concat(batch);
        candidatesPage.value = Number(d.page || targetPage);
        candidatesTotal.value = Number(d.total || candidates.value.length);
        candidatesHasMore.value = Boolean(d.has_more);
        favNeedsBinding.value = Boolean(d.needs_binding);
      } catch (e) {
        if (reset) showToast(e.message);
      } finally {
        candidatesLoading.value = false;
      }
    };

    const switchPoolSource = (src) => {
      if (poolSource.value === src) return;
      poolSource.value = src;
      loadCandidates(true);
    };

    const setEvalSourceType = (st) => {
      if (evalSourceType.value === st) return;
      evalSourceType.value = st;
      loadCandidates(true);
    };

    const setEvalSortBy = (sortKey) => {
      if (evalSortBy.value === sortKey) return;
      evalSortBy.value = sortKey;
      loadCandidates(true);
    };

    const setFavSortBy = (sortKey) => {
      if (favSortBy.value === sortKey) return;
      favSortBy.value = sortKey;
      loadCandidates(true);
    };

    const setListingSortBy = (sortKey) => {
      if (listingSortBy.value === sortKey) return;
      listingSortBy.value = sortKey;
      loadListings(true);
    };

    const togglePoolIncludeAll = () => {
      poolIncludeAll.value = !poolIncludeAll.value;
      if (!poolIncludeAll.value && toOptionalFilterParam(evalFilters.minRatio) !== '' && Number(evalFilters.minRatio) < 1) {
        evalFilters.minRatio = '';
      }
      loadCandidates(true);
    };

    const resetEvalFilters = () => {
      Object.assign(evalFilters, { minCommission: '', minCommissionRate: '', minRatio: '', minPrice: '', maxPrice: '' });
      loadCandidates(true);
    };

    const resetFavFilters = () => {
      Object.assign(favFilters, { minCommission: '', minCommissionRate: '', minPrice: '', maxPrice: '' });
      loadCandidates(true);
    };

    const resetListingFilters = () => {
      Object.assign(listingFilters, { minCommission: '', minCommissionRate: '', minPrice: '', maxPrice: '' });
      loadListings(true);
    };

    const loadPosts = async () => {
      if (postStatus.value === 'chats') {
        const d = await api('/api/channels/xianyu/conversations?limit=80');
        shopChats.value = d.conversations || [];
        return;
      }
      const d = await api(`/api/channels/xianyu/posts?status=${postStatus.value}`);
      posts.value = d.items || [];
      Object.assign(postsCounts, d.counts || {});
    };

    const loadLogs = async () => {
      const d = await api(`/api/channels/xianyu/logs?kind=${logFilter.value}&limit=80`);
      logs.value = d.logs || [];
    };

    const refreshCurrentView = async (opts = {}) => {
      const fromPoll = Boolean(opts && opts.fromPoll);
      const modalBlocking = editor.visible || linkModal.visible || reconcileModal.visible;
      try {
        await loadOverview();
        if (!fromPoll || !modalBlocking) {
          if (activeTab.value === 'listings') {
            if (listingMode.value === 'mine') await loadListings(true, { keepPages: true });
            else if (candidates.value.length === 0) await loadCandidates(true);
          } else if (activeTab.value === 'shop') {
            await loadPosts();
          } else if (activeTab.value === 'mine') {
            await loadLogs();
          }
        }
        if (editor.visible && editor.listingId) {
          api(`/api/items/${editor.listingId}`).then((latest) => {
            if (editor.visible && latest && latest.listing_id === editor.listingId) editor.item = latest;
          }).catch(() => {});
        }
        if (chat.visible && chat.externalItemId) {
          await refreshChat('', { preserveScroll: true });
        }
      } catch (_) {}
    };

    const ensureXianyuBound = () => {
      if (overview.account && overview.account.bound) return true;
      if (window.confirm('尚未扫码绑定闲鱼卖家号，现在前往「我的」页面扫码绑定吗？')) {
        switchTab('mine');
        startXianyuQr();
      }
      return false;
    };

    const switchTab = async (tab, recordHistory = true) => {
      activeTab.value = tab;
      if (recordHistory) {
        if (tabHistory[tabHistory.length - 1] !== tab) tabHistory.push(tab);
        if (tabHistory.length > 20) tabHistory = tabHistory.slice(-20);
      }
      ensureHistoryGuard();
      await refreshCurrentView();
    };

    const doLogin = async () => {
      if (!loginForm.username || !loginForm.password) return showToast('请输入用户名和密码');
      loginLoading.value = true;
      try {
        await api('/api/auth/login', { method: 'POST', body: JSON.stringify(loginForm) });
        await bootstrap();
      } catch (e) {
        showToast(e.message);
      } finally {
        loginLoading.value = false;
      }
    };

    const doLogout = async () => {
      if (!window.confirm('确定退出当前工作台登录吗？')) return;
      try {
        await api('/api/auth/logout', { method: 'POST' });
        authed.value = false;
      } catch (e) { showToast(e.message); }
    };

    const bootstrap = async () => {
      const m = await api('/api/auth/me');
      Object.assign(me, m);
      if (m.item_counts) Object.assign(listingCounts, m.item_counts);
      authed.value = true;
      tabHistory = [activeTab.value || 'todo'];
      ensureHistoryGuard();
      await refreshCurrentView();
    };

    const triggerSync = async () => {
      if (!ensureXianyuBound()) return;
      try {
        syncing.value = true;
        const res = await api('/api/channels/xianyu/sync', { method: 'POST' });
        showToast('正在后台同步店铺与实时核价...');
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '店铺同步');
        await loadOverview();
      } catch (e) {
        syncing.value = false;
        showToast(e.message);
      }
    };

    const downshelfPost = async (extId, title) => {
      if (!ensureXianyuBound()) return;
      try {
        const res = await api('/api/channels/xianyu/downshelf', { method: 'POST', body: JSON.stringify({ external_item_id: extId }) });
        showToast(`正在下架：${title || extId}`);
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, `下架「${title || extId}」`);
      } catch (e) { showToast(e.message, 4500); }
    };

    const clearPostDownshelfError = async (extId) => {
      try {
        await api(`/api/channels/xianyu/posts/${extId}/downshelf-error/clear`, { method: 'POST' });
        await refreshCurrentView();
      } catch (e) { showToast(e.message); }
    };

    const downshelfAllAlerts = async () => {
      if (!ensureXianyuBound()) return;
      const ids = (overview.alerts || []).map((a) => a.external_item_id).filter(Boolean);
      if (!ids.length) return;
      if (!window.confirm(`确定批量下架全部 ${ids.length} 件货源异常商品吗？`)) return;
      try {
        const res = await api('/api/channels/xianyu/reconcile/apply', {
          method: 'POST',
          body: JSON.stringify({ downshelf_item_ids: ids, publish_listing_ids: [] }),
        });
        showToast(`已提交批量下架 ${ids.length} 件异常商品`);
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '批量下架');
      } catch (e) { showToast(e.message, 4500); }
    };

    const refreshAfterFulfillmentOp = async () => {
      await loadOverview();
      if (chat.visible && chat.externalItemId) {
        await refreshChat(chat.activeCid || '', { preserveScroll: true });
      }
      if (activeTab.value === 'shop') {
        await loadPosts();
      }
    };

    const bindPddSn = async (f) => {
      const sn = (pddSnInputs[f.cid] || '').trim();
      if (!sn) return showToast('请输入拼多多订单号');
      try {
        await api('/api/pdd-buyer/fulfillments/bind', {
          method: 'POST',
          body: JSON.stringify({ channel: 'xianyu', external_item_id: f.external_item_id, cid: f.cid, pdd_order_sn: sn }),
        });
        delete pddSnInputs[f.cid];
        showToast('已绑定！后台每180秒自动跟单发货');
        await refreshAfterFulfillmentOp();
      } catch (e) { showToast(e.message, 4000); }
    };

    const ignoreFulfillment = async (f) => {
      if (!window.confirm('确定将该笔订单标记为「无需拼多多代拍」吗？')) return;
      try {
        await api('/api/pdd-buyer/fulfillments/ignore', {
          method: 'POST',
          body: JSON.stringify({ channel: 'xianyu', external_item_id: f.external_item_id, cid: f.cid, xianyu_order_id: f.xianyu_order_id || '' }),
        });
        showToast('已设为无需拼多多代拍');
        await refreshAfterFulfillmentOp();
      } catch (e) { showToast(e.message); }
    };

    const syncFulfillment = async (fid) => {
      if (!fid || fulfillBusyId.value) return;
      fulfillBusyId.value = fid;
      try {
        await api(`/api/pdd-buyer/fulfillments/${fid}/sync`, { method: 'POST' });
        showToast('已核查一次拼多多物流');
        await refreshAfterFulfillmentOp();
      } catch (e) {
        showToast(e.message, 4000);
      } finally {
        fulfillBusyId.value = '';
      }
    };

    const retryFulfillment = async (fid) => {
      if (!fid || fulfillBusyId.value) return;
      fulfillBusyId.value = fid;
      try {
        await api(`/api/pdd-buyer/fulfillments/${fid}/retry`, { method: 'POST' });
        showToast('已触发重试');
        await refreshAfterFulfillmentOp();
      } catch (e) {
        showToast(e.message, 4000);
      } finally {
        fulfillBusyId.value = '';
      }
    };

    const unbindFulfillment = async (fid) => {
      if (!window.confirm('确定解绑当前拼多多单号吗？')) return;
      try {
        await api(`/api/pdd-buyer/fulfillments/${fid}`, { method: 'DELETE' });
        showToast('已解绑单号');
        await refreshAfterFulfillmentOp();
      } catch (e) { showToast(e.message); }
    };

    const confirmOrderPlaced = async (ord) => {
      if (!ord || !ord.cid) return;
      const no = (orderNoInputs[ord.cid] || '').trim();
      if (!no) return showToast('请先输入上游采购订单号（方便后续追溯）', 3500);
      const busyKey = ord.fulfillment_id || ord.cid;
      if (fulfillBusyId.value) return;
      fulfillBusyId.value = busyKey;
      try {
        const res = await api(`/api/channels/xianyu/orders/${encodeURIComponent(ord.cid)}/order-confirm`, {
          method: 'POST',
          body: JSON.stringify({ ordered: true, upstream_order_no: no }),
        });
        delete orderNoInputs[ord.cid];
        if (res && res.pdd_tracking_started) {
          showToast('已记录采购单号，并已开启拼多多自动追物流');
        } else if (res && res.pdd_tracking_note) {
          showToast(`已记录采购单号（未开启PDD自动追单：${res.pdd_tracking_note}）`, 4000);
        } else {
          showToast('已标记为「已下单 · 待发货」，拿到快递单号填回闲鱼后点我已发货');
        }
        await refreshAfterFulfillmentOp();
      } catch (e) {
        showToast(e.message, 4000);
      } finally {
        fulfillBusyId.value = '';
      }
    };

    const cancelOrderPlaced = async (ord) => {
      if (!ord || !ord.cid) return;
      const busyKey = ord.fulfillment_id || ord.cid;
      if (fulfillBusyId.value) return;
      fulfillBusyId.value = busyKey;
      try {
        const prevNo = ord.upstream_order_no || '';
        await api(`/api/channels/xianyu/orders/${encodeURIComponent(ord.cid)}/order-confirm`, {
          method: 'POST',
          body: JSON.stringify({ ordered: false }),
        });
        if (prevNo) orderNoInputs[ord.cid] = prevNo;
        showToast('已撤回为未下单，可修改单号后重新确认');
        await refreshAfterFulfillmentOp();
      } catch (e) {
        showToast(e.message, 4000);
      } finally {
        fulfillBusyId.value = '';
      }
    };

    const enablePddTracking = async (ord) => {
      if (!ord || !ord.cid) return;
      const sn = String(ord.upstream_order_no || '').trim();
      if (!sn) return showToast('请先输入拼多多单号');
      const busyKey = ord.fulfillment_id || ord.cid;
      if (fulfillBusyId.value) return;
      fulfillBusyId.value = busyKey;
      try {
        await api('/api/pdd-buyer/fulfillments/bind', {
          method: 'POST',
          body: JSON.stringify({
            channel: 'xianyu',
            external_item_id: ord.external_item_id,
            cid: ord.cid,
            pdd_order_sn: sn,
          }),
        });
        showToast('已开启拼多多自动追物流');
        await refreshAfterFulfillmentOp();
      } catch (e) {
        showToast(e.message, 4000);
      } finally {
        fulfillBusyId.value = '';
      }
    };

    const confirmOrderShipped = async (ord, shipped = true) => {
      if (!ord || !ord.cid) return;
      const busyKey = ord.fulfillment_id || ord.cid;
      if (fulfillBusyId.value) return;
      fulfillBusyId.value = busyKey;
      try {
        await api(`/api/channels/xianyu/orders/${encodeURIComponent(ord.cid)}/ship-confirm`, {
          method: 'POST',
          body: JSON.stringify({ shipped: Boolean(shipped) }),
        });
        showToast(shipped ? '已标记发货，取消强制提醒' : '已撤回为未发货，恢复强制提醒');
        await refreshAfterFulfillmentOp();
      } catch (e) {
        showToast(e.message, 4000);
      } finally {
        fulfillBusyId.value = '';
      }
    };

    const refreshOrderCard = async (ord) => {
      if (!ord || !ord.cid) return;
      const busyKey = ord.fulfillment_id || ord.cid;
      if (fulfillBusyId.value) return;
      fulfillBusyId.value = busyKey;
      try {
        await api(`/api/channels/xianyu/conversations/${encodeURIComponent(ord.cid)}/order/refresh`, { method: 'POST' });
        showToast('已刷新闲鱼订单状态');
        await refreshAfterFulfillmentOp();
      } catch (e) {
        showToast(e.message, 4000);
      } finally {
        fulfillBusyId.value = '';
      }
    };

    const retryRepublish = async (extId) => {
      if (!ensureXianyuBound()) return;
      try {
        const res = await api(`/api/channels/xianyu/posts/${extId}/retry-republish`, { method: 'POST' });
        showToast('已提交自动补架');
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '自动补架');
      } catch (e) { showToast(e.message, 4500); }
    };

    const disableItemRepublish = async (rp) => {
      if (!rp || !rp.listing_id) return;
      if (!window.confirm(`确定关闭「${rp.title || rp.listing_id}」的售罄自动补架吗？之后可在商品编辑页重新开启。`)) return;
      try {
        await api(`/api/items/${rp.listing_id}`, {
          method: 'PATCH',
          body: JSON.stringify({ auto_republish_enabled: false }),
        });
        showToast('已关闭该商品自动补架并清理提醒');
        await refreshCurrentView();
      } catch (e) { showToast(e.message); }
    };

    // Pool & Listings
    const draftCandidate = async (c) => {
      try {
        const res = await api('/api/items/draft', {
          method: 'POST',
          body: JSON.stringify({ platform: c.platform, product_id: c.product_id, source_origin: c.source_origin, auto_generate_copy: true }),
        });
        showToast('已录用并开始后台生成文案');
        candidates.value = candidates.value.filter((x) => !(x.platform === c.platform && x.product_id === c.product_id));
        candidatesTotal.value = Math.max(0, Number(candidatesTotal.value || 0) - 1);
        await openEditor(res.listing_id);
      } catch (e) { showToast(e.message); }
    };

    const dismissCandidate = async (c) => {
      try {
        await api('/api/candidates/dismiss', { method: 'POST', body: JSON.stringify({ platform: c.platform, product_id: c.product_id, source_origin: c.source_origin }) });
        candidates.value = candidates.value.filter((x) => !(x.platform === c.platform && x.product_id === c.product_id));
        candidatesTotal.value = Math.max(0, Number(candidatesTotal.value || 0) - 1);
      } catch (e) { showToast(e.message); }
    };

    const openEditor = async (lid) => {
      try {
        const it = await api(`/api/items/${lid}`);
        editor.listingId = lid;
        editor.item = it;
        editor.initialTitle = it.title || '';
        editor.initialDescription = it.description || '';
        editor.form = {
          title: it.title || '',
          description: it.description || '',
          template_ids: [...(it.template_ids || [])],
          images: [...(it.images || [])],
          price: Number(it.price || 0),
          auto_reply_enabled: it.auto_reply_enabled !== false,
          auto_republish_enabled: it.auto_republish_enabled !== false,
        };
        editor.generating = it.copy_status === 'generating';
        editor.visible = true;
        ensureHistoryGuard();
        if (editor.generating) startCopyPoll(lid);
      } catch (e) { showToast(e.message); }
    };

    const startCopyPoll = (lid) => {
      if (copyPollTimer) clearInterval(copyPollTimer);
      copyPollTimer = setInterval(async () => {
        if (!editor.visible || editor.listingId !== lid) {
          clearInterval(copyPollTimer);
          return;
        }
        try {
          const it = await api(`/api/items/${lid}`);
          if (it.copy_status !== 'generating') {
            clearInterval(copyPollTimer);
            editor.generating = false;
            editor.item = it;
            if ((editor.form.description === editor.initialDescription || !editor.form.description.trim()) && it.description) {
              editor.form.description = it.description;
              editor.initialDescription = it.description;
            }
            if (editor.form.title === editor.initialTitle && it.title) {
              editor.form.title = it.title;
              editor.initialTitle = it.title;
            }
            if (it.copy_status === 'failed') showToast(it.copy_error || 'AI 生成失败');
          }
        } catch (_) {}
      }, 1500);
    };

    const closeEditor = () => {
      editor.visible = false;
      if (copyPollTimer) clearInterval(copyPollTimer);
    };

    const toggleTemplate = (tid) => {
      const idx = editor.form.template_ids.indexOf(tid);
      if (idx >= 0) editor.form.template_ids.splice(idx, 1);
      else editor.form.template_ids.push(tid);
    };

    const regenerateCopy = async () => {
      editor.generating = true;
      try {
        const res = await api(`/api/items/${editor.listingId}/generate-copy`, { method: 'POST' });
        editor.form.title = res.title;
        editor.form.description = res.description;
        editor.initialTitle = res.title;
        editor.initialDescription = res.description;
        Object.assign(editor.item, res);
        showToast('文案已重新生成');
      } catch (e) {
        showToast(e.message);
      } finally {
        editor.generating = false;
      }
    };

    const unusedPoolImages = computed(() => {
      const used = new Set((editor.form.images || []).map((x) => (x && x.url ? x.url : '')));
      const pool = [];
      const seen = new Set();
      const pushUrl = (url, origin) => {
        if (!url || used.has(url) || seen.has(url)) return;
        seen.add(url);
        pool.push({ url, origin });
      };
      (editor.item.available_official_images || []).forEach((u) => pushUrl(u, 'official'));
      (editor.item.available_deal_images || []).forEach((u) => pushUrl(u, 'deal'));
      return pool;
    });

    const addPoolImage = (pimg) => {
      if (!pimg || !pimg.url) return;
      if ((editor.form.images || []).length >= 9) return showToast('最多保留 9 张图片');
      if ((editor.form.images || []).some((x) => x.url === pimg.url)) return;
      editor.form.images.push({ url: pimg.url, origin: pimg.origin || 'official' });
    };

    const setEditorCover = (idx) => {
      const list = editor.form.images || [];
      if (idx <= 0 || idx >= list.length) return;
      const [picked] = list.splice(idx, 1);
      list.unshift(picked);
    };

    const attractTemplates = computed(() => (me.copy_templates || []).filter((t) => t.group === 'attract'));
    const ruleTemplates = computed(() => (me.copy_templates || []).filter((t) => t.group !== 'attract'));
    const templateOrderIndex = (tid) => (editor.form.template_ids || []).indexOf(tid);
    const clearEditorTemplates = () => { editor.form.template_ids = []; };

    const selectedTemplateText = computed(() => {
      const byId = {};
      (me.copy_templates || []).forEach((t) => { byId[t.id] = t.content || ''; });
      return (editor.form.template_ids || []).map((id) => byId[id]).filter(Boolean).join('\n\n');
    });

    const editorFormattedPreview = computed(() => {
      const parts = [
        (editor.form.title || '').trim(),
        (editor.form.description || '').trim(),
        selectedTemplateText.value.trim(),
      ].filter(Boolean);
      return parts.join('\n\n');
    });

    const copyText = async (txt) => {
      if (!txt) return;
      try {
        await navigator.clipboard.writeText(txt);
        showToast('已复制到剪贴板');
      } catch (_) {
        showToast('复制失败，请长按手动选择');
      }
    };

    const onUploadImage = (e) => {
      const files = Array.from((e.target && e.target.files) || []);
      if (!files.length) return;
      for (const file of files) {
        if ((editor.form.images || []).length >= 9) break;
        const reader = new FileReader();
        reader.onload = () => {
          const img = new Image();
          img.onload = async () => {
            if ((editor.form.images || []).length >= 9) return;
            const canvas = document.createElement('canvas');
            const scale = Math.min(1, 1400 / Math.max(img.width, img.height));
            canvas.width = Math.round(img.width * scale);
            canvas.height = Math.round(img.height * scale);
            canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
            try {
              const b64 = canvas.toDataURL('image/jpeg', 0.85);
              const res = await api('/api/assets/upload', { method: 'POST', body: JSON.stringify({ image_base64: b64 }) });
              editor.form.images.push({ url: res.url, origin: 'upload' });
            } catch (err) { showToast(err.message); }
          };
          img.src = reader.result;
        };
        reader.readAsDataURL(file);
      }
      e.target.value = '';
    };

    const saveEditor = async (targetStatus) => {
      try {
        await api(`/api/items/${editor.listingId}`, {
          method: 'PATCH',
          body: JSON.stringify({ ...editor.form, status: targetStatus }),
        });
        showToast(targetStatus === 'ready' ? '已保存为就绪' : '草稿已保存');
        closeEditor();
        await refreshCurrentView();
      } catch (e) { showToast(e.message); }
    };

    const saveAndPublish = async () => {
      if (editor.item && editor.item.is_published_online) {
        return showToast('该商品已在闲鱼在售中，请先下架或点「保存本地修改」');
      }
      if (!(editor.form.images && editor.form.images.length)) return showToast('请至少保留 1 张商品图片');
      if (!String(editor.form.title || '').trim()) return showToast('请先填写商品标题');
      if (!String(editor.form.description || '').trim()) {
        return showToast(editor.generating ? 'AI 正在生成文案，请稍等几秒再上架' : '请先生成或填写商品文案');
      }
      if (!(Number(editor.form.price) > 0)) return showToast('请填写大于 0 的闲鱼售价');
      if (!ensureXianyuBound()) return;
      try {
        await api(`/api/items/${editor.listingId}`, {
          method: 'PATCH',
          body: JSON.stringify({ ...editor.form, status: 'ready' }),
        });
        closeEditor();
        await publishListing(editor.listingId);
      } catch (e) { showToast(e.message); }
    };

    const dismissEditingItem = async () => {
      const tip = (editor.item && editor.item.is_published_online)
        ? `⚠️「${editor.form.title || editor.listingId}」当前正在闲鱼在售！移出选品库后不会自动下架线上帖（可通过「对账同步」统一下架）。确定继续移出吗？`
        : `确定将「${editor.form.title || editor.listingId}」移出选品库吗？（之后仍可在挑品池重新选用）`;
      if (!window.confirm(tip)) return;
      try {
        await api(`/api/items/${editor.listingId}`, { method: 'DELETE' });
        showToast('已移出选品库');
        closeEditor();
        await refreshCurrentView();
      } catch (e) { showToast(e.message); }
    };

    const dismissListing = async (it) => {
      if (!it || !it.listing_id) return;
      if (it.is_published_online) {
        const tip = `⚠️「${it.title || it.listing_id}」当前正在闲鱼在售！移出后不会自动下架线上帖（可通过「对账同步」统一下架）。确定继续移出吗？`;
        if (!window.confirm(tip)) return;
      }
      try {
        await api(`/api/items/${it.listing_id}`, { method: 'DELETE' });
        listings.value = listings.value.filter((x) => x.listing_id !== it.listing_id);
        showToast('已移出商品库，挑品池中仍可随时选用');
        await refreshCurrentView();
      } catch (e) { showToast(e.message); }
    };

    const restoreListing = async (it) => {
      if (!it || !it.listing_id) return;
      try {
        await api(`/api/items/${it.listing_id}`, { method: 'PATCH', body: JSON.stringify({ status: 'draft' }) });
        showToast('已恢复到商品库（草稿）');
        await refreshCurrentView();
      } catch (e) { showToast(e.message); }
    };

    const clearEditorFailure = async () => {
      if (!editor.listingId) return;
      try {
        await api(`/api/items/${editor.listingId}/failure/clear`, { method: 'POST' });
        if (editor.item) editor.item.last_publish_error = null;
        if (activeTab.value === 'listings' && listingMode.value === 'mine') await loadListings(true);
      } catch (e) { showToast(e.message); }
    };

    const openChatFromEditor = async () => {
      const extId = editor.item && editor.item.online_item_id;
      if (!extId) return;
      closeEditor();
      await openChatByItem(extId);
    };

    const downshelfFromEditor = async () => {
      const extId = editor.item && editor.item.online_item_id;
      if (!extId) return;
      await downshelfPost(extId, editor.form.title || editor.item.title);
    };

    const publishListing = async (lid) => {
      if (!ensureXianyuBound()) return;
      try {
        const res = await api('/api/channels/xianyu/publish', { method: 'POST', body: JSON.stringify({ listing_id: lid }) });
        showToast('正在后台核价并上架...');
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '商品上架');
      } catch (e) {
        showToast(e.message, 4500);
        if (String(e.message || '').includes('在售')) await refreshCurrentView();
      }
    };

    const clearItemFailure = async (lid) => {
      try {
        await api(`/api/items/${lid}/failure/clear`, { method: 'POST' });
        await loadListings(true);
      } catch (e) { showToast(e.message); }
    };

    const openReconcile = async (forceRefresh = false) => {
      if (forceRefresh && !ensureXianyuBound()) return;
      reconcileModal.loading = true;
      reconcileModal.visible = true;
      ensureHistoryGuard();
      try {
        const d = await api('/api/channels/xianyu/reconcile/preview', {
          method: 'POST',
          body: JSON.stringify({ refresh: Boolean(forceRefresh), scan_upstream: true }),
        });
        reconcileModal.data = d;
        reconcileModal.selectedDownshelf = (d.to_downshelf || []).map((x) => x.external_item_id).filter(Boolean);
        reconcileModal.selectedPublish = (d.to_publish || []).map((x) => x.listing_id).filter(Boolean);
      } catch (e) {
        showToast(e.message);
      } finally {
        reconcileModal.loading = false;
      }
    };

    const applyReconcile = async () => {
      if (!ensureXianyuBound()) return;
      if (!reconcileModal.selectedDownshelf.length && !reconcileModal.selectedPublish.length) {
        return showToast('请至少勾选 1 项待处理商品');
      }
      try {
        const res = await api('/api/channels/xianyu/reconcile/apply', {
          method: 'POST',
          body: JSON.stringify({
            downshelf_item_ids: [...reconcileModal.selectedDownshelf],
            publish_listing_ids: [...reconcileModal.selectedPublish],
          }),
        });
        reconcileModal.visible = false;
        showToast('正在执行对账同步...');
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '对账同步');
      } catch (e) { showToast(e.message, 4500); }
    };

    // Chat Drawer
    const scrollChatToBottom = (force = false) => {
      const el = chatBodyRef.value;
      if (!el) return;
      if (force || (el.scrollHeight - el.scrollTop - el.clientHeight < 90)) {
        el.scrollTop = el.scrollHeight;
      }
    };

    const openChatByItem = async (extId, preferCid = '') => {
      chat.externalItemId = extId;
      chat.tab = 'chat';
      chat.visible = true;
      ensureHistoryGuard();
      await refreshChat(preferCid, { forceScroll: true });
      if (activeConv.value && (activeConv.value.unread_count > 0 || activeConv.value.ai_replied_unread)) {
        await markChatRead(activeConv.value.cid, { silent: true });
      }
    };

    const refreshChat = async (preferCid = '', opts = {}) => {
      const preserveScroll = Boolean(opts && opts.preserveScroll);
      const forceScroll = Boolean(opts && opts.forceScroll);
      const el = chatBodyRef.value;
      const wasNearBottom = !el || (el.scrollHeight - el.scrollTop - el.clientHeight < 90);
      try {
        const d = await api(`/api/channels/xianyu/posts/${chat.externalItemId}/conversations`);
        chat.data = d;
        const convs = d.conversations || [];
        if (preferCid && convs.some((c) => c.cid === preferCid)) {
          chat.activeCid = preferCid;
        } else if (!convs.some((c) => c.cid === chat.activeCid)) {
          chat.activeCid = convs[0] ? convs[0].cid : '';
        }
        if (forceScroll || (preserveScroll && wasNearBottom)) {
          await nextTick();
          scrollChatToBottom(true);
        }
      } catch (e) { showToast(e.message); }
    };

    const selectChatConv = async (cid) => {
      chat.activeCid = cid;
      await nextTick();
      scrollChatToBottom(true);
      const c = (chat.data.conversations || []).find((x) => x.cid === cid);
      if (c && (c.unread_count > 0 || c.ai_replied_unread)) {
        markChatRead(cid, { silent: true });
      }
    };

    const markChatRead = async (cid, opts = {}) => {
      const silent = Boolean(opts && opts.silent);
      if (!cid) return;
      (chat.data.conversations || []).forEach((c) => {
        if (c.cid === cid) {
          c.unread_count = 0;
          c.ai_replied_unread = false;
          c.awaiting_reply = false;
        }
      });
      overview.inbox_chats = (overview.inbox_chats || []).filter((c) => c.cid !== cid);
      overview.counts.chats_attention = overview.inbox_chats.length;
      try {
        const res = await api(`/api/channels/xianyu/conversations/${cid}/read`, { method: 'POST' });
        if (res && res.conversation) {
          const idx = (chat.data.conversations || []).findIndex((c) => c.cid === cid);
          if (idx >= 0) chat.data.conversations.splice(idx, 1, res.conversation);
        }
        await loadOverview();
        if (activeTab.value === 'shop') await loadPosts();
      } catch (e) {
        if (!silent) showToast(e.message);
      }
    };

    const onChatEnter = (e) => {
      if (!e || e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      sendChatText();
    };

    const sendChatText = async () => {
      const txt = chat.replyText.trim();
      if (!txt || !chat.activeCid || chat.sending) return;
      chat.sending = true;
      try {
        await api(`/api/channels/xianyu/conversations/${chat.activeCid}/reply`, { method: 'POST', body: JSON.stringify({ text: txt }) });
        chat.replyText = '';
        await refreshChat(chat.activeCid, { forceScroll: true });
        await loadOverview();
      } catch (e) { showToast(e.message); } finally { chat.sending = false; }
    };

    const onPickChatImg = (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file || !chat.activeCid) return;
      const reader = new FileReader();
      reader.onload = async () => {
        try {
          await api(`/api/channels/xianyu/conversations/${chat.activeCid}/reply-image`, {
            method: 'POST',
            body: JSON.stringify({ image_base64: reader.result }),
          });
          await refreshChat(chat.activeCid, { forceScroll: true });
        } catch (err) { showToast(err.message); }
      };
      reader.readAsDataURL(file);
      e.target.value = '';
    };

    const toggleChatListingAi = async () => {
      const lid = chat.data.listing_id;
      if (!lid) return;
      const nextVal = !chat.data.auto_reply_enabled;
      try {
        await api(`/api/items/${lid}`, { method: 'PATCH', body: JSON.stringify({ auto_reply_enabled: nextVal }) });
        chat.data.auto_reply_enabled = nextVal;
        showToast(nextVal ? '已开启本品 AI 自动回复' : '已切为手动模式');
      } catch (e) { showToast(e.message); }
    };

    const openEditorFromChat = async () => {
      const lid = chat.data && chat.data.listing_id;
      if (!lid) return;
      closeChat();
      await openEditor(lid);
    };

    const loadChatLogs = async () => {
      try {
        const d = await api(`/api/channels/xianyu/logs?external_item_id=${chat.externalItemId}&limit=40`);
        chat.logs = d.logs || [];
      } catch (_) {}
    };

    const refreshConvOrder = async (cid) => {
      if (!cid || orderRefreshing.value) return;
      orderRefreshing.value = true;
      try {
        const res = await api(`/api/channels/xianyu/conversations/${cid}/order/refresh`, { method: 'POST' });
        if (res && res.conversation) {
          const idx = (chat.data.conversations || []).findIndex((c) => c.cid === cid);
          if (idx >= 0) chat.data.conversations.splice(idx, 1, res.conversation);
        }
        showToast('已拉取最新闲鱼订单状态');
        await loadOverview();
        if (activeTab.value === 'shop') await loadPosts();
      } catch (e) {
        showToast(e.message);
      } finally {
        orderRefreshing.value = false;
      }
    };

    const switchChatPost = async (extId) => {
      if (!extId) return;
      chat.externalItemId = extId;
      chat.activeCid = '';
      chat.tab = 'chat';
      await refreshChat('', { forceScroll: true });
    };

    const closeChat = () => { chat.visible = false; };

    // Link & History & Accounts
    const openLinkModal = async (p) => {
      linkModal.post = p;
      linkModal.search = '';
      try {
        const d = await api('/api/items?status=active&page=1&page_size=100');
        linkModal.choices = d.items || [];
        linkModal.visible = true;
        ensureHistoryGuard();
      } catch (e) { showToast(e.message); }
    };

    const confirmLink = async (lid) => {
      try {
        await api(`/api/channels/xianyu/posts/${linkModal.post.external_item_id}/link`, { method: 'POST', body: JSON.stringify({ listing_id: lid }) });
        linkModal.visible = false;
        showToast(lid ? '已关联到选品库' : '已解除关联');
        await loadPosts();
      } catch (e) { showToast(e.message); }
    };

    const openHistory = async (lid) => {
      try {
        historyModal.data = await api(`/api/items/${lid}/history`);
        historyModal.visible = true;
        ensureHistoryGuard();
      } catch (e) { showToast(e.message); }
    };

    const startXianyuQr = async () => {
      try {
        const s = await api('/api/channels/xianyu/login/start', { method: 'POST' });
        qrModal.sessionId = s.session_id;
        qrModal.message = s.message || '请用闲鱼 App 扫码';
        qrModal.qrSrc = `/api/channels/xianyu/login/qr/${s.session_id}?t=${Date.now()}`;
        qrModal.visible = true;
        ensureHistoryGuard();
        if (qrPollTimer) clearInterval(qrPollTimer);
        qrPollTimer = setInterval(async () => {
          if (!qrModal.visible) { clearInterval(qrPollTimer); return; }
          try {
            const st = await api(`/api/channels/xianyu/login/status/${qrModal.sessionId}`);
            qrModal.message = st.message || st.state;
            if (st.state === 'success') {
              clearInterval(qrPollTimer);
              qrModal.visible = false;
              showToast('闲鱼登录成功！');
              await loadOverview();
            } else if (st.state === 'expired' || st.state === 'failed' || st.state === 'risk_blocked') {
              clearInterval(qrPollTimer);
            }
          } catch (_) {}
        }, 1500);
      } catch (e) { showToast(e.message); }
    };

    const closeQrModal = async () => {
      qrModal.visible = false;
      if (qrPollTimer) clearInterval(qrPollTimer);
      if (qrModal.sessionId) {
        api('/api/channels/xianyu/login/cancel', { method: 'POST', body: JSON.stringify({ session_id: qrModal.sessionId }) }).catch(() => {});
      }
    };

    const checkXianyuStatus = async () => {
      try {
        const r = await api('/api/channels/xianyu/status', { method: 'POST' });
        showToast(r.online ? '闲鱼在线状态正常' : (r.message || '账号未在线'));
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const reconnectIm = async () => {
      try {
        await api('/api/channels/xianyu/im/reconnect', { method: 'POST', body: JSON.stringify({ force_refresh: true }) });
        showToast('正在重连 IM 实时消息...');
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const refreshPddShot = () => {
      if (pddModal.sessionId) {
        pddModal.shotSrc = `/api/pdd-buyer/login/${pddModal.sessionId}/screenshot?t=${Date.now()}`;
      }
    };

    const startPddLogin = async () => {
      try {
        const s = await api('/api/pdd-buyer/login/start', { method: 'POST' });
        pddModal.sessionId = s.session_id;
        pddModal.visible = true;
        ensureHistoryGuard();
        refreshPddShot();
        if (pddPollTimer) clearInterval(pddPollTimer);
        pddPollTimer = setInterval(async () => {
          if (!pddModal.visible) { clearInterval(pddPollTimer); return; }
          refreshPddShot();
          try {
            const st = await api(`/api/pdd-buyer/login/${pddModal.sessionId}/status`);
            if (st.state === 'success') {
              clearInterval(pddPollTimer);
              pddModal.visible = false;
              showToast('拼多多账号绑定成功！');
              await loadOverview();
            }
          } catch (_) {}
        }, 1200);
      } catch (e) { showToast(e.message); }
    };

    const onClickPddScreen = async (e) => {
      try {
        const rect = e.target.getBoundingClientRect();
        const rx = (e.clientX - rect.left) / rect.width;
        const ry = (e.clientY - rect.top) / rect.height;
        await api(`/api/pdd-buyer/login/${pddModal.sessionId}/click`, { method: 'POST', body: JSON.stringify({ rx, ry }) });
        refreshPddShot();
      } catch (err) { showToast(err.message); }
    };

    const sendPddInput = async () => {
      if (!pddModal.inputText) return showToast('请先输入要发送的内容');
      try {
        await api(`/api/pdd-buyer/login/${pddModal.sessionId}/input`, { method: 'POST', body: JSON.stringify({ text: pddModal.inputText, clear_first: false }) });
        pddModal.inputText = '';
        refreshPddShot();
      } catch (err) { showToast(err.message); }
    };

    const finishPddLogin = async () => {
      try {
        const r = await api(`/api/pdd-buyer/login/${pddModal.sessionId}/finish`, { method: 'POST' });
        if (r.ok) {
          pddModal.visible = false;
          if (pddPollTimer) clearInterval(pddPollTimer);
          showToast('拼多多绑定成功！');
          await loadOverview();
        } else {
          showToast(r.message || '尚未进入拼多多订单页，请先完成登录');
        }
      } catch (e) { showToast(e.message); }
    };

    const closePddModal = () => {
      pddModal.visible = false;
      if (pddPollTimer) clearInterval(pddPollTimer);
      if (pddModal.sessionId) {
        api('/api/pdd-buyer/login/cancel', { method: 'POST', body: JSON.stringify({ session_id: pddModal.sessionId }) }).catch(() => {});
      }
    };

    const checkPddStatus = async () => {
      try {
        const r = await api('/api/pdd-buyer/status/check', { method: 'POST' });
        showToast(r.online ? '拼多多在线正常' : (r.message || '拼多多未在线'));
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const logoutPdd = async () => {
      if (!window.confirm('确定解绑当前拼多多买家号吗？')) return;
      try {
        await api('/api/pdd-buyer/logout', { method: 'POST' });
        showToast('已解绑拼多多账号');
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const saveShopBinding = async () => {
      const val = shopBindPhone.value.trim();
      if (!val) return showToast('请输入主站手机号或 UID');
      try {
        const payload = /^1\d{10}$/.test(val) ? { shop_phone: val } : { shop_uid: val };
        const r = await api('/api/auth/binding', { method: 'PATCH', body: JSON.stringify(payload) });
        me.bound_shop_uid = r.bound_shop_uid;
        shopBindPhone.value = '';
        showToast('主站收藏夹绑定已更新');
      } catch (e) { showToast(e.message); }
    };

    const onUserGestureGuard = () => {
      if (authed.value) ensureHistoryGuard();
    };

    const onPopState = () => {
      if (allowExitNext) return;
      if (!authed.value) return;

      if (zoomUrl.value) {
        zoomUrl.value = '';
        ensureHistoryGuard();
        return;
      }
      if (historyModal.visible) {
        historyModal.visible = false;
        ensureHistoryGuard();
        return;
      }
      if (linkModal.visible) {
        linkModal.visible = false;
        ensureHistoryGuard();
        return;
      }
      if (reconcileModal.visible) {
        reconcileModal.visible = false;
        ensureHistoryGuard();
        return;
      }
      if (qrModal.visible) {
        closeQrModal();
        ensureHistoryGuard();
        return;
      }
      if (pddModal.visible) {
        closePddModal();
        ensureHistoryGuard();
        return;
      }
      if (chat.visible) {
        closeChat();
        ensureHistoryGuard();
        return;
      }
      if (editor.visible) {
        closeEditor();
        ensureHistoryGuard();
        return;
      }
      if (activeTab.value === 'listings' && listingMode.value === 'pool') {
        listingMode.value = 'mine';
        loadListings(true);
        ensureHistoryGuard();
        return;
      }
      if (tabHistory.length > 1) {
        tabHistory.pop();
        const prevTab = tabHistory[tabHistory.length - 1] || 'todo';
        switchTab(prevTab, false);
        return;
      }
      if (activeTab.value !== 'todo') {
        tabHistory = ['todo'];
        switchTab('todo', false);
        return;
      }

      const nowMs = Date.now();
      if (nowMs - lastBackHintAt > 2500) {
        lastBackHintAt = nowMs;
        showToast('再返回一次将离开工作台');
        ensureHistoryGuard();
        return;
      }
      allowExitNext = true;
      window.history.back();
      setTimeout(() => { allowExitNext = false; }, 500);
    };

    let searchDebounceTimer = null;
    let evalFilterTimer = null;
    let favFilterTimer = null;
    let listingFilterTimer = null;
    watch(listingSearch, () => {
      if (!authed.value || activeTab.value !== 'listings' || listingMode.value !== 'mine') return;
      if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
      searchDebounceTimer = setTimeout(() => {
        loadListings(true);
      }, 240);
    });
    watch(listingFilters, () => {
      if (!authed.value || activeTab.value !== 'listings' || listingMode.value !== 'mine') return;
      if (listingFilterTimer) clearTimeout(listingFilterTimer);
      listingFilterTimer = setTimeout(() => {
        loadListings(true);
      }, 300);
    }, { deep: true });
    watch(evalFilters, () => {
      if (toOptionalFilterParam(evalFilters.minRatio) !== '' && Number(evalFilters.minRatio) < 1 && !poolIncludeAll.value) {
        poolIncludeAll.value = true;
      }
      if (!authed.value || activeTab.value !== 'listings' || listingMode.value !== 'pool' || poolSource.value !== 'eval') return;
      if (evalFilterTimer) clearTimeout(evalFilterTimer);
      evalFilterTimer = setTimeout(() => {
        loadCandidates(true);
      }, 300);
    }, { deep: true });
    watch(favFilters, () => {
      if (!authed.value || activeTab.value !== 'listings' || listingMode.value !== 'pool' || poolSource.value !== 'fav') return;
      if (favFilterTimer) clearTimeout(favFilterTimer);
      favFilterTimer = setTimeout(() => {
        loadCandidates(true);
      }, 300);
    }, { deep: true });

    onMounted(async () => {
      window.addEventListener('popstate', onPopState);
      window.addEventListener('pointerdown', onUserGestureGuard, { passive: true });
      try { await bootstrap(); } catch (_) {}
      mainPollTimer = setInterval(() => {
        if (authed.value) refreshCurrentView({ fromPoll: true });
      }, 4500);
    });

    onBeforeUnmount(() => {
      window.removeEventListener('popstate', onPopState);
      window.removeEventListener('pointerdown', onUserGestureGuard);
      if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
      if (evalFilterTimer) clearTimeout(evalFilterTimer);
      if (favFilterTimer) clearTimeout(favFilterTimer);
      if (listingFilterTimer) clearTimeout(listingFilterTimer);
      if (mainPollTimer) clearInterval(mainPollTimer);
      if (qrPollTimer) clearInterval(qrPollTimer);
      if (pddPollTimer) clearInterval(pddPollTimer);
      if (copyPollTimer) clearInterval(copyPollTimer);
      jobWatchTimers.forEach((t) => clearInterval(t));
      jobWatchTimers.clear();
    });

    return {
      authed, activeTab, toast, loginForm, loginLoading, me, shopBindPhone,
      overview, pddSnInputs, orderNoInputs, fulfillBusyId, orderRefreshing, syncing, todoTotalBadge,
      listingMode, listingStatus, listingSortBy, listingSearch, listingFilters, listings, listingsPage, listingsHasMore, listingsLoading, listingCounts, filteredListings,
      poolSource, evalSourceType, evalSortBy, favSortBy, poolIncludeAll, evalFilters, favFilters,
      candidates, candidatesPage, candidatesTotal, candidatesHasMore, candidatesLoading, favNeedsBinding,
      platformLabel, isReasonExpanded, toggleReason, switchPoolSource, setEvalSourceType, setEvalSortBy, setFavSortBy, setListingSortBy, togglePoolIncludeAll,
      hasActiveFilters, resetEvalFilters, resetFavFilters, resetListingFilters,
      postStatus, postSearch, posts, shopChats, postsCounts, filteredPosts, filteredShopChats, logFilter, logs,
      editor, chatBodyRef, chat, activeConv,
      unusedPoolImages, addPoolImage, setEditorCover,
      attractTemplates, ruleTemplates, templateOrderIndex, clearEditorTemplates, selectedTemplateText, editorFormattedPreview, copyText,
      qrModal, pddModal, reconcileModal, linkModal, filteredLinkChoices, historyModal, zoomUrl, openZoom,
      formatTime, formatDateTimeSec, formatTimeOnly, formatMoney, formatRate, hasCommission, imStateText, fulfillStateText, fulfillBadgeClass, logKindText, logOutcomeText, postStatusText, isListingPublishable, scrollToSection,
      switchTab, doLogin, doLogout, triggerSync, downshelfPost, clearPostDownshelfError, downshelfAllAlerts,
      bindPddSn, ignoreFulfillment, syncFulfillment, retryFulfillment, unbindFulfillment, confirmOrderPlaced, cancelOrderPlaced, enablePddTracking, confirmOrderShipped, refreshOrderCard, retryRepublish, disableItemRepublish,
      loadListings, loadCandidates, loadPosts, loadLogs,
      draftCandidate, dismissCandidate, openEditor, closeEditor, toggleTemplate, regenerateCopy,
      onUploadImage, saveEditor, saveAndPublish, dismissEditingItem, dismissListing, restoreListing, clearEditorFailure, openChatFromEditor, downshelfFromEditor, publishListing, clearItemFailure,
      openReconcile, applyReconcile,
      openChatByItem, refreshChat, selectChatConv, markChatRead, onChatEnter, sendChatText, onPickChatImg, toggleChatListingAi, openEditorFromChat, loadChatLogs, refreshConvOrder, switchChatPost, closeChat,
      openLinkModal, confirmLink, openHistory,
      startXianyuQr, closeQrModal, checkXianyuStatus, reconnectIm,
      startPddLogin, closePddModal, onClickPddScreen, sendPddInput, refreshPddShot, finishPddLogin, checkPddStatus, logoutPdd, saveShopBinding,
    };
  },
}).mount('#app');
