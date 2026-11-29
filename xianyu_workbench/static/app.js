const { createApp, ref, reactive, computed, onMounted, onBeforeUnmount } = Vue;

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
      counts: { alerts: 0, chats_attention: 0, fulfillment_todos: 0, republish_alerts: 0, online_posts: 0, sold_posts: 0, ready_listings: 0, draft_listings: 0 },
      alerts: [],
      inbox_chats: [],
      fulfillment_todos: [],
      republish_alerts: [],
    });
    const pddSnInputs = reactive({});
    const syncing = ref(false);

    const todoTotalBadge = computed(() => (
      Number(overview.counts.alerts || 0)
      + Number(overview.counts.chats_attention || 0)
      + Number(overview.counts.fulfillment_todos || 0)
      + Number(overview.counts.republish_alerts || 0)
    ));

    // Listings & Pool
    const listingMode = ref('mine');
    const listingStatus = ref('active');
    const listings = ref([]);
    const poolSource = ref('eval');
    const evalSourceType = ref('all');
    const evalSortBy = ref('want');
    const poolIncludeAll = ref(false);
    const candidates = ref([]);
    const candidatesPage = ref(1);
    const candidatesTotal = ref(0);
    const candidatesHasMore = ref(false);
    const candidatesLoading = ref(false);
    const favNeedsBinding = ref(false);
    const expandedReasons = reactive({});

    // Shop Posts
    const postStatus = ref('online');
    const posts = ref([]);
    const postsCounts = reactive({ online: 0, sold: 0, downshelf: 0, abnormal: 0 });

    // Mine Logs
    const logFilter = ref('all');
    const logs = ref([]);

    // Editor
    const editor = reactive({
      visible: false,
      listingId: '',
      item: {},
      generating: false,
      form: { title: '', description: '', template_ids: [], images: [], price: 0, auto_reply_enabled: true, auto_republish_enabled: true },
    });

    // Chat Drawer
    const chat = reactive({
      visible: false,
      externalItemId: '',
      activeCid: '',
      tab: 'chat',
      data: { conversations: [], title: '', price: '', pic_url: '', listing_id: '', auto_reply_enabled: true },
      logs: [],
      replyText: '',
      sending: false,
    });
    const activeConv = computed(() => (chat.data.conversations || []).find((c) => c.cid === chat.activeCid) || null);

    // Modals
    const qrModal = reactive({ visible: false, sessionId: '', qrSrc: '', message: '等待扫码...' });
    const pddModal = reactive({ visible: false, sessionId: '', shotSrc: '', inputText: '' });
    const reconcileModal = reactive({ visible: false, data: { to_downshelf: [], to_publish: [], blocked_listings: [], external_protected_count: 0 } });
    const linkModal = reactive({ visible: false, post: {}, choices: [] });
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
          if (j.status === 'failed' || j.status === 'partial') {
            const firstErr = (j.failed && j.failed[0] && j.failed[0].message) || '';
            showToast(j.error || firstErr || `${label || '操作'}失败`, 5200);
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
    };

    const loadListings = async () => {
      const d = await api(`/api/items?status=${listingStatus.value}&page=1&page_size=50`);
      listings.value = d.items || [];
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
          ? `/api/candidates/favorites?page=${targetPage}&page_size=20`
          : `/api/candidates/evaluations?source_type=${encodeURIComponent(evalSourceType.value)}&sort_by=${encodeURIComponent(evalSortBy.value)}&include_all_winners=${poolIncludeAll.value}&page=${targetPage}&page_size=20`;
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

    const toggleEvalSortBy = () => {
      evalSortBy.value = evalSortBy.value === 'want' ? 'ratio' : 'want';
      loadCandidates(true);
    };

    const togglePoolIncludeAll = () => {
      poolIncludeAll.value = !poolIncludeAll.value;
      loadCandidates(true);
    };

    const loadPosts = async () => {
      const d = await api(`/api/channels/xianyu/posts?status=${postStatus.value}`);
      posts.value = d.items || [];
      Object.assign(postsCounts, d.counts || {});
    };

    const loadLogs = async () => {
      const d = await api(`/api/channels/xianyu/logs?kind=${logFilter.value}&limit=40`);
      logs.value = d.logs || [];
    };

    const refreshCurrentView = async () => {
      try {
        await loadOverview();
        if (activeTab.value === 'listings') {
          if (listingMode.value === 'mine') await loadListings();
          else if (candidates.value.length === 0) await loadCandidates(true);
        } else if (activeTab.value === 'shop') {
          await loadPosts();
        } else if (activeTab.value === 'mine') {
          await loadLogs();
        }
        if (chat.visible && chat.externalItemId) {
          await refreshChat();
        }
      } catch (_) {}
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
      await api('/api/auth/logout', { method: 'POST' });
      authed.value = false;
    };

    const bootstrap = async () => {
      const m = await api('/api/auth/me');
      Object.assign(me, m);
      authed.value = true;
      tabHistory = [activeTab.value || 'todo'];
      ensureHistoryGuard();
      await refreshCurrentView();
    };

    const triggerSync = async () => {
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
      const ids = (overview.alerts || []).map((a) => a.external_item_id).filter(Boolean);
      if (!ids.length) return;
      try {
        const res = await api('/api/channels/xianyu/reconcile/apply', {
          method: 'POST',
          body: JSON.stringify({ downshelf_item_ids: ids, publish_listing_ids: [] }),
        });
        showToast(`已提交批量下架 ${ids.length} 件异常商品`);
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '批量下架');
      } catch (e) { showToast(e.message, 4500); }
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
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const ignoreFulfillment = async (f) => {
      try {
        await api('/api/pdd-buyer/fulfillments/ignore', {
          method: 'POST',
          body: JSON.stringify({ channel: 'xianyu', external_item_id: f.external_item_id, cid: f.cid, xianyu_order_id: f.xianyu_order_id || '' }),
        });
        showToast('已设为无需拼多多代拍');
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const syncFulfillment = async (fid) => {
      try {
        await api(`/api/pdd-buyer/fulfillments/${fid}/sync`, { method: 'POST' });
        showToast('已核查一次拼多多物流');
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const retryFulfillment = async (fid) => {
      try {
        await api(`/api/pdd-buyer/fulfillments/${fid}/retry`, { method: 'POST' });
        showToast('已触发重试');
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const unbindFulfillment = async (fid) => {
      try {
        await api(`/api/pdd-buyer/fulfillments/${fid}`, { method: 'DELETE' });
        showToast('已解绑单号');
        await loadOverview();
      } catch (e) { showToast(e.message); }
    };

    const retryRepublish = async (extId) => {
      try {
        const res = await api(`/api/channels/xianyu/posts/${extId}/retry-republish`, { method: 'POST' });
        showToast('已提交自动补架');
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '自动补架');
      } catch (e) { showToast(e.message, 4500); }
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
        await openEditor(res.listing_id);
      } catch (e) { showToast(e.message); }
    };

    const dismissCandidate = async (c) => {
      try {
        await api('/api/candidates/dismiss', { method: 'POST', body: JSON.stringify({ platform: c.platform, product_id: c.product_id, source_origin: c.source_origin }) });
        candidates.value = candidates.value.filter((x) => !(x.platform === c.platform && x.product_id === c.product_id));
      } catch (e) { showToast(e.message); }
    };

    const openEditor = async (lid) => {
      try {
        const it = await api(`/api/items/${lid}`);
        editor.listingId = lid;
        editor.item = it;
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
            if (!editor.form.description && it.description) editor.form.description = it.description;
            if (it.title) editor.form.title = it.title;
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
      try {
        await api(`/api/items/${editor.listingId}`, { method: 'DELETE' });
        showToast('已移出选品库');
        closeEditor();
        await refreshCurrentView();
      } catch (e) { showToast(e.message); }
    };

    const publishListing = async (lid) => {
      try {
        const res = await api('/api/channels/xianyu/publish', { method: 'POST', body: JSON.stringify({ listing_id: lid }) });
        showToast('正在后台核价并上架...');
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '商品上架');
      } catch (e) { showToast(e.message, 4500); }
    };

    const clearItemFailure = async (lid) => {
      await api(`/api/items/${lid}/failure/clear`, { method: 'POST' });
      await loadListings();
    };

    const openReconcile = async () => {
      try {
        const d = await api('/api/channels/xianyu/reconcile/preview', { method: 'POST', body: JSON.stringify({ refresh: false, scan_upstream: true }) });
        reconcileModal.data = d;
        reconcileModal.visible = true;
        ensureHistoryGuard();
      } catch (e) { showToast(e.message); }
    };

    const applyReconcile = async () => {
      try {
        const res = await api('/api/channels/xianyu/reconcile/apply', {
          method: 'POST',
          body: JSON.stringify({
            downshelf_item_ids: (reconcileModal.data.to_downshelf || []).map((x) => x.external_item_id),
            publish_listing_ids: (reconcileModal.data.to_publish || []).map((x) => x.listing_id),
          }),
        });
        reconcileModal.visible = false;
        showToast('正在执行对账同步...');
        if (res && res.job && res.job.job_id) watchJobOutcome(res.job.job_id, '对账同步');
      } catch (e) { showToast(e.message, 4500); }
    };

    // Chat Drawer
    const openChatByItem = async (extId, preferCid = '') => {
      chat.externalItemId = extId;
      chat.tab = 'chat';
      chat.visible = true;
      ensureHistoryGuard();
      await refreshChat(preferCid);
      if (activeConv.value && (activeConv.value.unread_count > 0 || activeConv.value.ai_replied_unread)) {
        await markChatRead(activeConv.value.cid, { silent: true });
      }
    };

    const refreshChat = async (preferCid = '') => {
      try {
        const d = await api(`/api/channels/xianyu/posts/${chat.externalItemId}/conversations`);
        chat.data = d;
        const convs = d.conversations || [];
        if (preferCid && convs.some((c) => c.cid === preferCid)) {
          chat.activeCid = preferCid;
        } else if (!convs.some((c) => c.cid === chat.activeCid)) {
          chat.activeCid = convs[0] ? convs[0].cid : '';
        }
      } catch (e) { showToast(e.message); }
    };

    const selectChatConv = (cid) => {
      chat.activeCid = cid;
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

    const sendChatText = async () => {
      const txt = chat.replyText.trim();
      if (!txt || !chat.activeCid) return;
      chat.sending = true;
      try {
        await api(`/api/channels/xianyu/conversations/${chat.activeCid}/reply`, { method: 'POST', body: JSON.stringify({ text: txt }) });
        chat.replyText = '';
        await refreshChat(chat.activeCid);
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
          await refreshChat(chat.activeCid);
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

    const loadChatLogs = async () => {
      try {
        const d = await api(`/api/channels/xianyu/logs?external_item_id=${chat.externalItemId}&limit=40`);
        chat.logs = d.logs || [];
      } catch (_) {}
    };

    const closeChat = () => { chat.visible = false; };

    // Link & History & Accounts
    const openLinkModal = async (p) => {
      linkModal.post = p;
      const d = await api('/api/items?status=active&page=1&page_size=50');
      linkModal.choices = d.items || [];
      linkModal.visible = true;
      ensureHistoryGuard();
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
      const rect = e.target.getBoundingClientRect();
      const rx = (e.clientX - rect.left) / rect.width;
      const ry = (e.clientY - rect.top) / rect.height;
      await api(`/api/pdd-buyer/login/${pddModal.sessionId}/click`, { method: 'POST', body: JSON.stringify({ rx, ry }) });
      refreshPddShot();
    };

    const sendPddInput = async () => {
      await api(`/api/pdd-buyer/login/${pddModal.sessionId}/input`, { method: 'POST', body: JSON.stringify({ text: pddModal.inputText, clear_first: false }) });
      pddModal.inputText = '';
      refreshPddShot();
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
      const r = await api('/api/pdd-buyer/status/check', { method: 'POST' });
      showToast(r.online ? '拼多多在线正常' : (r.message || '拼多多未在线'));
      await loadOverview();
    };

    const logoutPdd = async () => {
      await api('/api/pdd-buyer/logout', { method: 'POST' });
      showToast('已解绑拼多多账号');
      await loadOverview();
    };

    const saveShopBinding = async () => {
      const val = shopBindPhone.value.trim();
      const payload = /^1\d{10}$/.test(val) ? { shop_phone: val } : { shop_uid: val };
      const r = await api('/api/auth/binding', { method: 'PATCH', body: JSON.stringify(payload) });
      me.bound_shop_uid = r.bound_shop_uid;
      shopBindPhone.value = '';
      showToast('主站收藏夹绑定已更新');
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
        loadListings();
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

    onMounted(async () => {
      window.addEventListener('popstate', onPopState);
      window.addEventListener('pointerdown', onUserGestureGuard, { passive: true });
      try { await bootstrap(); } catch (_) {}
      mainPollTimer = setInterval(() => {
        if (authed.value) refreshCurrentView();
      }, 4500);
    });

    onBeforeUnmount(() => {
      window.removeEventListener('popstate', onPopState);
      window.removeEventListener('pointerdown', onUserGestureGuard);
      if (mainPollTimer) clearInterval(mainPollTimer);
      if (qrPollTimer) clearInterval(qrPollTimer);
      if (pddPollTimer) clearInterval(pddPollTimer);
      if (copyPollTimer) clearInterval(copyPollTimer);
      jobWatchTimers.forEach((t) => clearInterval(t));
      jobWatchTimers.clear();
    });

    return {
      authed, activeTab, toast, loginForm, loginLoading, me, shopBindPhone,
      overview, pddSnInputs, syncing, todoTotalBadge,
      listingMode, listingStatus, listings, poolSource, evalSourceType, evalSortBy, poolIncludeAll,
      candidates, candidatesPage, candidatesTotal, candidatesHasMore, candidatesLoading, favNeedsBinding,
      platformLabel, isReasonExpanded, toggleReason, switchPoolSource, setEvalSourceType, toggleEvalSortBy, togglePoolIncludeAll,
      postStatus, posts, postsCounts, logFilter, logs,
      editor, chat, activeConv,
      unusedPoolImages, addPoolImage, setEditorCover,
      attractTemplates, ruleTemplates, templateOrderIndex, clearEditorTemplates, selectedTemplateText, editorFormattedPreview, copyText,
      qrModal, pddModal, reconcileModal, linkModal, historyModal, zoomUrl, openZoom,
      formatTime, imStateText, fulfillStateText, fulfillBadgeClass, logKindText, scrollToSection,
      switchTab, doLogin, doLogout, triggerSync, downshelfPost, clearPostDownshelfError, downshelfAllAlerts,
      bindPddSn, ignoreFulfillment, syncFulfillment, retryFulfillment, unbindFulfillment, retryRepublish,
      loadListings, loadCandidates, loadPosts, loadLogs,
      draftCandidate, dismissCandidate, openEditor, closeEditor, toggleTemplate, regenerateCopy,
      onUploadImage, saveEditor, saveAndPublish, dismissEditingItem, publishListing, clearItemFailure,
      openReconcile, applyReconcile,
      openChatByItem, refreshChat, selectChatConv, markChatRead, sendChatText, onPickChatImg, toggleChatListingAi, loadChatLogs, closeChat,
      openLinkModal, confirmLink, openHistory,
      startXianyuQr, closeQrModal, checkXianyuStatus, reconnectIm,
      startPddLogin, closePddModal, onClickPddScreen, sendPddInput, refreshPddShot, finishPddLogin, checkPddStatus, logoutPdd, saveShopBinding,
    };
  },
}).mount('#app');
