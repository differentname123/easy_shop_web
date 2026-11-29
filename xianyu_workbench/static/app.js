const { createApp, ref, computed, nextTick, onMounted, onBeforeUnmount } = Vue;

const PLATFORM_NAMES = { pdd: '拼多多', jd: '京东', taobao: '淘宝' };
const ACTIVE_JOB_STATUSES = new Set(['queued', 'running']);

async function api(url, options = {}) {
  const opts = {
    credentials: 'include',
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options,
  };
  const resp = await fetch(url, opts);
  const text = await resp.text();
  let json = null;
  try {
    json = text ? JSON.parse(text) : {};
  } catch (_) {
    throw new Error(`服务返回异常 (${resp.status})`);
  }
  if (!resp.ok) {
    const msg = (json && (json.detail || json.message)) || `请求失败 (${resp.status})`;
    const err = new Error(msg);
    err.status = resp.status;
    throw err;
  }
  return json.data;
}

function compressImageToDataUrl(file, maxDim = 1400, quality = 0.85) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const img = new Image();
      img.onload = () => {
        let { width, height } = img;
        if (Math.max(width, height) > maxDim) {
          const ratio = maxDim / Math.max(width, height);
          width = Math.max(1, Math.round(width * ratio));
          height = Math.max(1, Math.round(height * ratio));
        }
        const canvas = document.createElement('canvas');
        canvas.width = width;
        canvas.height = height;
        const ctx = canvas.getContext('2d');
        ctx.drawImage(img, 0, 0, width, height);
        resolve(canvas.toDataURL('image/jpeg', quality));
      };
      img.onerror = () => reject(new Error('无法读取该图片'));
      img.src = reader.result;
    };
    reader.onerror = () => reject(new Error('读取文件失败'));
    reader.readAsDataURL(file);
  });
}

