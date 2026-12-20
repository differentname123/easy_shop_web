// 拼多多多人团互助独立前端控制器 (零阻塞后台上传 + 本地缓存含失败记录 + 一键直达拼团页 + 返回自动展开状态反馈)
(function (global) {
  'use strict';
  const { createApp, ref, computed, onMounted, onUnmounted, watch } = global.Vue;
  const shop = global.EasyShop || {};

  const MY_GROUPS_STORAGE_KEY = 'pdd_gh_my_groups_v1';
  const CREDIT_WARN_ACK_KEY = 'pdd_gh_credit_ack_v1';
  const JOINED_GROUPS_KEY = 'pdd_gh_joined_gids_v1';
  const CLICKED_GROUPS_KEY = 'pdd_gh_clicked_gids_v1';
  const REMOVED_GROUPS_KEY = 'pdd_gh_removed_gids_v1';
  const ONBOARDING_ACK_KEY = 'pdd_gh_onboarding_v1';
  const ONBOARDING_ACK_VERSION = '20261209-v4';
  const ONBOARDING_TOTAL_STEPS = 1;
  const FIRST_CARD_MAX_BONUS = 4;
  const RETURN_GROUP_SESSION_KEY = 'pdd_gh_return_group_v1';
  const ACKED_CLAIMS_STORAGE_KEY = 'pdd_gh_ack_claims_v1';
  const DISMISSED_CLAIMS_STORAGE_KEY = 'pdd_gh_dismissed_claims_v1';
  const ECO_SHARE_STATE_KEY = 'pdd_gh_eco_share_v1';
  const OFFICIAL_SUPPORT_WECHAT = 'easyeverything98';
  const ECO_SHARE_MIN_GAP_SEC = 3600;
  const RETURN_GROUP_LOCAL_TTL_MS = 2 * 60 * 60 * 1000;
  const RETURN_POPUP_MIN_AWAY_MS = 8000;
  const DEAL_FALLBACK_IMG =
    'data:image/svg+xml;charset=UTF-8,' +
    encodeURIComponent(
      '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120" viewBox="0 0 120 120">' +
        '<rect width="120" height="120" rx="10" fill="#f2f3f5"/>' +
        '<text x="60" y="64" text-anchor="middle" font-size="13" fill="#8f959e" font-family="sans-serif">好价商品</text>' +
      '</svg>'
    );
  const RETURN_GROUP_TTL_MS = 10 * 60 * 1000;
  const APP_WAKE_FALLBACK_MS = 800;
  const DEFAULT_PAGE_TITLE = '多人团 · 帮拼攒次数';
  const MAX_LOCAL_MY_GROUPS = 30;

  const formatMoneySafe = shop.formatMoney || (v => {
    const n = Number(v);
    return (Number.isFinite(n) ? n : 0).toFixed(2);
  });
  const goodsKeySafe = shop.goodsKey || (g => String((typeof g === 'string' ? g : g && g.item_code) || '').trim());

  // 独立子控制器 1：二次成功发团（>= 1 小时）生态分享弹窗
  function createEcoShareController({ ref, computed, global, session, copyText, onViewGroup }) {
    const modal = ref({ visible: false, copied: false, publishedGroup: null });
    const isWeChatEnv = computed(() =>
      /MicroMessenger/i.test(String((global.navigator && global.navigator.userAgent) || ''))
    );

    const nowEpochSec = () => Math.floor(Date.now() / 1000);
    const normalizePastSec = (val, nowSec) => {
      const n = Math.floor(Number(val) || 0);
      return n > 0 && n <= nowSec + 300 ? n : 0;
    };

    const getEcoKey = () => {
      const sc = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest').trim() || 'guest';
      return sc === 'guest' ? ECO_SHARE_STATE_KEY : `${ECO_SHARE_STATE_KEY}::${sc}`;
    };

    const readState = () => {
      try {
        const raw = global.localStorage && global.localStorage.getItem(getEcoKey());
        if (!raw) return { firstAt: 0, firstGid: '', shown: false };
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object') {
          return { firstAt: 0, firstGid: '', shown: false };
        }
        return {
          firstAt: Math.max(0, Math.floor(Number(parsed.firstAt) || 0)),
          firstGid: typeof parsed.firstGid === 'string' ? parsed.firstGid.trim() : '',
          shown: Boolean(parsed.shown),
        };
      } catch (_) {
        return { firstAt: 0, firstGid: '', shown: false };
      }
    };

    const writeState = state => {
      try {
        if (global.localStorage) {
          global.localStorage.setItem(
            getEcoKey(),
            JSON.stringify({
              firstAt: Math.max(0, Math.floor(Number(state.firstAt) || 0)),
              firstGid: String(state.firstGid || '').trim(),
              shown: Boolean(state.shown),
            })
          );
        }
      } catch (_) {}
    };

    const seedFromMyGroups = groups => {
      if (!Array.isArray(groups) || groups.length === 0) return;
      const state = readState();
      if (state.firstAt > 0 || state.shown) return;
      const nowSec = nowEpochSec();
      let earliestAt = 0;
      let earliestGid = '';
      groups.forEach(it => {
        if (!it || !it.group_order_id || it.parse_status !== 'parsed' || it.group_status === 'pending_confirm') {
          return;
        }
        const createdSec = normalizePastSec(it.created_at, nowSec);
        if (createdSec > 0 && (!earliestAt || createdSec < earliestAt)) {
          earliestAt = createdSec;
          earliestGid = String(it.group_order_id).trim();
        }
      });
      if (earliestAt > 0) {
        writeState({ firstAt: earliestAt, firstGid: earliestGid, shown: false });
      }
    };

    const buildShareText = () => {
      const origin = String((global.location && global.location.origin) || '').replace(/\/+$/, '');
      const qs = new URLSearchParams();
      const myInv = String(session.myInviteCode() || '').trim();
      if (/^[A-Za-z0-9_-]{3,32}$/.test(myInv)) qs.set('invite_code', myInv);
      const query = qs.toString();
      const shareUrl = `${origin}/group_help${query ? `?${query}` : ''}`;
      return `多人团凑人：帮人拼攒次数，自己开团必有人帮拼成（公众号「好价商品」）👉 ${shareUrl}`;
    };

    const open = (publishedGroup = null) => {
      modal.value = {
        visible: true,
        copied: false,
        publishedGroup: publishedGroup ? { ...publishedGroup } : null,
      };
    };

    const close = () => {
      modal.value = { visible: false, copied: false, publishedGroup: null };
    };

    const viewPublishedGroup = () => {
      const target = modal.value.publishedGroup;
      close();
      if (target && typeof onViewGroup === 'function') {
        onViewGroup(target);
      }
    };

    const copyInvite = () => {
      const text = buildShareText();
      if (!text) return null;
      const res = copyText(text, '🙏 太感谢你啦！分享文案已复制，直接发给朋友或微信群就行');
      if (res && typeof res.then === 'function') {
        return res.then(ok => {
          if (ok !== false) modal.value.copied = true;
          return ok;
        });
      }
      if (res !== false) modal.value.copied = true;
      return res;
    };

    const checkOnPublish = (groupData, allowOpenModal = true) => {
      if (
        !groupData ||
        !groupData.group_order_id ||
        groupData.parse_status !== 'parsed' ||
        groupData.group_status !== 'active'
      ) {
        return false;
      }
      const gid = String(groupData.group_order_id).trim();
      if (!gid) return false;
      const state = readState();
      if (state.shown) return false;

      const nowSec = nowEpochSec();
      const firstAt = normalizePastSec(state.firstAt, nowSec);
      if (!firstAt) {
        const createdSec = normalizePastSec(groupData.created_at, nowSec) || nowSec;
        writeState({ firstAt: createdSec, firstGid: gid, shown: false });
        return false;
      }
      if (gid !== state.firstGid && nowSec - firstAt >= ECO_SHARE_MIN_GAP_SEC && allowOpenModal) {
        writeState({ firstAt, firstGid: state.firstGid, shown: true });
        open(groupData);
        return true;
      }
      return false;
    };

    return {
      modal,
      isWeChatEnv,
      seedFromMyGroups,
      checkOnPublish,
      open,
      close,
      viewPublishedGroup,
      copyInvite,
      buildShareText,
    };
  }

  createApp({
    setup() {
      const api = shop.createApi();
      const session = shop.createSessionStore();
      const browser = shop.createBrowserTools({ ref, enableDesktopBanner: false });
      const ime = shop.createImeGuard();

      const keyword = ref('');
      const activeKeyword = ref('');
      const filterMode = ref('active'); // 'active' | 'almost' | 'mine'
      const items = ref([]);
      const hasMore = ref(false);
      const loading = ref(false);
      const listError = ref('');
      const centerError = ref('');
      const failedThumbUrls = ref({});
      const submittingFeedback = ref(false);

      const myGroups = ref([]);
      const joinedGroupIds = ref({});
      const clickedGroupIds = ref({});
      const dismissedRejectedClaims = ref({});
      const pendingClaimsByGroup = ref({});
      const mySubmittedClaims = ref([]);
      const mineSubTab = ref('claims'); // 'claims' | 'groups'
      let mineSubTabUserTouched = false;
      const submittingReward = ref(false);
      const selectedGroup = ref(null);
      const copiedGroupId = ref('');
      const manualCopyPendingGid = ref('');
      const showRawToken = ref(false);
      const fullPosterUrl = ref('');
      const toastMsg = browser.toastMessage;
      const fileInputRef = ref(null);
      const searchInputRef = ref(null);

      const createEmptyViewerGuard = () => ({
        logged_in: false,
        uid: '',
        phone: '',
        can_takedown: false,
        strikes: 0,
        help_card_balance: 0,
        help_card_frozen: 0,
        has_used_help_card: false,
        first_card_boost_eligible: true,
        pdd_nick: '',
        can_claim_help_card: true,
        pending_owner_claims_count: 0,
        reason: '',
      });
      const viewerGuard = ref(createEmptyViewerGuard());

      const pendingOwnerClaimsCount = computed(() => {
        let mapTotal = 0;
        const mapObj = pendingClaimsByGroup.value || {};
        Object.keys(mapObj).forEach(gid => {
          const arr = mapObj[gid];
          if (Array.isArray(arr)) mapTotal += arr.length;
        });
        return Math.max(mapTotal, Number(viewerGuard.value.pending_owner_claims_count || 0));
      });

      const rejectedDismissSig = cl => {
        if (!cl || !cl.claim_id || getClaimStatus(cl) !== 'rejected') return '';
        return `rejected:${Number(cl.resubmit_count || 0)}`;
      };

      const isRejectedClaimDismissed = cl => {
        const sig = rejectedDismissSig(cl);
        return Boolean(sig && dismissedRejectedClaims.value[cl.claim_id] === sig);
      };

      const isClaimSettledForView = cl => {
        if (!cl) return false;
        const st = getClaimStatus(cl);
        if (st === 'confirmed' || st === 'closed') return true;
        return st === 'rejected' && isRejectedClaimDismissed(cl);
      };

      const myActionableRejectedClaimsList = computed(() =>
        (Array.isArray(mySubmittedClaims.value) ? mySubmittedClaims.value : []).filter(
          cl =>
            cl &&
            getClaimStatus(cl) === 'rejected' &&
            (cl.can_resubmit || cl.needs_support) &&
            !isRejectedClaimDismissed(cl)
        )
      );

      const hallOwnGroups = computed(() =>
        (Array.isArray(myGroups.value) ? myGroups.value : []).filter(it => {
          if (!it || !isMyOwnGroup(it.group_order_id, it)) return false;
          if (filterMode.value === 'almost') {
            return (
              it.parse_status === 'parsed' &&
              it.group_status === 'active' &&
              Number(it.remaining_seconds || 0) > 0 &&
              Number(it.remain_people || 0) === 1
            );
          }
          if (it.parse_status === 'uploading' || it.parse_status === 'pending') return true;
          if (it.parse_status !== 'parsed') return false;
          if (it.group_status === 'pending_confirm') return Number(it.remaining_seconds || 0) > 0;
          return (
            it.group_status === 'active' &&
            Number(it.remaining_seconds || 0) > 0 &&
            Number(it.remain_people || 0) > 0
          );
        })
      );

      const activeUnboostedOwnGroup = computed(
        () =>
          (Array.isArray(myGroups.value) ? myGroups.value : []).find(
            g =>
              g &&
              isMyOwnGroup(g.group_order_id, g) &&
              g.parse_status === 'parsed' &&
              g.group_status === 'active' &&
              Number(g.remaining_seconds || 0) > 0 &&
              Number(g.remain_people || 0) > 0 &&
              !g.has_custom_reward
          ) || null
      );

      const pendingOwnerClaimsList = computed(() => {
        const list = [];
        const mapObj = pendingClaimsByGroup.value || {};
        Object.keys(mapObj).forEach(gid => {
          const arr = mapObj[gid];
          if (!Array.isArray(arr) || arr.length === 0) return;
          const groupDoc = myGroups.value.find(g => g && g.group_order_id === gid) || null;
          arr.forEach(cl => {
            if (!cl || !cl.claim_id) return;
            list.push({
              ...cl,
              group_order_id: gid,
              goods_name: cl.goods_name || (groupDoc && groupDoc.goods_name) || '拼多多多人团商品',
              group: groupDoc,
            });
          });
        });
        list.sort((a, b) => Number(a.created_at || 0) - Number(b.created_at || 0));
        return list;
      });

      const localPendingCount = computed(
        () =>
          myGroups.value.filter(
            it => it && (it.parse_status === 'uploading' || it.parse_status === 'pending')
          ).length
      );

      const hasJoinedGroup = gid => Boolean(gid && joinedGroupIds.value[gid]);
      const hasClickedGroup = gid =>
        Boolean(gid && (clickedGroupIds.value[gid] || copiedGroupId.value === gid));
      const scopedStorageKey = baseKey => {
        const sc = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest').trim() || 'guest';
        return sc === 'guest' ? baseKey : `${baseKey}::${sc}`;
      };

      const getClaimStatus = cl => String((cl && (cl.status || cl.claim_status)) || '').trim();

      const myClaimForGroup = gid => {
        if (!gid || !Array.isArray(mySubmittedClaims.value)) return null;
        return mySubmittedClaims.value.find(c => c && c.group_order_id === gid) || null;
      };

      const mergeSubmittedClaim = cl => {
        if (!cl || !cl.group_order_id) return;
        const cid = String(cl.claim_id || '').trim();
        const gid = String(cl.group_order_id).trim();
        mySubmittedClaims.value = [
          cl,
          ...mySubmittedClaims.value.filter(
            c => c && (cid ? c.claim_id !== cid : c.group_order_id !== gid) && c.group_order_id !== gid
          ),
        ];
      };

      const hasClaimedGroup = gid => {
        const cl = myClaimForGroup(gid);
        if (!cl) return false;
        const st = getClaimStatus(cl);
        return st === 'pending' || st === 'confirmed';
      };

      const persistKeyMap = (storageKey, mapObj, valSelector) => {
        try {
          const keys = Object.keys(mapObj || {}).slice(-60);
          const compact = {};
          keys.forEach(k => {
            if (mapObj[k]) compact[k] = valSelector ? valSelector(mapObj[k]) : 1;
          });
          global.localStorage.setItem(scopedStorageKey(storageKey), JSON.stringify(compact));
        } catch (_) {}
      };

      const loadKeyMap = storageKey => {
        try {
          const raw = global.localStorage.getItem(scopedStorageKey(storageKey));
          if (!raw) return {};
          const parsed = JSON.parse(raw);
          return parsed && typeof parsed === 'object' ? parsed : {};
        } catch (_) {
          return {};
        }
      };

      const persistJoinedGroups = mapObj => persistKeyMap(JOINED_GROUPS_KEY, mapObj);
      const loadJoinedGroupsFromStorage = () => loadKeyMap(JOINED_GROUPS_KEY);
      const persistClickedGroups = mapObj =>
        persistKeyMap(CLICKED_GROUPS_KEY, mapObj, v => Number(v) || 1);
      const loadClickedGroupsFromStorage = () => loadKeyMap(CLICKED_GROUPS_KEY);
      const persistDismissedClaims = mapObj =>
        persistKeyMap(DISMISSED_CLAIMS_STORAGE_KEY, mapObj, v => String(v));
      const loadDismissedClaimsFromStorage = () => loadKeyMap(DISMISSED_CLAIMS_STORAGE_KEY);
      const persistRemovedGroups = setObj => {
        const obj = {};
        Array.from(setObj).slice(-80).forEach(gid => {
          if (gid) obj[gid] = 1;
        });
        persistKeyMap(REMOVED_GROUPS_KEY, obj);
      };
      const loadRemovedGroupsFromStorage = () => {
        const map = loadKeyMap(REMOVED_GROUPS_KEY);
        return new Set(Object.keys(map || {}).filter(k => map[k]));
      };

      const currentToken = () => String(session.token() || '').trim();

      const migrateUnscopedGuestStorageToCurrentScope = () => {
        [
          MY_GROUPS_STORAGE_KEY,
          CREDIT_WARN_ACK_KEY,
          JOINED_GROUPS_KEY,
          CLICKED_GROUPS_KEY,
          REMOVED_GROUPS_KEY,
          ACKED_CLAIMS_STORAGE_KEY,
          DISMISSED_CLAIMS_STORAGE_KEY,
          ECO_SHARE_STATE_KEY,
        ].forEach(baseKey => {
          try {
            const scoped = scopedStorageKey(baseKey);
            if (scoped !== baseKey && !global.localStorage.getItem(scoped)) {
              const legacyVal = global.localStorage.getItem(baseKey);
              if (legacyVal) {
                global.localStorage.setItem(scoped, legacyVal);
                global.localStorage.removeItem(baseKey);
              }
            }
          } catch (_) {}
        });
      };

      const captureAccountToken = json => {
        const tok = String((json && json.auth_token) || '').trim();
        const curTok = String((session && typeof session.token === 'function' ? session.token() : '') || '').trim();
        if (tok && tok !== curTok) {
          if (typeof session.saveToken === 'function') {
            session.saveToken(tok);
          } else {
            session.saveUser({ auth_token: tok });
          }
          if (!curTok) {
            migrateUnscopedGuestStorageToCurrentScope();
          }
          activeScope = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest');
          if (myGroups.value.some(it => it && it.owner_token)) {
            refreshMyCenter(false);
          }
        }
      };

      let activeScope = '';
      let seenOwnerClaimIds = new Set();
      let dismissedLiveBannerIds = new Set();
      let prevSubmittedClaimStates = new Map();
      let centerHydrated = false;
      let lastSuccessfulKeyword = '';

      const reloadScopedState = (resetCenter = true) => {
        activeScope = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest');
        removedLocalGids.clear();
        loadRemovedGroupsFromStorage().forEach(gid => removedLocalGids.add(gid));
        seenOwnerClaimIds = new Set();
        dismissedLiveBannerIds = new Set();
        prevSubmittedClaimStates = new Map();
        centerHydrated = false;
        centerError.value = '';
        mineSubTabUserTouched = false;
        clearCenterPoll();
        joinedGroupIds.value = loadJoinedGroupsFromStorage();
        clickedGroupIds.value = loadClickedGroupsFromStorage();
        dismissedRejectedClaims.value = loadDismissedClaimsFromStorage();
        myGroups.value = loadMyGroupsFromStorage();
        ecoShare.seedFromMyGroups(myGroups.value);
        if (resetCenter) {
          pendingClaimsByGroup.value = {};
          mySubmittedClaims.value = [];
          liveClaimBanner.value = null;
          claimResultModal.value = { visible: false, kind: '', claim: null };
          publishChoiceVisible.value = false;
          creditWarnModal.value.visible = false;
          claimModal.value = {
            ...claimModal.value,
            visible: false,
            group: null,
            claim_id: '',
            submitting: false,
            errorMsg: '',
          };
          returnClaimModal.value = { visible: false, group: null };
          nickModal.value = { ...nickModal.value, visible: false, submitting: false, errorMsg: '' };
          rewardConfirmModal.value = {
            ...rewardConfirmModal.value,
            visible: false,
            group: null,
            submitting: false,
          };
          resolveClaimModal.value = {
            ...resolveClaimModal.value,
            visible: false,
            claim: null,
            submitting: false,
          };
          uploadResultModal.value = { visible: false, mode: '', ownGroup: null, matchedGroup: null };
          textSubmitModal.value = {
            ...textSubmitModal.value,
            visible: false,
            submitting: false,
            errorMsg: '',
            errorCode: '',
          };
          actionDialog.value = { ...actionDialog.value, visible: false, submitting: false };
        }
      };

      const syncScopeTransition = () => {
        const nextScope = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest');
        if (!activeScope) {
          activeScope = nextScope;
          return false;
        }
        if (nextScope === activeScope) return false;
        const wasGuest = activeScope === 'guest';
        activeScope = nextScope;
        if (wasGuest && nextScope !== 'guest') {
          migrateUnscopedGuestStorageToCurrentScope();
        }
        consumeReturnGroup();
        if (!wasGuest && selectedGroup.value) {
          clearSelectedGroup({ popHistory: false, clearUrl: true });
        }
        viewerGuard.value = createEmptyViewerGuard();
        reloadScopedState(true);
        return true;
      };

      const clearExpiredAuth = () => {
        session.clear();
        reloadScopedState(true);
      };

      const applyViewerGuard = guard => {
        if (!guard || typeof guard !== 'object') return;
        if (guard.token_expired) {
          clearExpiredAuth();
        }
        viewerGuard.value = {
          ...viewerGuard.value,
          ...guard,
        };
      };

      // 隐藏传海报发团入口（保留全部识图/上传/校验功能，改为 true 即可一键恢复）
      const POSTER_UPLOAD_ENABLED = false;
      const posterUploadEnabled = ref(POSTER_UPLOAD_ENABLED);
      // 发团方式选择抽屉 & 玩法说明 / 失败原因引导弹窗
      const publishChoiceVisible = ref(false);
      const helpModal = ref({
        visible: false,
        failedItem: null,
        step: 0,
        mandatory: false,
      });

      // 首次下架他人拼团时的诚信提醒弹窗（仅首次触发）
      const creditWarnModal = ref({
        visible: false,
        pendingAction: '',
        pendingRemain: null,
      });

      const claimModal = ref({
        visible: false,
        group: null,
        claim_id: '',
        mode: 'submit', // 'submit' | 'resubmit' | 'edit_pending'
        step: 'input', // 'input' | 'confirm'
        pdd_nick: '',
        isResubmit: false,
        submitting: false,
        errorMsg: '',
      });

      const returnClaimModal = ref({
        visible: false,
        group: null,
      });

      const claimResultModal = ref({
        visible: false,
        kind: '', // 'confirmed' | 'rejected'
        claim: null,
      });

      const nickModal = ref({
        visible: false,
        pdd_nick: '',
        submitting: false,
        errorMsg: '',
      });

      const rewardConfirmModal = ref({
        visible: false,
        group: null,
        tier: 1,
        needCards: 1,
        remainPeople: 1,
        fromPublish: false,
        isFirstBoost: false,
        submitting: false,
      });

      const actionDialog = ref({
        visible: false,
        kind: '', // 'insufficient_cards' | 'claim_success' | 'takedown_confirm' | 'support_appeal' | 'pending_block'
        title: '',
        body: '',
        note: '',
        copyValue: '',
        copied: false,
        appealSummary: '',
        appealCopied: false,
        cancelText: '取消',
        confirmText: '知道了',
        submitting: false,
        payload: null,
      });

      const liveClaimBanner = ref(null);

      const resolveClaimModal = ref({
        visible: false,
        claim: null,
        decision: 'confirm',
        submitting: false,
      });

      // 审核完成反馈 / 发现相同在拼商品选择弹窗
      const uploadResultModal = ref({
        visible: false,
        mode: '', // 'matched' | 'published'
        ownGroup: null,
        matchedGroup: null,
      });

      // 无图口令 / 官方链接直接发布弹窗
      let lastParsedShareText = '';
      const textSubmitModal = ref({
        visible: false,
        step: 'input', // 'input' | 'confirm' | 'supplement'
        editingFields: false,
        supplementTip: '',
        share_text: '',
        goods_name: '',
        group_price: '',
        remain_people: '',
        total_people: '',
        boostExpanded: false,
        extra_link: '',
        extraLinkStatus: 'empty',
        extraLinkHint: '',
        submitting: false,
        errorMsg: '',
        errorCode: '',
        warningMsg: '',
        showGuide: false,
        autoFilledTip: '',
      });

      let pollTimer = null;
      let centerPollTimer = null;
      let fastBurstQueue = [];
      let focusSearchTimer = null;
      let lastHiddenAt = 0;
      let listGeneration = 0;
      let pushedHistoryCount = 0;
      let ignoreNextPopState = false;
      const removedLocalGids = new Set();

      const showToast = (msg, duration = 2800) => {
        browser.showToast(msg, duration);
      };

      const syncGroupPageTitle = group => {
        if (!global.document) return;
        if (group && group.goods_name) {
          const rem = group.group_status === 'active' && Number(group.remain_people) > 0
            ? `差${group.remain_people}人 `
            : '';
          const price = group.group_price ? `¥${group.group_price}` : '好价';
          const shortName = String(group.goods_name).trim().slice(0, 26);
          global.document.title = `【${rem}${price}】${shortName} - 攒次拼团`;
        } else {
          global.document.title = DEFAULT_PAGE_TITLE;
        }
      };

      const copyShareText = (text, successMsg) => {
        if (!text) return;
        return browser.copyText(text, successMsg);
      };

      const buildGroupShareText = group => {
        if (!group || !group.group_order_id) return '';
        const origin = String((global.location && global.location.origin) || '').replace(/\/+$/, '');
        const qs = new URLSearchParams({ gid: String(group.group_order_id) });
        const myInv = String(session.myInviteCode() || '').trim();
        if (/^[A-Za-z0-9_-]{3,32}$/.test(myInv)) qs.set('invite_code', myInv);
        const shareUrl = `${origin}/group_help?${qs.toString()}`;
        const rem = Math.max(1, Number(group.remain_people) || 1);
        const pricePart = group.group_price ? `¥${group.group_price} ` : '';
        const shortName = String(group.goods_name || '拼多多好物').trim().slice(0, 42);
        return `🔥 拼多多多人团【还差${rem}人】${pricePart}拼「${shortName}」，点链接直接参团（大厅还有更多凑团好价）👉 ${shareUrl}`;
      };

      const shareGroup = group => {
        const target = group || selectedGroup.value;
        const text = buildGroupShareText(target);
        if (!text) return;
        return copyShareText(text, '✅ 凑团分享链接已复制，快去微信粘贴喊人拼团吧！');
      };

      const ecoShare = createEcoShareController({
        ref,
        computed,
        global,
        session,
        copyText: copyShareText,
        onViewGroup: group => openDetail(group),
      });
      const ecoShareModal = ecoShare.modal;
      const isWeChatEnv = ecoShare.isWeChatEnv;
      const recDeals = shop.createGroupHelpRecsController({ ref, computed, api, session, global });

      // ==================== 手机返回键历史栈管理 (打开详情时同步 ?gid= 链接供微信右上角直接转发，返回时留在互助大厅) ====================
      const pushModalHistory = (gid = '') => {
        try {
          if (global.history && typeof global.history.pushState === 'function') {
            ignoreNextPopState = false;
            const nextUrl = gid ? `/group_help?gid=${encodeURIComponent(gid)}` : undefined;
            global.history.pushState({ ghModal: true, gid: gid || '' }, '', nextUrl);
            pushedHistoryCount += 1;
          }
        } catch (_) {}
      };

      const popModalHistorySilently = () => {
        if (pushedHistoryCount > 0) {
          pushedHistoryCount -= 1;
          ignoreNextPopState = true;
          try {
            global.history.back();
          } catch (_) {
            ignoreNextPopState = false;
          }
        }
      };

      // 统一弹窗互斥检查（替代 4 处各写一套的可见性判断）
      const hasBlockingModalOpen = () =>
        Boolean(
          fullPosterUrl.value ||
          (helpModal.value.visible && helpModal.value.mandatory) ||
          claimResultModal.value.visible ||
          actionDialog.value.visible ||
          returnClaimModal.value.visible ||
          resolveClaimModal.value.visible ||
          rewardConfirmModal.value.visible ||
          creditWarnModal.value.visible ||
          publishChoiceVisible.value ||
          claimModal.value.visible ||
          nickModal.value.visible ||
          textSubmitModal.value.visible ||
          uploadResultModal.value.visible ||
          ecoShareModal.value.visible
        );

      // 严格按 HTML CSS z-index 从高到低关闭最顶层弹窗（300 -> 200）
      const closeTopmostModal = () => {
        if (fullPosterUrl.value) {
          fullPosterUrl.value = '';
          return 'history';
        }
        if (helpModal.value.visible && helpModal.value.mandatory) {
          return 'local';
        }
        if (claimResultModal.value.visible) {
          return 'local';
        }
        if (actionDialog.value.visible) {
          if (!actionDialog.value.submitting) {
            closeActionDialog();
          }
          return 'local';
        }
        if (returnClaimModal.value.visible) {
          returnClaimModal.value.visible = false;
          return 'local';
        }
        if (resolveClaimModal.value.visible) {
          if (!resolveClaimModal.value.submitting) {
            resolveClaimModal.value.visible = false;
          }
          return 'local';
        }
        if (ecoShareModal.value.visible) {
          ecoShare.close();
          return 'local';
        }
        if (nickModal.value.visible) {
          if (!nickModal.value.submitting) {
            nickModal.value.visible = false;
          }
          return 'local';
        }
        if (rewardConfirmModal.value.visible) {
          if (!rewardConfirmModal.value.submitting) {
            rewardConfirmModal.value.visible = false;
          }
          return 'local';
        }
        if (claimModal.value.visible) {
          if (!claimModal.value.submitting) {
            claimModal.value.visible = false;
            return 'history';
          }
          return 'local';
        }
        if (textSubmitModal.value.visible) {
          if (!textSubmitModal.value.submitting) {
            textSubmitModal.value.visible = false;
            return 'history';
          }
          return 'local';
        }
        if (uploadResultModal.value.visible) {
          uploadResultModal.value.visible = false;
          return 'local';
        }
        if (creditWarnModal.value.visible) {
          creditWarnModal.value.visible = false;
          return 'local';
        }
        if (helpModal.value.visible) {
          helpModal.value.visible = false;
          helpModal.value.failedItem = null;
          helpModal.value.step = 0;
          return 'local';
        }
        if (publishChoiceVisible.value) {
          publishChoiceVisible.value = false;
          return 'local';
        }
        if (selectedGroup.value) {
          clearSelectedGroup({ popHistory: false });
          return 'history';
        }
        return '';
      };

      const onWindowPopState = () => {
        if (ignoreNextPopState) {
          ignoreNextPopState = false;
          return;
        }
        if (pushedHistoryCount > 0) {
          pushedHistoryCount -= 1;
        }
        const closedKind = closeTopmostModal();
        if (closedKind === 'local' && selectedGroup.value && pushedHistoryCount === 0) {
          clearSelectedGroup({ popHistory: false });
        }
      };

      const onWindowKeyDown = ev => {
        if (ev && ev.key === 'Escape') {
          const closedKind = closeTopmostModal();
          if (closedKind === 'history') {
            popModalHistorySilently();
          }
        }
      };

      const clearDetailUrlIfNeeded = () => {
        try {
          if (
            global.history &&
            typeof global.history.replaceState === 'function' &&
            global.location &&
            String(global.location.search || '').includes('gid=')
          ) {
            global.history.replaceState(null, '', '/group_help');
          }
        } catch (_) {}
      };

      // ==================== 本地缓存“我的团” (含上传中、已收录、失败记录) ====================
      const getRecordKey = item => {
        if (!item) return '';
        return item.group_order_id || item.local_id || '';
      };

      const loadMyGroupsFromStorage = () => {
        try {
          const raw = global.localStorage.getItem(scopedStorageKey(MY_GROUPS_STORAGE_KEY));
          if (!raw) return [];
          const parsed = JSON.parse(raw);
          if (!Array.isArray(parsed)) return [];
          const nowSec = Math.floor(Date.now() / 1000);
          return parsed
            .filter(it => it && (it.group_order_id || it.local_id))
            .map(it => {
              if (it.parse_status === 'uploading') {
                return {
                  ...it,
                  parse_status: 'failed',
                  parse_error: '上传中断，请重新上传拼团二维码图片',
                };
              }
              if (it.expires_at && it.parse_status === 'parsed') {
                const rem = Math.max(0, Math.floor(Number(it.expires_at) - nowSec));
                return {
                  ...it,
                  remaining_seconds: rem,
                  group_status: rem <= 0 ? 'expired' : it.group_status,
                };
              }
              return it;
            });
        } catch (_) {
          return [];
        }
      };

      const sanitizeGroupForStorage = it => {
        if (!it || typeof it !== 'object') return it;
        const cleaned = { ...it };
        delete cleaned.local_thumb;
        if (typeof cleaned.poster_url === 'string' && cleaned.poster_url.startsWith('data:')) {
          delete cleaned.poster_url;
        }
        return cleaned;
      };

      const saveMyGroupsToStorage = list => {
        try {
          const trimmed = (list || []).slice(0, MAX_LOCAL_MY_GROUPS).map(sanitizeGroupForStorage);
          global.localStorage.setItem(scopedStorageKey(MY_GROUPS_STORAGE_KEY), JSON.stringify(trimmed));
        } catch (_) {}
      };

      const upsertMyGroup = (groupData, moveToTop = false, matchLocalId = '') => {
        if (!groupData) return;
        const list = myGroups.value.slice();
        const gid = groupData.group_order_id || '';
        const lid = matchLocalId || groupData.local_id || '';

        const matchedIndices = [];
        for (let i = 0; i < list.length; i += 1) {
          const it = list[i];
          if ((gid && it.group_order_id === gid) || (lid && it.local_id === lid)) {
            matchedIndices.push(i);
          }
        }

        if (matchedIndices.length > 0) {
          const primaryIdx = matchedIndices[0];
          let base = {};
          for (let k = matchedIndices.length - 1; k >= 0; k -= 1) {
            base = { ...base, ...list[matchedIndices[k]] };
          }
          const merged = { ...base, ...groupData };
          for (let k = matchedIndices.length - 1; k >= 1; k -= 1) {
            list.splice(matchedIndices[k], 1);
          }
          if (moveToTop && primaryIdx > 0) {
            list.splice(primaryIdx, 1);
            list.unshift(merged);
          } else {
            list[primaryIdx] = merged;
          }
        } else {
          list.unshift({ ...groupData });
        }
        myGroups.value = list.slice(0, MAX_LOCAL_MY_GROUPS);
        saveMyGroupsToStorage(myGroups.value);
      };

      const removeMyGroup = item => {
        const key = getRecordKey(item);
        if (!key) return;
        if (item && item.group_order_id) {
          removedLocalGids.add(String(item.group_order_id));
          persistRemovedGroups(removedLocalGids);
        }
        myGroups.value = myGroups.value.filter(it => getRecordKey(it) !== key);
        saveMyGroupsToStorage(myGroups.value);
        showToast('已隐藏该条记录（仅本机隐藏，不删云端历史）');
      };

      const isMyOwnGroup = (gid, item = null) => {
        if (item && item.is_owner === true) return true;
        if (!gid) return false;
        const loggedIn = Boolean(currentToken());
        if (loggedIn) {
          if (item && item.is_owner === false) return false;
          if (selectedGroup.value && selectedGroup.value.group_order_id === gid) {
            if (selectedGroup.value.is_owner === true) return true;
            if (selectedGroup.value.is_owner === false) return false;
          }
          const listHit = items.value.find(it => it && it.group_order_id === gid);
          if (listHit) {
            if (listHit.is_owner === true) return true;
            if (listHit.is_owner === false) return false;
          }
        }
        const myHit = myGroups.value.find(it => it && it.group_order_id === gid);
        return Boolean(myHit && (!loggedIn || myHit.is_owner !== false));
      };

      const getOwnerToken = gid => {
        if (!gid) return '';
        const rec = myGroups.value.find(it => it && it.group_order_id === gid);
        return rec && rec.owner_token ? String(rec.owner_token) : '';
      };

      const buildFeedbackPayload = (gid, action, remainPeople = null) => {
        const payload = { action };
        if (remainPeople !== null) payload.remain_people = remainPeople;
        const ownerTok = getOwnerToken(gid);
        if (ownerTok) payload.owner_token = ownerTok;
        return payload;
      };

      const isTakedownBlockedForSelected = computed(() => {
        if (!selectedGroup.value) return false;
        if (isMyOwnGroup(selectedGroup.value.group_order_id)) return false;
        return Boolean(viewerGuard.value.logged_in && viewerGuard.value.can_takedown === false);
      });

      const hasNotClickedSelected = computed(() => {
        if (!selectedGroup.value) return false;
        if (isMyOwnGroup(selectedGroup.value.group_order_id, selectedGroup.value)) return false;
        return !hasClickedGroup(selectedGroup.value.group_order_id);
      });

      const isJoinedBtnDisabled = group => {
        if (!group || submittingFeedback.value) return true;
        if (!isMyOwnGroup(group.group_order_id, group) && !hasClickedGroup(group.group_order_id)) return true;
        if (hasJoinedGroup(group.group_order_id)) return true;
        if (Number(group.remain_people) <= 1 && isTakedownBlockedForSelected.value) return true;
        return false;
      };

      const refreshMyGroups = async (showNotice = false, onlyPending = false) => {
        let centerOk = true;
        if (showNotice) {
          centerOk = await refreshMyCenter();
        }
        if (myGroups.value.length === 0) {
          if (showNotice) {
            showToast(centerOk ? '已同步最新状态' : '网络异常，暂未同步到最新状态');
          }
          return;
        }
        const targets = myGroups.value.filter(it => {
          if (!it.group_order_id) return false;
          return onlyPending ? it.parse_status === 'pending' : true;
        });
        if (targets.length === 0) {
          if (showNotice) {
            showToast(centerOk ? '已同步最新状态' : '网络异常，暂未同步到最新状态');
          }
          return;
        }

        let newlyParsedGroup = null;
        let newlyFailedGroup = null;
        let okCount = 0;
        await Promise.all(
          targets.map(async item => {
            try {
              const res = await api.get(`/api/group_help/detail/${encodeURIComponent(item.group_order_id)}`, {
                token: currentToken(),
              });
              if (!res.ok) return;
              const json = res.data || {};
              if (json.status === 'success' && json.data) {
                okCount += 1;
                const wasPending = item.parse_status === 'pending';
                upsertMyGroup(json.data, false, item.local_id || '');
                if (wasPending && json.data.parse_status === 'parsed') {
                  newlyParsedGroup = json.data;
                } else if (wasPending && json.data.parse_status === 'failed') {
                  newlyFailedGroup = json.data;
                }
              }
            } catch (_) {}
          })
        );

        if (newlyParsedGroup) {
          const canShowModal = !hasBlockingModalOpen();
          if (
            !(
              newlyParsedGroup.group_status === 'active' &&
              ecoShare.checkOnPublish(newlyParsedGroup, canShowModal)
            )
          ) {
            openUploadResultModal(newlyParsedGroup);
          }
          if (newlyParsedGroup.group_status === 'active' && filterMode.value !== 'mine') {
            fetchGroups(true);
          }
        } else if (newlyFailedGroup) {
          if (!hasBlockingModalOpen()) {
            openHelpGuide(newlyFailedGroup);
          } else {
            showToast('⚠️ 拼团图片未能通过核验，请点顶部「我的拼团」查看原因', 3500);
          }
        } else if (showNotice) {
          showToast(centerOk || okCount > 0 ? '已同步最新状态' : '网络异常，暂未同步到最新状态');
        }
        managePendingPoll();
      };

      const buildOwnerTokensMap = () => {
        const map = {};
        myGroups.value.forEach(it => {
          if (it && it.group_order_id && it.owner_token) {
            map[String(it.group_order_id)] = String(it.owner_token);
          }
        });
        return map;
      };

      const refreshMyCenter = async (fromPoll = false) => {
        const scopeChanged = syncScopeTransition();
        if (scopeChanged) {
          fetchGroups(true);
        }
        const curScope = activeScope;
        const ownerTokens = buildOwnerTokensMap();
        const hasTokens = Object.keys(ownerTokens).length > 0;
        if (!currentToken() && !hasTokens) {
          centerError.value = '';
          return true;
        }
        try {
          const res = await api.post(
            '/api/group_help/my_center',
            { owner_tokens: ownerTokens },
            { token: currentToken() }
          );
          if (String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest') !== curScope) {
            return true;
          }
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.data) {
            centerError.value = '';
            const d = json.data;
            if (d.viewer_guard) {
              applyViewerGuard(d.viewer_guard);
            }
            const nextPendingMap = d.pending_claims_by_group || {};
            pendingClaimsByGroup.value = nextPendingMap;

            const currentPendingClaims = [];
            Object.keys(nextPendingMap).forEach(gid => {
              const arr = nextPendingMap[gid];
              if (!Array.isArray(arr)) return;
              const gDoc = myGroups.value.find(g => g && g.group_order_id === gid) || null;
              arr.forEach(cl => {
                if (cl && cl.claim_id) {
                  currentPendingClaims.push({
                    ...cl,
                    group_order_id: gid,
                    goods_name: cl.goods_name || (gDoc && gDoc.goods_name) || '拼多多多人团商品',
                    group: gDoc,
                  });
                }
              });
            });
            if (centerHydrated && fromPoll) {
              const brandNew = currentPendingClaims.find(cl => !seenOwnerClaimIds.has(cl.claim_id));
              if (brandNew) {
                liveClaimBanner.value = brandNew;
              }
            } else if (!liveClaimBanner.value && currentPendingClaims.length > 0) {
              const firstPending = currentPendingClaims.find(cl => !dismissedLiveBannerIds.has(cl.claim_id));
              if (firstPending) {
                liveClaimBanner.value = firstPending;
              }
            }
            if (
              liveClaimBanner.value &&
              !currentPendingClaims.some(cl => cl.claim_id === liveClaimBanner.value.claim_id)
            ) {
              liveClaimBanner.value = null;
            }
            currentPendingClaims.forEach(cl => seenOwnerClaimIds.add(cl.claim_id));

            if (Array.isArray(d.my_submitted_claims)) {
              const oldPrevStates = prevSubmittedClaimStates;
              if (centerHydrated) {
                for (const cl of d.my_submitted_claims) {
                  if (!cl || !cl.claim_id) continue;
                  const prev = oldPrevStates.get(cl.claim_id);
                  const curSt = getClaimStatus(cl);
                  if (prev && prev.status === 'pending' && curSt === 'confirmed') {
                    const cards = Number(cl.reward_cards || 1);
                    showToast(
                      cl.auto_verified
                        ? `✅ 已自动审核通过！+${cards} 张必成卡已到账，快去顶部「我的拼团」用上置顶`
                        : cl.auto_settled
                          ? `✅ 团长逾期未核对，系统已自动补发 +${cards} 张必成卡`
                          : `✅ 团长已核对通过！+${cards} 张必成卡已到账，快去顶部「我的拼团」用上置顶`,
                      3800
                    );
                    break;
                  }
                  if (prev && prev.status === 'pending' && curSt === 'rejected') {
                    const rejectedMsg = cl.auto_rejected
                      ? (cl.can_resubmit
                        ? '⚠️ 拼多多真实名单暂未核对到你的参团，请修改拼多多名字重新提交'
                        : `⚠️ 系统核对未查到你的参团记录，可联系客服 ${OFFICIAL_SUPPORT_WECHAT}`)
                      : (cl.can_resubmit
                        ? '⚠️ 有团长未核对到你的参团，请修改拼多多名字重新提交'
                        : `⚠️ 帮拼申请未通过，可联系客服 ${OFFICIAL_SUPPORT_WECHAT}`);
                    showToast(rejectedMsg, 4200);
                    break;
                  }
                }
              }
              const nextStates = new Map();
              d.my_submitted_claims.forEach(cl => {
                if (cl && cl.claim_id) {
                  nextStates.set(cl.claim_id, {
                    status: getClaimStatus(cl),
                    resubmit_count: Number(cl.resubmit_count || 0),
                    nick_edit_count: Number(cl.nick_edit_count || 0),
                  });
                }
              });
              prevSubmittedClaimStates = nextStates;
              mySubmittedClaims.value = d.my_submitted_claims;
              if (!mineSubTabUserTouched) {
                mineSubTab.value = resolveDefaultMineSubTab();
              }
              checkUnseenClaimResults(d.my_submitted_claims, oldPrevStates);
            }
            if (Array.isArray(d.owner_groups)) {
              const existingGids = new Set(myGroups.value.map(it => it && it.group_order_id).filter(Boolean));
              // 逆序头插保持服务端原始「最新优先」顺序，不再把旧团顶到新团上方
              d.owner_groups
                .slice()
                .reverse()
                .forEach(og => {
                  if (!og || !og.group_order_id) return;
                  if (existingGids.has(og.group_order_id)) {
                    upsertMyGroup(og, false);
                  } else if (
                    !removedLocalGids.has(og.group_order_id) &&
                    (Number(og.remaining_seconds || 0) > 0 ||
                      (nextPendingMap[og.group_order_id] &&
                        Array.isArray(nextPendingMap[og.group_order_id]) &&
                        nextPendingMap[og.group_order_id].length > 0))
                  ) {
                    upsertMyGroup(og, false);
                  }
                });
            }
            centerHydrated = true;
            managePendingPoll();
            return true;
          }
          centerError.value = (json && json.error_msg) || '个人数据加载失败，请点击重试';
          return false;
        } catch (_) {
          centerError.value = '网络异常，个人数据加载失败，请点击重试';
          return false;
        }
      };

      // ==================== 状态文案格式化 ====================
      const formatRemaining = seconds => {
        const s = Math.max(0, Number(seconds) || 0);
        if (s <= 0) return '已到期';
        const hrs = Math.floor(s / 3600);
        const mins = Math.floor((s % 3600) / 60);
        if (hrs > 0) return `${hrs}小时`;
        return `${Math.max(1, mins)}分钟`;
      };

      const statusBadgeText = item => {
        if (!item) return '';
        if (item.group_status === 'expired' || item.remaining_seconds <= 0) {
          return '已结束';
        }
        if (item.group_status === 'full' || item.remain_people <= 0) {
          return '已拼满';
        }
        const totalNum = Number(item.total_people) || 0;
        const prefix = totalNum >= 2 ? `${totalNum}人团 · ` : '';
        return `${prefix}差 ${item.remain_people} 人`;
      };

      const isLocalUserGroup = item => {
        if (!item || typeof item !== 'object') return false;
        if (typeof item.is_local_user === 'boolean') return item.is_local_user;
        return item.source === 'user_upload' || item.source === 'user_text';
      };

      const myGroupStatusText = item => {
        if (!item) return '';
        if (item.remaining_seconds <= 0) {
          return '⚪ 已到期失效';
        }
        if (item.group_status === 'pending_confirm') {
          return '🟡 发现同款 · 待您确认';
        }
        if (item.group_status === 'active' && item.remaining_seconds > 0 && item.remain_people > 0) {
          return '🟢 大厅展示中';
        }
        if (item.group_status === 'full' || item.remain_people <= 0) {
          return '🎉 已拼满下架';
        }
        if (item.group_status === 'expired') {
          return '⚪ 已下架（可恢复）';
        }
        return '⚪ 已到期失效';
      };

      const myGroupStatusClass = item => {
        if (!item) return 'status-inactive';
        if (item.group_status === 'expired' || item.remaining_seconds <= 0) {
          return 'status-inactive';
        }
        if (item.group_status === 'pending_confirm') {
          return 'status-pending';
        }
        if (item.group_status === 'active' && item.remaining_seconds > 0 && item.remain_people > 0) {
          return 'status-active';
        }
        return 'status-inactive';
      };

      // ==================== 大厅列表加载与搜索 ====================
      const fetchGroups = async (reset = true) => {
        if (!reset && loading.value) return;
        const generation = ++listGeneration;
        const reqKw = activeKeyword.value;
        loading.value = true;
        if (reset) {
          listError.value = '';
          failedThumbUrls.value = {};
        }
        try {
          const offset = reset ? 0 : items.value.length;
          const apiFilter = filterMode.value === 'almost' ? 'almost' : 'active';
          const params = new URLSearchParams({
            keyword: reqKw,
            filter_mode: apiFilter,
            offset: String(offset),
            limit: '20',
          });
          const res = await api.get(`/api/group_help/list?${params}`, { token: currentToken() });
          if (generation !== listGeneration) return;
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.data) {
            const list = json.data.items || [];
            items.value = reset ? list : items.value.concat(list);
            hasMore.value = Boolean(json.data.has_more);
            listError.value = '';
            lastSuccessfulKeyword = reqKw;
            if (json.data.viewer_guard) {
              applyViewerGuard(json.data.viewer_guard);
            }
            syncSelectedGroup();
            managePendingPoll();
            if (reset) {
              if (reqKw) {
                recDeals.search(reqKw);
              } else {
                recDeals.clear();
              }
            }
          } else {
            const msg = json.error_msg || '加载列表失败';
            if (reset) {
              if (reqKw !== lastSuccessfulKeyword) items.value = [];
              listError.value = msg;
            }
            showToast(msg);
          }
        } catch (_) {
          if (generation === listGeneration) {
            if (reset) {
              if (reqKw !== lastSuccessfulKeyword) items.value = [];
              listError.value = '网络异常，暂未加载到拼团列表';
            }
            showToast('网络异常，请稍后重试');
          }
        } finally {
          if (generation === listGeneration) {
            loading.value = false;
          }
        }
      };

      const syncSelectedGroup = () => {
        if (!selectedGroup.value) return;
        const gid = selectedGroup.value.group_order_id;
        const found =
          items.value.find(it => it.group_order_id === gid) ||
          myGroups.value.find(it => it.group_order_id === gid);
        if (found) {
          selectedGroup.value = { ...found };
          syncGroupPageTitle(selectedGroup.value);
        }
      };

      const hasLocalPending = () =>
        myGroups.value.some(it => it.parse_status === 'pending' && it.group_order_id);

      const clearCenterPoll = () => {
        if (centerPollTimer) {
          global.clearTimeout(centerPollTimer);
          centerPollTimer = null;
        }
        fastBurstQueue = [];
      };

      const hasPendingCenterWatch = () => {
        const hasOwnerWatch = myGroups.value.some(
          it =>
            it &&
            it.group_order_id &&
            ((it.group_status === 'active' &&
              Number(it.remaining_seconds || 0) > 0 &&
              (Number(it.reward_per_helper || 0) > 0 || isLocalUserGroup(it))) ||
              pendingClaimsForGroup(it.group_order_id).length > 0)
        );
        const hasHelperPendingWatch = mySubmittedClaims.value.some(
          cl => cl && getClaimStatus(cl) === 'pending'
        );
        return Boolean(hasOwnerWatch || hasHelperPendingWatch || pendingOwnerClaimsCount.value > 0);
      };

      const managePendingPoll = (forceRescheduleCenter = false) => {
        const isHidden = Boolean(global.document && global.document.hidden);
        const shouldPoll = !isHidden && hasLocalPending();
        if (shouldPoll && !pollTimer) {
          pollTimer = global.setInterval(async () => {
            if (global.document && global.document.hidden) {
              global.clearInterval(pollTimer);
              pollTimer = null;
              return;
            }
            if (hasLocalPending()) {
              await refreshMyGroups(false, true);
            }
            if (!hasLocalPending()) {
              if (pollTimer) {
                global.clearInterval(pollTimer);
                pollTimer = null;
              }
              if (filterMode.value !== 'mine') {
                fetchGroups(true);
              }
            }
          }, 3500);
        } else if (!shouldPoll && pollTimer) {
          global.clearInterval(pollTimer);
          pollTimer = null;
        }

        const shouldPollCenter = !isHidden && hasPendingCenterWatch();
        if (!shouldPollCenter) {
          clearCenterPoll();
          return;
        }
        if (forceRescheduleCenter && centerPollTimer) {
          global.clearTimeout(centerPollTimer);
          centerPollTimer = null;
        }
        if (!centerPollTimer) {
          const delayMs = fastBurstQueue.length > 0 ? fastBurstQueue.shift() : 12000;
          centerPollTimer = global.setTimeout(async () => {
            centerPollTimer = null;
            if (global.document && global.document.hidden) {
              fastBurstQueue = [];
              return;
            }
            if (!mySubmittedClaims.value.some(c => c && getClaimStatus(c) === 'pending')) {
              fastBurstQueue = [];
            }
            await refreshMyCenter(true);
            managePendingPoll();
          }, delayMs);
        }
      };

      const onSearch = ev => {
        const fromUi = Boolean(ev && typeof ev === 'object' && ('target' in ev || 'type' in ev || 'preventDefault' in ev));
        ime.syncElementToRef(keyword, searchInputRef.value, fromUi);
        if (searchInputRef.value && typeof searchInputRef.value.blur === 'function') {
          try { searchInputRef.value.blur(); } catch (_) {}
        }
        activeKeyword.value = keyword.value.trim();
        if (filterMode.value === 'mine') {
          filterMode.value = 'active';
        }
        fetchGroups(true);
      };

      const onSearchKeydownEnter = event =>
        ime.onEnterKeydown(keyword, searchInputRef.value, () => onSearch(), event);

      const clearSearch = () => {
        ime.clearElementAndRef(keyword, searchInputRef.value);
        activeKeyword.value = '';
        recDeals.clear();
        fetchGroups(true);
      };

      const resolveDefaultMineSubTab = () => {
        if (myActionableRejectedClaimsList.value.length > 0) return 'claims';
        if (mySubmittedClaims.value.some(cl => cl && getClaimStatus(cl) === 'pending')) return 'claims';
        if (myGroups.value.length === 0 && mySubmittedClaims.value.length > 0) return 'claims';
        return 'groups';
      };

      const openMyGroupsFromHall = () => {
        switchFilter('mine');
        mineSubTabUserTouched = true;
        mineSubTab.value = 'groups';
      };

      const scrollToEveryoneHall = () => {
        try {
          if (global.document && typeof global.document.getElementById === 'function') {
            const el = global.document.getElementById('gh-hall-everyone-section');
            if (el && typeof el.scrollIntoView === 'function') {
              el.scrollIntoView({ behavior: 'smooth', block: 'start' });
            }
          }
        } catch (_) {}
        showToast('👇 认准大厅带「必成卡」标志的团，帮拼 1 单即可赚卡', 3200);
      };

      const switchMineSubTab = tab => {
        mineSubTabUserTouched = true;
        mineSubTab.value = tab === 'claims' ? 'claims' : 'groups';
      };

      const switchFilter = mode => {
        if (filterMode.value === mode) return;
        clearDetailUrlIfNeeded();
        filterMode.value = mode;
        syncSsrSnapshotVisibility();
        if (mode === 'mine') {
          liveClaimBanner.value = null;
          recDeals.clear();
          mineSubTabUserTouched = false;
          mineSubTab.value = resolveDefaultMineSubTab();
          refreshMyCenter();
          if (hasLocalPending()) {
            refreshMyGroups(false, true);
          }
        } else {
          fetchGroups(true);
        }
      };

      // ==================== 零阻塞后台上传 + 失败留存本地记录 ====================
      const openFilePickerDirectly = () => {
        if (fileInputRef.value) {
          fileInputRef.value.value = '';
          fileInputRef.value.click();
        }
      };

      const triggerUpload = () => {
        openFilePickerDirectly();
      };

      const readFileAsDataUrl = file =>
        new Promise((resolve, reject) => {
          const reader = new global.FileReader();
          reader.onload = () => resolve(String(reader.result || ''));
          reader.onerror = () => reject(new Error('读取图片失败'));
          reader.readAsDataURL(file);
        });

      const resizeImageDataUrl = (rawDataUrl, maxSide, quality) =>
        new Promise(resolve => {
          const img = new global.Image();
          img.onload = () => {
            try {
              let w = img.naturalWidth || img.width;
              let h = img.naturalHeight || img.height;
              if (w > maxSide || h > maxSide) {
                const scale = maxSide / Math.max(w, h);
                w = Math.max(1, Math.round(w * scale));
                h = Math.max(1, Math.round(h * scale));
              }
              const canvas = global.document.createElement('canvas');
              canvas.width = w;
              canvas.height = h;
              const ctx = canvas.getContext('2d');
              ctx.drawImage(img, 0, 0, w, h);
              resolve(canvas.toDataURL('image/jpeg', quality));
            } catch (_) {
              resolve(rawDataUrl);
            }
          };
          img.onerror = () => resolve(rawDataUrl);
          img.src = rawDataUrl;
        });

      const onFileSelected = async event => {
        const file = event.target && event.target.files && event.target.files[0];
        if (!file) return;
        if (file.size > 10 * 1024 * 1024) {
          showToast('图片不能超过 10MB');
          return;
        }

        const localId = 'local_' + Date.now() + '_' + Math.random().toString(36).slice(2, 6);
        let rawDataUrl = '';
        try {
          rawDataUrl = await readFileAsDataUrl(file);
        } catch (_) {
          showToast('无法读取所选图片');
          return;
        }

        // 生成轻量本地缩略图存入“我的团”，立即非阻塞反馈给用户
        const thumbUrl = await resizeImageDataUrl(rawDataUrl, 180, 0.7);
        const initialRecord = {
          local_id: localId,
          group_order_id: '',
          goods_name: '正在核验拼团二维码...',
          parse_status: 'uploading',
          parse_error: '',
          group_status: 'active',
          local_thumb: thumbUrl,
          poster_url: thumbUrl,
          click_count: 0,
          remain_people: 1,
          remaining_seconds: 86400,
          created_at: Math.floor(Date.now() / 1000),
        };
        upsertMyGroup(initialRecord, true, localId);
        showToast('已提交后台识别！可在【我的团】随时查看结果', 3000);

        // 后台异步压缩并上传，不阻塞用户当前浏览
        (async () => {
          try {
            const uploadDataUrl = await resizeImageDataUrl(rawDataUrl, 1440, 0.88);
            const res = await api.post('/api/group_help/upload', { image_base64: uploadDataUrl }, { token: currentToken() });
            const json = res.data || null;
            if (res.ok && json && json.status === 'success' && json.data) {
              captureAccountToken(json);
              if (json.viewer_guard) applyViewerGuard(json.viewer_guard);
              const ownerPatch = json.owner_token ? { owner_token: String(json.owner_token) } : {};
              upsertMyGroup(
                {
                  ...json.data,
                  ...ownerPatch,
                  local_id: localId,
                  local_thumb: thumbUrl,
                },
                false,
                localId
              );
              if (json.data.parse_status === 'parsed') {
                openUploadResultModal(json.data);
              }
              managePendingPoll();
              if (filterMode.value !== 'mine') {
                fetchGroups(true);
              }
            } else if (res.status === 403 && json && json.error_code === 'owner_has_pending_claims') {
              myGroups.value = myGroups.value.filter(it => getRecordKey(it) !== localId);
              saveMyGroupsToStorage(myGroups.value);
              openPendingBlockModal(json.pending_count || pendingOwnerClaimsCount.value, json.error_msg);
              refreshMyCenter(false);
            } else {
              const errMsg =
                (res.status === 413 ? '上传图片过大，请控制在 10MB 以内' : '') ||
                (json && json.error_msg) ||
                '未在图片中识别到有效的拼多多多人团二维码';
              upsertMyGroup(
                {
                  ...initialRecord,
                  goods_name: '上传未成功',
                  parse_status: 'failed',
                  parse_error: errMsg,
                },
                false,
                localId
              );
              if (!hasBlockingModalOpen()) {
                openHelpGuide({
                  ...initialRecord,
                  goods_name: '上传未成功',
                  parse_status: 'failed',
                  parse_error: errMsg,
                });
              } else {
                showToast('⚠️ 图片未能通过核验，请点【我的团】查看原因', 3500);
              }
            }
          } catch (_) {
            upsertMyGroup(
              {
                ...initialRecord,
                goods_name: '上传未成功',
                parse_status: 'failed',
                parse_error: '网络请求异常，请检查网络后重新上传',
              },
              false,
              localId
            );
            showToast('⚠️ 上传网络异常，已记录在【我的团】', 3200);
          }
        })();
      };

      // ==================== 弹窗交互与问号引导 ====================
      const setBodyScrollLock = locked => {
        try {
          const val = locked ? 'hidden' : '';
          if (global.document && global.document.documentElement && global.document.documentElement.style) {
            global.document.documentElement.style.overflow = val;
          }
          if (global.document && global.document.body && global.document.body.style) {
            global.document.body.style.overflow = val;
          }
        } catch (_) {}
      };

      const syncSsrSnapshotVisibility = () => {
        try {
          const el =
            global.document && typeof global.document.getElementById === 'function'
              ? global.document.getElementById('ghSsrSnapshot')
              : null;
          if (el && el.style) {
            el.style.display = filterMode.value === 'mine' ? 'none' : '';
          }
        } catch (_) {}
      };

      if (typeof watch === 'function') {
        watch(selectedGroup, val => {
          setBodyScrollLock(Boolean(val));
        });
        watch(filterMode, () => {
          syncSsrSnapshotVisibility();
        });
      }

      const clearSelectedGroup = ({ popHistory = false, clearUrl = false } = {}) => {
        if (!selectedGroup.value) {
          setBodyScrollLock(false);
          return;
        }
        const closingGid = String(selectedGroup.value.group_order_id || '');
        const pendingRet = peekReturnGroup();
        if (pendingRet && (!closingGid || pendingRet.gid === closingGid)) {
          consumeReturnGroup();
        }
        selectedGroup.value = null;
        copiedGroupId.value = '';
        manualCopyPendingGid.value = '';
        showRawToken.value = false;
        setBodyScrollLock(false);
        syncGroupPageTitle(null);
        if (popHistory) {
          popModalHistorySilently();
        } else if (clearUrl) {
          clearDetailUrlIfNeeded();
        }
      };

      const openDetail = (item, { replaceHistory = false } = {}) => {
        if (!item) return;
        const gid = item.group_order_id || '';
        const itemThumb = String(item.poster_url || item.hd_thumb_url || '').trim();
        if (itemThumb && failedThumbUrls.value[itemThumb]) {
          const nextFailed = { ...failedThumbUrls.value };
          delete nextFailed[itemThumb];
          failedThumbUrls.value = nextFailed;
        }
        if (!selectedGroup.value) {
          if (replaceHistory && pushedHistoryCount > 0) {
            try {
              if (global.history && typeof global.history.replaceState === 'function') {
                const nextUrl = gid ? `/group_help?gid=${encodeURIComponent(gid)}` : undefined;
                global.history.replaceState({ ghModal: true, gid }, '', nextUrl);
              }
            } catch (_) {}
          } else {
            pushModalHistory(gid);
          }
        } else if (gid && selectedGroup.value.group_order_id !== gid) {
          try {
            if (global.history && typeof global.history.replaceState === 'function') {
              global.history.replaceState({ ghModal: true, gid }, '', `/group_help?gid=${encodeURIComponent(gid)}`);
            }
          } catch (_) {}
        }
        if (!selectedGroup.value || selectedGroup.value.group_order_id !== item.group_order_id) {
          copiedGroupId.value = '';
          manualCopyPendingGid.value = '';
          showRawToken.value = false;
        }
        selectedGroup.value = { ...item };
        setBodyScrollLock(true);
        syncGroupPageTitle(selectedGroup.value);
        if (!isMyOwnGroup(selectedGroup.value.group_order_id, selectedGroup.value)) {
          recDeals.matchForGroup(selectedGroup.value);
        } else {
          recDeals.clearSimilar();
        }
        if (gid && item.parse_status !== 'uploading' && item.parse_status !== 'pending' && item.parse_status !== 'failed') {
          refreshSingleGroupSilently(gid);
        }
      };

      const toggleRawToken = () => {
        showRawToken.value = !showRawToken.value;
      };

      const closeDetail = () => {
        consumeReturnGroup();
        clearSelectedGroup({ popHistory: true });
      };

      const openFullPoster = url => {
        if (!url) return;
        if (!fullPosterUrl.value) {
          pushModalHistory('');
        }
        fullPosterUrl.value = url;
      };

      const closeFullPoster = () => {
        if (!fullPosterUrl.value) return;
        fullPosterUrl.value = '';
        popModalHistorySilently();
      };

      const openPosterAndRecord = item => {
        if (!item || !item.poster_url) return;
        openFullPoster(item.poster_url);
      };

      const smartParsePddShareText = raw => {
        const text = String(raw || '').trim();
        const res = { goods_name: '', group_price: '', remain_people: null, total_people: null };
        if (!text) return res;

        // 1. 价格：支持 59.9元 / ¥59.9 / ￥59.9
        const priceM = text.match(/(?:(?:¥|￥|拼团价|实付)\s*([0-9]+(?:\.[0-9]{1,2})?)|([0-9]+(?:\.[0-9]{1,2})?)\s*元)/);
        if (priceM) {
          res.group_price = priceM[1] || priceM[2] || '';
        }

        // 2. 还差人数：与后端保持一致，支持 "仅剩 1 个名额" / "还差 2 人" / "差 1 人" / "剩 1 人"
        const remainM = text.match(/(?:仅剩|还差|差|剩)\s*([0-9]{1,2})\s*(?:个名额|人)/);
        if (remainM) {
          const num = parseInt(remainM[1], 10);
          if (Number.isInteger(num) && num >= 1 && num <= 20) {
            res.remain_people = num;
          }
        }

        // 3. 几人团：支持 "2人团" / "3人团"
        const totalM = text.match(/([0-9]{1,2})\s*人团/);
        if (totalM) {
          const tNum = parseInt(totalM[1], 10);
          if (Number.isInteger(tNum) && tNum >= 2 && tNum <= 50) {
            res.total_people = tNum;
          }
        }

        // 4. 商品名称：支持截断在省略号、价格分隔符（,¥ / ，¥ / 拼团价 / 实付 / 元）及人数说明之前
        const buyM = text.match(/拼团购买\s*(.*?)(?:\.\.\.|…|[,，。\s]+(?:¥|￥|拼团价|实付|[0-9]+(?:\.[0-9]{1,2})?\s*元|[0-9]{1,2}\s*人团|仅剩|还差|差|剩)|$)/);
        if (buyM && buyM[1].trim()) {
          let title = buyM[1].replace(/[，,。.\s]+$/, '').trim();
          const suffixM = text.match(/仅剩\s*\d+\s*个名额[。，、\s]+(.+?)$/);
          if (suffixM) {
            const suffix = suffixM[1]
              .replace(/⇥\s*[A-Za-z0-9]{6,28}\s*⇤/g, ' ')
              .replace(/https?:\/\/[^\s"'<>\\]+/gi, ' ')
              .replace(/[0-9]{1,2}\s*人团/g, ' ')
              .replace(/[。，、.,!?！？\s]+/g, '')
              .trim();
            if (suffix.length >= 2 && !title.includes(suffix)) {
              if (!/(?:点击|复制|打开|微信|qq|私信|加群)/i.test(suffix)) {
                title = `${title}（${suffix.slice(0, 24)}）`;
              }
            }
          }
          res.goods_name = title.slice(0, 120);
        }
        return res;
      };

      const detectLikelyWrongPddShare = raw => {
        const text = String(raw || '').trim();
        if (!text) return '';
        if (/⇥\s*[A-Za-z0-9]{6,28}\s*⇤/.test(text)) return '';
        const urlM = text.match(/https?:\/\/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+/i);
        if (!urlM) return '';
        const url = urlM[0];
        if (!/(?:pinduoduo|yangkeduo)\.com/i.test(url)) return '';
        if (/group_order_id=/i.test(url)) return '';
        if (/\/(?:goods\d*|item|mall_page|duo_coupon_landing)\.html/i.test(url) || /[?&]goods_id=/i.test(url)) {
          return '这条像是普通商品链接（还没开团），别人点了拼不了。请先付款开团，点「邀请好友」复制口令或链接';
        }
        return '';
      };

      const hasPddShareToken = raw => /⇥\s*[A-Za-z0-9]{6,28}\s*⇤/.test(String(raw || ''));

      const extractPddUrlsFromText = raw => {
        const text = String(raw || '').trim();
        if (!text) return [];
        const matches = text.match(/https?:\/\/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+/gi) || [];
        return matches.map(m => m.replace(/[.,;!?，。；！？)）】\]"']+$/g, '')).filter(Boolean);
      };

      const compactPddInviteUrl = rawUrl => {
        const clean = String(rawUrl || '').trim();
        if (!clean || clean.length <= 220) return clean;
        try {
          const sp = new URL(clean);
          let gid = String(sp.searchParams.get('group_order_id') || '').trim();
          let referSource = sp.searchParams;
          if (!/^\d{15,24}$/.test(gid)) {
            for (const key of ['url', 'redirect_url', 'target_url', 'refer_page_url']) {
              const rawNested = String(sp.searchParams.get(key) || '').trim();
              if (!rawNested || !rawNested.includes('group_order_id=')) continue;
              const decoded = decodeURIComponent(rawNested);
              const qIdx = decoded.indexOf('?');
              const qs = new URLSearchParams(qIdx >= 0 ? decoded.slice(qIdx + 1) : decoded);
              const nestedGid = String(qs.get('group_order_id') || '').trim();
              if (/^\d{15,24}$/.test(nestedGid)) {
                gid = nestedGid;
                referSource = qs;
                break;
              }
            }
          }
          if (/^\d{15,24}$/.test(gid)) {
            const out = new URLSearchParams();
            out.set('group_order_id', gid);
            ['refer_share_channel', 'refer_share_uin', 'refer_share_id'].forEach(k => {
              const val = String(referSource.get(k) || '').trim();
              if (val) out.set(k, val);
            });
            return `https://mobile.yangkeduo.com/group7.html?${out.toString()}`;
          }
        } catch (_) {}
        return clean;
      };

      const extractBoostPddInviteUrl = raw => {
        const text = String(raw || '').trim();
        if (!text) return { status: 'empty', url: '', hint: '' };
        const urls = extractPddUrlsFromText(text);
        const pddUrl = urls.find(u => {
          const m = u.match(/^https?:\/\/([A-Za-z0-9.-]+)(?::\d+)?(?:[/?#]|$)/i);
          return Boolean(m && /(?:^|\.)(?:pinduoduo|yangkeduo)\.com$/i.test(String(m[1] || '')));
        });
        if (!pddUrl) {
          return {
            status: 'invalid',
            url: '',
            hint: '没识别到拼团链接，不影响发团（不填也能直接发布）',
          };
        }
        if (detectLikelyWrongPddShare(pddUrl)) {
          return {
            status: 'product_link',
            url: '',
            hint: '这是普通商品链接，不影响发团（不填也能直接发布）',
          };
        }
        return {
          status: 'ok',
          url: compactPddInviteUrl(pddUrl),
          hint: '✓ 已识别拼团链接，发布后拼友可直接一键参团',
        };
      };

      const hasPddInviteUrl = raw => extractBoostPddInviteUrl(raw).status === 'ok';

      const buildSubmitShareText = (baseShare, extraLink) => {
        const base = String(baseShare || '').trim();
        if (!base || hasPddInviteUrl(base)) return base;
        const parsed = extractBoostPddInviteUrl(extraLink);
        if (parsed.status !== 'ok' || !parsed.url) return base;
        const combined = `${base}\n${parsed.url}`;
        return combined.length <= 500 ? combined : base;
      };

      const hasValidPddShareInput = raw => {
        const text = String(raw || '').trim();
        if (!text) return 'missing_token_or_link';
        if (hasPddShareToken(text)) return 'ok';
        const urlM = text.match(/https?:\/\/([A-Za-z0-9.-]+)(?::\d+)?(?:[/?#]|$)/i);
        if (!urlM) return 'missing_token_or_link';
        const host = String(urlM[1] || '').toLowerCase();
        if (!/(?:^|\.)(?:pinduoduo|yangkeduo)\.com$/.test(host)) {
          return 'non_pdd_link';
        }
        if (detectLikelyWrongPddShare(text)) return 'product_link_not_group';
        return 'ok';
      };

      const shouldAutoExpandTextGuide = (errorCode, errorMsg) => {
        const code = String(errorCode || '').trim();
        if ([
          'product_link_not_group',
          'unresolved_group_link',
          'missing_token_or_link',
          'non_pdd_link',
          'client_missing_share',
        ].includes(code)) {
          return true;
        }
        const msg = String(errorMsg || '');
        return /拼团单号|邀请好友|官方域名|⇥/.test(msg);
      };

      const textGuideTitle = computed(() => {
        const code = String(textSubmitModal.value.errorCode || '').trim();
        if (code === 'product_link_not_group') return '贴成了普通商品链接，别人没法拼你的团';
        if (code === 'unresolved_group_link') return '这条链接里没有拼团单号，发不出去';
        if (code === 'missing_token_or_link' || code === 'client_missing_share') return '缺少拼多多拼团口令或邀请链接';
        if (code === 'non_pdd_link') return '请粘贴拼多多官方拼团口令或链接';
        return '怎么从拼多多复制拼团口令？';
      });

      const openTextSubmitModal = (expandGuide = false) => {
        if (pendingOwnerClaimsCount.value > 0) {
          openPendingBlockModal(pendingOwnerClaimsCount.value);
          return;
        }
        const wasVisible = textSubmitModal.value.visible;
        lastParsedShareText = '';
        textSubmitModal.value = {
          visible: true,
          step: 'input',
          editingFields: false,
          supplementTip: '',
          share_text: '',
          goods_name: '',
          group_price: '',
          remain_people: '',
          total_people: '',
          boostExpanded: false,
          extra_link: '',
          extraLinkStatus: 'empty',
          extraLinkHint: '',
          submitting: false,
          errorMsg: '',
          errorCode: '',
          warningMsg: '',
          showGuide: Boolean(expandGuide),
          autoFilledTip: '',
        };
        if (!wasVisible) pushModalHistory('');
      };

      const closeTextSubmitModal = () => {
        if (textSubmitModal.value.submitting) return;
        if (!textSubmitModal.value.visible) return;
        textSubmitModal.value.visible = false;
        popModalHistorySilently();
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const toggleTextGuide = () => {
        textSubmitModal.value.showGuide = !textSubmitModal.value.showGuide;
      };

      const openTextGuideInline = () => {
        textSubmitModal.value.showGuide = true;
      };

      const clearTextShareInput = () => {
        lastParsedShareText = '';
        const m = textSubmitModal.value;
        m.share_text = '';
        m.step = 'input';
        m.editingFields = false;
        m.supplementTip = '';
        m.goods_name = '';
        m.group_price = '';
        m.remain_people = '';
        m.total_people = '';
        m.boostExpanded = false;
        m.extra_link = '';
        m.extraLinkStatus = 'empty';
        m.extraLinkHint = '';
        m.errorMsg = '';
        m.errorCode = '';
        m.warningMsg = '';
        m.autoFilledTip = '';
      };

      const switchTextModalToPoster = () => {
        if (textSubmitModal.value.submitting) return;
        if (textSubmitModal.value.visible) {
          textSubmitModal.value.visible = false;
          popModalHistorySilently();
        }
        triggerUpload();
      };

      const openTextGuideFromPublish = () => {
        publishChoiceVisible.value = false;
        openTextSubmitModal(true);
      };

      const switchHelpModalToText = () => {
        closeHelpGuide();
        openTextSubmitModal(false);
      };

      const focusHallSearch = () => {
        if (filterMode.value === 'mine') {
          filterMode.value = 'active';
          fetchGroups(true);
        }
        if (focusSearchTimer) {
          global.clearTimeout(focusSearchTimer);
          focusSearchTimer = null;
        }
        focusSearchTimer = global.setTimeout(() => {
          focusSearchTimer = null;
          if (searchInputRef.value && typeof searchInputRef.value.focus === 'function') {
            try { searchInputRef.value.focus(); } catch (_) {}
          }
        }, 50);
      };

      const openActionDialog = opts => {
        const hasCancelText = Boolean(opts && Object.prototype.hasOwnProperty.call(opts, 'cancelText'));
        actionDialog.value = {
          visible: true,
          kind: String((opts && opts.kind) || ''),
          title: String((opts && opts.title) || ''),
          body: String((opts && opts.body) || ''),
          note: String((opts && opts.note) || ''),
          copyValue: String((opts && opts.copyValue) || ''),
          copied: false,
          appealSummary: String((opts && opts.appealSummary) || ''),
          appealCopied: false,
          cancelText: hasCancelText ? String(opts.cancelText || '') : '取消',
          confirmText: String((opts && opts.confirmText) || '知道了'),
          submitting: false,
          payload: (opts && opts.payload) || null,
        };
      };

      const closeActionDialog = (fromCancelBtn = false) => {
        if (actionDialog.value.submitting || !actionDialog.value.visible) return;
        const kind = actionDialog.value.kind;
        actionDialog.value.visible = false;
        if (fromCancelBtn === true && kind === 'claim_success') {
          goToHallForCards();
        }
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const copyActionDialogValue = () => {
        const val = String(actionDialog.value.copyValue || '').trim();
        if (!val) return null;
        const res = copyShareText(val, `已复制客服微信号 ${val}，去微信添加并发送参团截图即可`);
        if (res && typeof res.then === 'function') {
          return res.then(ok => {
            if (ok !== false) actionDialog.value.copied = true;
            return ok;
          });
        }
        if (res !== false) actionDialog.value.copied = true;
        return res;
      };

      const copyAppealSummary = () => {
        const txt = String(actionDialog.value.appealSummary || '').trim();
        if (!txt) return null;
        const res = copyShareText(txt, '已复制拼单信息，加微信后直接粘贴发给客服即可');
        if (res && typeof res.then === 'function') {
          return res.then(ok => {
            if (ok !== false) actionDialog.value.appealCopied = true;
            return ok;
          });
        }
        if (res !== false) actionDialog.value.appealCopied = true;
        return res;
      };

      const confirmActionDialog = async () => {
        const d = actionDialog.value;
        if (d.submitting) return;
        if (d.kind === 'support_appeal') {
          closeActionDialog();
          return;
        }
        if (d.kind === 'takedown_confirm' && d.payload) {
          d.submitting = true;
          try {
            await quickMyGroupTakedown(d.payload);
          } finally {
            d.submitting = false;
            d.visible = false;
          }
          return;
        }
        d.visible = false;
        if (d.kind === 'insufficient_cards') {
          if (filterMode.value !== 'mine' && !selectedGroup.value) {
            scrollToEveryoneHall();
          } else {
            goToHallForCards();
            if (hallOwnGroups.value.length > 0) {
              global.setTimeout(() => scrollToEveryoneHall(), 80);
            } else {
              showToast('👇 认准大厅带「必成卡」标志的团，帮拼 1 单即可赚卡', 3200);
            }
          }
          return;
        }
        if (d.kind === 'claim_success' || d.kind === 'pending_block') {
          clearSelectedGroup({ popHistory: true, clearUrl: true });
          switchFilter('mine');
          if (d.kind === 'claim_success') {
            mineSubTabUserTouched = true;
            mineSubTab.value = 'claims';
          }
        }
      };

      const dismissLiveClaimBanner = () => {
        if (liveClaimBanner.value && liveClaimBanner.value.claim_id) {
          dismissedLiveBannerIds.add(liveClaimBanner.value.claim_id);
        }
        liveClaimBanner.value = null;
      };

      const openMineFromLiveBanner = () => {
        liveClaimBanner.value = null;
        clearSelectedGroup({ popHistory: true, clearUrl: true });
        if (filterMode.value !== 'mine') {
          switchFilter('mine');
        } else {
          refreshMyCenter(false);
        }
      };

      const openPendingBlockModal = (pendingCount = 0, msg = '') => {
        const cnt = Math.max(1, Number(pendingCount || pendingOwnerClaimsCount.value || 1));
        openActionDialog({
          kind: 'pending_block',
          title: '先核对一下，再发新团',
          body:
            String(msg || '').trim() ||
            `还有 ${cnt} 位拼友帮你拼完在等发卡，先核对完就能马上发新团。`,
          note: '你帮别人确认发卡，大家才愿意继续帮你拼。',
          cancelText: '知道了',
          confirmText: '去核对',
          payload: { pendingCount: cnt },
        });
      };

      const openPublishEntry = () => {
        if (pendingOwnerClaimsCount.value > 0) {
          openPendingBlockModal(pendingOwnerClaimsCount.value);
          return;
        }
        if (posterUploadEnabled.value) {
          openPublishChoiceModal();
        } else {
          openTextSubmitModal();
        }
      };

      const openPublishChoiceModal = () => {
        if (pendingOwnerClaimsCount.value > 0) {
          openPendingBlockModal(pendingOwnerClaimsCount.value);
          return;
        }
        publishChoiceVisible.value = true;
      };

      const closePublishChoiceModal = () => {
        publishChoiceVisible.value = false;
      };

      const choosePublishByText = () => {
        publishChoiceVisible.value = false;
        openTextSubmitModal();
      };

      const choosePublishByPoster = () => {
        publishChoiceVisible.value = false;
        triggerUpload();
      };

      const openPosterGuideFromPublish = () => {
        publishChoiceVisible.value = false;
        openHelpGuide(null);
      };

      const goSearchFromPublishChoice = () => {
        publishChoiceVisible.value = false;
        focusHallSearch();
      };

      const isValidGoodsTitle = name => {
        const clean = String(name || '').trim();
        if (!clean || clean.length > 120) return false;
        const meaningful = clean.replace(/[^\u4e00-\u9fa5A-Za-z0-9]/g, '');
        return meaningful.length >= 3;
      };

      const applyParsedTextToForm = () => {
        const m = textSubmitModal.value;
        m.errorMsg = '';
        m.errorCode = '';
        const raw = String(m.share_text || '').trim();
        if (!raw) {
          lastParsedShareText = '';
          m.step = 'input';
          m.editingFields = false;
          m.supplementTip = '';
          m.goods_name = '';
          m.group_price = '';
          m.remain_people = '';
          m.total_people = '';
          m.boostExpanded = false;
          m.extra_link = '';
          m.extraLinkStatus = 'empty';
          m.extraLinkHint = '';
          m.autoFilledTip = '';
          m.warningMsg = '';
          return;
        }
        if (raw === lastParsedShareText) {
          return;
        }
        lastParsedShareText = raw;
        m.warningMsg = detectLikelyWrongPddShare(raw);
        if (
          /⇥\s*[A-Za-z0-9]{6,28}\s*⇤/.test(raw) ||
          /group_order_id=/i.test(raw) ||
          /https?:\/\/file-link\.pinduoduo\.com\/[A-Za-z0-9]+/i.test(raw)
        ) {
          m.showGuide = false;
        }
        const parsed = smartParsePddShareText(raw);
        // 口令一变动即彻底重解析覆盖（并清掉上一团的附带链接），绝不串商品、不留旧草稿
        m.goods_name = parsed.goods_name || '';
        m.group_price = parsed.group_price || '';
        m.remain_people = parsed.remain_people || '';
        m.total_people = parsed.total_people || '';
        m.boostExpanded = false;
        m.extra_link = '';
        m.extraLinkStatus = 'empty';
        m.extraLinkHint = '';

        const priceNum = Number(m.group_price);
        const remainNum = Number(m.remain_people);
        const hasValidAllFields =
          isValidGoodsTitle(m.goods_name) &&
          Number.isFinite(priceNum) &&
          Math.round(priceNum * 100) >= 1 &&
          priceNum <= 50000 &&
          String(m.remain_people ?? '').trim() !== '' &&
          Number.isInteger(remainNum) &&
          remainNum >= 1 &&
          remainNum <= 20;
        if (m.step === 'confirm' && !hasValidAllFields) {
          m.step = 'input';
          m.editingFields = false;
        }

        if (m.goods_name || m.group_price) {
          const priceDisplay = m.group_price ? `¥${m.group_price}` : '';
          const remainDisplay = m.remain_people ? `差${m.remain_people}人` : '';
          const parts = [priceDisplay, remainDisplay].filter(Boolean).join('，');
          m.autoFilledTip = `✨ 已为您自动识别商品信息${parts ? `（${parts}）` : ''}，可直接核验上架！`;
        } else {
          m.autoFilledTip = '';
        }
      };

      const onTextShareInput = () => {
        applyParsedTextToForm();
      };

      const onTextSharePaste = () => {
        global.setTimeout(() => applyParsedTextToForm(), 50);
      };

      const confirmTextShareStep = () => {
        const f = textSubmitModal.value;
        if (f.submitting) return false;
        applyParsedTextToForm();
        if (!f.share_text) {
          f.errorCode = 'client_missing_share';
          f.errorMsg = '请先粘贴从拼多多「邀请好友」复制的拼团口令或邀请链接';
          f.showGuide = true;
          return false;
        }
        const inputStatus = hasValidPddShareInput(f.share_text);
        if (inputStatus === 'product_link_not_group') {
          f.errorCode = 'product_link_not_group';
          f.errorMsg = f.warningMsg || '您粘贴的是拼多多普通商品链接（还没开团，别人点了拼不了）';
          f.showGuide = true;
          return false;
        }
        if (inputStatus === 'non_pdd_link') {
          f.errorCode = 'non_pdd_link';
          f.errorMsg = '仅支持拼多多官方拼团口令或邀请链接';
          f.showGuide = true;
          return false;
        }
        if (inputStatus === 'missing_token_or_link') {
          f.errorCode = 'missing_token_or_link';
          f.errorMsg = '未检测到拼团口令或链接（不要只打商品名，请从拼多多点「邀请好友」复制）';
          f.showGuide = true;
          return false;
        }

        f.showGuide = false;
        f.errorMsg = '';
        f.errorCode = '';
        const hasName = isValidGoodsTitle(f.goods_name);
        const priceNum = Number(f.group_price);
        const hasPrice = Number.isFinite(priceNum) && Math.round(priceNum * 100) >= 1 && priceNum <= 50000;
        const remainStr = String(f.remain_people ?? '').trim();
        const remainNum = Number(remainStr);
        const hasRemain = Boolean(remainStr) && Number.isInteger(remainNum) && remainNum >= 1 && remainNum <= 20;
        if (hasName && hasPrice && hasRemain) {
          f.step = 'confirm';
          f.editingFields = false;
          f.supplementTip = '';
        } else {
          const hasLink = /https?:\/\//i.test(f.share_text);
          const missing = [];
          if (!hasName) missing.push('商品名');
          if (!hasPrice) missing.push('拼团价');
          if (!hasRemain) missing.push('还差几人');
          f.step = 'supplement';
          f.editingFields = true;
          f.supplementTip =
            missing.length === 1
              ? `补填${missing[0]}即可发布：`
              : (hasLink ? `链接不含${missing.join('、')}，补填即可发布：` : `这条口令没带全${missing.join('、')}，补填即可发布：`);
        }
        return true;
      };

      const backToTextShareInput = () => {
        const f = textSubmitModal.value;
        if (f.submitting) return;
        f.step = 'input';
        f.editingFields = false;
        f.errorMsg = '';
        f.errorCode = '';
      };

      const toggleEditTextFields = () => {
        const f = textSubmitModal.value;
        f.editingFields = !f.editingFields;
        f.errorMsg = '';
        f.errorCode = '';
      };

      const canOfferBoostLink = computed(() => {
        const f = textSubmitModal.value;
        return (
          (f.step === 'confirm' || f.step === 'supplement') &&
          hasPddShareToken(f.share_text) &&
          !hasPddInviteUrl(f.share_text)
        );
      });

      const toggleBoostLinkPanel = () => {
        textSubmitModal.value.boostExpanded = !textSubmitModal.value.boostExpanded;
      };

      const onExtraLinkInput = () => {
        const f = textSubmitModal.value;
        const res = extractBoostPddInviteUrl(f.extra_link);
        f.extraLinkStatus = res.status;
        f.extraLinkHint = res.hint;
      };

      const submitTextGroupForm = async () => {
        const f = textSubmitModal.value;
        if (f.submitting) return;
        if (!f.share_text) {
          f.errorCode = 'client_missing_share';
          f.errorMsg = '请先粘贴从拼多多「邀请好友」复制的拼团口令或邀请链接';
          f.showGuide = true;
          return;
        }
        if (!isValidGoodsTitle(f.goods_name)) {
          f.step = 'supplement';
          f.editingFields = true;
          f.errorCode = 'invalid_field';
          f.errorMsg = '请填写完整商品名称（至少 3 个字）';
          return;
        }
        const priceNum = Number(f.group_price);
        if (!Number.isFinite(priceNum) || Math.round(priceNum * 100) < 1 || priceNum > 50000) {
          f.step = 'supplement';
          f.editingFields = true;
          f.errorCode = 'invalid_field';
          f.errorMsg = '请填写正确的拼团价（最低 0.01 元）';
          return;
        }
        const remainStr = String(f.remain_people ?? '').trim();
        const remainNum = Number(remainStr);
        if (!remainStr || !Number.isInteger(remainNum) || remainNum < 1 || remainNum > 20) {
          f.step = 'supplement';
          f.editingFields = true;
          f.errorCode = 'invalid_field';
          f.errorMsg = '还差人数请填 1 到 20';
          return;
        }
        const totalNum = f.total_people ? Number(f.total_people) : 0;

        const curScope = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest');
        if (activeScope && activeScope !== 'guest' && curScope !== activeScope) {
          syncScopeIfChanged();
          showToast('账号已切换，请用当前账号重新操作', 3200);
          return;
        }
        if (activeScope !== curScope) {
          activeScope = curScope;
        }
        const reqScope = curScope;
        f.submitting = true;
        f.errorMsg = '';
        f.errorCode = '';
        try {
          const res = await api.post('/api/group_help/submit_text', {
            share_text: buildSubmitShareText(f.share_text, f.extra_link),
            goods_name: f.goods_name,
            group_price: priceNum,
            remain_people: remainNum,
            total_people: Number.isInteger(totalNum) && totalNum >= 0 ? totalNum : 0,
          }, { token: currentToken() });
          const postScope = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest');
          if (postScope !== reqScope) {
            syncScopeIfChanged();
            return;
          }
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.data) {
            captureAccountToken(json);
            if (json.viewer_guard) applyViewerGuard(json.viewer_guard);
            const ownerPatch = json.owner_token ? { owner_token: String(json.owner_token) } : {};
            upsertMyGroup({ ...json.data, ...ownerPatch }, true);
            f.visible = false;
            if (filterMode.value !== 'mine') {
              fetchGroups(true);
            }
            if (json.data.group_status === 'pending_confirm') {
              popModalHistorySilently();
              showToast(json.message || '发布成功！', 3400);
              openUploadResultModal(json.data);
            } else if (ecoShare.checkOnPublish(json.data)) {
              popModalHistorySilently();
            } else {
              showToast(json.message || '发布成功！', 3400);
              openDetail(json.data, { replaceHistory: true });
              if (
                !viewerGuard.value.has_used_help_card &&
                json.data.group_status === 'active' &&
                !json.data.has_custom_reward
              ) {
                requestSetGroupReward(json.data, 1, { fromPublish: true });
              }
            }
            managePendingPoll();
          } else if (res.status === 403 && json && json.error_code === 'owner_has_pending_claims') {
            f.visible = false;
            popModalHistorySilently();
            openPendingBlockModal(json.pending_count || pendingOwnerClaimsCount.value, json.error_msg);
            refreshMyCenter(false);
          } else {
            f.errorCode = String((json && json.error_code) || 'invalid_group_text');
            f.errorMsg = (json && (json.error_msg || json.detail)) || '发布失败，请检查口令或链接内容';
            if (shouldAutoExpandTextGuide(f.errorCode, f.errorMsg)) {
              f.step = 'input';
              f.editingFields = false;
              f.showGuide = true;
            }
          }
        } catch (_) {
          f.errorCode = 'network_error';
          f.errorMsg = '网络异常，请稍后重试';
        } finally {
          f.submitting = false;
        }
      };

      const hasAckedOnboarding = () => {
        try {
          return Boolean(
            global.localStorage &&
              global.localStorage.getItem(ONBOARDING_ACK_KEY) === ONBOARDING_ACK_VERSION
          );
        } catch (_) {
          return false;
        }
      };

      const openHelpGuide = (failedItem = null) => {
        helpModal.value = {
          visible: true,
          failedItem: failedItem || null,
          step: 0,
          mandatory: false,
        };
      };

      const openMandatoryOnboarding = () => {
        helpModal.value = {
          visible: true,
          failedItem: null,
          step: 0,
          mandatory: true,
        };
      };

      const closeHelpGuide = () => {
        if (helpModal.value.mandatory) return;
        helpModal.value = {
          visible: false,
          failedItem: null,
          step: 0,
          mandatory: false,
        };
      };

      const completeOnboardingGuide = () => {
        const wasMandatory = Boolean(helpModal.value.mandatory);
        if (
          wasMandatory &&
          Number(helpModal.value.step || 0) < ONBOARDING_TOTAL_STEPS - 1
        ) {
          return;
        }
        try {
          if (global.localStorage) {
            global.localStorage.setItem(ONBOARDING_ACK_KEY, ONBOARDING_ACK_VERSION);
          }
        } catch (_) {}
        helpModal.value = {
          visible: false,
          failedItem: null,
          step: 0,
          mandatory: false,
        };
        if (wasMandatory && filterMode.value !== 'active') {
          filterMode.value = 'active';
          syncSsrSnapshotVisibility();
          fetchGroups(true);
        }
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const firstPosterExampleUrl = computed(() => {
        const hit = items.value.find(it => it && it.poster_url);
        return hit ? hit.poster_url : '';
      });

      const goSeeOthersExample = () => {
        closeHelpGuide();
        // 如果列表里已经有别人上传的海报团，直接弹出首张真实海报大图供用户直观参考
        if (firstPosterExampleUrl.value) {
          openFullPoster(firstPosterExampleUrl.value);
          return;
        }
        filterMode.value = 'active';
        fetchGroups(true);
      };

      const reuploadFromHelp = () => {
        closeHelpGuide();
        openFilePickerDirectly();
      };

      const openUploadResultModal = item => {
        if (!item || item.parse_status !== 'parsed') return;
        recDeals.matchForGroup(item);
        if (item.group_status === 'pending_confirm') {
          uploadResultModal.value = {
            visible: true,
            mode: 'matched',
            ownGroup: { ...item },
            matchedGroup: item.matched_group ? { ...item.matched_group } : null,
          };
        } else {
          uploadResultModal.value = {
            visible: true,
            mode: 'published',
            ownGroup: { ...item },
            matchedGroup: null,
          };
        }
      };

      const closeUploadResultModal = () => {
        uploadResultModal.value = {
          visible: false,
          mode: '',
          ownGroup: null,
          matchedGroup: null,
        };
      };

      const viewPublishedOwnGroup = () => {
        const own = uploadResultModal.value.ownGroup;
        closeUploadResultModal();
        if (own) {
          openDetail(own);
        }
      };

      const sharePublishedOwnGroup = () => {
        const own = uploadResultModal.value.ownGroup;
        closeUploadResultModal();
        if (own) {
          shareGroup(own);
          openDetail(own);
        }
      };

      const boostPublishedOwnGroup = () => {
        const own = uploadResultModal.value.ownGroup;
        closeUploadResultModal();
        if (own) {
          openDetail(own);
          requestSetGroupReward(own, 1);
        }
      };

      const chooseJoinMatchedGroup = () => {
        const matched = uploadResultModal.value.matchedGroup;
        const own = uploadResultModal.value.ownGroup;
        uploadResultModal.value = { visible: false, mode: '', ownGroup: null, matchedGroup: null };
        // 用户选择直接去拼已有同款团，取消待确认草稿并从“我的团”清理，不触发违约计分，随后一键直达该团
        if (own && own.group_order_id) {
          try {
            api.post(
              `/api/group_help/feedback/${encodeURIComponent(own.group_order_id)}`,
              buildFeedbackPayload(own.group_order_id, 'cancel_match'),
              { token: currentToken(), keepalive: true }
            ).catch(() => {});
          } catch (_) {}
          myGroups.value = myGroups.value.filter(it => it.group_order_id !== own.group_order_id);
          saveMyGroupsToStorage(myGroups.value);
        }
        if (matched) {
          openDetail(matched);
        }
      };

      const choosePublishOwnGroup = async () => {
        const own = uploadResultModal.value.ownGroup;
        if (!own || !own.group_order_id || submittingFeedback.value) return;
        submittingFeedback.value = true;
        try {
          const res = await api.post(
            `/api/group_help/feedback/${encodeURIComponent(own.group_order_id)}`,
            buildFeedbackPayload(own.group_order_id, 'confirm_publish'),
            { token: currentToken() }
          );
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.data) {
            upsertMyGroup(json.data, false);
            closeUploadResultModal();
            if (filterMode.value !== 'mine') {
              fetchGroups(true);
            }
            if (!ecoShare.checkOnPublish(json.data)) {
              showToast('🎉 您的拼团已上架互助大厅！', 3200);
              openDetail(json.data);
              if (
                !viewerGuard.value.has_used_help_card &&
                json.data.group_status === 'active' &&
                !json.data.has_custom_reward
              ) {
                requestSetGroupReward(json.data, 1, { fromPublish: true });
              }
            }
            managePendingPoll();
          } else {
            showToast((json && json.error_msg) || '上架失败，请稍后重试');
          }
        } catch (_) {
          showToast('网络异常，请稍后重试');
        } finally {
          submittingFeedback.value = false;
        }
      };

      const onMyGroupCardClick = item => {
        if (!item) return;
        if (item.parse_status === 'failed') {
          openHelpGuide(item);
        } else if (item.parse_status === 'parsed' && item.group_status === 'pending_confirm') {
          openUploadResultModal(item);
        } else if (item.parse_status === 'parsed') {
          openDetail(item);
        } else {
          showToast('正在后台识别商品信息，请稍候...');
        }
      };

      // ==================== 参团一键直达与计数 (keepalive 防丢失 + 微信/手机浏览器全环境直接跳团，绝不弹截图二次阻断) ====================
      let appFallbackTimer = null;
      let pddAppWakeTimer = null;

      const clearAppFallbackTimer = () => {
        if (appFallbackTimer) {
          global.clearTimeout(appFallbackTimer);
          appFallbackTimer = null;
        }
        if (pddAppWakeTimer) {
          global.clearTimeout(pddAppWakeTimer);
          pddAppWakeTimer = null;
        }
      };

      const isNumericGroupId = gid => /^\d{15,24}$/.test(String(gid || ''));

      const isSafePddHttpsUrl = raw => {
        const s = String(raw || '').trim();
        if (!s) return false;
        try {
          const u = new URL(s);
          const host = String(u.hostname || '').toLowerCase();
          return (
            u.protocol === 'https:' &&
            (host === 'yangkeduo.com' ||
              host.endsWith('.yangkeduo.com') ||
              host === 'pinduoduo.com' ||
              host.endsWith('.pinduoduo.com'))
          );
        } catch (_) {
          return false;
        }
      };

      const isSafePddAppUrl = raw => /^pinduoduo:\/\/[^\s"'<>]+$/i.test(String(raw || '').trim());

      const resolveH5JoinUrl = item => {
        if (!item) return '';
        if (isSafePddHttpsUrl(item.h5_join_url)) return String(item.h5_join_url).trim();
        if (isNumericGroupId(item.group_order_id)) {
          return `https://mobile.yangkeduo.com/group7.html?group_order_id=${encodeURIComponent(String(item.group_order_id))}`;
        }
        return '';
      };

      const resolveAppWakeUrl = item => {
        if (!item) return '';
        if (isSafePddAppUrl(item.app_wake_url)) return String(item.app_wake_url).trim();
        if (isNumericGroupId(item.group_order_id)) {
          return `pinduoduo://com.xunmeng.pinduoduo/group7.html?group_order_id=${encodeURIComponent(String(item.group_order_id))}`;
        }
        return '';
      };

      const copyGroupToken = item => {
        if (!item) return false;
        const gid = String(item.group_order_id || '');
        const tokenText = String(item.share_text || (item.share_code ? `⇥${item.share_code}⇤` : '')).trim();
        if (!tokenText) {
          showToast('该拼团暂无可复制口令');
          return false;
        }
        const markCopyFailed = () => {
          showRawToken.value = true;
          manualCopyPendingGid.value = gid;
          showToast('自动复制受限，请长按上方口令复制后点「我已手动复制，去拼多多」', 3600);
          return false;
        };
        const markCopied = ok => {
          if (ok === false) {
            return markCopyFailed();
          }
          manualCopyPendingGid.value = '';
          showRawToken.value = true;
          recordClick(gid);
          if (
            !isMyOwnGroup(gid, item) &&
            item.group_status === 'active' &&
            Number(item.remaining_seconds || 0) > 0
          ) {
            rememberReturnGroup(item);
          }
          copiedGroupId.value = gid;
          return true;
        };
        const hasShareCode = Boolean(String(item.share_code || '').trim());
        const copySuccessTip = hasShareCode
          ? '口令已复制，打开拼多多 App 即可自动参团'
          : '拼团链接已复制，可打开拼多多或浏览器参团';
        const res = copyShareText(tokenText, copySuccessTip);
        if (res && typeof res.then === 'function') {
          return res.then(
            val => markCopied(val),
            () => markCopyFailed()
          );
        }
        return markCopied(res);
      };

      const launchPddAppNow = () => {
        if (!(global.document && global.document.hidden)) {
          global.location.href = 'pinduoduo://com.xunmeng.pinduoduo/index.html';
        }
      };

      const openPddHomeApp = item => {
        if (!item) return false;
        clearAppFallbackTimer();
        const onCopyDone = ok => {
          if (!ok) return false;
          rememberReturnGroup(item);
          launchPddAppNow();
          return true;
        };
        const copyRes = copyGroupToken(item);
        if (copyRes && typeof copyRes.then === 'function') {
          return copyRes.then(onCopyDone, () => false);
        }
        return onCopyDone(copyRes);
      };

      const confirmManualCopyAndGo = item => {
        if (!item) return;
        const gid = String(item.group_order_id || '');
        manualCopyPendingGid.value = '';
        copiedGroupId.value = gid;
        recordClick(gid);
        if (
          !isMyOwnGroup(gid, item) &&
          item.group_status === 'active' &&
          Number(item.remaining_seconds || 0) > 0
        ) {
          rememberReturnGroup(item);
        }
        if (canWakeNativeApp.value) {
          clearAppFallbackTimer();
          launchPddAppNow();
        } else {
          showToast('已确认复制，请打开拼多多 App 粘贴参团，拼完回来即可领卡', 3400);
        }
      };

      const isInAppWebView = () => {
        const ua = String((global.navigator && global.navigator.userAgent) || '');
        return /MicroMessenger|QQ\/|Qzone|Weibo|AlipayClient|DingTalk|Feishu|BytedanceWebview/i.test(ua);
      };

      const isMobileNonWeChat = () => {
        const ua = String((global.navigator && global.navigator.userAgent) || '');
        const isMobile = /Android|iPhone|iPad|iPod|Mobile|HarmonyOS/i.test(ua);
        return isMobile && !isInAppWebView();
      };

      const canWakeNativeApp = computed(() => isMobileNonWeChat());

      const rememberReturnGroup = item => {
        if (!item || !item.group_order_id) return;
        const payload = JSON.stringify({
          gid: String(item.group_order_id),
          ts: Date.now(),
          snapshot: sanitizeGroupForStorage(item),
        });
        const key = scopedStorageKey(RETURN_GROUP_SESSION_KEY);
        try {
          if (global.sessionStorage) {
            global.sessionStorage.setItem(key, payload);
          }
        } catch (_) {}
        try {
          if (global.localStorage) {
            global.localStorage.setItem(key, payload);
          }
        } catch (_) {}
      };

      const peekReturnGroup = () => {
        const key = scopedStorageKey(RETURN_GROUP_SESSION_KEY);
        const nowMs = Date.now();
        try {
          if (global.sessionStorage) {
            const raw = global.sessionStorage.getItem(key);
            if (raw) {
              const parsed = JSON.parse(raw);
              if (parsed && parsed.gid && nowMs - Number(parsed.ts || 0) <= RETURN_GROUP_TTL_MS) {
                return parsed;
              }
            }
          }
        } catch (_) {}
        try {
          if (global.localStorage) {
            const raw = global.localStorage.getItem(key);
            if (raw) {
              const parsed = JSON.parse(raw);
              if (parsed && parsed.gid && nowMs - Number(parsed.ts || 0) <= RETURN_GROUP_LOCAL_TTL_MS) {
                return parsed;
              }
            }
          }
        } catch (_) {}
        return null;
      };

      const consumeReturnGroup = () => {
        const key = scopedStorageKey(RETURN_GROUP_SESSION_KEY);
        const found = peekReturnGroup();
        try {
          if (global.sessionStorage) global.sessionStorage.removeItem(key);
        } catch (_) {}
        try {
          if (global.localStorage) global.localStorage.removeItem(key);
        } catch (_) {}
        return found;
      };

      const recordClick = async gid => {
        if (!gid) return;
        const clickTs = Math.floor(Date.now() / 1000);
        const nextClicked = { ...clickedGroupIds.value, [gid]: clickTs };
        clickedGroupIds.value = nextClicked;
        persistClickedGroups(nextClicked);
        try {
          const res = await api.post(`/api/group_help/click/${encodeURIComponent(gid)}`, undefined, {
            keepalive: true,
            token: currentToken(),
          });
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.data) {
            const idx = items.value.findIndex(it => it.group_order_id === gid);
            if (idx !== -1) items.value[idx] = json.data;
            if (isMyOwnGroup(gid)) upsertMyGroup(json.data, false);
            if (selectedGroup.value && selectedGroup.value.group_order_id === gid) {
              selectedGroup.value = json.data;
              syncGroupPageTitle(selectedGroup.value);
            }
          }
        } catch (_) {}
      };

      const navigateExternalGroupUrls = (h5Url, appUrl, { allowAppWake = true } = {}) => {
        if (allowAppWake && isMobileNonWeChat() && appUrl) {
          global.location.href = appUrl;
          return true;
        }
        if (h5Url) {
          global.location.href = h5Url;
          return true;
        }
        return false;
      };

      const CLICK_FLUSH_TIMEOUT_MS = 250;
      const waitBrieflyForClickRecord = clickPromise => {
        if (!clickPromise || typeof clickPromise.then !== 'function') return Promise.resolve();
        return new Promise(resolve => {
          let done = false;
          const finish = () => {
            if (done) return;
            done = true;
            global.clearTimeout(timer);
            resolve();
          };
          const timer = global.setTimeout(finish, CLICK_FLUSH_TIMEOUT_MS);
          clickPromise.then(finish, finish);
        });
      };

      const jumpToGroup = (item, options = {}) => {
        if (!item) return;
        const userGesture = options.userGesture !== false;
        const preferH5Only = Boolean(options.preferH5Only);
        const h5Url = resolveH5JoinUrl(item);
        const appUrl = resolveAppWakeUrl(item);
        if (!h5Url && !appUrl) {
          if (item.share_text || item.share_code) {
            copyGroupToken(item);
          }
          return;
        }

        clearAppFallbackTimer();
        const clickPromise = recordClick(item.group_order_id);
        rememberReturnGroup(item);
        const allowAppWake = !preferH5Only && userGesture;
        if (allowAppWake && isMobileNonWeChat() && appUrl) {
          navigateExternalGroupUrls(h5Url, appUrl, { allowAppWake: true });
          if (h5Url) {
            showToast('正在打开拼多多，如未打开可点上方「改用浏览器参团」', 3600);
          }
          return;
        }
        if (h5Url) {
          return waitBrieflyForClickRecord(clickPromise).then(() => {
            navigateExternalGroupUrls(h5Url, '', { allowAppWake: false });
          });
        }
      };

      const jumpToGroupH5 = item => jumpToGroup(item, { userGesture: true, preferH5Only: true });

      const directJoinGroup = (item, options = {}) => {
        if (!item) return;
        if (
          item.group_status !== 'active' ||
          Number(item.remaining_seconds) <= 0 ||
          Number(item.remain_people) <= 0
        ) {
          openDetail(item);
          return;
        }
        selectedGroup.value = { ...item };
        syncGroupPageTitle(selectedGroup.value);
        jumpToGroup(item, options);
      };

      const jumpToApp = item => {
        jumpToGroup(item, { userGesture: true, preferH5Only: false });
      };

      // ==================== 必成卡互助闭环交互（申请领卡、改昵称、固定档位放卡、团长核对红点） ====================
      const goToHallForCards = () => {
        actionDialog.value.visible = false;
        keyword.value = '';
        activeKeyword.value = '';
        clearSelectedGroup({ popHistory: true, clearUrl: true });
        if (filterMode.value !== 'active') {
          filterMode.value = 'active';
        }
        fetchGroups(true);
      };

      const goToMineFromDetailBoost = () => {
        clearSelectedGroup({ popHistory: true, clearUrl: true });
        if (filterMode.value !== 'mine') {
          switchFilter('mine');
        } else {
          refreshMyCenter(false);
        }
      };

      // 客户端仅做基本结构格式检查，占位词/4位尾号等业务校验统一收口在后端 validate_pdd_nick
      const validatePddNickClient = raw => {
        const clean = String(raw || '').replace(/\s+/g, ' ').trim();
        if (!clean || clean.length > 32) {
          return { ok: false, errorMsg: '请填写 1~32 个字的拼多多名字，方便核对' };
        }
        if (/https?:\/\//i.test(clean)) {
          return { ok: false, errorMsg: '拼多多名字里不能包含网址链接' };
        }
        if (/⇥\s*[A-Za-z0-9]{6,28}\s*⇤/.test(clean) || (/拼团购买/.test(clean) && /(?:仅剩|还差|差|人团)/.test(clean))) {
          return { ok: false, errorMsg: '你贴成了拼团口令！这里请填你自己的拼多多名字（个人中心头像旁）' };
        }
        return { ok: true, nick: clean };
      };

      const loadAckedClaimsMap = () => loadKeyMap(ACKED_CLAIMS_STORAGE_KEY);
      const saveAckedClaimsMap = mapObj => {
        try {
          const keys = Object.keys(mapObj || {}).slice(-80);
          const compact = {};
          keys.forEach(k => {
            if (mapObj[k]) compact[k] = String(mapObj[k]);
          });
          global.localStorage.setItem(scopedStorageKey(ACKED_CLAIMS_STORAGE_KEY), JSON.stringify(compact));
        } catch (_) {}
      };

      const claimAckSignature = cl => {
        if (!cl || !cl.claim_id) return '';
        const st = getClaimStatus(cl);
        if (st === 'confirmed') return 'confirmed';
        if (st === 'rejected') {
          return `rejected:${Number(cl.resubmit_count || 0)}:${cl.can_resubmit ? 1 : 0}`;
        }
        return '';
      };

      const markClaimAcked = cl => {
        if (!cl || !cl.claim_id) return;
        const sig = claimAckSignature(cl);
        if (!sig) return;
        const mapObj = loadAckedClaimsMap();
        mapObj[cl.claim_id] = sig;
        saveAckedClaimsMap(mapObj);
      };

      const clearClaimAcked = claimId => {
        if (!claimId) return;
        const mapObj = loadAckedClaimsMap();
        if (mapObj[claimId]) {
          delete mapObj[claimId];
          saveAckedClaimsMap(mapObj);
        }
      };

      const checkUnseenClaimResults = (claimsList, oldPrevStates = null) => {
        if (hasBlockingModalOpen()) {
          return;
        }
        if (!Array.isArray(claimsList) || claimsList.length === 0) return;
        const ackedMap = loadAckedClaimsMap();
        const prevMap = oldPrevStates || prevSubmittedClaimStates;
        const nowSec = Math.floor(Date.now() / 1000);
        const candidates = [];

        claimsList.forEach(cl => {
          if (!cl || !cl.claim_id) return;
          if (claimModal.value.visible && claimModal.value.claim_id === cl.claim_id) return;
          const sig = claimAckSignature(cl);
          if (!sig || ackedMap[cl.claim_id] === sig) return;
          const st = getClaimStatus(cl);
          const prev = prevMap ? prevMap.get(cl.claim_id) : null;
          const wasPending = Boolean(prev && prev.status === 'pending');
          if (st === 'confirmed' || st === 'rejected') {
            const resAt = Number(cl.resolved_at || 0);
            const isRecentOffline = resAt > 0 && nowSec - resAt <= 7 * 86400;
            if (!wasPending && !isRecentOffline) return;
            candidates.push({
              priority: st === 'confirmed' ? 0 : 2,
              kind: st,
              claim: cl,
            });
          }
        });

        if (candidates.length === 0) return;
        candidates.sort((a, b) => a.priority - b.priority);
        const picked = candidates[0];
        returnClaimModal.value.visible = false;
        claimResultModal.value = {
          visible: true,
          kind: picked.kind,
          claim: { ...picked.claim },
        };
      };

      const acknowledgeClaimResultModal = () => {
        const cur = claimResultModal.value;
        if (!cur.visible) return;
        if (cur.claim) {
          markClaimAcked(cur.claim);
        }
        claimResultModal.value = { visible: false, kind: '', claim: null };
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const dismissRejectedClaimAlert = cl => {
        if (!cl || !cl.claim_id) return;
        const sig = rejectedDismissSig(cl);
        if (!sig) return;
        const nextMap = { ...dismissedRejectedClaims.value, [cl.claim_id]: sig };
        dismissedRejectedClaims.value = nextMap;
        persistDismissedClaims(nextMap);
        markClaimAcked(cl);
        showToast('已关闭该条提醒（记录仍保留在「领卡记录」）', 2600);
      };

      const dismissClaimFromResultModal = () => {
        const cur = claimResultModal.value;
        const cl = cur && cur.claim;
        if (cl && getClaimStatus(cl) === 'rejected') {
          dismissRejectedClaimAlert(cl);
        } else if (cl) {
          markClaimAcked(cl);
        }
        claimResultModal.value = { visible: false, kind: '', claim: null };
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const goBoostOwnGroupFromResult = () => {
        const target = activeUnboostedOwnGroup.value;
        acknowledgeClaimResultModal();
        if (target) {
          openDetail(target);
          requestSetGroupReward(target, 1);
        } else {
          switchFilter('mine');
          mineSubTabUserTouched = true;
          mineSubTab.value = 'groups';
        }
      };

      const goMineClaimsFromResult = () => {
        acknowledgeClaimResultModal();
        clearSelectedGroup({ popHistory: true, clearUrl: true });
        if (filterMode.value !== 'mine') {
          switchFilter('mine');
        }
        mineSubTabUserTouched = true;
        mineSubTab.value = 'claims';
      };

      const handleActionFromClaimResult = () => {
        const cur = claimResultModal.value;
        const cl = cur.claim;
        const kind = cur.kind;
        if (!cl) {
          acknowledgeClaimResultModal();
          return;
        }
        markClaimAcked(cl);
        claimResultModal.value = { visible: false, kind: '', claim: null };
        if (kind === 'rejected') {
          if (cl.can_resubmit) {
            resubmitRejectedClaimFromCenter(cl);
          } else {
            openSupportAppealModal(cl);
          }
        }
      };

      const scheduleFastVerifyBurst = () => {
        fastBurstQueue = [8000, 10000, 12000, 15000];
        managePendingPoll(true);
      };

      const openClaimModal = (group, existingClaim = null, explicitMode = '') => {
        if (!group) return;
        const wasVisible = Boolean(claimModal.value.visible);
        const isResub = Boolean(existingClaim && getClaimStatus(existingClaim) === 'rejected');
        const mode = explicitMode || (isResub ? 'resubmit' : 'submit');
        const fallbackNick = existingClaim && existingClaim.helper_pdd_nick
          ? String(existingClaim.helper_pdd_nick).trim()
          : '';
        const presetNick = mode === 'edit_pending'
          ? fallbackNick
          : String(viewerGuard.value.pdd_nick || fallbackNick || '').trim();
        claimModal.value = {
          visible: true,
          group: { ...group },
          claim_id: existingClaim && existingClaim.claim_id ? String(existingClaim.claim_id) : '',
          mode,
          step: 'input',
          pdd_nick: presetNick,
          isResubmit: isResub,
          submitting: false,
          errorMsg: '',
        };
        if (!wasVisible) {
          pushModalHistory('');
        }
      };

      const openPendingNickEditModal = cl => {
        if (!cl || !cl.claim_id) return;
        if (!cl.can_edit_nick) {
          openSupportAppealModal(cl);
          return;
        }
        const targetGroup =
          items.value.find(it => it && it.group_order_id === cl.group_order_id) ||
          myGroups.value.find(it => it && it.group_order_id === cl.group_order_id) ||
          {
            group_order_id: cl.group_order_id,
            goods_name: cl.goods_name || '拼多多多人团商品',
            help_reward_cards: cl.reward_cards || 1,
          };
        openClaimModal(targetGroup, cl, 'edit_pending');
      };

      const proceedClaimConfirmStep = () => {
        const m = claimModal.value;
        if (m.submitting) return false;
        const check = validatePddNickClient(m.pdd_nick);
        if (!check.ok) {
          m.errorMsg = check.errorMsg;
          return false;
        }
        m.pdd_nick = check.nick;
        if (m.mode === 'edit_pending' && m.claim_id) {
          const curClaim = mySubmittedClaims.value.find(c => c && c.claim_id === m.claim_id);
          if (curClaim && String(curClaim.helper_pdd_nick || '').trim().toLowerCase() === check.nick.toLowerCase()) {
            m.errorMsg = '请输入修改后的拼多多名字（不能与当前相同）';
            return false;
          }
        } else if (m.isResubmit && m.group) {
          const prev = myClaimForGroup(m.group.group_order_id);
          if (prev && String(prev.helper_pdd_nick || '').trim().toLowerCase() === check.nick.toLowerCase()) {
            m.errorMsg = '请修改为你真实的拼多多名字后再重新提交（不能与上次被驳回的名字相同）';
            return false;
          }
        }
        m.errorMsg = '';
        m.step = 'confirm';
        return true;
      };

      const backToClaimInputStep = () => {
        if (claimModal.value.submitting) return;
        claimModal.value.step = 'input';
        claimModal.value.errorMsg = '';
      };

      const hideClaimModal = (popHistory = true) => {
        if (!claimModal.value.visible) return;
        claimModal.value.visible = false;
        if (popHistory) {
          popModalHistorySilently();
        }
      };

      const closeClaimModal = () => {
        if (claimModal.value.submitting || !claimModal.value.visible) return;
        hideClaimModal(true);
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const buildAppealSummaryText = claimOrGroup => {
        if (!claimOrGroup || typeof claimOrGroup !== 'object') return '';
        const gname = String(claimOrGroup.goods_name || '').trim().slice(0, 30);
        const gid = String(claimOrGroup.group_order_id || '').trim();
        const nick = String(claimOrGroup.helper_pdd_nick || viewerGuard.value.pdd_nick || '').trim();
        const phone = String(viewerGuard.value.phone || '').trim();
        if (!gid && !gname) return '';
        return [
          '领卡核实',
          gname ? `商品:${gname}` : '',
          gid ? `团号:${gid}` : '',
          nick ? `名字:${nick}` : '',
          phone ? `账号:${phone}` : '',
        ].filter(Boolean).join(' | ');
      };

      const openSupportAppealModal = (claimOrGroup = null, reason = '') => {
        openActionDialog({
          kind: 'support_appeal',
          title: '联系客服人工核实补卡',
          body:
            String(reason || '').trim() ||
            `如确认已真实参团，请添加官方客服微信 ${OFFICIAL_SUPPORT_WECHAT} 并发送拼单截图，客服会为您核实补卡`,
          copyValue: OFFICIAL_SUPPORT_WECHAT,
          appealSummary: buildAppealSummaryText(claimOrGroup),
          cancelText: '',
          confirmText: '我知道了',
          payload: claimOrGroup || null,
        });
      };

      const resubmitRejectedClaimFromCenter = cl => {
        if (!cl || !cl.group_order_id) return;
        if (!cl.can_resubmit) {
          openSupportAppealModal(cl);
          return;
        }
        const targetGroup =
          items.value.find(it => it && it.group_order_id === cl.group_order_id) ||
          myGroups.value.find(it => it && it.group_order_id === cl.group_order_id) ||
          {
            group_order_id: cl.group_order_id,
            goods_name: cl.goods_name || '拼多多多人团商品',
            help_reward_cards: cl.reward_cards || 1,
          };
        openClaimModal(targetGroup, cl, 'resubmit');
      };

      const requestClaimHelpCard = group => {
        const target = group || selectedGroup.value;
        if (!target || submittingFeedback.value) return;
        const gid = target.group_order_id;
        const existingClaim = myClaimForGroup(gid);
        if (existingClaim) {
          const exSt = getClaimStatus(existingClaim);
          if (exSt === 'rejected') {
            if (existingClaim.can_resubmit) {
              openClaimModal(target, existingClaim, 'resubmit');
            } else {
              openSupportAppealModal(existingClaim);
            }
            return;
          }
          if (exSt === 'confirmed') {
            showToast(`该拼团已核对通过，+${Number(existingClaim.reward_cards || 1)} 张必成卡已到账`);
            return;
          }
          if (existingClaim.can_edit_nick) {
            openPendingNickEditModal(existingClaim);
            return;
          }
          showToast('您已提交过该拼团的帮拼申请，请等待核对确认');
          return;
        }
        if (hasClaimedGroup(gid)) {
          showToast('您已提交过该拼团的帮拼申请，请等待核对确认');
          return;
        }
        if (!hasClickedGroup(gid)) {
          showToast('请先点击底部按钮去拼多多参团，拼完回来即可领必成卡', 3200);
          return;
        }
        openClaimModal(target);
      };

      const submitClaimHelpCard = async () => {
        const m = claimModal.value;
        if (m.submitting || !m.group) return;
        const check = validatePddNickClient(m.pdd_nick);
        if (!check.ok) {
          m.errorMsg = check.errorMsg;
          return;
        }
        const cleanNick = check.nick;
        const curScope = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest');
        if (activeScope && activeScope !== 'guest' && curScope !== activeScope) {
          syncScopeIfChanged();
          showToast('账号已切换，请用当前账号重新操作', 3200);
          return;
        }
        if (activeScope !== curScope) {
          activeScope = curScope;
        }
        const reqScope = curScope;
        m.errorMsg = '';
        m.submitting = true;
        const gid = m.group.group_order_id;

        if (m.mode === 'edit_pending' && m.claim_id) {
          try {
            const res = await api.post(
              `/api/group_help/claims/${encodeURIComponent(m.claim_id)}/update_nick`,
              { pdd_nick: cleanNick },
              { token: currentToken() }
            );
            const postEditScope = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest');
            if (postEditScope !== reqScope) {
              syncScopeIfChanged();
              return;
            }
            const json = res.data || {};
            if (res.status === 401 || (json && json.error_code === 'auth_required')) {
              clearExpiredAuth();
              m.step = 'input';
              m.errorMsg = '当前身份已失效，请刷新页面后重试';
              return;
            }
            if (json && json.error_code === 'claim_needs_support') {
              hideClaimModal(true);
              openSupportAppealModal(m.group, json.error_msg);
              return;
            }
            if (res.ok && json.status === 'success') {
              if (json.viewer_guard) applyViewerGuard(json.viewer_guard);
              if (json.claim) {
                clearClaimAcked(json.claim.claim_id);
                mySubmittedClaims.value = mySubmittedClaims.value.map(c =>
                  c && c.claim_id === json.claim.claim_id ? json.claim : c
                );
                prevSubmittedClaimStates.set(json.claim.claim_id, {
                  status: getClaimStatus(json.claim) || 'pending',
                  resubmit_count: Number(json.claim.resubmit_count || 0),
                  nick_edit_count: Number(json.claim.nick_edit_count || 0),
                });
              }
              hideClaimModal(true);
              scheduleFastVerifyBurst();
              openActionDialog({
                kind: 'claim_success',
                title: '✅ 名字已修改，正在重新核对拼单',
                body: `已按「${cleanNick}」重新核对拼单，你可以先自由逛大厅。`,
                note: '结果出来会自动弹窗！也能随时点顶部「我的拼团」看状态或改名字。',
                cancelText: '继续逛大厅',
                confirmText: '去「我的拼团」看进度',
              });
            } else {
              m.step = 'input';
              m.errorMsg = (json && (json.error_msg || json.detail)) || '修改失败，请稍后重试';
            }
          } catch (_) {
            m.errorMsg = '网络异常，请稍后重试';
          } finally {
            m.submitting = false;
          }
          return;
        }

        const clickedAt = Number(clickedGroupIds.value[gid] || 0) || Math.floor(Date.now() / 1000);
        try {
          const res = await api.post(
            `/api/group_help/claims/${encodeURIComponent(gid)}`,
            { pdd_nick: cleanNick, clicked_at: clickedAt },
            { token: currentToken() }
          );
          const postClaimScope = String((session && typeof session.scope === 'function' ? session.scope() : '') || 'guest');
          if (postClaimScope !== reqScope) {
            syncScopeIfChanged();
            return;
          }
          const json = res.data || {};
          if (json && json.error_code === 'claim_needs_support') {
            hideClaimModal(true);
            openSupportAppealModal(
              { ...m.group, helper_pdd_nick: cleanNick },
              json.error_msg
            );
            return;
          }
          if (res.ok && json.status === 'success') {
            captureAccountToken(json);
            if (json.viewer_guard) applyViewerGuard(json.viewer_guard);
            const claimDoc = json.claim || {
              claim_id: '',
              group_order_id: gid,
              helper_pdd_nick: cleanNick,
              reward_cards: effectiveClaimRewardCards(m.group) || 1,
              status: 'pending',
            };
            if (claimDoc.claim_id) {
              clearClaimAcked(claimDoc.claim_id);
              if (dismissedRejectedClaims.value[claimDoc.claim_id]) {
                const nextDismissed = { ...dismissedRejectedClaims.value };
                delete nextDismissed[claimDoc.claim_id];
                dismissedRejectedClaims.value = nextDismissed;
                persistDismissedClaims(nextDismissed);
              }
              prevSubmittedClaimStates.set(claimDoc.claim_id, {
                status: getClaimStatus(claimDoc) || 'pending',
                resubmit_count: Number(claimDoc.resubmit_count || 0),
                nick_edit_count: Number(claimDoc.nick_edit_count || 0),
              });
              centerHydrated = true;
            }
            mergeSubmittedClaim(claimDoc);
            if (json.data) {
              if (selectedGroup.value && selectedGroup.value.group_order_id === gid) {
                selectedGroup.value = json.data;
              }
              const idx = items.value.findIndex(it => it.group_order_id === gid);
              if (idx !== -1) items.value[idx] = json.data;
            }
            const rewardCards = Number(
              (json.claim && json.claim.reward_cards) || effectiveClaimRewardCards(m.group) || 1
            );
            consumeReturnGroup();
            hideClaimModal(true);
            scheduleFastVerifyBurst();
            openActionDialog({
              kind: 'claim_success',
              title: '✅ 已提交核对',
              body: `已按「${cleanNick}」登记领 ${rewardCards} 张必成卡，你可以先自由逛大厅。`,
              note: '结果出来会自动弹窗！也能随时点顶部「我的拼团」看状态或改名字。',
              cancelText: '继续逛大厅',
              confirmText: '去「我的拼团」看进度',
            });
          } else {
            m.step = 'input';
            m.errorMsg = (json && (json.error_msg || json.detail)) || '提交失败，请稍后重试';
          }
        } catch (_) {
          m.errorMsg = '网络异常，请稍后重试';
        } finally {
          m.submitting = false;
        }
      };

      const openNickModal = () => {
        nickModal.value = {
          visible: true,
          pdd_nick: String(viewerGuard.value.pdd_nick || '').trim(),
          submitting: false,
          errorMsg: '',
        };
      };

      const closeNickModal = () => {
        if (nickModal.value.submitting || !nickModal.value.visible) return;
        nickModal.value.visible = false;
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const onClaimNickEnter = event => {
        const modelProxy = {
          get value() { return claimModal.value.pdd_nick; },
          set value(v) { claimModal.value.pdd_nick = v; },
        };
        return ime.onEnterKeydown(modelProxy, event && event.target, proceedClaimConfirmStep, event);
      };

      const onEditNickEnter = event => {
        const modelProxy = {
          get value() { return nickModal.value.pdd_nick; },
          set value(v) { nickModal.value.pdd_nick = v; },
        };
        return ime.onEnterKeydown(modelProxy, event && event.target, submitNickModal, event);
      };

      const submitNickModal = async () => {
        const m = nickModal.value;
        if (m.submitting) return;
        const check = validatePddNickClient(m.pdd_nick);
        if (!check.ok) {
          m.errorMsg = check.errorMsg;
          return;
        }
        const cleanNick = check.nick;
        m.errorMsg = '';
        m.submitting = true;
        try {
          const res = await api.post(
            '/api/group_help/profile/pdd_nick',
            { pdd_nick: cleanNick },
            { token: currentToken() }
          );
          const json = res.data || {};
          if (res.ok && json.status === 'success') {
            captureAccountToken(json);
            if (json.viewer_guard) applyViewerGuard(json.viewer_guard);
            m.visible = false;
            showToast('拼多多昵称已保存！');
          } else {
            m.errorMsg = (json && (json.error_msg || json.detail)) || '保存失败';
          }
        } catch (_) {
          m.errorMsg = '网络异常，请稍后重试';
        } finally {
          m.submitting = false;
        }
      };

      const isFirstCardBoostEligible = (item, tier = 1) =>
        Boolean(
          Number(tier) === 1 &&
          Number((item && item.reward_per_helper) || 0) <= 0 &&
          !viewerGuard.value.has_used_help_card &&
          viewerGuard.value.first_card_boost_eligible !== false
        );

      const needCardsForTier = (item, tier) => {
        const rem = Math.max(1, Number((item && item.remain_people) || 1));
        const curEscrow = Math.max(0, Number((item && item.escrow_cards) || 0));
        const totalNeed = Math.max(0, rem * Number(tier) - curEscrow);
        if (isFirstCardBoostEligible(item, tier)) {
          const minOwn = Math.max(1, totalNeed - FIRST_CARD_MAX_BONUS);
          const bal = Math.max(0, Number(viewerGuard.value.help_card_balance || 0));
          return bal >= minOwn ? Math.min(bal, totalNeed) : minOwn;
        }
        return totalNeed;
      };

      const nextBoostTier = item => {
        if (!item) return 1;
        const cur = Math.max(0, Number(item.reward_per_helper || 0));
        return cur >= 3 ? 0 : cur + 1;
      };

      const boostActionMeta = item => {
        const nextTier = nextBoostTier(item);
        if (!nextTier) return null;
        const need = needCardsForTier(item, nextTier);
        if (nextTier === 1) {
          const rem = Math.max(1, Number((item && item.remain_people) || 1));
          const isFirstDiscount = isFirstCardBoostEligible(item, 1) && rem >= 2 && need < rem;
          return {
            tier: 1,
            need,
            main: '⚡ 用必成卡 · 24小时必成',
            pill: isFirstDiscount ? `首单用${need}张 ›` : `用${need}张 ›`,
          };
        }
        if (nextTier === 2) {
          return {
            tier: 2,
            need,
            main: '🚀 极速成团 · 抢着帮你拼',
            pill: `再加${need}张 ›`,
          };
        }
        return {
          tier: 3,
          need,
          main: '👑 最高加速 · 全场最快抢拼',
          pill: `再加${need}张 ›`,
        };
      };

      const hallCardCtaText = item => {
        if (!item) return '去参团';
        const isOwn = isMyOwnGroup(item.group_order_id, item);
        if (!isOwn) {
          const cl = myClaimForGroup(item.group_order_id);
          if (cl) {
            const st = getClaimStatus(cl);
            if (st === 'confirmed') return '已领卡';
            if (st === 'pending') return '待核对';
          }
        }
        const rewardCards = Math.max(0, Number(item.help_reward_cards || 0));
        if (rewardCards > 0 && !isOwn && !item.is_starter_reward) {
          return rewardCards >= 2 ? `抢拼得${rewardCards}张卡` : '帮拼领卡';
        }
        if (rewardCards > 0 && !isOwn) {
          return '帮拼领卡';
        }
        return resolveH5JoinUrl(item) || resolveAppWakeUrl(item) ? '去参团' : '复制口令';
      };

      const boostStatusText = item => {
        if (!item || !item.has_custom_reward) return '';
        const cur = Math.max(1, Number(item.reward_per_helper || 1));
        if (cur >= 3) return '👑 最高级加速中（每人送3张）';
        if (cur === 2) return '🚀 极速加速中（每人送2张）';
        return '🔥 已用必成卡 · 24小时必成';
      };

      const requestSetGroupReward = (item, tier, opts = {}) => {
        if (!item || submittingReward.value) return;
        const targetTier = Number(tier);
        const curReward = Math.max(0, Number(item.reward_per_helper || 0));
        if (targetTier <= curReward) {
          showToast(targetTier === curReward ? '当前已是此档位' : '已选更高档位，不能调低', 2600);
          return;
        }
        const needCards = needCardsForTier(item, targetTier);
        const remainPeople = Math.max(1, Number(item.remain_people || 1));
        rewardConfirmModal.value = {
          visible: true,
          group: { ...item },
          tier: targetTier,
          needCards,
          remainPeople,
          fromPublish: Boolean(opts && opts.fromPublish),
          isFirstBoost: isFirstCardBoostEligible(item, targetTier),
          submitting: false,
        };
      };

      const closeRewardConfirmModal = () => {
        if (rewardConfirmModal.value.submitting || !rewardConfirmModal.value.visible) return;
        rewardConfirmModal.value.visible = false;
      };

      const openGroupInPddToVerify = target => {
        const gid = target && target.group_order_id ? String(target.group_order_id) : '';
        const g =
          (target && target.group) ||
          (gid ? myGroups.value.find(it => it && it.group_order_id === gid) : null) ||
          target;
        clearAppFallbackTimer();
        if (g) {
          if (navigateExternalGroupUrls(resolveH5JoinUrl(g), resolveAppWakeUrl(g))) {
            return;
          }
          const tokenText = String(g.share_text || (g.share_code ? `⇥${g.share_code}⇤` : '')).trim();
          if (tokenText) {
            const copyRes = copyShareText(
              tokenText,
              isMobileNonWeChat()
                ? '已复制本团口令，正在打开拼多多核对'
                : '已复制本团口令，打开拼多多即可核对拼团成员'
            );
            if (isMobileNonWeChat()) {
              if (copyRes && typeof copyRes.then === 'function') {
                copyRes.then(ok => {
                  if (ok !== false) launchPddAppNow();
                }, () => {});
              } else if (copyRes !== false) {
                launchPddAppNow();
              }
            }
            return;
          }
        }
        if (isMobileNonWeChat()) {
          global.location.href = 'pinduoduo://com.xunmeng.pinduoduo/index.html';
        } else {
          showToast('请打开拼多多「待分享」核对拼团成员');
        }
      };

      const effectiveClaimRewardCards = item => {
        if (!item) return 0;
        const direct = Math.max(0, Number(item.help_reward_cards || 0));
        if (direct > 0) return direct;
        if (item.full_claim_grace_active && (hasClickedGroup(item.group_order_id) || Boolean(item.viewer_clicked))) {
          return Math.max(0, Number(item.grace_reward_cards || 0));
        }
        return 0;
      };

      const confirmSetGroupReward = async () => {
        const m = rewardConfirmModal.value;
        if (m.submitting || !m.group) return;
        const needCards = Number(m.needCards || needCardsForTier(m.group, m.tier));
        const bal = Number(viewerGuard.value.help_card_balance || 0);
        if (bal < needCards) {
          const shortCards = Math.max(1, needCards - bal);
          m.visible = false;
          openActionDialog({
            kind: 'insufficient_cards',
            title: `还差 ${shortCards} 张必成卡`,
            body: m.isFirstBoost
              ? '必成卡不卖不充，纯靠大家「你帮我、我帮你」免费获得，新人首次开卡系统最多帮你补齐 4 张。'
              : '必成卡纯靠大家「你帮我、我帮你」拼单获得。',
            note: `去大厅找带「必成卡」标志的团，帮别人拼 ${shortCards} 单，回来填拼多多名字马上领卡！`,
            cancelText: '知道了',
            confirmText: '🔥 去大厅帮拼赚卡',
            payload: { tier: m.tier, needCards, shortCards, currentBalance: bal, item: m.group },
          });
          return;
        }
        m.submitting = true;
        submittingReward.value = true;
        const gid = m.group.group_order_id;
        try {
          const payload = { reward_per_helper: m.tier };
          const ownerTok = getOwnerToken(gid);
          if (ownerTok) payload.owner_token = ownerTok;
          const res = await api.post(
            `/api/group_help/reward/${encodeURIComponent(gid)}`,
            payload,
            { token: currentToken() }
          );
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.data) {
            if (json.viewer_guard) applyViewerGuard(json.viewer_guard);
            upsertMyGroup(json.data, false);
            if (selectedGroup.value && selectedGroup.value.group_order_id === gid) {
              selectedGroup.value = json.data;
            }
            const hallIdx = items.value.findIndex(it => it && it.group_order_id === gid);
            if (hallIdx !== -1) {
              items.value[hallIdx] = json.data;
            }
            if (filterMode.value !== 'mine') {
              fetchGroups(true);
            }
            m.visible = false;
            managePendingPoll();
            const tierUsed = Math.max(1, Number(m.tier || 1));
            const successSpec =
              tierUsed >= 3
                ? {
                    title: '👑 已开启最高级加速！',
                    body: '每人拼成可得 3 张必成卡，全场最高奖励，急单优先被抢着拼齐！',
                    note: '万一未成团，全部必成卡自动退回你的账号！',
                  }
                : tierUsed === 2
                  ? {
                      title: '🚀 已开启极速成团！',
                      body: '每人拼成可得 2 张必成卡，大家会抢着优先帮你拼！',
                      note: '万一未成团，全部必成卡自动退回你的账号！',
                    }
                  : {
                      title: '✅ 已使用必成卡！',
                      body: '24 小时内 100% 成团（不是秒成，耐心等待即可）。',
                      note: '万一 24 小时未成团，必成卡自动退回你的账号！',
                    };
            openActionDialog({
              kind: 'boost_success',
              title: successSpec.title,
              body: successSpec.body,
              note: successSpec.note,
              cancelText: '',
              confirmText: '知道了',
              payload: { tier: tierUsed, rewardPerHelper: tierUsed },
            });
          } else {
            showToast((json && (json.error_msg || json.detail)) || '使用必成卡失败，请稍后重试', 3400);
          }
        } catch (_) {
          showToast('网络异常，请稍后重试');
        } finally {
          m.submitting = false;
          submittingReward.value = false;
        }
      };

      const pendingClaimsForGroup = gid => {
        if (!gid || !pendingClaimsByGroup.value) return [];
        const list = pendingClaimsByGroup.value[gid];
        return Array.isArray(list) ? list : [];
      };

      const myGroupSortPriority = item => {
        if (!item) return 9;
        if (item.group_order_id && pendingClaimsForGroup(item.group_order_id).length > 0) return 0;
        if (item.parse_status === 'uploading' || item.parse_status === 'pending') return 1;
        if (item.group_status === 'pending_confirm' && Number(item.remaining_seconds || 0) > 0) return 1;
        if (
          item.parse_status === 'parsed' &&
          item.group_status === 'active' &&
          Number(item.remaining_seconds || 0) > 0 &&
          Number(item.remain_people || 0) > 0
        ) {
          return 1;
        }
        return 2;
      };

      const sortedMyGroups = computed(() =>
        (Array.isArray(myGroups.value) ? myGroups.value : [])
          .slice()
          .sort((a, b) => {
            const pa = myGroupSortPriority(a);
            const pb = myGroupSortPriority(b);
            if (pa !== pb) return pa - pb;
            return Number((b && b.created_at) || 0) - Number((a && a.created_at) || 0);
          })
      );

      const formatClockTime = epochSec => {
        const ts = Number(epochSec) || 0;
        if (!ts) return '刚刚';
        try {
          const d = new Date(ts * 1000);
          const hh = String(d.getHours()).padStart(2, '0');
          const mm = String(d.getMinutes()).padStart(2, '0');
          return `${hh}:${mm}`;
        } catch (_) {
          return '刚刚';
        }
      };

      const formatConfirmedHelperLabel = h => {
        if (!h) return '';
        const nick = String(h.pdd_nick || '').trim();
        return h.source === 'pdd_auto_verify' ? `${nick}（已自动审核）` : nick;
      };

      const claimStatusText = claimOrStatus => {
        if (claimOrStatus && typeof claimOrStatus === 'object') {
          const st = getClaimStatus(claimOrStatus);
          if (st === 'confirmed') {
            if (claimOrStatus.auto_verified) return '已自动审核 · 已到账';
            return claimOrStatus.auto_settled ? '逾期未核对 · 系统已自动补卡' : '已确认 · 已到账';
          }
          if (st === 'rejected') {
            if (claimOrStatus.auto_rejected) {
              return claimOrStatus.can_resubmit ? '名单未查到 · 可改昵称重交' : '名单未查到 · 可联系客服';
            }
            return claimOrStatus.can_resubmit ? '未核对到 · 可改昵称重交' : '未核对到 · 可联系客服';
          }
          if (st === 'closed') return '该团必成卡已领完';
          return '待团长核对';
        }
        if (claimOrStatus === 'confirmed') return '已确认 · 已到账';
        if (claimOrStatus === 'rejected') return '未核对到 · 未发卡';
        if (claimOrStatus === 'closed') return '该团必成卡已领完';
        return '待团长核对';
      };

      const requestResolveClaim = (claim, decision) => {
        if (!claim || !claim.claim_id) return;
        resolveClaimModal.value = {
          visible: true,
          claim: { ...claim },
          decision: decision === 'reject' ? 'reject' : 'confirm',
          submitting: false,
        };
      };

      const closeResolveClaimModal = () => {
        if (resolveClaimModal.value.submitting || !resolveClaimModal.value.visible) return;
        resolveClaimModal.value.visible = false;
      };

      const confirmResolveClaim = async () => {
        const m = resolveClaimModal.value;
        if (m.submitting || !m.claim) return;
        m.submitting = true;
        const cl = m.claim;
        const gid = cl.group_order_id;
        try {
          const payload = { decision: m.decision };
          const ownerTok = getOwnerToken(gid);
          if (ownerTok) payload.owner_token = ownerTok;
          const res = await api.post(
            `/api/group_help/claims/${encodeURIComponent(cl.claim_id)}/resolve`,
            payload,
            { token: currentToken() }
          );
          const json = res.data || {};
          if (res.ok && json.status === 'success') {
            if (json.viewer_guard) applyViewerGuard(json.viewer_guard);
            const curList = pendingClaimsForGroup(gid).filter(it => it.claim_id !== cl.claim_id);
            const nextMap = { ...pendingClaimsByGroup.value };
            if (curList.length > 0) {
              nextMap[gid] = curList;
            } else {
              delete nextMap[gid];
            }
            pendingClaimsByGroup.value = nextMap;
            let remainingPending = 0;
            Object.keys(nextMap).forEach(k => {
              if (Array.isArray(nextMap[k])) remainingPending += nextMap[k].length;
            });
            viewerGuard.value = {
              ...viewerGuard.value,
              pending_owner_claims_count: remainingPending,
            };
            if (json.data) {
              upsertMyGroup(json.data, false);
              if (selectedGroup.value && selectedGroup.value.group_order_id === gid) {
                selectedGroup.value = json.data;
              }
            }
            if (liveClaimBanner.value && liveClaimBanner.value.claim_id === cl.claim_id) {
              liveClaimBanner.value = null;
            }
            m.visible = false;
            managePendingPoll();
            showToast(json.message || '处理成功！', 3200);
          } else {
            showToast((json && (json.error_msg || json.detail)) || '处理失败，请稍后重试', 3400);
          }
        } catch (_) {
          showToast('网络异常，请稍后重试');
        } finally {
          m.submitting = false;
        }
      };

      // ==================== 状态反馈 & 防恶意下架门禁 & 首次诚信提醒 ====================
      const requestFeedback = (action, remainPeople = null) => {
        if (!selectedGroup.value || submittingFeedback.value) return;
        const gid = selectedGroup.value.group_order_id;
        if (action === 'joined_one' && hasJoinedGroup(gid)) {
          showToast('您已反馈过参团，无需重复点击');
          return;
        }
        if (
          !isMyOwnGroup(gid, selectedGroup.value) &&
          (action === 'joined_one' || action === 'mark_full' || action === 'mark_expired') &&
          !hasClickedGroup(gid)
        ) {
          showToast('请先点击底部按钮去拼多多查看，参团后再来反馈', 3200);
          return;
        }
        const isTakedown =
          action === 'mark_full' ||
          action === 'mark_expired' ||
          (action === 'set_remain' && remainPeople !== null && Number(remainPeople) <= 0) ||
          (action === 'joined_one' && Number(selectedGroup.value.remain_people) <= 1);

        if (isTakedown && !isMyOwnGroup(gid, selectedGroup.value)) {
          if (viewerGuard.value.logged_in && viewerGuard.value.can_takedown === false) {
            showToast(viewerGuard.value.reason || '暂不可标记他人拼团下架（参团和发团不受影响）', 3600);
            return;
          }

          let hasAcked = false;
          try {
            hasAcked = global.localStorage.getItem(scopedStorageKey(CREDIT_WARN_ACK_KEY)) === '1';
          } catch (_) {}

          if (!hasAcked) {
            creditWarnModal.value = {
              visible: true,
              pendingAction: action,
              pendingRemain: remainPeople,
            };
            return;
          }
        }
        submitFeedback(action, remainPeople);
      };

      const cancelCreditWarn = () => {
        creditWarnModal.value = {
          visible: false,
          pendingAction: '',
          pendingRemain: null,
        };
      };

      const confirmCreditWarnAndSubmit = () => {
        const { pendingAction, pendingRemain } = creditWarnModal.value;
        try {
          global.localStorage.setItem(scopedStorageKey(CREDIT_WARN_ACK_KEY), '1');
        } catch (_) {}
        cancelCreditWarn();
        if (pendingAction) {
          submitFeedback(pendingAction, pendingRemain);
        }
      };

      const submitFeedback = async (action, remainPeople = null) => {
        if (!selectedGroup.value || submittingFeedback.value) return;
        const gid = selectedGroup.value.group_order_id;
        submittingFeedback.value = true;
        try {
          const res = await api.post(
            `/api/group_help/feedback/${encodeURIComponent(gid)}`,
            buildFeedbackPayload(gid, action, remainPeople),
            { token: currentToken() }
          );
          const json = res.data || {};
          if (res.ok && json.status === 'success') {
            captureAccountToken(json);
          }
          if (json && json.viewer_guard) {
            applyViewerGuard(json.viewer_guard);
          }
          if (res.status === 401 || (json && json.error_code === 'auth_required')) {
            clearExpiredAuth();
            showToast('状态同步异常，请刷新页面后重试', 3200);
            return;
          }
          if (res.ok && json.status === 'success' && json.data) {
            if (action === 'joined_one') {
              const nextJoined = { ...joinedGroupIds.value, [gid]: true };
              joinedGroupIds.value = nextJoined;
              persistJoinedGroups(nextJoined);
            } else if (action === 'set_remain') {
              const nextJoined = { ...joinedGroupIds.value };
              delete nextJoined[gid];
              joinedGroupIds.value = nextJoined;
              persistJoinedGroups(nextJoined);
            }
            selectedGroup.value = json.data;
            syncGroupPageTitle(selectedGroup.value);
            if (isMyOwnGroup(gid)) {
              upsertMyGroup(json.data, false);
            }
            const idx = items.value.findIndex(it => it.group_order_id === gid);
            if (idx !== -1) {
              if (json.data.group_status !== 'active') {
                items.value.splice(idx, 1);
              } else {
                items.value[idx] = json.data;
              }
            } else if (json.data.group_status === 'active' && filterMode.value !== 'mine') {
              fetchGroups(true);
            }
            if (json.penalized_saboteur) {
              showToast('✅ 已恢复上架大厅！系统已记录对方的误标行为', 3600);
            } else if (action === 'mark_full' && Number(json.pending_refund_cards || 0) > 0) {
              showToast(
                `已标记满员，未发出的 ${Number(json.pending_refund_cards)} 张必成卡将在 30 分钟补领期后自动退回`,
                3600
              );
            } else if (Number(json.refunded_cards || 0) > 0) {
              showToast(`状态已更新，未发出的 ${Number(json.refunded_cards)} 张必成卡已自动退回`, 3400);
            } else {
              showToast(
                action === 'set_remain'
                  ? `已更新为还差 ${json.data.remain_people} 人！`
                  : '状态已更新，感谢反馈！'
              );
            }
            // 若该团已满或已失效下架，自动收起详情抽屉方便用户继续看其他团
            if (json.data.group_status !== 'active') {
              closeDetail();
            }
          } else {
            showToast((json && json.error_msg) || '反馈失败', 3400);
          }
        } catch (_) {
          showToast('网络异常');
        } finally {
          submittingFeedback.value = false;
        }
      };

      const requestMyGroupTakedown = item => {
        if (!item || !item.group_order_id) return;
        if (item.group_status === 'expired' || item.remaining_seconds <= 0) {
          showToast('该拼团已到期失效，无需下架');
          refreshMyCenter(false);
          return;
        }
        const hasCardsOrPending =
          Number(item.escrow_cards || 0) > 0 || pendingClaimsForGroup(item.group_order_id).length > 0;
        openActionDialog({
          kind: 'takedown_confirm',
          title: '确认将该团设为已满下架？',
          body: hasCardsOrPending
            ? '下架后大厅不再展示，没发完的必成卡会先为刚拼单的拼友保留 30 分钟补领期，到期后自动退回。'
            : '下架后大厅不再展示，如未拼满 24 小时内可随时恢复。',
          cancelText: '先不下了',
          confirmText: '确认已满下架',
          payload: { ...item },
        });
      };

      const quickMyGroupTakedown = async item => {
        if (!item || !item.group_order_id) return;
        if (item.group_status === 'expired' || item.remaining_seconds <= 0) {
          showToast('该拼团已到期失效，无需下架');
          refreshMyCenter(false);
          return;
        }
        try {
          const res = await api.post(
            `/api/group_help/feedback/${encodeURIComponent(item.group_order_id)}`,
            buildFeedbackPayload(item.group_order_id, 'mark_full'),
            { token: currentToken() }
          );
          const json = res.data || {};
          if (json && json.viewer_guard) applyViewerGuard(json.viewer_guard);
          if (res.ok && json.status === 'success' && json.data) {
            upsertMyGroup(json.data, false);
            const idx = items.value.findIndex(it => it.group_order_id === item.group_order_id);
            if (idx !== -1) items.value.splice(idx, 1);
            if (selectedGroup.value && selectedGroup.value.group_order_id === item.group_order_id) {
              closeDetail();
            }
            const refunded = Number(json.refunded_cards ?? -1);
            const pendingRefund = Number(json.pending_refund_cards || 0);
            if (refunded > 0) {
              showToast(`已将该团下架，未发出的 ${refunded} 张必成卡已自动退回`);
            } else if (pendingRefund > 0) {
              showToast(
                `已将该团下架，未发出的 ${pendingRefund} 张必成卡将在 30 分钟补领期后自动退回`,
                3600
              );
            } else if (refunded < 0 && Number(item.escrow_cards || 0) > 0 && Number(json.data.escrow_cards || 0) === 0) {
              showToast('已将该团下架，未发出的必成卡已自动退回');
            } else {
              showToast('已将该团下架');
            }
          } else {
            showToast((json && json.error_msg) || '操作失败');
            refreshMyCenter(false);
          }
        } catch (_) {
          showToast('操作失败');
        }
      };

      const quickMyGroupRelist = async item => {
        if (!item || !item.group_order_id) return;
        if (item.remaining_seconds <= 0) {
          showToast('该拼团已超过24小时有效期失效，无法重新上架');
          refreshMyCenter(false);
          return;
        }
        const targetRemain =
          item.remain_people > 0
            ? item.remain_people
            : Math.max(1, Number(item.pre_takedown_remain || 1));
        try {
          const res = await api.post(
            `/api/group_help/feedback/${encodeURIComponent(item.group_order_id)}`,
            buildFeedbackPayload(item.group_order_id, 'set_remain', targetRemain),
            { token: currentToken() }
          );
          const json = res.data || {};
          if (json && json.viewer_guard) applyViewerGuard(json.viewer_guard);
          if (res.ok && json.status === 'success' && json.data) {
            upsertMyGroup(json.data, false);
            if (selectedGroup.value && selectedGroup.value.group_order_id === item.group_order_id) {
              selectedGroup.value = json.data;
              syncGroupPageTitle(selectedGroup.value);
            }
            const hallIdx = items.value.findIndex(it => it && it.group_order_id === item.group_order_id);
            if (hallIdx !== -1) {
              items.value[hallIdx] = json.data;
            } else if (filterMode.value !== 'mine') {
              fetchGroups(true);
            }
            if (json.penalized_saboteur) {
              showToast(
                `✅ 已恢复上架（差${json.data.remain_people}人），系统已记录对方的误标行为`,
                3600
              );
            } else {
              showToast(`已恢复上架大厅展示（差${json.data.remain_people}人）`);
            }
          } else {
            showToast((json && json.error_msg) || '该拼团已失效，无法恢复上架');
            refreshMyCenter(false);
          }
        } catch (_) {
          showToast('操作失败');
        }
      };

      // ==================== 分享直达链接自动展开详情 + 返回自动恢复反馈抽屉 + 已拼满留存引导 ====================
      const refreshSingleGroupSilently = async gid => {
        if (!gid) return;
        try {
          const res = await api.get(`/api/group_help/detail/${encodeURIComponent(gid)}`, {
            token: currentToken(),
          });
          if (!res.ok) return;
          const json = res.data || {};
          if (json && json.status === 'success' && json.data) {
            if (json.my_claim && json.my_claim.group_order_id) {
              mergeSubmittedClaim(json.my_claim);
            }
            if (selectedGroup.value && selectedGroup.value.group_order_id === gid) {
              selectedGroup.value = json.data;
              syncGroupPageTitle(selectedGroup.value);
            }
            const idx = items.value.findIndex(it => it.group_order_id === gid);
            if (idx !== -1) {
              if (json.data.group_status === 'active' && Number(json.data.remain_people) > 0) {
                items.value[idx] = json.data;
              } else {
                items.value.splice(idx, 1);
              }
            }
          }
        } catch (_) {}
      };

      const maybePromptReturnClaim = returned => {
        if (!returned || !returned.gid) return false;
        if (hasBlockingModalOpen() || helpModal.value.visible) {
          return false;
        }
        const g = returned.snapshot || items.value.find(it => it && it.group_order_id === returned.gid);
        if (!g || isMyOwnGroup(g.group_order_id, g)) return false;
        if (effectiveClaimRewardCards(g) <= 0) return false;
        if (myClaimForGroup(g.group_order_id) || hasClaimedGroup(g.group_order_id)) return false;
        if (g.group_status === 'expired' || Number(g.remaining_seconds || 0) <= 0) return false;
        returnClaimModal.value = {
          visible: true,
          group: { ...g },
        };
        return true;
      };

      const tryPromptAndConsumeReturnClaim = returned => {
        if (!returned || !returned.gid) return false;
        if (hasBlockingModalOpen() || helpModal.value.visible) {
          return false;
        }
        const shown = maybePromptReturnClaim(returned);
        consumeReturnGroup();
        return shown;
      };

      const closeReturnClaimModal = () => {
        consumeReturnGroup();
        returnClaimModal.value = { visible: false, group: null };
      };

      const confirmReturnClaimModal = () => {
        consumeReturnGroup();
        const g = returnClaimModal.value.group;
        returnClaimModal.value = { visible: false, group: null };
        if (g) {
          requestClaimHelpCard(g);
        }
      };

      const restoreReturnedGroupDetail = async returned => {
        if (!returned || !returned.gid) return;
        if (returned.snapshot && returned.snapshot.group_order_id === returned.gid) {
          openDetail(returned.snapshot);
        }
        let latestGroup = returned.snapshot || null;
        try {
          const res = await api.get(`/api/group_help/detail/${encodeURIComponent(returned.gid)}`, {
            token: currentToken(),
          });
          if (res.ok) {
            const json = res.data || {};
            if (json && json.status === 'success' && json.data) {
              if (json.my_claim && json.my_claim.group_order_id) {
                mergeSubmittedClaim(json.my_claim);
              }
              latestGroup = json.data;
              openDetail(json.data);
            }
          }
        } catch (_) {}
        if (latestGroup) {
          tryPromptAndConsumeReturnClaim({ ...returned, snapshot: latestGroup });
        } else {
          consumeReturnGroup();
        }
      };

      const openDeepLinkedGroup = async (gid, fromModalHistory = false) => {
        if (!/^(?:\d{15,24}|tok_[A-Za-z0-9]{6,28})$/.test(gid)) {
          try {
            if (global.history && typeof global.history.replaceState === 'function') {
              global.history.replaceState(null, '', '/group_help');
            }
          } catch (_) {}
          showToast('拼团链接格式无效，已为您展示大厅最新拼团', 3200);
          return;
        }
        const pendingReturn = peekReturnGroup();
        const clearDeepLinkUrl = () => {
          try {
            if (global.history && typeof global.history.replaceState === 'function') {
              global.history.replaceState(null, '', '/group_help');
            }
          } catch (_) {}
        };
        try {
          const res = await api.get(`/api/group_help/detail/${encodeURIComponent(gid)}`, {
            token: currentToken(),
          });
          const json = res.data || {};
          if (res.ok && json && json.status === 'success' && json.data) {
            const d = json.data;
            if (json.my_claim && json.my_claim.group_order_id) {
              mergeSubmittedClaim(json.my_claim);
            }
            if (
              d.parse_status === 'parsed' &&
              Number(d.remaining_seconds) > 0 &&
              ((d.group_status === 'active' && Number(d.remain_people) > 0) ||
                isMyOwnGroup(d.group_order_id, d) ||
                effectiveClaimRewardCards(d) > 0 ||
                Boolean(json.my_claim))
            ) {
              if (fromModalHistory) {
                pushedHistoryCount = Math.max(pushedHistoryCount, 1);
                selectedGroup.value = { ...d };
                setBodyScrollLock(true);
                syncGroupPageTitle(selectedGroup.value);
                if (!isMyOwnGroup(selectedGroup.value.group_order_id, selectedGroup.value)) {
                  recDeals.matchForGroup(selectedGroup.value);
                } else {
                  recDeals.clearSimilar();
                }
              } else {
                clearDeepLinkUrl();
                openDetail(d);
              }
              if (pendingReturn && pendingReturn.gid === gid) {
                tryPromptAndConsumeReturnClaim({ ...pendingReturn, snapshot: d });
              }
              return;
            }
            if (pendingReturn && pendingReturn.gid === gid) {
              consumeReturnGroup();
            }
            clearDeepLinkUrl();
            showToast('该拼团刚刚拼满或已结束，快看看大厅其他正在凑人的好价拼团吧！', 3800);
            return;
          }
          if (res.status === 404) {
            if (pendingReturn && pendingReturn.gid === gid) {
              consumeReturnGroup();
            }
            clearDeepLinkUrl();
            showToast('该拼团刚刚拼满或已结束，快看看大厅其他正在凑人的好价拼团吧！', 3800);
            return;
          }
          showToast('网络波动，请刷新页面重试', 3600);
        } catch (_) {
          showToast('网络波动，请刷新页面重试', 3600);
        }
      };

      const syncScopeIfChanged = () => {
        if (!syncScopeTransition()) return false;
        fetchGroups(true);
        if (currentToken() || Object.keys(buildOwnerTokensMap()).length > 0) {
          refreshMyCenter(false);
        }
        return true;
      };

      const refreshCurrentView = () => {
        if (syncScopeIfChanged()) return;
        if (!selectedGroup.value) {
          try {
            const params = new URLSearchParams((global.location && global.location.search) || '');
            const pendingGid = String(params.get('gid') || '').trim();
            if (pendingGid) {
              openDeepLinkedGroup(pendingGid, false);
            }
          } catch (_) {}
        }
        if (filterMode.value === 'mine') {
          refreshMyGroups(true);
        } else {
          fetchGroups(true);
        }
      };

      const onWindowStorage = ev => {
        if (!ev || !ev.key || ev.key === 'easy_shop_token' || ev.key === 'pdd_gh_account_token_v1') {
          syncScopeIfChanged();
        }
      };

      const onDocumentVisibilityChange = () => {
        if (global.document && global.document.hidden) {
          lastHiddenAt = Date.now();
          clearAppFallbackTimer();
          managePendingPoll();
          return;
        }
        if (syncScopeIfChanged()) {
          lastHiddenAt = 0;
          return;
        }
        managePendingPoll();
        if (currentToken()) {
          refreshMyCenter(true);
        }
        const peeked = peekReturnGroup();
        if (peeked && peeked.gid) {
          const awayMs = lastHiddenAt > 0
            ? (Date.now() - lastHiddenAt)
            : (Date.now() - Number(peeked.ts || 0));
          lastHiddenAt = 0;
          if (awayMs >= RETURN_POPUP_MIN_AWAY_MS) {
            tryPromptAndConsumeReturnClaim(peeked);
          }
        } else {
          lastHiddenAt = 0;
        }
      };

      const onWindowPageShow = event => {
        clearAppFallbackTimer();
        if (event && event.persisted) {
          if (syncScopeIfChanged()) {
            return;
          }
          const returned = peekReturnGroup();
          if (returned && returned.gid) {
            restoreReturnedGroupDetail(returned);
          } else if (selectedGroup.value && selectedGroup.value.group_order_id) {
            refreshSingleGroupSilently(selectedGroup.value.group_order_id);
          }
          if (currentToken()) {
            refreshMyCenter(true);
          }
        }
      };

      const resolveGroupThumbUrl = item => {
        if (!item || typeof item !== 'object') return '';
        const url = String(item.poster_url || item.hd_thumb_url || '').trim();
        if (!url || failedThumbUrls.value[url]) return '';
        return url;
      };

      const onGroupThumbError = url => {
        const clean = String(url || '').trim();
        if (!clean || failedThumbUrls.value[clean]) return;
        failedThumbUrls.value = { ...failedThumbUrls.value, [clean]: true };
      };

      const onDealImageError = ev => {
        try {
          const img = ev && ev.target;
          if (!img || img.dataset.fallbackApplied === '1') return;
          img.dataset.fallbackApplied = '1';
          img.src = DEAL_FALLBACK_IMG;
        } catch (_) {}
      };

      onMounted(() => {
        global.addEventListener('popstate', onWindowPopState);
        global.addEventListener('keydown', onWindowKeyDown);
        global.addEventListener('pagehide', clearAppFallbackTimer);
        global.addEventListener('pageshow', onWindowPageShow);
        global.addEventListener('storage', onWindowStorage);
        if (global.document && typeof global.document.addEventListener === 'function') {
          global.document.addEventListener('visibilitychange', onDocumentVisibilityChange);
        }
        let deepGid = '';
        let initialTab = '';
        let fromModalHistory = false;
        try {
          const params = new URLSearchParams((global.location && global.location.search) || '');
          const inv = String(params.get('invite_code') || '').trim();
          if (/^[A-Za-z0-9_-]{3,32}$/.test(inv)) {
            session.savePendingInvite(inv);
          }
          deepGid = String(params.get('gid') || '').trim();
          initialTab = String(params.get('tab') || '').trim();
          fromModalHistory = Boolean(global.history && global.history.state && global.history.state.ghModal);
        } catch (_) {}
        let hadLegacyGuestToken = false;
        try {
          hadLegacyGuestToken = Boolean(
            global.localStorage &&
            !global.localStorage.getItem('easy_shop_token') &&
            String(global.localStorage.getItem('pdd_gh_account_token_v1') || '').trim()
          );
        } catch (_) {}
        currentToken();
        if (hadLegacyGuestToken) {
          migrateUnscopedGuestStorageToCurrentScope();
        }
        reloadScopedState(false);
        if (initialTab === 'mine') {
          filterMode.value = 'mine';
        }
        syncSsrSnapshotVisibility();
        fetchGroups(true);
        if (deepGid) {
          openDeepLinkedGroup(deepGid, fromModalHistory);
        } else {
          const returned = peekReturnGroup();
          if (returned && returned.gid) {
            restoreReturnedGroupDetail(returned);
          } else if (initialTab !== 'mine' && !hasAckedOnboarding()) {
            openMandatoryOnboarding();
          }
        }
        if (hasLocalPending()) {
          refreshMyGroups(false, true);
        }
        if (currentToken() || Object.keys(buildOwnerTokensMap()).length > 0) {
          refreshMyCenter(false);
        }
      });

      onUnmounted(() => {
        global.removeEventListener('popstate', onWindowPopState);
        global.removeEventListener('keydown', onWindowKeyDown);
        global.removeEventListener('pagehide', clearAppFallbackTimer);
        global.removeEventListener('pageshow', onWindowPageShow);
        global.removeEventListener('storage', onWindowStorage);
        if (global.document && typeof global.document.removeEventListener === 'function') {
          global.document.removeEventListener('visibilitychange', onDocumentVisibilityChange);
        }
        clearAppFallbackTimer();
        clearCenterPoll();
        if (focusSearchTimer) {
          global.clearTimeout(focusSearchTimer);
          focusSearchTimer = null;
        }
        if (pollTimer) global.clearInterval(pollTimer);
        setBodyScrollLock(false);
        browser.dispose();
      });

      return {
        keyword,
        activeKeyword,
        filterMode,
        items,
        hasMore,
        localPendingCount,
        loading,
        listError,
        centerError,
        failedThumbUrls,
        resolveGroupThumbUrl,
        onGroupThumbError,
        submittingFeedback,
        submittingReward,
        myGroups,
        sortedMyGroups,
        pendingClaimsByGroup,
        pendingOwnerClaimsList,
        mySubmittedClaims,
        myActionableRejectedClaimsList,
        hallOwnGroups,
        activeUnboostedOwnGroup,
        mineSubTab,
        switchMineSubTab,
        openMyGroupsFromHall,
        scrollToEveryoneHall,
        isRejectedClaimDismissed,
        isClaimSettledForView,
        dismissRejectedClaimAlert,
        dismissClaimFromResultModal,
        pendingOwnerClaimsCount,
        selectedGroup,
        copiedGroupId,
        manualCopyPendingGid,
        showRawToken,
        toggleRawToken,
        fullPosterUrl,
        toastMsg,
        fileInputRef,
        searchInputRef,
        focusHallSearch,
        viewerGuard,
        isMyOwnGroup,
        isTakedownBlockedForSelected,
        hasNotClickedSelected,
        isJoinedBtnDisabled,
        canWakeNativeApp,
        helpModal,
        creditWarnModal,
        DEAL_FALLBACK_IMG,
        claimModal,
        returnClaimModal,
        claimResultModal,
        nickModal,
        rewardConfirmModal,
        actionDialog,
        liveClaimBanner,
        resolveClaimModal,
        openActionDialog,
        closeActionDialog,
        confirmActionDialog,
        copyActionDialogValue,
        copyAppealSummary,
        dismissLiveClaimBanner,
        openMineFromLiveBanner,
        formatConfirmedHelperLabel,
        openClaimModal,
        openPendingNickEditModal,
        proceedClaimConfirmStep,
        backToClaimInputStep,
        closeClaimModal,
        requestClaimHelpCard,
        submitClaimHelpCard,
        closeReturnClaimModal,
        confirmReturnClaimModal,
        acknowledgeClaimResultModal,
        handleActionFromClaimResult,
        goBoostOwnGroupFromResult,
        goMineClaimsFromResult,
        openSupportAppealModal,
        resubmitRejectedClaimFromCenter,
        openNickModal,
        closeNickModal,
        submitNickModal,
        needCardsForTier,
        isFirstCardBoostEligible,
        nextBoostTier,
        boostActionMeta,
        hallCardCtaText,
        boostStatusText,
        effectiveClaimRewardCards,
        requestSetGroupReward,
        openGroupInPddToVerify,
        goToHallForCards,
        closeRewardConfirmModal,
        confirmSetGroupReward,
        pendingClaimsForGroup,
        formatClockTime,
        claimStatusText,
        requestResolveClaim,
        closeResolveClaimModal,
        confirmResolveClaim,
        goToMineFromDetailBoost,
        refreshMyCenter,
        uploadResultModal,
        hasJoinedGroup,
        hasClickedGroup,
        hasClaimedGroup,
        getClaimStatus,
        myClaimForGroup,
        formatRemaining,
        statusBadgeText,
        isLocalUserGroup,
        myGroupStatusText,
        myGroupStatusClass,
        fetchGroups,
        refreshCurrentView,
        refreshMyGroups,
        removeMyGroup,
        requestMyGroupTakedown,
        quickMyGroupTakedown,
        quickMyGroupRelist,
        onDealImageError,
        onSearchKeydownEnter,
        onSearch,
        clearSearch,
        switchFilter,
        triggerUpload,
        onFileSelected,
        openDetail,
        closeDetail,
        openFullPoster,
        closeFullPoster,
        openPosterAndRecord,
        openHelpGuide,
        closeHelpGuide,
        ONBOARDING_TOTAL_STEPS,
        ONBOARDING_ACK_VERSION,
        completeOnboardingGuide,
        firstPosterExampleUrl,
        goSeeOthersExample,
        reuploadFromHelp,
        openUploadResultModal,
        closeUploadResultModal,
        ecoShareModal,
        isWeChatEnv,
        buildEcosystemShareText: ecoShare.buildShareText,
        openEcoShareModal: ecoShare.open,
        closeEcoShareModal: ecoShare.close,
        viewGroupFromEcoShareModal: ecoShare.viewPublishedGroup,
        copyEcoShareInvite: ecoShare.copyInvite,
        recommendedDeals: recDeals.list,
        recommendedLoading: recDeals.loading,
        similarDeals: recDeals.similarList,
        similarDealsGroupId: recDeals.similarGroupId,
        similarDealsQuery: recDeals.similarQuery,
        similarDealsBanner: recDeals.similarBanner,
        matchSimilarDealsForGroup: recDeals.matchForGroup,
        clearSimilarDeals: recDeals.clearSimilar,
        openRecommendedDeal: recDeals.openDeal,
        buildHomeSearchUrl: recDeals.buildHomeSearchUrl,
        formatMoney: formatMoneySafe,
        goodsKey: goodsKeySafe,
        textSubmitModal,
        textGuideTitle,
        openTextSubmitModal,
        closeTextSubmitModal,
        toggleTextGuide,
        openTextGuideInline,
        clearTextShareInput,
        switchTextModalToPoster,
        openTextGuideFromPublish,
        switchHelpModalToText,
        posterUploadEnabled,
        openPublishEntry,
        publishChoiceVisible,
        openPublishChoiceModal,
        closePublishChoiceModal,
        choosePublishByText,
        choosePublishByPoster,
        openPosterGuideFromPublish,
        goSearchFromPublishChoice,
        onTextShareInput,
        onTextSharePaste,
        confirmTextShareStep,
        backToTextShareInput,
        toggleEditTextFields,
        canOfferBoostLink,
        toggleBoostLinkPanel,
        onExtraLinkInput,
        submitTextGroupForm,
        copyShareText,
        copyGroupToken,
        openPddHomeApp,
        confirmManualCopyAndGo,
        resolveH5JoinUrl,
        resolveAppWakeUrl,
        viewPublishedOwnGroup,
        sharePublishedOwnGroup,
        boostPublishedOwnGroup,
        shareGroup,
        chooseJoinMatchedGroup,
        choosePublishOwnGroup,
        onMyGroupCardClick,
        jumpToApp,
        jumpToGroupH5,
        onClaimNickEnter,
        onEditNickEnter,
        requestFeedback,
        cancelCreditWarn,
        confirmCreditWarnAndSubmit,
        submitFeedback,
      };
    },
  }).mount('#group-help-app');
})(window);