createApp({
  setup() {
    const toast = ref({ message: '', actionLabel: '', onAction: null });
    let toastTimer = null;

    function showToast(msg, options = {}) {
      toast.value = {
        message: String(msg || ''),
        actionLabel: options.actionLabel || '',
        onAction: typeof options.onAction === 'function' ? options.onAction : null,
      };
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(() => {
        toast.value = { message: '', actionLabel: '', onAction: null };
      }, options.durationMs || (options.actionLabel ? 3800 : 2400));
    }

    function triggerToastAction() {
      const fn = toast.value.onAction;
      toast.value = { message: '', actionLabel: '', onAction: null };
      if (toastTimer) clearTimeout(toastTimer);
      if (typeof fn === 'function') fn();
    }

    async function copyText(text) {
      const val = String(text || '').trim();
      if (!val) {
        showToast('内容为空');
        return;
      }
      try {
        if (navigator.clipboard && window.isSecureContext) {
          await navigator.clipboard.writeText(val);
          showToast('已复制文案');
          return;
        }
      } catch (_) {}
      try {
        const ta = document.createElement('textarea');
        ta.value = val;
        ta.setAttribute('readonly', '');
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        ta.setSelectionRange(0, val.length);
        const ok = document.execCommand('copy');
        document.body.removeChild(ta);
        showToast(ok ? '已复制文案' : '请长按文案手动复制');
      } catch (_) {
        showToast('请长按文案手动复制');
      }
    }

    // 登录与账号态
    const user = ref(null);
    const itemCounts = ref({ draft: 0, ready: 0, active: 0, dismissed: 0 });
    const loginForm = ref({ username: '', password: '' });
    const loginError = ref('');
    const loginLoading = ref(false);
    const bindPhoneInput = ref('');

    // 导航状态
    const mainTab = ref('pick');
    const pickSource = ref('eval');
    const itemsSubTab = ref('ready');

    // 挑品流
    const candidates = ref([]);
    const candidatesPage = ref(1);
    const candidatesHasMore = ref(false);
    const candidatesLoading = ref(false);
    const evalTotal = ref(0);
    const evalSourceType = ref('all');
    const evalSortBy = ref('want');
    const includeAllWinners = ref(false);
    const favNeedsBinding = ref(false);
    const expandedReasons = ref(new Set());

    // 本地待上架商品（支持筛选与分页）
    const localItems = ref([]);
    const itemFilter = ref('all'); // all | ready | draft | online
    const itemsPage = ref(1);
    const itemsHasMore = ref(false);
    const itemsLoading = ref(false);
    const itemsLoadingMore = ref(false);

    // 可插拔渠道与在售同步
    const channels = ref([]);
    const activeChannelCode = ref('xianyu');
    const channelBusy = ref('');
    const reconcilePreviewLoading = ref(false);
    const sellingFilter = ref('online'); // online | has_msg | sold | downshelf | abnormal
    const sellingData = ref({
      online_items: [],
      sold_items: [],
      abnormal_items: [],
      downshelf_items: [],
      publications: {},
      online_count: 0,
      sold_count: 0,
      abnormal_count: 0,
      downshelf_count: 0,
      off_promotion_alert_count: 0,
      price_inverted_alert_count: 0,
      upstream_alert_count: 0,
      pending_pdd_order_count: 0,
      unpaid_order_count: 0,
      fulfillment_paused_count: 0,
      pending_fulfillment_attention_count: 0,
      total_unread_messages: 0,
      total_awaiting_reply: 0,
      auto_republish_enabled: false,
      synced_at: '',
    });

    // 后台任务队列状态
    const channelJobs = ref({ active_jobs: [], recent_jobs: [], latest_job: null });
    const dismissedJobId = ref('');
    const jobDetailModal = ref({ visible: false, job: null });
    let jobsPollTimer = null;
    let prevActiveJobIds = new Set();

    // 商品买家对话 & 本品复盘抽屉与消息监控状态
    const chatMessagesRef = ref(null);
    const chatImageInputRef = ref(null);
    const imReconnecting = ref(false);
    const markingReadCid = ref('');
    const autoReplyBusy = ref(false);
    const autoRepublishBusy = ref(false);
    const retryRepublishBusyId = ref('');
    const itemAutoReplyBusyMap = ref({});
    const itemActionSheet = ref({ visible: false, item: null });
    const itemHistoryModal = ref({
      visible: false,
      loading: false,
      tab: 'posts', // posts | sold | inquirers
      data: null,
    });
    const chatDrawer = ref({
      visible: false,
      channel: 'xianyu',
      tab: 'chat', // chat | logs
      item: null,
      conversations: [],
      activeCid: '',
      imState: '',
      imMessage: '',
      loading: false,
      draftsByCid: {},
      pendingByCid: {},
      sendingCountByCid: {},
      logs: [],
      logsLoading: false,
      logsOutcome: 'all',
    });
    const activeChatConv = computed(() => {
      const convs = chatDrawer.value.conversations || [];
      if (!convs.length) return null;
      return convs.find((c) => c.cid === chatDrawer.value.activeCid) || convs[0];
    });
    const activeChatFulfillment = computed(() => {
      const conv = activeChatConv.value;
      const ti = conv && conv.trade_info;
      const oid = ti && ti.order_id ? String(ti.order_id) : '';
      const cid = conv && conv.cid ? String(conv.cid) : '';
      const itemId = chatDrawer.value && chatDrawer.value.item && chatDrawer.value.item.item_id
        ? String(chatDrawer.value.item.item_id)
        : '';
      const list = pddFulfillments.value || [];
      if (oid) {
        const byOid = list.find((f) => f && String(f.xianyu_order_id || '') === oid);
        if (byOid) return byOid;
      }
      return list.find(
        (f) =>
          f &&
          f.state === 'ignored' &&
          ((cid && String(f.cid || '') === cid) ||
            (itemId && String(f.xianyu_order_id || '') === `__ignored_item__:${itemId}`))
      ) || null;
    });
    function isNonPddLinkedItem(item) {
      const p = String((item && item.linked_platform) || '').trim().toLowerCase();
      return p === 'jd' || p === 'taobao' || p === 'tb';
    }
    const currentChatDraft = computed({
      get() {
        const cid = activeChatConv.value ? activeChatConv.value.cid : '';
        return cid ? (chatDrawer.value.draftsByCid[cid] || '') : '';
      },
      set(val) {
        const cid = activeChatConv.value ? activeChatConv.value.cid : '';
        if (!cid) return;
        chatDrawer.value.draftsByCid = {
          ...chatDrawer.value.draftsByCid,
          [cid]: val,
        };
      },
    });
    const activeConvSendingCount = computed(() => {
      const cid = activeChatConv.value ? activeChatConv.value.cid : '';
      return cid ? (chatDrawer.value.sendingCountByCid[cid] || 0) : 0;
    });
    const activeChatMessages = computed(() => {
      const conv = activeChatConv.value;
      if (!conv) return [];
      const srv = Array.isArray(conv.messages) ? conv.messages : [];
      const pending = chatDrawer.value.pendingByCid[conv.cid] || [];
      if (!pending.length) return srv;
      const seenKeys = new Set(srv.map((m) => m.client_uuid || m.message_id).filter(Boolean));
      const extra = pending.filter((p) => !seenKeys.has(p.client_uuid));
      return [...srv, ...extra];
    });
    let chatPollTimer = null;
    let sellingImPollTimer = null;

    // 页内通用确认弹窗
    const confirmModal = ref({
      visible: false,
      title: '',
      message: '',
      confirmText: '确定',
      confirmClass: 'btn-primary',
      altText: '',
      altClass: 'btn-danger-soft',
      onConfirm: null,
      onAlt: null,
      loading: false,
    });

    const activeChannel = computed(() => {
      return channels.value.find((c) => c.channel === activeChannelCode.value) || {
        channel: activeChannelCode.value,
        name: '闲鱼',
        bound: false,
        online: false,
        nickname: '',
        account_id: '',
        online_count: 0,
        capabilities: {},
      };
    });
    const autoReplyEnabled = computed(() => {
      if (typeof sellingData.value.auto_reply_enabled === 'boolean') {
        return sellingData.value.auto_reply_enabled;
      }
      if (typeof activeChannel.value.auto_reply_enabled === 'boolean') {
        return activeChannel.value.auto_reply_enabled;
      }
      return true;
    });
    const autoRepublishEnabled = computed(() => {
      if (typeof sellingData.value.auto_republish_enabled === 'boolean') {
        return sellingData.value.auto_republish_enabled;
      }
      return !!activeChannel.value.auto_republish_enabled;
    });

    const onlineByListingId = computed(() => {
      const map = {};
      for (const item of (sellingData.value.online_items || [])) {
        if (item.linked_listing_id) {
          map[item.linked_listing_id] = item;
        }
      }
      return map;
    });

    function onlineItemFor(listingId) {
      return onlineByListingId.value[listingId] || null;
    }

    const upstreamAlertLocalItems = computed(() => {
      return (localItems.value || []).filter((it) => it.off_promotion_alert || it.price_inverted_alert);
    });

    const filteredLocalItems = computed(() => {
      const list = localItems.value || [];
      if (itemFilter.value === 'ready') {
        return list.filter((it) => it.status === 'ready' && !onlineItemFor(it.listing_id));
      }
      if (itemFilter.value === 'draft') {
        return list.filter((it) => it.status === 'draft');
      }
      if (itemFilter.value === 'dismissed') {
        return list.filter((it) => it.status === 'dismissed');
      }
      if (itemFilter.value === 'online') {
        return list.filter((it) => !!onlineItemFor(it.listing_id));
      }
      if (itemFilter.value === 'upstream_alert') {
        return list.filter((it) => it.off_promotion_alert || it.price_inverted_alert);
      }
      return list;
    });

    const offPromoOnlineItems = computed(() => {
      return (sellingData.value.online_items || []).filter(
        (x) => x.off_promotion_alert && x.link_mode !== 'removed'
      );
    });

    const priceInvertedOnlineItems = computed(() => {
      return (sellingData.value.online_items || []).filter(
        (x) => x.price_inverted_alert && !x.off_promotion_alert && x.link_mode !== 'removed'
      );
    });

    const upstreamAlertOnlineItems = computed(() => {
      return (sellingData.value.online_items || []).filter(
        (x) => (x.upstream_alert || x.off_promotion_alert || x.price_inverted_alert) && x.link_mode !== 'removed'
      );
    });

    const blockedRepublishSoldItems = computed(() => {
      return (sellingData.value.sold_items || []).filter(
        (x) =>
          x.status === 'sold' &&
          x.auto_republish_status &&
          (x.auto_republish_status.startsWith('blocked') || x.auto_republish_status === 'failed')
      );
    });

    const needsPddOrderItems = computed(() => {
      const all = [
        ...(sellingData.value.sold_items || []),
        ...(sellingData.value.online_items || []),
        ...(sellingData.value.abnormal_items || []),
      ];
      return all.filter((x) => x.fulfillment_todo === 'needs_pdd_order');
    });

    const pendingFulfillmentAttentionItems = computed(() => {
      const rank = { needs_pdd_order: 0, fulfillment_paused: 1, unpaid_order: 2 };
      const all = [
        ...(sellingData.value.sold_items || []),
        ...(sellingData.value.online_items || []),
        ...(sellingData.value.abnormal_items || []),
      ];
      return all
        .filter((x) => Object.prototype.hasOwnProperty.call(rank, x.fulfillment_todo))
        .sort((a, b) => (rank[a.fulfillment_todo] ?? 9) - (rank[b.fulfillment_todo] ?? 9));
    });

    const hasMsgSellingItems = computed(() => {
      return (sellingData.value.online_items || [])
        .filter(
          (x) =>
            (x.conversation_count || 0) > 0 ||
            (x.unread_message_count || 0) > 0 ||
            ((x.auto_reply_summary && x.auto_reply_summary.total_count) || 0) > 0
        )
        .sort((a, b) => {
          const unreadDiff = (b.unread_message_count || 0) - (a.unread_message_count || 0);
          if (unreadDiff !== 0) return unreadDiff;
          return String(b.last_message_at || '').localeCompare(String(a.last_message_at || ''));
        });
    });

    const visibleOnlineItems = computed(() => {
      if (sellingFilter.value === 'upstream_alert') {
        return upstreamAlertOnlineItems.value;
      }
      if (sellingFilter.value === 'has_msg') {
        return hasMsgSellingItems.value;
      }
      return sellingData.value.online_items || [];
    });

    const isChannelSyncing = computed(() => {
      return (channelJobs.value.active_jobs || []).some((j) => j.kind === 'sync');
    });

    const activePublishListingIds = computed(() => {
      const set = new Set();
      for (const j of (channelJobs.value.active_jobs || [])) {
        if (j.kind === 'publish' || j.kind === 'reconcile') {
          for (const lid of (j.target_listing_ids || [])) set.add(lid);
        }
      }
      return set;
    });

    const activeDownshelfItemIds = computed(() => {
      const set = new Set();
      for (const j of (channelJobs.value.active_jobs || [])) {
        if (j.kind === 'downshelf' || j.kind === 'reconcile') {
          for (const iid of (j.target_item_ids || [])) set.add(iid);
        }
      }
      return set;
    });

    function isListingPublishing(listingId) {
      return activePublishListingIds.value.has(listingId);
    }

    function isItemDownshelving(itemId) {
      return activeDownshelfItemIds.value.has(itemId);
    }

    function isJobActive(job) {
      return !!(job && ACTIVE_JOB_STATUSES.has(job.status));
    }

    const bannerJob = computed(() => {
      const active = channelJobs.value.active_jobs || [];
      if (active.length > 0) return active[0];
      const latest = channelJobs.value.latest_job;
      if (!latest || latest.job_id === dismissedJobId.value) return null;
      const ts = latest.finished_at || latest.updated_at;
      if (ts) {
        const dt = new Date(ts);
        if (!Number.isNaN(dt.getTime()) && (Date.now() - dt.getTime()) > 15 * 60 * 1000) {
          return null;
        }
      }
      return latest;
    });

    const mainSiteCfg = ref({ port: 8001, baseUrl: '' });
    const copyTemplates = ref([]);
    const defaultTemplateId = ref('direct_fast');
    const defaultTemplateIds = ref(['direct_fast']);

    function mainProductUrl(code) {
      const raw = String(code || '').trim();
      if (!raw) return '';
      const base = String(mainSiteCfg.value.baseUrl || '').replace(/\/+$/, '');
      if (base) return `${base}/detail?item=${encodeURIComponent(raw)}`;
      const port = mainSiteCfg.value.port || 8001;
      return `${window.location.protocol}//${window.location.hostname}:${port}/detail?item=${encodeURIComponent(raw)}`;
    }

    // 全屏编辑抽屉
    const editing = ref(null);
    const uploading = ref(false);
    const aiGenerating = ref(false);
    const savingEditor = ref(false);
    const zoomImageUrl = ref('');
    const titleDirty = ref(false);
    const descDirty = ref(false);
    let editCopyPollTimer = null;
    let itemsCopyPollTimer = null;

    function markTitleDirty() { titleDirty.value = true; }
    function markDescDirty() { descDirty.value = true; }
    function resetCopyDirty() {
      titleDirty.value = false;
      descDirty.value = false;
    }

    function resolveTemplateIds(obj) {
      if (!obj) return [];
      if (Array.isArray(obj.template_ids)) {
        return obj.template_ids.filter((id) => id && id !== 'none');
      }
      const single = String(obj.template_id || '').trim().toLowerCase();
      if (single === 'none') return [];
      if (single) return [single];
      return [...(defaultTemplateIds.value || ['direct_fast'])];
    }

    function templateContentFor(templateIdsOrId) {
      let ids = [];
      if (Array.isArray(templateIdsOrId)) {
        ids = templateIdsOrId.filter((id) => id && id !== 'none');
      } else {
        const tid = String(templateIdsOrId || '').trim().toLowerCase();
        if (tid === 'none') return '';
        ids = tid ? [tid] : [...(defaultTemplateIds.value || ['direct_fast'])];
      }
      const byId = new Map((copyTemplates.value || []).map((t) => [t.id, t]));
      return ids
        .map((id) => (byId.get(id) ? String(byId.get(id).content || '').trim() : ''))
        .filter(Boolean)
        .join('\n\n');
    }

    function templateOrderIndex(tid) {
      if (!editing.value) return -1;
      return resolveTemplateIds(editing.value).indexOf(tid);
    }

    const attractTemplates = computed(() =>
      (copyTemplates.value || []).filter((t) => t.group !== 'rules')
    );

    const ruleTemplates = computed(() =>
      (copyTemplates.value || []).filter((t) => t.group === 'rules')
    );

    const selectedTemplates = computed(() => {
      if (!editing.value) return [];
      const byId = new Map((copyTemplates.value || []).map((t) => [t.id, t]));
      return resolveTemplateIds(editing.value)
        .map((id) => byId.get(id))
        .filter(Boolean);
    });

    const selectedTemplateObj = computed(() => selectedTemplates.value[0] || null);

    const editorFormattedPreview = computed(() => {
      if (!editing.value) return '';
      const t = String(editing.value.title || '').trim();
      const body = String(editing.value.description || '').trim();
      const tplText = templateContentFor(resolveTemplateIds(editing.value));
      let composedDesc = body;
      if (tplText) {
        if (!body) composedDesc = tplText;
        else if (!body.endsWith(tplText)) composedDesc = `${body}\n\n${tplText}`;
      }
      if (!t && !composedDesc) return '';
      if (!composedDesc || composedDesc === t) return t;
      if (!t) return composedDesc;
      return `${t}\n\n${composedDesc}`;
    });

    function stopEditCopyPoll() {
      if (editCopyPollTimer) {
        clearInterval(editCopyPollTimer);
        editCopyPollTimer = null;
      }
    }

    function stopItemsCopyPoll() {
      if (itemsCopyPollTimer) {
        clearTimeout(itemsCopyPollTimer);
        itemsCopyPollTimer = null;
      }
    }

    function stopJobsPoll() {
      if (jobsPollTimer) {
        clearTimeout(jobsPollTimer);
        jobsPollTimer = null;
      }
    }

    const unusedPoolImages = computed(() => {
      if (!editing.value) return [];
      const selected = new Set((editing.value.images || []).map((x) => x.url));
      const pool = [];
      for (const u of (editing.value.available_official_images || [])) {
        if (!selected.has(u)) pool.push({ url: u, origin: 'official' });
      }
      for (const u of (editing.value.available_deal_images || [])) {
        if (!selected.has(u)) pool.push({ url: u, origin: 'deal' });
      }
      return pool;
    });

    // 扫码弹窗状态
    const qrModal = ref({
      visible: false,
      channel: 'xianyu',
      channelName: '闲鱼',
      sessionId: '',
      state: 'starting',
      message: '',
      hasQr: false,
      qrUrl: '',
      expiresIn: 0,
    });
    let qrPollTimer = null;

    // 拼多多买家网页版交互式登录状态
    const pddBuyer = ref({
      bound: false,
      online: false,
      account_id: '',
      nickname: '',
      auth_method: '',
      error_code: '',
      message: '尚未绑定拼多多网页版账号',
      checked_at: '',
    });
    const pddStatusBusy = ref(false);
    const pddFulfillSummary = ref({
      total: 0,
      waiting_count: 0,
      shipping_count: 0,
      shipped_count: 0,
      paused_count: 0,
    });
    const pddFulfillments = ref([]);
    const pddFulfillInputByOrderId = ref({});
    const pddFulfillBusyOrderId = ref('');
    const showManualPddBindInChat = ref(false);
    const pddLoginModal = ref({
      visible: false,
      sessionId: '',
      state: 'starting',
      message: '',
      hasScreenshot: false,
      screenshotSeq: 0,
      screenshotUrl: '',
      hasLoginCookie: false,
      expiresIn: 0,
      busy: false,
      finishing: false,
      inputText: '',
      clickMarker: null,
    });
    let pddLoginPollTimer = null;

    // 关联本地商品弹窗
    const linkModal = ref({ visible: false, sellingItem: null });

    // 同步选品库预览抽屉
    const reconcileModal = ref({
      visible: false,
      submitting: false,
      showExternal: false,
      preview: null,
      publishIds: [],
      downshelfIds: [],
    });

    const recommendedDownshelfList = computed(() => {
      return ((reconcileModal.value.preview && reconcileModal.value.preview.to_downshelf) || [])
        .filter((d) => !!d.recommended);
    });

    const externalDownshelfList = computed(() => {
      return ((reconcileModal.value.preview && reconcileModal.value.preview.to_downshelf) || [])
        .filter((d) => !d.recommended);
    });

    function platformLabel(code) {
      return PLATFORM_NAMES[String(code || '').toLowerCase()] || String(code || '').toUpperCase();
    }

    function formatTime(iso) {
      if (!iso) return '';
      const d = new Date(String(iso).replace(' ', 'T'));
      if (Number.isNaN(d.getTime())) return '';
      const pad = (n) => String(n).padStart(2, '0');
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }

    function jobBannerClass(job) {
      if (!job) return '';
      if (isJobActive(job)) return '';
      if (job.status === 'completed') return 'done';
      if (job.status === 'partial' || job.status === 'cancelled') return 'warn';
      return 'fail';
    }

    function jobStatusLabel(st) {
      const map = {
        queued: '排队中',
        running: '执行中',
        completed: '已完成',
        partial: '部分完成',
        failed: '失败',
        cancelled: '已停止',
      };
      return map[st] || st;
    }

    function jobSummaryText(job) {
      if (!job) return '';
      if (job.kind === 'sync') {
        return job.status === 'completed' ? ' · 已更新' : ` · ${job.error || '失败'}`;
      }
      if (job.kind === 'publish') {
        if (job.status === 'completed') return ' · 上架成功';
        return ` · ${job.error || '上架失败'}`;
      }
      if (job.kind === 'downshelf') {
        if (job.status === 'completed') return ' · 已下架';
        return ` · ${job.error || '下架失败'}`;
      }
      const pubCnt = (job.published || []).length;
      const dwCnt = (job.downshelved || []).length;
      const failCnt = (job.failed || []).length;
      const parts = [];
      if (pubCnt) parts.push(`上架${pubCnt}`);
      if (dwCnt) parts.push(`下架${dwCnt}`);
      if (failCnt) parts.push(`失败${failCnt}`);
      if (job.status === 'cancelled') parts.push('已停止');
      return parts.length ? ` · ${parts.join(' ')}` : '';
    }

    async function refreshMeAndChannels() {
      const [me, chData, pddData, pddFulfillData] = await Promise.all([
        api('/api/auth/me'),
        api('/api/channels'),
        api('/api/pdd-buyer/status').catch(() => null),
        api('/api/pdd-buyer/fulfillments').catch(() => null),
      ]);
      user.value = { username: me.username, bound_shop_uid: me.bound_shop_uid };
      if (pddData && typeof pddData === 'object') {
        pddBuyer.value = pddData;
      }
      if (pddFulfillData && pddFulfillData.summary) {
        pddFulfillSummary.value = pddFulfillData.summary;
      }
      itemCounts.value = me.item_counts || itemCounts.value;
      mainSiteCfg.value = {
        port: Number(me.main_site_port || 8001),
        baseUrl: String(me.main_site_base_url || ''),
      };
      if (Array.isArray(me.copy_templates)) {
        copyTemplates.value = me.copy_templates;
      }
      if (me.default_template_id) {
        defaultTemplateId.value = me.default_template_id;
      }
      if (Array.isArray(me.default_template_ids)) {
        defaultTemplateIds.value = me.default_template_ids;
      }
      channels.value = chData.channels || [];
      if (channels.value.length > 0 && !channels.value.some((c) => c.channel === activeChannelCode.value)) {
        activeChannelCode.value = channels.value[0].channel;
      }
    }

    async function bootstrapSession() {
      try {
        await refreshMeAndChannels();
        await Promise.all([
          loadCandidates(true),
          loadItems({ reset: true }),
          loadChannelSelling(),
          loadChannelJobs(),
        ]);
      } catch (_) {
        user.value = null;
      }
    }

    async function doLogin() {
      if (!loginForm.value.username || !loginForm.value.password) {
        loginError.value = '请输入账号和密码';
        return;
      }
      loginLoading.value = true;
      loginError.value = '';
      try {
        await api('/api/auth/login', {
          method: 'POST',
          body: JSON.stringify(loginForm.value),
        });
        await bootstrapSession();
      } catch (e) {
        loginError.value = e.message;
      } finally {
        loginLoading.value = false;
      }
    }

    async function doLogout() {
      stopQrPolling();
      stopPddLoginPolling();
      stopEditCopyPoll();
      stopItemsCopyPoll();
      stopJobsPoll();
      stopChatPoll();
      stopSellingImPoll();
      chatDrawer.value.visible = false;
      try { await api('/api/auth/logout', { method: 'POST' }); } catch (_) {}
      user.value = null;
      pddBuyer.value = {
        bound: false,
        online: false,
        account_id: '',
        nickname: '',
        auth_method: '',
        error_code: '',
        message: '尚未绑定拼多多网页版账号',
        checked_at: '',
      };
      pddFulfillSummary.value = { total: 0, waiting_count: 0, shipping_count: 0, shipped_count: 0, paused_count: 0 };
      pddFulfillments.value = [];
      pddFulfillInputByOrderId.value = {};
      pddFulfillBusyOrderId.value = '';
      candidates.value = [];
      localItems.value = [];
      channelJobs.value = { active_jobs: [], recent_jobs: [], latest_job: null };
      prevActiveJobIds = new Set();
      sellingData.value = {
        online_items: [],
        sold_items: [],
        abnormal_items: [],
        downshelf_items: [],
        publications: {},
        online_count: 0,
        sold_count: 0,
        abnormal_count: 0,
        downshelf_count: 0,
        off_promotion_alert_count: 0,
        price_inverted_alert_count: 0,
        upstream_alert_count: 0,
        pending_pdd_order_count: 0,
        unpaid_order_count: 0,
        fulfillment_paused_count: 0,
        pending_fulfillment_attention_count: 0,
        auto_republish_enabled: false,
        synced_at: '',
      };
      editing.value = null;
    }

    async function updateShopBinding() {
      if (!bindPhoneInput.value) {
        showToast('请输入主站手机号');
        return;
      }
      try {
        const res = await api('/api/auth/binding', {
          method: 'PATCH',
          body: JSON.stringify({ shop_phone: bindPhoneInput.value }),
        });
        user.value = { ...user.value, bound_shop_uid: res.bound_shop_uid };
        bindPhoneInput.value = '';
        showToast('主站收藏账号绑定成功');
        if (pickSource.value === 'fav') loadCandidates(true);
      } catch (e) {
        showToast(e.message);
      }
    }

    // 挑品逻辑
    function switchPickSource(src) {
      if (pickSource.value === src) return;
      pickSource.value = src;
      loadCandidates(true);
    }

    function setEvalSourceType(st) {
      if (evalSourceType.value === st) return;
      evalSourceType.value = st;
      loadCandidates(true);
    }

    function toggleEvalSortBy() {
      evalSortBy.value = evalSortBy.value === 'want' ? 'ratio' : 'want';
      loadCandidates(true);
    }

    function toggleAllWinners() {
      includeAllWinners.value = !includeAllWinners.value;
      loadCandidates(true);
    }

    function toggleReason(c) {
      const key = `${c.platform}:${c.product_id}`;
      const s = expandedReasons.value;
      if (s.has(key)) { s.delete(key); } else { s.add(key); }
      expandedReasons.value = new Set(s);
    }

    async function loadCandidates(reset = true) {
      if (candidatesLoading.value) return;
      candidatesLoading.value = true;
      const targetPage = reset ? 1 : candidatesPage.value + 1;
      try {
        const url = pickSource.value === 'eval'
          ? `/api/candidates/evaluations?source_type=${encodeURIComponent(evalSourceType.value)}&sort_by=${encodeURIComponent(evalSortBy.value)}&include_all_winners=${includeAllWinners.value}&page=${targetPage}&page_size=15`
          : `/api/candidates/favorites?page=${targetPage}&page_size=15`;
        const data = await api(url);
        if (reset) {
          candidates.value = data.items || [];
        } else {
          candidates.value = [...candidates.value, ...(data.items || [])];
        }
        candidatesPage.value = targetPage;
        candidatesHasMore.value = !!data.has_more;
        favNeedsBinding.value = !!data.needs_binding;
        if (pickSource.value === 'eval') evalTotal.value = data.total || 0;
      } catch (e) {
        showToast(e.message);
      } finally {
        candidatesLoading.value = false;
      }
    }

    async function dismissCandidate(c) {
      try {
        await api('/api/candidates/dismiss', {
          method: 'POST',
          body: JSON.stringify({
            platform: c.platform,
            product_id: c.product_id,
            source_origin: c.source_origin,
          }),
        });
        candidates.value = candidates.value.filter(
          (x) => !(x.platform === c.platform && x.product_id === c.product_id)
        );
        if (pickSource.value === 'eval' && evalTotal.value > 0) evalTotal.value -= 1;
        showToast('已跳过');
      } catch (e) {
        showToast(e.message);
      }
    }

    function startEditCopyPoll(listingId) {
      stopEditCopyPoll();
      if (!listingId) return;
      editCopyPollTimer = setInterval(async () => {
        if (!editing.value || editing.value.listing_id !== listingId) {
          stopEditCopyPoll();
          return;
        }
        try {
          const fresh = await api(`/api/items/${encodeURIComponent(listingId)}`);
          if (!editing.value || editing.value.listing_id !== listingId) {
            stopEditCopyPoll();
            return;
          }
          editing.value.copy_status = fresh.copy_status || '';
          editing.value.copy_error = fresh.copy_error || '';
          if (fresh.copy_status !== 'generating') {
            stopEditCopyPoll();
            let updated = false;
            if (fresh.title && !titleDirty.value) {
              editing.value.title = fresh.title;
              updated = true;
            }
            if (fresh.description && (!descDirty.value || !String(editing.value.description || '').trim())) {
              editing.value.description = fresh.description;
              updated = true;
            }
            if (updated) {
              showToast('✨ 后台已自动生成文案');
            }
            loadItems({ silent: true }).catch(() => {});
          }
        } catch (_) {}
      }, 1200);
    }

    async function pickCandidate(c) {
      try {
        const doc = await api('/api/items/draft', {
          method: 'POST',
          body: JSON.stringify({
            platform: c.platform,
            product_id: c.product_id,
            source_origin: c.source_origin,
          }),
        });
        candidates.value = candidates.value.filter(
          (x) => !(x.platform === c.platform && x.product_id === c.product_id)
        );
        if (pickSource.value === 'eval' && evalTotal.value > 0) evalTotal.value -= 1;
        showToast(
          doc.copy_status === 'generating' ? '已加入草稿，后台生成文案中' : '已加入选品草稿',
          { actionLabel: '去编辑', onAction: () => openEditor(doc) }
        );
        Promise.all([loadItems({ silent: true }), refreshMeAndChannels()]).catch(() => {});
      } catch (e) {
        showToast(e.message);
      }
    }

    // 本地待上架 & 在售切换
    function apiStatusForFilter() {
      if (itemFilter.value === 'draft') return 'draft';
      if (itemFilter.value === 'dismissed') return 'dismissed';
      if (itemFilter.value === 'ready' || itemFilter.value === 'online') return 'ready';
      return 'active';
    }

    function setItemFilter(f) {
      if (itemFilter.value === f) return;
      itemFilter.value = f;
      loadItems({ reset: true });
    }

    async function loadItems({ reset = true, silent = false } = {}) {
      stopItemsCopyPoll();
      const apiStatus = apiStatusForFilter();
      const targetPage = reset ? 1 : itemsPage.value + 1;
      const pageSize = silent ? Math.min(100, Math.max(40, localItems.value.length || 40)) : 40;
      if (!silent) {
        if (reset) itemsLoading.value = true;
        else itemsLoadingMore.value = true;
      }
      try {
        const data = await api(
          `/api/items?status=${encodeURIComponent(apiStatus)}&page=${silent ? 1 : targetPage}&page_size=${pageSize}`
        );
        if (reset || silent) {
          localItems.value = data.items || [];
          if (!silent) itemsPage.value = 1;
        } else {
          const existingIds = new Set(localItems.value.map((x) => x.listing_id));
          const merged = [...localItems.value];
          for (const row of (data.items || [])) {
            if (!existingIds.has(row.listing_id)) merged.push(row);
          }
          localItems.value = merged;
          itemsPage.value = targetPage;
        }
        itemsHasMore.value = !!data.has_more;
        if (data.item_counts) itemCounts.value = data.item_counts;
        if (user.value && localItems.value.some((it) => it.copy_status === 'generating')) {
          itemsCopyPollTimer = setTimeout(() => {
            if (user.value) loadItems({ silent: true }).catch(() => {});
          }, 2500);
        }
      } catch (e) {
        if (!silent) showToast(e.message);
      } finally {
        if (!silent) {
          itemsLoading.value = false;
          itemsLoadingMore.value = false;
        }
      }
    }

    async function loadChannelSelling(code = activeChannelCode.value, { silent = false } = {}) {
      try {
        const data = await api(`/api/channels/${encodeURIComponent(code)}/selling`);
        sellingData.value = data;
      } catch (e) {
        if (!silent) showToast(e.message);
      } finally {
        scheduleSellingImPoll();
      }
    }

    function imStateLabel(state) {
      if (state === 'online') return '消息实时监控中';
      if (state === 'recovering') return '消息自动恢复中';
      if (state === 'attention') return '部分消息待核对';
      if (state === 'paused_risk') return '风控熔断已暂停';
      if (state === 'offline') return '消息通道已断开';
      return '消息监控未开启';
    }

    function imStateColor(state) {
      if (state === 'online') return 'var(--green)';
      if (state === 'recovering' || state === 'attention') return 'var(--amber)';
      if (state === 'paused_risk' || state === 'offline') return 'var(--red)';
      return 'var(--muted)';
    }

    function stopSellingImPoll() {
      if (sellingImPollTimer) {
        clearTimeout(sellingImPollTimer);
        sellingImPollTimer = null;
      }
    }

    function scheduleSellingImPoll() {
      stopSellingImPoll();
      if (!user.value || document.hidden) return;
      if (mainTab.value !== 'items' || itemsSubTab.value !== 'selling') return;
      const ch = activeChannel.value;
      if (!ch || !ch.bound || !ch.capabilities || !ch.capabilities.im_messaging) return;
      sellingImPollTimer = setTimeout(() => {
        if (!user.value || document.hidden || mainTab.value !== 'items' || itemsSubTab.value !== 'selling') return;
        loadChannelSelling(activeChannelCode.value, { silent: true }).catch(() => {});
      }, 5000);
    }

    function stopChatPoll() {
      if (chatPollTimer) {
        clearTimeout(chatPollTimer);
        chatPollTimer = null;
      }
    }

    function scheduleChatPoll() {
      stopChatPoll();
      if (!user.value || !chatDrawer.value.visible || document.hidden) return;
      chatPollTimer = setTimeout(() => {
        if (!user.value || !chatDrawer.value.visible || document.hidden) return;
        refreshItemChat({ silent: true }).catch(() => {});
      }, 3000);
    }

    function scrollChatToBottom() {
      nextTick(() => {
        const el = chatMessagesRef.value;
        if (el) el.scrollTop = el.scrollHeight;
      });
    }

    function selectDefaultChatCid(convs, currentCid) {
      if (!convs || !convs.length) return '';
      if (currentCid && convs.some((c) => c.cid === currentCid)) return currentCid;
      const unreadFirst = convs.find((c) => (c.unread_count || 0) > 0);
      return (unreadFirst || convs[0]).cid;
    }

    async function refreshItemChat({ silent = false } = {}) {
      const item = chatDrawer.value.item;
      const chCode = chatDrawer.value.channel || activeChannelCode.value;
      if (!item || !item.item_id) return;
      if (!silent) chatDrawer.value.loading = true;
      try {
        const prevCount = ((activeChatConv.value && activeChatConv.value.messages) || []).length;
        const [data, fulfillData] = await Promise.all([
          api(`/api/channels/${encodeURIComponent(chCode)}/items/${encodeURIComponent(item.item_id)}/conversations`),
          api(`/api/pdd-buyer/fulfillments?external_item_id=${encodeURIComponent(item.item_id)}`).catch(() => null),
        ]);
        const convs = data.conversations || [];
        chatDrawer.value.conversations = convs;
        if (fulfillData) {
          pddFulfillments.value = fulfillData.fulfillments || [];
          if (fulfillData.summary) pddFulfillSummary.value = fulfillData.summary;
        }
        chatDrawer.value.activeCid = selectDefaultChatCid(convs, chatDrawer.value.activeCid);
        chatDrawer.value.imState = data.im_state || '';
        chatDrawer.value.imMessage = data.im_message || '';
        if (chatDrawer.value.item && typeof data.auto_reply_enabled === 'boolean') {
          chatDrawer.value.item.auto_reply_enabled = data.auto_reply_enabled;
        }
        const nextConv = convs.find((c) => c.cid === chatDrawer.value.activeCid) || convs[0];
        const nextCount = ((nextConv && nextConv.messages) || []).length;
        if (!silent || nextCount > prevCount) scrollChatToBottom();
        if (silent && chatDrawer.value.tab === 'logs') {
          loadItemAutoReplyLogs({ silent: true }).catch(() => {});
        }
      } catch (e) {
        if (!silent) showToast(e.message);
      } finally {
        chatDrawer.value.loading = false;
        scheduleChatPoll();
      }
    }

    function _addPendingBubble(cid, bubble) {
      const prev = chatDrawer.value.pendingByCid[cid] || [];
      chatDrawer.value.pendingByCid = {
        ...chatDrawer.value.pendingByCid,
        [cid]: [...prev, bubble],
      };
    }

    function _updatePendingBubble(cid, localUuid, patch) {
      const prev = chatDrawer.value.pendingByCid[cid] || [];
      if (!prev.length) return;
      chatDrawer.value.pendingByCid = {
        ...chatDrawer.value.pendingByCid,
        [cid]: prev.map((m) => (m.client_uuid === localUuid ? { ...m, ...patch } : m)),
      };
    }

    function _removePendingBubble(cid, localUuid) {
      const prev = chatDrawer.value.pendingByCid[cid] || [];
      if (!prev.length) return;
      chatDrawer.value.pendingByCid = {
        ...chatDrawer.value.pendingByCid,
        [cid]: prev.filter((m) => m.client_uuid !== localUuid),
      };
    }

    function _bumpSendingCount(cid, delta) {
      const cur = chatDrawer.value.sendingCountByCid[cid] || 0;
      chatDrawer.value.sendingCountByCid = {
        ...chatDrawer.value.sendingCountByCid,
        [cid]: Math.max(0, cur + delta),
      };
    }

    function openItemChat(item, initialTab = 'chat', preferredCid = '') {
      if (!item || !item.item_id) return;
      itemActionSheet.value.visible = false;
      chatDrawer.value = {
        visible: true,
        channel: item.channel || activeChannelCode.value,
        tab: initialTab === 'logs' ? 'logs' : 'chat',
        item: { ...item },
        conversations: [],
        activeCid: preferredCid || '',
        imState: sellingData.value.im_state || (activeChannel.value && activeChannel.value.im_state) || '',
        imMessage: sellingData.value.im_message || (activeChannel.value && activeChannel.value.im_message) || '',
        loading: true,
        draftsByCid: {},
        pendingByCid: {},
        sendingCountByCid: {},
        logs: [],
        logsLoading: false,
        logsOutcome: 'all',
      };
      pddFulfillments.value = [];
      showManualPddBindInChat.value = false;
      refreshItemChat({ silent: false });
      loadItemAutoReplyLogs({ silent: initialTab !== 'logs' });
    }

    async function openListingHistory(listingId, initialTab = 'posts') {
      const lid = String(listingId || '').trim();
      if (!lid) return;
      itemActionSheet.value.visible = false;
      itemHistoryModal.value = {
        visible: true,
        loading: true,
        tab: initialTab || 'posts',
        data: null,
      };
      try {
        const data = await api(`/api/items/${encodeURIComponent(lid)}/history`);
        itemHistoryModal.value.data = data;
      } catch (e) {
        showToast(e.message);
        itemHistoryModal.value.visible = false;
      } finally {
        itemHistoryModal.value.loading = false;
      }
    }

    function closeListingHistory() {
      itemHistoryModal.value.visible = false;
    }

    function openHistoryBuyerChat(channel, itemId, cid = '', postMeta = null) {
      if (!itemId) return;
      const base = postMeta && typeof postMeta === 'object' ? postMeta : {};
      const histListing = (itemHistoryModal.value.data && itemHistoryModal.value.data.listing) || {};
      openItemChat(
        {
          channel: channel || base.channel || activeChannelCode.value || 'xianyu',
          item_id: itemId,
          title: base.title || base.post_title || ('商品 ' + itemId),
          price: base.price || '',
          pic_url: base.pic_url || '',
          item_url: base.item_url || '',
          linked_platform: base.platform || histListing.platform || '',
        },
        'chat',
        cid || ''
      );
    }

    function openPendingPddChat(item) {
      if (!item || !item.item_id) return;
      openItemChat(item, 'chat', item.pending_pdd_cid || '');
    }

    function goHandlePendingPdd() {
      const list = pendingFulfillmentAttentionItems.value;
      if (list.length === 1 && list[0].item_id && list[0].pending_pdd_cid) {
        openPendingPddChat(list[0]);
        return;
      }
      mainTab.value = 'items';
      itemsSubTab.value = 'selling';
      sellingFilter.value = 'pending_pdd';
    }

    function switchChatDrawerTab(tab) {
      chatDrawer.value.tab = tab === 'logs' ? 'logs' : 'chat';
      if (chatDrawer.value.tab === 'logs') {
        loadItemAutoReplyLogs({ silent: false });
      } else {
        scrollChatToBottom();
      }
    }

    function openItemActionSheet(item) {
      if (!item) return;
      itemActionSheet.value = { visible: true, item };
    }

    function closeItemActionSheet() {
      itemActionSheet.value.visible = false;
    }

    function selectChatBuyer(cid) {
      chatDrawer.value.activeCid = cid;
      scrollChatToBottom();
    }

    function unreadSummaryLabel(totalUnread, awaitingReply) {
      const total = Number(totalUnread || 0);
      if (total <= 0) return '';
      const wait = awaitingReply === undefined || awaitingReply === null ? total : Number(awaitingReply || 0);
      if (wait > 0 && wait >= total) return `待回复 ${wait} 条`;
      if (wait > 0) return `未看 ${total} 条（含待回复 ${wait}）`;
      return `未看 ${total} 条（AI已回）`;
    }

    async function markConvHumanRead(conv) {
      const targetConv = conv || activeChatConv.value;
      const item = chatDrawer.value.item;
      if (!targetConv || !targetConv.cid || !item || !item.item_id) return;
      const chCode = chatDrawer.value.channel || activeChannelCode.value || 'xianyu';
      const targetCid = String(targetConv.cid);
      if (markingReadCid.value === targetCid) return;
      markingReadCid.value = targetCid;
      try {
        const res = await api(
          `/api/channels/${encodeURIComponent(chCode)}/items/${encodeURIComponent(item.item_id)}/conversations/${encodeURIComponent(targetCid)}/read`,
          { method: 'POST' }
        );
        if (chatDrawer.value.item && chatDrawer.value.item.item_id === item.item_id) {
          if (Array.isArray(res.conversations)) {
            chatDrawer.value.conversations = res.conversations;
          }
          chatDrawer.value.item.unread_message_count = Number(res.unread_message_count || 0);
          chatDrawer.value.item.awaiting_reply_count = Number(res.awaiting_reply_count || 0);
        }
        showToast('已标记为本人看过，仅当买家发新消息时再次提醒');
        await Promise.all([
          loadChannelSelling(chCode, { silent: true }).catch(() => {}),
          refreshMeAndChannels().catch(() => {}),
        ]);
      } catch (e) {
        showToast(e.message);
      } finally {
        markingReadCid.value = '';
      }
    }

    function closeItemChat() {
      stopChatPoll();
      chatDrawer.value.visible = false;
    }

    function restoreFailedDraft(msg) {
      const conv = activeChatConv.value;
      if (!conv || !msg || !msg.text) return;
      const cid = conv.cid;
      chatDrawer.value.draftsByCid = {
        ...chatDrawer.value.draftsByCid,
        [cid]: msg.text,
      };
      _removePendingBubble(cid, msg.client_uuid);
    }

    async function sendChatReply() {
      const conv = activeChatConv.value;
      const item = chatDrawer.value.item;
      if (!conv || !item) return;
      const targetCid = conv.cid;
      const targetItemId = item.item_id;
      const chCode = chatDrawer.value.channel || activeChannelCode.value;
      const text = (chatDrawer.value.draftsByCid[targetCid] || '').trim();
      if (!text) return;

      // 立即清空当前买家草稿并上屏乐观「发送中」气泡，不卡输入框、不阻断切换买家
      chatDrawer.value.draftsByCid = {
        ...chatDrawer.value.draftsByCid,
        [targetCid]: '',
      };
      const localUuid = `local_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
      _addPendingBubble(targetCid, {
        message_id: localUuid,
        client_uuid: localUuid,
        sender: 'me',
        msg_type: 'text',
        text,
        image_url: '',
        created_at: new Date().toISOString(),
        delivery_status: 'sending',
        error: '',
      });
      if (chatDrawer.value.activeCid === targetCid) scrollChatToBottom();
      _bumpSendingCount(targetCid, 1);

      try {
        const res = await api(
          `/api/channels/${encodeURIComponent(chCode)}/items/${encodeURIComponent(targetItemId)}/conversations/${encodeURIComponent(targetCid)}/reply`,
          { method: 'POST', body: JSON.stringify({ text }) }
        );
        const sameItem = chatDrawer.value.item && chatDrawer.value.item.item_id === targetItemId;
        if (sameItem && Array.isArray(res.conversations)) {
          _removePendingBubble(targetCid, localUuid);
          chatDrawer.value.conversations = res.conversations;
          // 保持用户当前正在看的目标买家，不强行跳转回原会话
          chatDrawer.value.activeCid = selectDefaultChatCid(res.conversations, chatDrawer.value.activeCid);
        }
        if (res.delivery_status === 'uncertain') {
          showToast(res.message || '发送回执超时，状态存疑，请稍后刷新核对');
        } else if (!res.ok) {
          showToast(res.message || '消息发送失败');
        }
        if (sameItem && chatDrawer.value.activeCid === targetCid) scrollChatToBottom();
        loadChannelSelling(chCode, { silent: true }).catch(() => {});
      } catch (e) {
        const errMsg = e.message || '发送失败';
        _updatePendingBubble(targetCid, localUuid, {
          delivery_status: 'failed',
          error: errMsg,
        });
        showToast(errMsg);
      } finally {
        _bumpSendingCount(targetCid, -1);
      }
    }

    function triggerPickChatImage() {
      if (chatImageInputRef.value) chatImageInputRef.value.click();
    }

    async function sendChatImageFile(file) {
      const conv = activeChatConv.value;
      const item = chatDrawer.value.item;
      if (!conv || !item || !file) return;
      const targetCid = conv.cid;
      const targetItemId = item.item_id;
      const chCode = chatDrawer.value.channel || activeChannelCode.value;

      let dataUrl = '';
      try {
        dataUrl = await compressImageToDataUrl(file, 1400, 0.85);
      } catch (e) {
        showToast((e && e.message) || '图片读取失败');
        return;
      }

      const localUuid = `local_img_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
      _addPendingBubble(targetCid, {
        message_id: localUuid,
        client_uuid: localUuid,
        sender: 'me',
        msg_type: 'image',
        text: '[图片]',
        image_url: dataUrl,
        created_at: new Date().toISOString(),
        delivery_status: 'sending',
        error: '',
      });
      if (chatDrawer.value.activeCid === targetCid) scrollChatToBottom();
      _bumpSendingCount(targetCid, 1);

      try {
        const res = await api(
          `/api/channels/${encodeURIComponent(chCode)}/items/${encodeURIComponent(targetItemId)}/conversations/${encodeURIComponent(targetCid)}/reply-image`,
          { method: 'POST', body: JSON.stringify({ image_base64: dataUrl }) }
        );
        const sameItem = chatDrawer.value.item && chatDrawer.value.item.item_id === targetItemId;
        if (sameItem && Array.isArray(res.conversations)) {
          _removePendingBubble(targetCid, localUuid);
          chatDrawer.value.conversations = res.conversations;
          chatDrawer.value.activeCid = selectDefaultChatCid(res.conversations, chatDrawer.value.activeCid);
        }
        if (res.delivery_status === 'uncertain') {
          showToast(res.message || '图片回执超时，状态存疑，请稍后刷新核对');
        } else if (!res.ok) {
          showToast(res.message || '图片发送失败');
        }
        if (sameItem && chatDrawer.value.activeCid === targetCid) scrollChatToBottom();
        loadChannelSelling(chCode, { silent: true }).catch(() => {});
      } catch (e) {
        const errMsg = e.message || '图片发送失败';
        _updatePendingBubble(targetCid, localUuid, {
          delivery_status: 'failed',
          error: errMsg,
        });
        showToast(errMsg);
      } finally {
        _bumpSendingCount(targetCid, -1);
      }
    }

    function onPickChatImage(ev) {
      const files = ev && ev.target && ev.target.files ? Array.from(ev.target.files) : [];
      if (ev && ev.target) ev.target.value = '';
      if (files.length > 0) sendChatImageFile(files[0]);
    }

    function onChatPaste(ev) {
      const items = ev && ev.clipboardData && ev.clipboardData.items ? Array.from(ev.clipboardData.items) : [];
      const imgItem = items.find((it) => it.kind === 'file' && String(it.type || '').startsWith('image/'));
      if (!imgItem) return;
      const file = imgItem.getAsFile();
      if (file) {
        ev.preventDefault();
        sendChatImageFile(file);
      }
    }

    async function reconnectChannelIm(code = activeChannelCode.value, forceRefresh = false) {
      if (imReconnecting.value) return;
      imReconnecting.value = true;
      try {
        const data = await api(`/api/channels/${encodeURIComponent(code)}/im/reconnect`, {
          method: 'POST',
          body: JSON.stringify({ force_refresh: !!forceRefresh }),
        });
        if (chatDrawer.value.visible && chatDrawer.value.channel === code) {
          chatDrawer.value.imState = data.im_state || '';
          chatDrawer.value.imMessage = data.im_message || '';
        }
        await Promise.all([
          loadChannels().catch(() => {}),
          loadChannelSelling(code, { silent: true }).catch(() => {}),
        ]);
        showToast(data.im_state === 'online' ? '消息通道已重连' : (data.im_message || '已触发重连'));
      } catch (e) {
        showToast(e.message);
      } finally {
        imReconnecting.value = false;
      }
    }

    async function toggleAutoReply(channelCode = activeChannelCode.value) {
      if (autoReplyBusy.value) return;
      const code = channelCode || activeChannelCode.value;
      const chObj = channels.value.find((c) => c.channel === code);
      const currentOn = code === activeChannelCode.value
        ? autoReplyEnabled.value
        : (chObj && typeof chObj.auto_reply_enabled === 'boolean' ? chObj.auto_reply_enabled : true);
      const next = !currentOn;
      autoReplyBusy.value = true;
      try {
        const res = await api(`/api/channels/${encodeURIComponent(code)}/auto-reply`, {
          method: 'PATCH',
          body: JSON.stringify({ enabled: next }),
        });
        if (code === activeChannelCode.value) {
          sellingData.value.auto_reply_enabled = !!res.enabled;
        }
        if (chObj) chObj.auto_reply_enabled = !!res.enabled;
        await refreshMeAndChannels().catch(() => {});
        showToast(res.enabled ? '全店自动回复已开启' : '全店自动回复已暂停');
      } catch (e) {
        showToast(e.message);
      } finally {
        autoReplyBusy.value = false;
      }
    }

    async function toggleAutoRepublish(channelCode = activeChannelCode.value) {
      if (autoRepublishBusy.value) return;
      const code = channelCode || activeChannelCode.value;
      const chObj = channels.value.find((c) => c.channel === code);
      const currentOn = code === activeChannelCode.value
        ? autoRepublishEnabled.value
        : !!(chObj && chObj.auto_republish_enabled);
      const next = !currentOn;
      autoRepublishBusy.value = true;
      try {
        const res = await api(`/api/channels/${encodeURIComponent(code)}/auto-republish`, {
          method: 'PATCH',
          body: JSON.stringify({ enabled: next }),
        });
        if (code === activeChannelCode.value) {
          sellingData.value.auto_republish_enabled = !!res.enabled;
        }
        if (chObj) chObj.auto_republish_enabled = !!res.enabled;
        await Promise.all([
          refreshMeAndChannels().catch(() => {}),
          loadChannelSelling(code, { silent: true }).catch(() => {}),
        ]);
        showToast(res.enabled ? '售罄自动补架已开启（将实时验价后补架新售出商品）' : '售罄自动补架已关闭');
      } catch (e) {
        showToast(e.message);
      } finally {
        autoRepublishBusy.value = false;
      }
    }

    async function retrySoldAutoRepublish(sellingItem, channelCode = activeChannelCode.value) {
      if (!sellingItem || !sellingItem.item_id || retryRepublishBusyId.value) return;
      const code = channelCode || activeChannelCode.value;
      retryRepublishBusyId.value = sellingItem.item_id;
      try {
        const res = await api(
          `/api/channels/${encodeURIComponent(code)}/selling/${encodeURIComponent(sellingItem.item_id)}/retry-republish`,
          { method: 'POST' }
        );
        if (res && res.auto_republish_status === 'queued') {
          showToast('已提交重新补架任务，正在发布中…');
          await Promise.all([
            loadChannelJobs(code).catch(() => {}),
            loadChannelSelling(code, { silent: true }).catch(() => {}),
            refreshMeAndChannels().catch(() => {}),
          ]);
        } else {
          const reason = (res && res.auto_republish_reason) || '未满足补架条件';
          showToast(reason);
          await loadChannelSelling(code, { silent: true }).catch(() => {});
        }
      } catch (e) {
        showToast(e.message);
      } finally {
        retryRepublishBusyId.value = '';
      }
    }

    async function toggleListingAutoRepublish(sellingItem) {
      const lid = sellingItem && (sellingItem.linked_listing_id || sellingItem.listing_id);
      if (!lid) return;
      const currentOn = sellingItem.linked_listing_id
        ? (sellingItem.listing_auto_republish_enabled !== false)
        : (sellingItem.auto_republish_enabled !== false);
      const next = !currentOn;
      try {
        await api(`/api/items/${encodeURIComponent(lid)}`, {
          method: 'PATCH',
          body: JSON.stringify({ auto_republish_enabled: next }),
        });
        for (const bucket of ['online_items', 'sold_items', 'downshelf_items', 'abnormal_items']) {
          for (const row of (sellingData.value[bucket] || [])) {
            if (row && row.linked_listing_id === lid) {
              row.listing_auto_republish_enabled = next;
            }
          }
        }
        if (itemActionSheet.value.item && itemActionSheet.value.item.linked_listing_id === lid) {
          itemActionSheet.value.item.listing_auto_republish_enabled = next;
        }
        for (const it of (localItems.value || [])) {
          if (it && it.listing_id === lid) {
            it.auto_republish_enabled = next;
          }
        }
        showToast(next ? '已恢复该商品售罄自动补架' : '已将该商品设为售出不自动补架');
      } catch (e) {
        showToast(e.message);
      }
    }

    function _syncItemAutoReplyInState(itemId, enabled) {
      for (const bucket of ['online_items', 'sold_items', 'downshelf_items', 'abnormal_items']) {
        const list = sellingData.value[bucket] || [];
        for (const row of list) {
          if (row && row.item_id === itemId) row.auto_reply_enabled = enabled;
        }
      }
      if (chatDrawer.value.item && chatDrawer.value.item.item_id === itemId) {
        chatDrawer.value.item.auto_reply_enabled = enabled;
      }
      if (itemActionSheet.value.item && itemActionSheet.value.item.item_id === itemId) {
        itemActionSheet.value.item.auto_reply_enabled = enabled;
      }
    }

    async function toggleItemAutoReply(item) {
      if (!item || !item.item_id) return;
      const id = item.item_id;
      if (itemAutoReplyBusyMap.value[id]) return;
      const next = item.auto_reply_enabled === false;
      itemAutoReplyBusyMap.value = { ...itemAutoReplyBusyMap.value, [id]: true };
      const code = (chatDrawer.value.visible && chatDrawer.value.channel) || activeChannelCode.value;
      try {
        const res = await api(
          `/api/channels/${encodeURIComponent(code)}/items/${encodeURIComponent(id)}/auto-reply`,
          { method: 'PATCH', body: JSON.stringify({ enabled: next }) }
        );
        const isOn = !!res.enabled;
        _syncItemAutoReplyInState(id, isOn);
        showToast(
          isOn
            ? (res.scanned > 0 ? `本品自动回复已开启，正在处理 ${res.scanned} 条未读咨询` : '本品自动回复已开启')
            : '本品自动回复已暂停'
        );
      } catch (e) {
        showToast(e.message);
      } finally {
        const copy = { ...itemAutoReplyBusyMap.value };
        delete copy[id];
        itemAutoReplyBusyMap.value = copy;
      }
    }

    function autoReplyOutcomeLabel(outcome) {
      const map = {
        sent: '已自动回复',
        abstained: '主动放弃',
        ai_failed: '模型故障',
        blocked_guard: '规则拦截',
        aborted_changed: '发前变化',
        send_failed: '发送失败',
      };
      return map[outcome] || outcome || '-';
    }

    function autoReplyOutcomeClass(outcome) {
      if (outcome === 'sent') return 'pill-green';
      if (outcome === 'abstained') return 'pill-gray';
      if (outcome === 'aborted_changed') return 'pill-amber';
      return 'pill-red';
    }

    function tradeStatusLabel(tradeInfo) {
      if (!tradeInfo || !tradeInfo.verified) return '';
      if (!tradeInfo.has_order) return '未下单';
      if (tradeInfo.is_refunding) return tradeInfo.status_name || '退款/售后中';
      const st = tradeInfo.trade_state;
      if (st === 'unpaid') return '已拍待付款';
      if (st === 'paid_to_ship') return '已付款待发货';
      if (st === 'shipped') return '已发货';
      if (st === 'completed') return '已成交';
      if (st === 'closed') return '交易关闭';
      return tradeInfo.status_name || '已有订单';
    }

    function tradeStatusClass(tradeInfo) {
      if (!tradeInfo || !tradeInfo.verified || !tradeInfo.has_order) return 'pill-gray';
      if (tradeInfo.is_refunding) return 'pill-red';
      const st = tradeInfo.trade_state;
      if (st === 'unpaid') return 'pill-amber';
      if (st === 'paid_to_ship' || st === 'shipped') return 'pill-blue';
      if (st === 'completed') return 'pill-green';
      return 'pill-gray';
    }

    function itemAutoReplySkipHint(item) {
      if (!autoReplyEnabled.value) {
        return '全店自动回复总开关已暂停，可在「我的」页重新开启。';
      }
      if (!item) return '';
      if (item.auto_reply_enabled === false) {
        return '本品已单独暂停自动回复，买家咨询将留给您手动处理。';
      }
      if (!item.linked_listing_id || item.link_mode === 'unlinked' || item.link_mode === 'removed') {
        return '该商品未关联有效选品库记录，为防误报价已跳过自动回复。';
      }
      if (item.off_promotion_alert || item.price_inverted_alert || (item.upstream_status && item.upstream_status !== 'online')) {
        return item.price_inverted_alert && !item.off_promotion_alert
          ? '上游现价高于闲鱼售价（涨价倒挂），AI 已自动停回保护安全。'
          : '上游货源活动失效或暂不可用，AI 已自动停回保护安全。';
      }
      return '';
    }

    function lastLogBrief(summary) {
      const last = summary && summary.last_log;
      if (!last) return '';
      return last.final_reply_text || last.generated_reply || last.outcome_reason || '';
    }

    async function loadItemAutoReplyLogs({ silent = false } = {}) {
      const item = chatDrawer.value.item;
      if (!item || !item.item_id) return;
      if (!silent) chatDrawer.value.logsLoading = true;
      try {
        const code = chatDrawer.value.channel || activeChannelCode.value;
        const outcome = chatDrawer.value.logsOutcome || 'all';
        const res = await api(
          `/api/channels/${encodeURIComponent(code)}/auto-reply/logs?external_item_id=${encodeURIComponent(item.item_id)}&outcome=${encodeURIComponent(outcome)}&limit=60`
        );
        if (chatDrawer.value.item && chatDrawer.value.item.item_id === item.item_id) {
          chatDrawer.value.logs = res.logs || [];
        }
      } catch (e) {
        if (!silent) showToast(e.message);
      } finally {
        chatDrawer.value.logsLoading = false;
      }
    }

    function openItemsTab() {
      mainTab.value = 'items';
      loadItems({ silent: localItems.value.length > 0 });
      if (itemsSubTab.value === 'selling') loadChannelSelling();
      else stopSellingImPoll();
    }

    function switchItemsSubTab(sub) {
      itemsSubTab.value = sub;
      if (sub === 'ready') {
        stopSellingImPoll();
        loadItems({ silent: localItems.value.length > 0 });
      } else {
        loadChannelSelling();
      }
    }

    function selectChannel(code) {
      activeChannelCode.value = code;
      loadChannelSelling(code);
      loadChannelJobs(code);
    }

    function openMeTab() {
      stopSellingImPoll();
      mainTab.value = 'me';
      refreshMeAndChannels().catch(() => {});
    }

    // 后台任务轮询与管理
    function scheduleJobsPoll() {
      stopJobsPoll();
      if (!user.value) return;
      if ((channelJobs.value.active_jobs || []).length > 0) {
        jobsPollTimer = setTimeout(() => {
          if (user.value) loadChannelJobs().catch(() => {});
        }, 1800);
      }
    }

    function syncDetailModalJob(data) {
      if (!jobDetailModal.value.visible || !jobDetailModal.value.job) return;
      const jid = jobDetailModal.value.job.job_id;
      const all = [...(data.active_jobs || []), ...(data.recent_jobs || [])];
      const match = all.find((x) => x.job_id === jid);
      if (match) jobDetailModal.value.job = match;
    }

    async function loadChannelJobs(code = activeChannelCode.value) {
      try {
        const data = await api(`/api/channels/${encodeURIComponent(code)}/jobs`);
        channelJobs.value = data;
        syncDetailModalJob(data);

        const activeNow = new Set((data.active_jobs || []).map((j) => j.job_id));
        const finishedIds = [...prevActiveJobIds].filter((id) => !activeNow.has(id));
        prevActiveJobIds = activeNow;

        if (finishedIds.length > 0) {
          await Promise.all([
            loadItems({ silent: true }),
            loadChannelSelling(code),
            refreshMeAndChannels(),
          ]).catch(() => {});

          const recent = data.recent_jobs || [];
          const doneJob = recent.find((j) => j.job_id === finishedIds[0]) || data.latest_job;
          if (doneJob) {
            if (doneJob.error_code === 'ACCOUNT_OFFLINE' && !activeChannel.value.online) {
              showToast(doneJob.error || '渠道账号已掉线，请重新扫码绑定');
              startQrLogin(code);
            } else {
              showToast(`${doneJob.label}${jobSummaryText(doneJob)}`);
            }
          }
        }
        scheduleJobsPoll();
      } catch (_) {}
    }

    function trackSubmittedJob(job) {
      if (!job || !job.job_id) return;
      dismissedJobId.value = '';
      const active = [...(channelJobs.value.active_jobs || []).filter((x) => x.job_id !== job.job_id)];
      if (isJobActive(job)) {
        active.unshift(job);
        prevActiveJobIds.add(job.job_id);
      }
      channelJobs.value = {
        ...channelJobs.value,
        active_jobs: active,
        latest_job: job,
      };
      scheduleJobsPoll();
    }

    function openJobDetail(job) {
      jobDetailModal.value = { visible: true, job };
    }

    function dismissJobBanner(jobId) {
      dismissedJobId.value = jobId || '';
    }

    async function cancelChannelJob(jobId) {
      if (!jobId) return;
      try {
        const updated = await api(
          `/api/channels/${encodeURIComponent(activeChannelCode.value)}/jobs/${encodeURIComponent(jobId)}/cancel`,
          { method: 'POST' }
        );
        if (jobDetailModal.value.job && jobDetailModal.value.job.job_id === jobId) {
          jobDetailModal.value.job = updated;
        }
        showToast(updated.status === 'cancelled' ? '已取消任务' : '已请求停止，当前步骤完成后中止');
        await loadChannelJobs();
      } catch (e) {
        showToast(e.message);
      }
    }

    // 页内确认弹窗控制
    function openConfirmModal(opts) {
      confirmModal.value = {
        visible: true,
        title: opts.title || '确认操作',
        message: opts.message || '',
        confirmText: opts.confirmText || '确定',
        confirmClass: opts.confirmClass || 'btn-primary',
        altText: opts.altText || '',
        altClass: opts.altClass || 'btn-danger-soft',
        onConfirm: opts.onConfirm || null,
        onAlt: opts.onAlt || null,
        loading: false,
      };
    }

    function closeConfirmModal() {
      if (confirmModal.value.loading) return;
      confirmModal.value.visible = false;
    }

    async function runConfirmPrimary() {
      const fn = confirmModal.value.onConfirm;
      confirmModal.value.loading = true;
      try {
        if (typeof fn === 'function') await fn();
        confirmModal.value.visible = false;
      } finally {
        confirmModal.value.loading = false;
      }
    }

    async function runConfirmAlt() {
      const fn = confirmModal.value.onAlt;
      confirmModal.value.loading = true;
      try {
        if (typeof fn === 'function') await fn();
        confirmModal.value.visible = false;
      } finally {
        confirmModal.value.loading = false;
      }
    }

    // 编辑抽屉逻辑
    async function openEditor(item) {
      try {
        const detail = await api(`/api/items/${encodeURIComponent(item.listing_id)}`);
        resetCopyDirty();
        const cloned = JSON.parse(JSON.stringify(detail));
        cloned.template_ids = resolveTemplateIds(cloned);
        cloned.template_id = cloned.template_ids[0] || 'none';
        editing.value = cloned;
        if (detail.copy_status === 'generating') {
          startEditCopyPoll(detail.listing_id);
        } else {
          stopEditCopyPoll();
          if (detail.status === 'draft' && !String(detail.description || '').trim() && !detail.copy_status) {
            generateEditorCopy();
          }
        }
      } catch (e) {
        showToast(e.message);
      }
    }

    function closeEditor() {
      stopEditCopyPoll();
      editing.value = null;
    }

    function toggleEditorTemplate(tid) {
      if (!editing.value) return;
      const current = resolveTemplateIds(editing.value);
      const next = current.includes(tid)
        ? current.filter((x) => x !== tid)
        : [...current, tid];
      editing.value.template_ids = next;
      editing.value.template_id = next[0] || 'none';
    }

    function clearEditorTemplates() {
      if (!editing.value) return;
      editing.value.template_ids = [];
      editing.value.template_id = 'none';
    }

    function removeEditorImage(idx) { editing.value.images.splice(idx, 1); }

    function setCoverImage(idx) {
      const imgs = editing.value.images;
      const [picked] = imgs.splice(idx, 1);
      imgs.unshift(picked);
    }

    function addPoolImage(pimg) {
      if ((editing.value.images || []).length >= 9) {
        showToast('最多保留 9 张图片');
        return;
      }
      editing.value.images.push({ url: pimg.url, origin: pimg.origin });
    }

    async function onPickUploadFiles(ev) {
      const files = Array.from(ev.target.files || []);
      ev.target.value = '';
      if (!files.length) return;
      uploading.value = true;
      try {
        for (const f of files) {
          if ((editing.value.images || []).length >= 9) {
            showToast('最多保留 9 张图片');
            break;
          }
          const b64 = await compressImageToDataUrl(f);
          const res = await api('/api/assets/upload', {
            method: 'POST',
            body: JSON.stringify({ image_base64: b64 }),
          });
          editing.value.images.push({ url: res.url, origin: 'upload' });
        }
        showToast('图片上传成功');
      } catch (e) {
        showToast(e.message);
      } finally {
        uploading.value = false;
      }
    }

    async function generateEditorCopy() {
      if (!editing.value) return;
      const targetId = editing.value.listing_id;
      aiGenerating.value = true;
      stopEditCopyPoll();
      try {
        const data = await api(`/api/items/${encodeURIComponent(targetId)}/generate-copy`, {
          method: 'POST',
        });
        if (!editing.value || editing.value.listing_id !== targetId) return;
        editing.value.title = data.title || editing.value.title;
        editing.value.description = data.description || editing.value.description;
        editing.value.copy_status = data.copy_status || 'ready';
        editing.value.copy_error = '';
        resetCopyDirty();
        loadItems({ silent: true }).catch(() => {});
        showToast('已生成并保存文案');
      } catch (e) {
        if (editing.value && editing.value.listing_id === targetId) {
          showToast(e.message);
        }
      } finally {
        aiGenerating.value = false;
      }
    }

    async function promoteDraftToReady(it) {
      try {
        await api(`/api/items/${encodeURIComponent(it.listing_id)}`, {
          method: 'PATCH',
          body: JSON.stringify({ status: 'ready' }),
        });
        showToast('已加入选品库');
        await Promise.all([loadItems({ silent: true }), refreshMeAndChannels()]);
      } catch (e) {
        showToast(e.message);
      }
    }

    async function saveEditor(targetStatus, publishAfter = false) {
      if (!editing.value) return;
      const targetId = editing.value.listing_id;
      if (publishAfter && !activeChannel.value.bound) {
        showToast(`请先扫码绑定${activeChannel.value.name}账号`);
        startQrLogin(activeChannelCode.value);
        return;
      }
      savingEditor.value = true;
      try {
        const chosenIds = resolveTemplateIds(editing.value);
        await api(`/api/items/${encodeURIComponent(targetId)}`, {
          method: 'PATCH',
          body: JSON.stringify({
            title: String(editing.value.title || '').slice(0, 30),
            description: editing.value.description,
            template_ids: chosenIds,
            template_id: chosenIds[0] || 'none',
            images: editing.value.images,
            price: Number(editing.value.price || 0),
            status: targetStatus,
          }),
        });
        if (publishAfter) {
          const pubRes = await api(`/api/channels/${encodeURIComponent(activeChannelCode.value)}/publish`, {
            method: 'POST',
            body: JSON.stringify({ listing_id: targetId }),
          });
          trackSubmittedJob(pubRes.job);
          showToast('已保存并提交后台上架');
        } else {
          showToast(targetStatus === 'ready' ? '已保存至选品库' : '草稿已保存');
        }
        closeEditor();
        await Promise.all([loadItems({ silent: true }), refreshMeAndChannels()]);
      } catch (e) {
        showToast(e.message);
      } finally {
        savingEditor.value = false;
      }
    }

    async function executeDismissListing(it, alsoDownshelf = false) {
      if (!it || !it.listing_id) return;
      const online = onlineItemFor(it.listing_id);
      await api(`/api/items/${encodeURIComponent(it.listing_id)}`, { method: 'DELETE' });
      if (editing.value && editing.value.listing_id === it.listing_id) {
        closeEditor();
      }
      if (alsoDownshelf && online && online.item_id) {
        try {
          const dwRes = await api(`/api/channels/${encodeURIComponent(activeChannelCode.value)}/downshelf`, {
            method: 'POST',
            body: JSON.stringify({ external_item_id: online.item_id }),
          });
          trackSubmittedJob(dwRes.job);
          showToast('已移出选品库，并提交后台下架');
        } catch (e) {
          showToast(`已移出选品库，但下架提交失败：${e.message}`);
        }
      } else if (online) {
        showToast('已移出选品库，同步时将自动标记下架');
      } else {
        showToast('已从选品库移出');
      }
      await Promise.all([
        loadItems({ silent: true }),
        loadChannelSelling(),
        refreshMeAndChannels(),
      ]).catch(() => {});
    }

    async function restoreDismissedItem(it) {
      if (!it || !it.platform || !it.product_id) return;
      try {
        const draft = await api('/api/items/draft', {
          method: 'POST',
          body: JSON.stringify({
            platform: it.platform,
            product_id: it.product_id,
            source_origin: it.source_origin || 'xianyu_eval',
            auto_generate_copy: true,
          }),
        });
        showToast('已选回选品库草稿');
        openEditor(draft);
        await Promise.all([
          loadItems({ reset: true }).catch(() => {}),
          refreshMeAndChannels().catch(() => {}),
        ]);
      } catch (e) {
        showToast(e.message);
      }
    }

    function requestDismissItem(it) {
      if (!it || !it.listing_id) return;
      const online = onlineItemFor(it.listing_id);
      const label = (it.title || it.product_name || '该商品').slice(0, 18);
      if (online) {
        openConfirmModal({
          title: '移出选品库',
          message: `「${label}」当前已在${activeChannel.value.name}在售。请选择仅移出选品库（下次同步时再下架），或立即在后台下架原帖：`,
          confirmText: '仅移出选品库',
          confirmClass: 'btn-soft',
          altText: '移出并立即后台下架',
          altClass: 'btn-danger-soft',
          onConfirm: () => executeDismissListing(it, false),
          onAlt: () => executeDismissListing(it, true),
        });
      } else {
        openConfirmModal({
          title: '移出选品库',
          message: `确定将「${label}」从选品库移出吗？移出后仍可在「已移除」或挑品列表中随时选回。`,
          confirmText: '确认移出',
          confirmClass: 'btn-danger-soft',
          onConfirm: () => executeDismissListing(it, false),
        });
      }
    }

    function copyItemCopy(it) {
      const body = String(it.full_description || it.description || '').trim();
      const t = String(it.title || '').trim();
      const txt = [t, body].filter(Boolean).join('\n\n');
      copyText(txt);
    }

    // 渠道能力：扫码绑定、状态检测、后台同步/上下架与关联
    function stopQrPolling() {
      if (qrPollTimer) {
        clearInterval(qrPollTimer);
        qrPollTimer = null;
      }
    }

    async function closeQrModal(cancelRemote = false) {
      stopQrPolling();
      const ch = qrModal.value.channel;
      const sid = qrModal.value.sessionId;
      qrModal.value.visible = false;
      if (cancelRemote && sid) {
        try {
          await api(`/api/channels/${encodeURIComponent(ch)}/login/cancel`, {
            method: 'POST',
            body: JSON.stringify({ session_id: sid }),
          });
        } catch (_) {}
      }
    }

    async function startQrLogin(channelCode = activeChannelCode.value) {
      stopQrPolling();
      const chObj = channels.value.find((c) => c.channel === channelCode) || { name: '闲鱼' };
      qrModal.value = {
        visible: true,
        channel: channelCode,
        channelName: chObj.name || channelCode,
        sessionId: '',
        state: 'starting',
        message: '正在打开登录页面...',
        hasQr: false,
        qrUrl: '',
        expiresIn: 0,
      };
      try {
        const snap = await api(`/api/channels/${encodeURIComponent(channelCode)}/login/start`, {
          method: 'POST',
        });
        qrModal.value.sessionId = snap.session_id;
        applyQrSnapshot(snap);
        if (snap.state === 'success') {
          await onQrSuccess();
          return;
        }
        qrPollTimer = setInterval(() => pollQrStatus(), 1500);
      } catch (e) {
        qrModal.value.state = 'error';
        qrModal.value.message = e.message;
      }
    }

    function applyQrSnapshot(snap) {
      qrModal.value.state = snap.state;
      qrModal.value.message = snap.message || '';
      qrModal.value.expiresIn = snap.expires_in_sec || 0;
      if (snap.has_qr) {
        qrModal.value.hasQr = true;
        if (!qrModal.value.qrUrl) {
          qrModal.value.qrUrl = `/api/channels/${encodeURIComponent(qrModal.value.channel)}/login/qr/${encodeURIComponent(snap.session_id)}?t=${Date.now()}`;
        }
      }
    }

    async function onQrSuccess() {
      stopQrPolling();
      showToast('账号绑定成功');
      await refreshMeAndChannels();
      setTimeout(() => { qrModal.value.visible = false; }, 900);
      if (itemsSubTab.value === 'selling') {
        await syncActiveChannel(qrModal.value.channel);
      }
    }

    async function pollQrStatus() {
      if (!qrModal.value.visible || !qrModal.value.sessionId) return;
      try {
        const snap = await api(
          `/api/channels/${encodeURIComponent(qrModal.value.channel)}/login/status/${encodeURIComponent(qrModal.value.sessionId)}`
        );
        applyQrSnapshot(snap);
        if (snap.state === 'success') {
          await onQrSuccess();
        } else if (['expired', 'risk_blocked', 'error', 'cancelled'].includes(snap.state)) {
          stopQrPolling();
        }
      } catch (e) {
        stopQrPolling();
        qrModal.value.state = 'error';
        qrModal.value.message = e.message;
      }
    }

    async function checkChannelStatus(channelCode) {
      channelBusy.value = channelCode;
      try {
        const res = await api(`/api/channels/${encodeURIComponent(channelCode)}/status`, { method: 'POST' });
        await refreshMeAndChannels();
        showToast(res.online ? `在线：${res.nickname || res.account_id}` : (res.message || '账号未在线'));
      } catch (e) {
        showToast(e.message);
      } finally {
        channelBusy.value = '';
      }
    }

    // 拼多多网页版：远程截图交互登录、状态检测与解绑
    function stopPddLoginPolling() {
      if (pddLoginPollTimer) {
        clearInterval(pddLoginPollTimer);
        pddLoginPollTimer = null;
      }
    }

    function applyPddLoginSnapshot(snap) {
      if (!snap || typeof snap !== 'object') return;
      pddLoginModal.value.state = snap.state || 'active';
      pddLoginModal.value.message = snap.message || '';
      pddLoginModal.value.hasLoginCookie = !!snap.has_login_cookie;
      pddLoginModal.value.expiresIn = snap.expires_in_sec || 0;
      if (snap.has_screenshot && snap.screenshot_seq && snap.screenshot_seq !== pddLoginModal.value.screenshotSeq) {
        pddLoginModal.value.hasScreenshot = true;
        pddLoginModal.value.screenshotSeq = snap.screenshot_seq;
        pddLoginModal.value.screenshotUrl =
          `/api/pdd-buyer/login/${encodeURIComponent(snap.session_id)}/screenshot?seq=${snap.screenshot_seq}&t=${Date.now()}`;
      }
    }

    async function closePddLoginModal(cancelRemote = false) {
      stopPddLoginPolling();
      const sid = pddLoginModal.value.sessionId;
      pddLoginModal.value.visible = false;
      pddLoginModal.value.sessionId = '';
      if (cancelRemote && sid) {
        try {
          await api('/api/pdd-buyer/login/cancel', {
            method: 'POST',
            body: JSON.stringify({ session_id: sid }),
          });
        } catch (_) {}
      }
    }

    async function pollPddLoginStatus() {
      const sid = pddLoginModal.value.sessionId;
      if (!pddLoginModal.value.visible || !sid) return;
      try {
        const snap = await api(`/api/pdd-buyer/login/${encodeURIComponent(sid)}/status`);
        applyPddLoginSnapshot(snap);
        if (['expired', 'error', 'cancelled', 'success'].includes(snap.state)) {
          stopPddLoginPolling();
        }
      } catch (e) {
        stopPddLoginPolling();
        pddLoginModal.value.state = 'error';
        pddLoginModal.value.message = e.message;
      }
    }

    async function startPddInteractiveLogin() {
      stopPddLoginPolling();
      pddLoginModal.value = {
        visible: true,
        sessionId: '',
        state: 'starting',
        message: '正在启动独立浏览器并打开拼多多登录页...',
        hasScreenshot: false,
        screenshotSeq: 0,
        screenshotUrl: '',
        hasLoginCookie: false,
        expiresIn: 0,
        busy: false,
        finishing: false,
        inputText: '',
        clickMarker: null,
      };
      try {
        const snap = await api('/api/pdd-buyer/login/start', { method: 'POST' });
        pddLoginModal.value.sessionId = snap.session_id;
        applyPddLoginSnapshot(snap);
        pddLoginPollTimer = setInterval(() => pollPddLoginStatus(), 1200);
      } catch (e) {
        pddLoginModal.value.state = 'error';
        pddLoginModal.value.message = e.message;
      }
    }

    async function onPddScreenClick(ev) {
      const m = pddLoginModal.value;
      if (!m.visible || !m.sessionId || m.busy || m.finishing || m.state !== 'active') return;
      const img = ev && ev.currentTarget;
      const rect = img ? img.getBoundingClientRect() : null;
      if (!rect || rect.width <= 0 || rect.height <= 0) return;
      const rx = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
      const ry = Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height));
      m.clickMarker = {
        key: `${Date.now()}_${Math.random()}`,
        leftPct: (rx * 100).toFixed(2),
        topPct: (ry * 100).toFixed(2),
      };
      m.busy = true;
      try {
        const res = await api(`/api/pdd-buyer/login/${encodeURIComponent(m.sessionId)}/click`, {
          method: 'POST',
          body: JSON.stringify({ rx, ry }),
        });
        if (res && res.snapshot) applyPddLoginSnapshot(res.snapshot);
        if (res && !res.ok && res.message) showToast(res.message);
      } catch (e) {
        showToast(e.message);
      } finally {
        m.busy = false;
      }
    }

    async function sendPddLoginInput() {
      const m = pddLoginModal.value;
      if (!m.visible || !m.sessionId || m.busy || m.finishing || m.state !== 'active') return;
      const text = String(m.inputText || '');
      if (!text) return;
      m.busy = true;
      try {
        const res = await api(`/api/pdd-buyer/login/${encodeURIComponent(m.sessionId)}/input`, {
          method: 'POST',
          body: JSON.stringify({ text, clear_first: false }),
        });
        if (res && res.snapshot) applyPddLoginSnapshot(res.snapshot);
        if (res && res.ok) m.inputText = '';
        else if (res && res.message) showToast(res.message);
      } catch (e) {
        showToast(e.message);
      } finally {
        m.busy = false;
      }
    }

    async function refreshPddLoginScreenshot() {
      const m = pddLoginModal.value;
      if (!m.visible || !m.sessionId || m.busy || m.finishing || m.state !== 'active') return;
      m.busy = true;
      try {
        const res = await api(`/api/pdd-buyer/login/${encodeURIComponent(m.sessionId)}/refresh`, { method: 'POST' });
        if (res && res.snapshot) applyPddLoginSnapshot(res.snapshot);
      } catch (e) {
        showToast(e.message);
      } finally {
        m.busy = false;
      }
    }

    async function finishPddInteractiveLogin() {
      const m = pddLoginModal.value;
      if (!m.visible || !m.sessionId || m.finishing) return;
      m.finishing = true;
      try {
        const res = await api(`/api/pdd-buyer/login/${encodeURIComponent(m.sessionId)}/finish`, { method: 'POST' });
        if (res && res.snapshot) applyPddLoginSnapshot(res.snapshot);
        if (res && res.account) pddBuyer.value = res.account;
        if (res && res.ok) {
          stopPddLoginPolling();
          showToast('拼多多网页版绑定成功');
          setTimeout(() => { pddLoginModal.value.visible = false; }, 600);
        } else {
          showToast((res && res.message) || '尚未检测到登录完成，请继续在画面中完成验证');
        }
      } catch (e) {
        showToast(e.message);
      } finally {
        m.finishing = false;
      }
    }

    async function checkPddStatus() {
      if (pddStatusBusy.value) return;
      pddStatusBusy.value = true;
      try {
        const res = await api('/api/pdd-buyer/status/check', { method: 'POST' });
        pddBuyer.value = res;
        showToast(res.online ? `拼多多在线：${res.nickname || res.account_id}` : (res.message || '拼多多未在线'));
      } catch (e) {
        showToast(e.message);
      } finally {
        pddStatusBusy.value = false;
      }
    }

    function confirmLogoutPdd() {
      openConfirmModal({
        title: '解除拼多多绑定',
        message: '确定清理本地保存的拼多多网页版登录态吗？解绑后可随时重新扫码登录。',
        confirmText: '确认解绑',
        confirmClass: 'btn-danger-soft',
        onConfirm: async () => {
          pddStatusBusy.value = true;
          try {
            pddBuyer.value = await api('/api/pdd-buyer/logout', { method: 'POST' });
            showToast('已解除拼多多账号绑定');
          } catch (e) {
            showToast(e.message);
          } finally {
            pddStatusBusy.value = false;
          }
        },
      });
    }

    function fulfillStateLabel(st) {
      const map = {
        waiting_pdd_ship: '待出单号',
        shipping_xianyu: '自动发货中',
        shipped: '已自动发货',
        paused_error: '需处理',
        ignored: '已忽略',
      };
      return map[st] || st || '-';
    }

    function fulfillStateClass(st) {
      if (st === 'shipped') return 'pill-green';
      if (st === 'shipping_xianyu') return 'pill-blue';
      if (st === 'paused_error') return 'pill-red';
      if (st === 'ignored') return 'pill-gray';
      return 'pill-amber';
    }

    async function loadItemFulfillments(itemId) {
      if (!itemId) return;
      try {
        const res = await api(`/api/pdd-buyer/fulfillments?external_item_id=${encodeURIComponent(itemId)}`);
        if (chatDrawer.value.item && chatDrawer.value.item.item_id === itemId) {
          pddFulfillments.value = res.fulfillments || [];
        }
        if (res.summary) pddFulfillSummary.value = res.summary;
      } catch (_) {}
    }

    async function bindPddFulfillment() {
      const conv = activeChatConv.value;
      const item = chatDrawer.value.item;
      const chCode = chatDrawer.value.channel || activeChannelCode.value || 'xianyu';
      const oid = conv && conv.trade_info && conv.trade_info.order_id ? String(conv.trade_info.order_id) : '';
      if (!conv || !item || !oid) return;
      const sn = String(pddFulfillInputByOrderId.value[oid] || '').trim();
      if (!sn) {
        showToast('请先填写拼多多订单号');
        return;
      }
      pddFulfillBusyOrderId.value = oid;
      try {
        await api('/api/pdd-buyer/fulfillments/bind', {
          method: 'POST',
          body: JSON.stringify({
            channel: chCode,
            external_item_id: item.item_id,
            cid: conv.cid,
            pdd_order_sn: sn,
          }),
        });
        pddFulfillInputByOrderId.value = { ...pddFulfillInputByOrderId.value, [oid]: '' };
        showToast('已绑定拼多多单号，后台将自动查物流并闲鱼发货');
        await Promise.all([
          loadItemFulfillments(item.item_id),
          loadChannelSelling(chCode, { silent: true }).catch(() => {}),
          refreshMeAndChannels().catch(() => {}),
        ]);
      } catch (e) {
        showToast(e.message);
      } finally {
        pddFulfillBusyOrderId.value = '';
      }
    }

    async function _executeIgnoreFulfillment({ channel, external_item_id, cid = '', xianyu_order_id = '' }) {
      const chCode = channel || activeChannelCode.value || 'xianyu';
      const extId = String(external_item_id || '').trim();
      if (!extId) return;
      const busyKey = String(xianyu_order_id || extId);
      pddFulfillBusyOrderId.value = busyKey;
      try {
        await api('/api/pdd-buyer/fulfillments/ignore', {
          method: 'POST',
          body: JSON.stringify({
            channel: chCode,
            external_item_id: extId,
            cid: String(cid || ''),
            xianyu_order_id: String(xianyu_order_id || ''),
          }),
        });
        showToast('已设为无需拼多多代拍，不再提示绑单（可在买家对话中随时恢复）');
        const tasks = [
          loadChannelSelling(chCode, { silent: true }).catch(() => {}),
          refreshMeAndChannels().catch(() => {}),
        ];
        if (chatDrawer.value.item && chatDrawer.value.item.item_id === extId) {
          tasks.push(loadItemFulfillments(extId));
        }
        await Promise.all(tasks);
      } catch (e) {
        showToast(e.message);
      } finally {
        pddFulfillBusyOrderId.value = '';
      }
    }

    function ignorePendingPdd(item) {
      if (!item || !item.item_id) return;
      const payload = {
        channel: item.channel || activeChannelCode.value || 'xianyu',
        external_item_id: item.item_id,
        cid: item.pending_pdd_cid || '',
        xianyu_order_id: item.pending_pdd_order_id || '',
      };
      if (item.pdd_order_sn) {
        openConfirmModal({
          title: '忽略该笔代拍履约提醒',
          message: `该订单已关联拼多多单号 ${item.pdd_order_sn}，确认改为手动处理并在待代拍提醒中隐藏吗？（之后仍可在买家对话中恢复）`,
          confirmText: '确认忽略',
          confirmClass: 'btn-dark',
          onConfirm: () => _executeIgnoreFulfillment(payload),
        });
        return;
      }
      _executeIgnoreFulfillment(payload);
    }

    function ignoreCurrentChatFulfillment() {
      const conv = activeChatConv.value;
      const item = chatDrawer.value.item;
      if (!item || !item.item_id || !conv) return;
      const ti = conv.trade_info || {};
      _executeIgnoreFulfillment({
        channel: chatDrawer.value.channel || activeChannelCode.value || 'xianyu',
        external_item_id: item.item_id,
        cid: conv.cid || '',
        xianyu_order_id: ti.order_id ? String(ti.order_id) : '',
      });
    }

    async function _triggerFulfillmentAction(f, actionPath) {
      if (!f || !f.fulfillment_id) return;
      const oid = String(f.xianyu_order_id || '');
      const chCode = chatDrawer.value.channel || activeChannelCode.value || 'xianyu';
      pddFulfillBusyOrderId.value = oid;
      try {
        const res = await api(`/api/pdd-buyer/fulfillments/${encodeURIComponent(f.fulfillment_id)}/${actionPath}`, {
          method: 'POST',
        });
        if (res && res.state === 'shipped') {
          showToast(`已自动发货：${res.xianyu_cp_name || res.pdd_courier_name || ''} ${res.pdd_tracking_number || ''}`);
          await Promise.all([
            refreshItemChat({ silent: true }),
            loadChannelSelling(chCode, { silent: true }).catch(() => {}),
            refreshMeAndChannels().catch(() => {}),
          ]);
        } else if (res && res.last_message) {
          showToast(res.last_message);
        }
        if (chatDrawer.value.item && chatDrawer.value.item.item_id) {
          await loadItemFulfillments(chatDrawer.value.item.item_id);
        }
      } catch (e) {
        showToast(e.message);
      } finally {
        pddFulfillBusyOrderId.value = '';
      }
    }

    function syncFulfillmentNow(f) {
      return _triggerFulfillmentAction(f, 'sync');
    }

    function retryFulfillment(f) {
      return _triggerFulfillmentAction(f, 'retry');
    }

    async function unbindFulfillment(f) {
      if (!f || !f.fulfillment_id) return;
      const oid = String(f.xianyu_order_id || (chatDrawer.value.item && chatDrawer.value.item.item_id) || '');
      const chCode = chatDrawer.value.channel || activeChannelCode.value || 'xianyu';
      const wasIgnored = f.state === 'ignored';
      pddFulfillBusyOrderId.value = oid;
      try {
        await api(`/api/pdd-buyer/fulfillments/${encodeURIComponent(f.fulfillment_id)}`, { method: 'DELETE' });
        showToast(wasIgnored ? '已恢复拼多多代拍绑单提醒' : '已解除拼多多单号绑定');
        const tasks = [
          loadChannelSelling(chCode, { silent: true }).catch(() => {}),
          refreshMeAndChannels().catch(() => {}),
        ];
        if (chatDrawer.value.item && chatDrawer.value.item.item_id) {
          tasks.push(loadItemFulfillments(chatDrawer.value.item.item_id));
        }
        await Promise.all(tasks);
      } catch (e) {
        showToast(e.message);
      } finally {
        pddFulfillBusyOrderId.value = '';
      }
    }

    async function syncActiveChannel(codeArg) {
      const code = typeof codeArg === 'string' && codeArg ? codeArg : activeChannelCode.value;
      try {
        const res = await api(`/api/channels/${encodeURIComponent(code)}/sync`, { method: 'POST' });
        trackSubmittedJob(res.job);
        showToast('已开始后台刷新在售列表');
      } catch (e) {
        showToast(e.message);
      }
    }

    async function openLinkModal(sellingItem) {
      if (localItems.value.length === 0) await loadItems({ reset: true });
      linkModal.value = { visible: true, sellingItem };
    }

    async function submitLink(listingId) {
      const ext = linkModal.value.sellingItem;
      if (!ext) return;
      try {
        const res = await api(
          `/api/channels/${encodeURIComponent(activeChannelCode.value)}/selling/${encodeURIComponent(ext.item_id)}/link`,
          {
            method: 'POST',
            body: JSON.stringify({ listing_id: listingId || '' }),
          }
        );
        sellingData.value = res;
        linkModal.value.visible = false;
        showToast(listingId ? '关联成功' : '已取消关联');
        await refreshMeAndChannels();
      } catch (e) {
        showToast(e.message);
      }
    }

    async function publishToChannel(it) {
      if (!activeChannel.value.bound) {
        showToast(`请先扫码绑定${activeChannel.value.name}账号`);
        startQrLogin(activeChannelCode.value);
        return;
      }
      try {
        const res = await api(`/api/channels/${encodeURIComponent(activeChannelCode.value)}/publish`, {
          method: 'POST',
          body: JSON.stringify({ listing_id: it.listing_id }),
        });
        trackSubmittedJob(res.job);
        showToast('已加入后台上架队列');
      } catch (e) {
        showToast(e.message);
        if (e.status === 409 && !activeChannel.value.online) {
          startQrLogin(activeChannelCode.value);
        }
      }
    }

    async function clearEditingFailure() {
      if (!editing.value?.listing_id) return;
      try {
        const res = await api(`/api/items/${encodeURIComponent(editing.value.listing_id)}/failure/clear`, {
          method: 'POST',
        });
        editing.value = res;
        await loadItems({ silent: true });
        showToast('已清除该商品的失败记录');
      } catch (e) {
        showToast(e.message);
      }
    }

    function confirmDownshelf(itemId, title = '') {
      if (!itemId) return;
      const label = title ? `「${String(title).slice(0, 18)}」` : `商品 ${itemId}`;
      openConfirmModal({
        title: `下架${activeChannel.value.name}商品`,
        message: `确定要在${activeChannel.value.name}后台下架 ${label} 吗？`,
        confirmText: '确认下架',
        confirmClass: 'btn-danger-soft',
        onConfirm: async () => {
          try {
            const res = await api(`/api/channels/${encodeURIComponent(activeChannelCode.value)}/downshelf`, {
              method: 'POST',
              body: JSON.stringify({ external_item_id: itemId }),
            });
            trackSubmittedJob(res.job);
            showToast('已提交后台下架');
          } catch (e) {
            showToast(e.message);
            if (e.status === 409 && !activeChannel.value.online) {
              startQrLogin(activeChannelCode.value);
            }
          }
        },
      });
    }

    function confirmDownshelfOffPromo() {
      const items = upstreamAlertOnlineItems.value;
      if (items.length === 0) return;
      const offCnt = items.filter((x) => x.off_promotion_alert).length;
      const invCnt = items.filter((x) => x.price_inverted_alert && !x.off_promotion_alert).length;
      const detailParts = [];
      if (offCnt > 0) detailParts.push(`${offCnt} 件上游失效`);
      if (invCnt > 0) detailParts.push(`${invCnt} 件涨价倒挂`);
      openConfirmModal({
        title: '一键下架异常商品',
        message: `确认将 ${items.length} 件异常在售商品（${detailParts.join('、') || '上游异常'}）提交后台批量下架吗？`,
        confirmText: '确认批量下架',
        confirmClass: 'btn-danger-soft',
        onConfirm: async () => {
          try {
            const res = await api(`/api/channels/${encodeURIComponent(activeChannelCode.value)}/reconcile/apply`, {
              method: 'POST',
              body: JSON.stringify({
                publish_listing_ids: [],
                downshelf_item_ids: items.map((x) => x.item_id),
              }),
            });
            trackSubmittedJob(res.job);
            showToast(`已提交后台下架 ${items.length} 件异常商品`);
          } catch (e) {
            showToast(e.message);
          }
        },
      });
    }

    async function scanUpstreamNow() {
      if (reconcilePreviewLoading.value) return;
      const code = activeChannelCode.value || 'xianyu';
      reconcilePreviewLoading.value = true;
      try {
        const preview = await api(`/api/channels/${encodeURIComponent(code)}/reconcile/preview`, {
          method: 'POST',
          body: JSON.stringify({ refresh: false, scan_upstream: true }),
        });
        if (preview.selling) sellingData.value = preview.selling;
        await Promise.all([
          loadItems({ reset: true, silent: true }).catch(() => {}),
          refreshMeAndChannels().catch(() => {}),
        ]);
        const s = preview.scan_summary || {};
        const offN = Number(s.off_promotion_count || 0);
        const invN = Number(s.price_inverted_count || 0);
        const failN = Number(s.failed_count || 0);
        if (offN + invN > 0) {
          showToast(`扫描完成：发现 ${offN} 件失效、${invN} 件涨价倒挂，已置顶列出具体商品！`);
        } else if (failN > 0) {
          showToast(`已扫描 ${s.scanned_count || 0} 件（${failN} 个商品拉取超时未覆盖）`);
        } else {
          showToast(`已扫描 ${s.scanned_count || 0} 件上游商品，价格均正常`);
        }
      } catch (e) {
        showToast(e.message);
      } finally {
        reconcilePreviewLoading.value = false;
      }
    }

    async function openReconcilePreview(refresh = false, scanUpstream = false) {
      if (!activeChannel.value.bound) {
        showToast(`请先扫码绑定${activeChannel.value.name}账号`);
        startQrLogin(activeChannelCode.value);
        return;
      }
      if (reconcilePreviewLoading.value) return;
      reconcilePreviewLoading.value = true;
      try {
        const preview = await api(`/api/channels/${encodeURIComponent(activeChannelCode.value)}/reconcile/preview`, {
          method: 'POST',
          body: JSON.stringify({ refresh: !!refresh, scan_upstream: !!scanUpstream }),
        });
        if (preview.selling) sellingData.value = preview.selling;
        if (scanUpstream) {
          await loadItems({ reset: true, silent: true }).catch(() => {});
        }
        if (refresh || scanUpstream) await refreshMeAndChannels();
        reconcileModal.value = {
          visible: true,
          submitting: false,
          showExternal: false,
          preview,
          publishIds: (preview.to_publish || []).map((x) => x.listing_id),
          // 默认勾选全部工作台建议下架的（已删选品/上游失效/涨价倒挂），外部未关联商品默认不勾选防误杀
          downshelfIds: (preview.to_downshelf || []).filter((x) => !!x.recommended).map((x) => x.item_id),
        };
      } catch (e) {
        showToast(e.message);
        await refreshMeAndChannels().catch(() => {});
        if (e.status === 409 && !activeChannel.value.online) {
          startQrLogin(activeChannelCode.value);
        }
      } finally {
        reconcilePreviewLoading.value = false;
      }
    }

    async function applyReconcile() {
      if (reconcileModal.value.submitting) return;
      reconcileModal.value.submitting = true;
      try {
        const res = await api(`/api/channels/${encodeURIComponent(activeChannelCode.value)}/reconcile/apply`, {
          method: 'POST',
          body: JSON.stringify({
            publish_listing_ids: reconcileModal.value.publishIds,
            downshelf_item_ids: reconcileModal.value.downshelfIds,
          }),
        });
        reconcileModal.value.visible = false;
        trackSubmittedJob(res.job);
        showToast('已提交后台同步，可继续操作其他页面');
      } catch (e) {
        showToast(e.message);
      } finally {
        reconcileModal.value.submitting = false;
      }
    }

    function handlePageUnload() {
      if (qrModal.value.visible && qrModal.value.sessionId) {
        navigator.sendBeacon?.(
          `/api/channels/${encodeURIComponent(qrModal.value.channel)}/login/cancel`,
          new Blob([JSON.stringify({ session_id: qrModal.value.sessionId })], { type: 'application/json' })
        );
      }
      if (pddLoginModal.value.visible && pddLoginModal.value.sessionId) {
        navigator.sendBeacon?.(
          '/api/pdd-buyer/login/cancel',
          new Blob([JSON.stringify({ session_id: pddLoginModal.value.sessionId })], { type: 'application/json' })
        );
      }
    }

    function handleVisibilityChange() {
      if (document.hidden) {
        stopChatPoll();
        stopSellingImPoll();
        return;
      }
      if (chatDrawer.value.visible) refreshItemChat({ silent: true }).catch(() => {});
      if (mainTab.value === 'items' && itemsSubTab.value === 'selling') {
        loadChannelSelling(activeChannelCode.value, { silent: true }).catch(() => {});
      }
    }

    function handlePopState() {
      history.pushState({ page: 'workbench' }, '', location.href);
      if (zoomImageUrl.value) { zoomImageUrl.value = ''; return; }
      if (itemActionSheet.value.visible) { closeItemActionSheet(); return; }
      if (chatDrawer.value.visible) { closeItemChat(); return; }
      if (itemHistoryModal.value.visible) { closeListingHistory(); return; }
      if (confirmModal.value.visible) { closeConfirmModal(); return; }
      if (jobDetailModal.value.visible) { jobDetailModal.value.visible = false; return; }
      if (reconcileModal.value.visible) { reconcileModal.value.visible = false; return; }
      if (linkModal.value.visible) { linkModal.value.visible = false; return; }
      if (pddLoginModal.value.visible) { closePddLoginModal(true); return; }
      if (qrModal.value.visible) { closeQrModal(true); return; }
      if (editing.value) { closeEditor(); }
    }

    onMounted(() => {
      bootstrapSession();
      window.addEventListener('beforeunload', handlePageUnload);
      window.addEventListener('popstate', handlePopState);
      document.addEventListener('visibilitychange', handleVisibilityChange);
      history.pushState({ page: 'workbench' }, '', location.href);
    });

    onBeforeUnmount(() => {
      stopQrPolling();
      stopPddLoginPolling();
      stopEditCopyPoll();
      stopItemsCopyPoll();
      stopJobsPoll();
      stopChatPoll();
      stopSellingImPoll();
      window.removeEventListener('beforeunload', handlePageUnload);
      window.removeEventListener('popstate', handlePopState);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    });

    return {
      toast,
      triggerToastAction,
      user,
      itemCounts,
      loginForm,
      loginError,
      loginLoading,
      bindPhoneInput,
      mainTab,
      pickSource,
      itemsSubTab,
      candidates,
      candidatesHasMore,
      candidatesLoading,
      evalTotal,
      evalSourceType,
      evalSortBy,
      includeAllWinners,
      expandedReasons,
      favNeedsBinding,
      localItems,
      filteredLocalItems,
      itemFilter,
      setItemFilter,
      itemsHasMore,
      itemsLoading,
      itemsLoadingMore,
      channels,
      activeChannelCode,
      activeChannel,
      autoReplyEnabled,
      autoReplyBusy,
      autoRepublishEnabled,
      autoRepublishBusy,
      retryRepublishBusyId,
      blockedRepublishSoldItems,
      needsPddOrderItems,
      pendingFulfillmentAttentionItems,
      itemAutoReplyBusyMap,
      itemActionSheet,
      itemHistoryModal,
      hasMsgSellingItems,
      visibleOnlineItems,
      upstreamAlertLocalItems,
      toggleAutoReply,
      toggleAutoRepublish,
      retrySoldAutoRepublish,
      toggleListingAutoRepublish,
      toggleItemAutoReply,
      openItemActionSheet,
      closeItemActionSheet,
      openListingHistory,
      closeListingHistory,
      openHistoryBuyerChat,
      openPendingPddChat,
      goHandlePendingPdd,
      switchChatDrawerTab,
      loadItemAutoReplyLogs,
      itemAutoReplySkipHint,
      lastLogBrief,
      autoReplyOutcomeLabel,
      autoReplyOutcomeClass,
      tradeStatusLabel,
      tradeStatusClass,
      channelBusy,
      isChannelSyncing,
      reconcilePreviewLoading,
      sellingFilter,
      sellingData,
      offPromoOnlineItems,
      priceInvertedOnlineItems,
      upstreamAlertOnlineItems,
      onlineItemFor,
      isListingPublishing,
      isItemDownshelving,
      bannerJob,
      isJobActive,
      jobBannerClass,
      jobStatusLabel,
      jobSummaryText,
      jobDetailModal,
      openJobDetail,
      dismissJobBanner,
      cancelChannelJob,
      confirmModal,
      closeConfirmModal,
      runConfirmPrimary,
      runConfirmAlt,
      mainProductUrl,
      editing,
      copyTemplates,
      attractTemplates,
      ruleTemplates,
      defaultTemplateId,
      defaultTemplateIds,
      resolveTemplateIds,
      templateContentFor,
      templateOrderIndex,
      selectedTemplates,
      selectedTemplateObj,
      toggleEditorTemplate,
      clearEditorTemplates,
      editorFormattedPreview,
      uploading,
      aiGenerating,
      savingEditor,
      zoomImageUrl,
      unusedPoolImages,
      qrModal,
      pddBuyer,
      pddStatusBusy,
      pddFulfillSummary,
      pddFulfillments,
      pddFulfillInputByOrderId,
      pddFulfillBusyOrderId,
      showManualPddBindInChat,
      activeChatFulfillment,
      isNonPddLinkedItem,
      fulfillStateLabel,
      fulfillStateClass,
      bindPddFulfillment,
      ignorePendingPdd,
      ignoreCurrentChatFulfillment,
      syncFulfillmentNow,
      retryFulfillment,
      unbindFulfillment,
      pddLoginModal,
      startPddInteractiveLogin,
      closePddLoginModal,
      onPddScreenClick,
      sendPddLoginInput,
      refreshPddLoginScreenshot,
      finishPddInteractiveLogin,
      checkPddStatus,
      confirmLogoutPdd,
      linkModal,
      reconcileModal,
      recommendedDownshelfList,
      externalDownshelfList,
      platformLabel,
      formatTime,
      copyText,
      doLogin,
      doLogout,
      updateShopBinding,
      switchPickSource,
      setEvalSourceType,
      toggleEvalSortBy,
      toggleAllWinners,
      toggleReason,
      loadCandidates,
      dismissCandidate,
      pickCandidate,
      loadItems,
      openItemsTab,
      switchItemsSubTab,
      selectChannel,
      openMeTab,
      openEditor,
      closeEditor,
      markTitleDirty,
      markDescDirty,
      removeEditorImage,
      setCoverImage,
      addPoolImage,
      onPickUploadFiles,
      generateEditorCopy,
      promoteDraftToReady,
      saveEditor,
      restoreDismissedItem,
      requestDismissItem,
      copyItemCopy,
      startQrLogin,
      closeQrModal,
      checkChannelStatus,
      syncActiveChannel,
      openLinkModal,
      submitLink,
      publishToChannel,
      clearEditingFailure,
      confirmDownshelf,
      confirmDownshelfOffPromo,
      scanUpstreamNow,
      openReconcilePreview,
      applyReconcile,
      chatMessagesRef,
      chatImageInputRef,
      imReconnecting,
      markingReadCid,
      chatDrawer,
      activeChatConv,
      currentChatDraft,
      activeConvSendingCount,
      activeChatMessages,
      imStateLabel,
      imStateColor,
      unreadSummaryLabel,
      openItemChat,
      refreshItemChat,
      selectChatBuyer,
      markConvHumanRead,
      closeItemChat,
      restoreFailedDraft,
      sendChatReply,
      triggerPickChatImage,
      onPickChatImage,
      onChatPaste,
      reconnectChannelIm,
    };
  },
}).mount('#app');
