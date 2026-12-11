// 拼多多多人团互助独立前端控制器 (零阻塞后台上传 + 本地缓存含失败记录 + 一键直达拼团页 + 返回自动展开状态反馈)
(function (global) {
  'use strict';
  const { createApp, ref, computed, onMounted, onUnmounted, watch } = global.Vue;
  const shop = global.EasyShop || {};

  const MY_GROUPS_STORAGE_KEY = 'pdd_gh_my_groups_v1';
  const CREDIT_WARN_ACK_KEY = 'pdd_gh_credit_ack_v1';
  const JOINED_GROUPS_KEY = 'pdd_gh_joined_gids_v1';
  const CLICKED_GROUPS_KEY = 'pdd_gh_clicked_gids_v1';
  const CLAIMED_GROUPS_KEY = 'pdd_gh_claimed_gids_v1';
  const PDD_NICK_STORAGE_KEY = 'pdd_gh_pdd_nick_v1';
  const HELP_CARD_INTRO_ACK_KEY = 'pdd_gh_card_intro_v1';
  const ONBOARDING_ACK_KEY = 'pdd_gh_onboarding_v1';
  const ONBOARDING_ACK_VERSION = '20261209-v4';
  const ONBOARDING_TOTAL_STEPS = 1;
  const RETURN_GROUP_SESSION_KEY = 'pdd_gh_return_group_v1';
  const ACKED_CLAIMS_STORAGE_KEY = 'pdd_gh_ack_claims_v1';
  const DISMISSED_CLAIMS_STORAGE_KEY = 'pdd_gh_dismissed_claims_v1';
  const ECO_SHARE_STATE_KEY = 'pdd_gh_eco_share_v1';
  const OFFICIAL_SUPPORT_WECHAT = 'easyeverything98';
  const ECO_SHARE_MIN_GAP_SEC = 3600;
  const RETURN_GROUP_LOCAL_TTL_MS = 2 * 60 * 60 * 1000;
  const RETURN_POPUP_MIN_AWAY_MS = 8000;
  const PLACEHOLDER_PDD_NICKS = new Set([
    '已拼', '拼了', '拼好', '拼好了', '拼完', '拼完了',
    '已参团', '参团', '参团了', '帮拼', '帮拼了',
    '完成', '已完成', '好了', '好的', 'ok', 'yes',
    '领卡', '必成卡', '谢谢', '测试', 'test',
    '随便', '无', '没有', '不知道',
    '123', '1234', '666', '888',
  ]);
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
  const DEFAULT_PAGE_TITLE = '拼多多多人团互助';
  const MAX_LOCAL_MY_GROUPS = 30;
  const REC_DEALS_LIMIT = 6;
  const REC_SEARCH_FETCH_LIMIT = 12;
  const SIMILAR_DEALS_LIMIT = 3;
  const LOCAL_MATCH_FETCH_LIMIT = 20;
  const MAX_SIMILAR_CACHE = 30;
  const PDD_FALLBACK_PAGE_SIZE = 10;
  const MAX_PDD_RP_PROBES = 5;

  const formatMoneySafe = shop.formatMoney || (v => {
    const n = Number(v);
    return (Number.isFinite(n) ? n : 0).toFixed(2);
  });
  const itemCodeSafe = shop.itemCode || (g => String((typeof g === 'string' ? g : g && g.item_code) || '').trim());
  const goodsKeySafe = shop.goodsKey || (g => itemCodeSafe(g));
  const buildDetailUrlSafe = shop.buildDetailUrl || (g => {
    const code = itemCodeSafe(g);
    return code ? `/detail?item=${encodeURIComponent(code)}` : '';
  });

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
      return `推荐一个免费拼多多多人团互助大厅（微信搜公众号「好价商品」也能进），搜同款或发团凑人都很快，顺手存一个备用 👉 ${shareUrl}`;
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
      modal.value.copied = true;
      return copyText(text, '🙏 太感谢你啦！分享文案已复制，直接发给朋友或微信群就行');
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

  // 独立子控制器 2：搜索与拼团详情站内同款单买好价推荐（有界缓存 + 故障隔离，失败静默降级）
  const INVALID_GROUP_NAME_RE = /正在识别|未识别|上传未成功|拼多多多人团商品|拼多多拼团商品|未知商品/;
  const PROMO_NOISE_RE = /拼多多|百亿补贴|多人团|官方正品|官方旗舰店|旗舰店|假一赔十|限时秒杀|限时特惠|秒杀|特惠|包邮|整箱|实惠装|家庭装|家用|热卖|爆款|正品保障|新品/gi;
  const SPEC_CHUNK_RE = /\d+(?:\.\d+)?\s*(?:[*×xX]\s*\d+(?:\.\d+)?\s*)?(?:(?:kg|ml|cm|mm|mah|g|l|w)(?![a-z])|[层抽包卷片支瓶罐盒袋桶斤两克升件个组箱提张米寸枚粒颗双条套只本节块]|毫升|英寸)/gi;
  const GENERIC_QUERY_STOP = new Set([
    '商品', '好物', '拼团', '拼多多', '百亿补贴', '零食', '食品',
    '水果', '日用品', '家居', '服饰', '数码', '家电', '美妆', '母婴',
  ]);

  function createRecommendedDealsController({ ref, computed, api, session, global }) {
    const list = ref([]);
    const loading = ref(false);
    const similarList = ref([]);
    const similarGroupId = ref('');
    const similarQuery = ref('');
    const similarSource = ref(''); // 'local' | 'pdd_exact' | 'pdd_exact_rp' | 'pdd_top' | 'pdd_top_rp' | ''
    const similarGroupPrice = ref(0);
    const similarBanner = computed(() => {
      const groupPrice = Number(similarGroupPrice.value || 0);
      const minDealPrice = Array.isArray(similarList.value) && similarList.value.length > 0
        ? Math.min(...similarList.value.map(d => Number(d && d.price) || Infinity))
        : Infinity;
      const isMarkedlyHigher =
        groupPrice > 0 && Number.isFinite(minDealPrice) && minDealPrice > groupPrice * 1.15;
      if (similarSource.value === 'pdd_exact_rp') {
        return {
          badge: '隐藏红包',
          title: '拼多多同款，不用拼团',
          sub: '点开领隐藏红包，',
          subHighlight: '实际付款比标价更便宜',
          isRp: true,
        };
      }
      if (similarSource.value === 'pdd_top_rp') {
        return {
          badge: '隐藏红包',
          title: '拼多多单买，不用拼团',
          sub: '点开领隐藏红包，',
          subHighlight: '实际付款比标价更便宜',
          isRp: true,
        };
      }
      if (isMarkedlyHigher) {
        return {
          badge: '单买备选',
          title: '同款/相关好物 · 可直接领券单买',
          sub: '不想等拼团，也可点开直接领券单买',
          subHighlight: '',
          isRp: false,
        };
      }
      if (similarSource.value === 'pdd_exact') {
        return { badge: '同款不用拼', title: '拼多多有同款，不用拼团', sub: '点开直接领券单买，不用等凑人', subHighlight: '', isRp: false };
      }
      if (similarSource.value === 'pdd_top') {
        return { badge: '单买推荐', title: '拼多多相关单买，不用拼团', sub: '点开直接领券单买，不用等凑人', subHighlight: '', isRp: false };
      }
      return { badge: '同款不用拼', title: '站内有同款商品，不用拼团', sub: '以下为同款单买优惠，点开直接领券买，不用等凑人', subHighlight: '', isRp: false };
    });
    const similarCache = new Map();
    let generation = 0;
    let lastKeyword = '';
    let similarGeneration = 0;

    const isSearchableKeyword = kw => {
      const s = String(kw || '').trim();
      if (!s || s.length > 60) return false;
      if (/[⇥⇤]|https?:\/\//i.test(s)) return false;
      if (/^(?:tok_[A-Za-z0-9]{6,28}|\d{15,24})$/i.test(s)) return false;
      return true;
    };

    const cleanGroupTitle = raw => {
      const s = String(raw || '').trim();
      if (!s || INVALID_GROUP_NAME_RE.test(s)) return '';
      return s
        .replace(/[【\[（(][^】\]）)]{1,24}[】\]）)]/g, ' ')
        .replace(PROMO_NOISE_RE, ' ')
        .replace(/[*×+＋/／,，、。·|]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
    };

    const stripSpecs = text =>
      String(text || '')
        .replace(SPEC_CHUNK_RE, ' ')
        .replace(/\s+/g, ' ')
        .trim();

    const truncateQuery = (text, maxLen = 20) => {
      const s = String(text || '').trim();
      if (s.length <= maxLen) return s;
      let cut = s.slice(0, maxLen);
      if (/[a-z0-9]/i.test(s[maxLen - 1] || '') && /[a-z0-9]/i.test(s[maxLen] || '')) {
        const lastSpace = cut.lastIndexOf(' ');
        if (lastSpace > 0) cut = cut.slice(0, lastSpace);
      }
      return cut.trim();
    };

    const isValidSimilarQuery = q => {
      if (!isSearchableKeyword(q)) return false;
      if (q.replace(/[^a-zA-Z\u4e00-\u9fff]/g, '').length < 2) return false;
      return !GENERIC_QUERY_STOP.has(q.toLowerCase());
    };

    const buildGroupSearchCandidates = groupData => {
      if (!groupData || typeof groupData !== 'object') return [];
      const rawKeywords = Array.isArray(groupData.keywords) ? groupData.keywords : [];
      const cleanKeywords = [];
      const seenKw = new Set();
      rawKeywords.forEach(raw => {
        const cleaned = String(raw || '')
          .replace(PROMO_NOISE_RE, ' ')
          .replace(/[*×+＋/／,，、。·|]+/g, ' ')
          .replace(/\s+/g, ' ')
          .trim();
        if (!cleaned || /^\d+$/.test(cleaned) || !isValidSimilarQuery(cleaned)) return;
        const key = cleaned.toLowerCase();
        if (!seenKw.has(key)) {
          seenKw.add(key);
          cleanKeywords.push(cleaned);
        }
      });

      const cleanName = cleanGroupTitle(groupData.goods_name);
      let primary = '';
      let usedKeywordsPrimary = false;
      if (cleanKeywords.length >= 2) {
        const k0 = cleanKeywords[0].toLowerCase();
        const k1 = cleanKeywords[1].toLowerCase();
        if (!k0.includes(k1) && !k1.includes(k0)) {
          primary = truncateQuery(`${cleanKeywords[0]} ${cleanKeywords[1]}`, 24);
          usedKeywordsPrimary = true;
        }
      }
      if (!primary && cleanName) {
        primary = cleanName.length <= 14 ? cleanName : truncateQuery(stripSpecs(cleanName) || cleanName, 20);
      }
      if (!primary && cleanKeywords.length >= 1) {
        primary = truncateQuery(cleanKeywords[0], 20);
        usedKeywordsPrimary = true;
      }

      const candidates = [];
      const seenCand = new Set();
      const pushCand = rawCand => {
        const c = String(rawCand || '').trim();
        if (!c || !isValidSimilarQuery(c)) return;
        const k = c.toLowerCase();
        if (!seenCand.has(k)) {
          seenCand.add(k);
          candidates.push(c);
        }
      };

      pushCand(primary);
      if (primary) {
        const strippedPrimary = truncateQuery(stripSpecs(primary), 20);
        if (strippedPrimary && strippedPrimary.toLowerCase() !== primary.toLowerCase()) {
          pushCand(strippedPrimary);
        } else if (usedKeywordsPrimary && cleanName) {
          const strippedName = truncateQuery(stripSpecs(cleanName), 20);
          if (strippedName) pushCand(strippedName);
        }
      }
      return candidates.slice(0, 2);
    };

    const extractCoreFilterTokens = text => {
      const matches = String(text || '').toLowerCase().match(/[\u4e00-\u9fff]+|[a-z0-9]+/g) || [];
      return matches.filter(tok => !/^\d+$/.test(tok) && tok.length >= 2);
    };

    const isSimilarDeal = (query, deal) => {
      if (!itemCodeSafe(deal)) return false;
      const dealText = `${deal.name || ''} ${deal.brand || ''}`.toLowerCase().trim();
      if (!dealText) return false;
      const tokens = extractCoreFilterTokens(query);
      if (tokens.length === 0) return false;
      return tokens.every(
        tok =>
          dealText.includes(tok) ||
          (/^[\u4e00-\u9fff]{4,}$/.test(tok) &&
            dealText.includes(tok.slice(0, 2)) &&
            dealText.includes(tok.slice(-2)))
      );
    };

    const isEligibleGroupHelpDeal = deal => {
      if (!itemCodeSafe(deal)) return false;
      const plat = String((deal && deal.platform) || '').trim().toLowerCase();
      if (plat === 'pdd') return deal.has_super_rp === true;
      return true;
    };

    const setSimilarCache = (key, val) => {
      if (!key) return;
      if (!similarCache.has(key) && similarCache.size >= MAX_SIMILAR_CACHE) {
        const oldestKey = similarCache.keys().next().value;
        if (oldestKey !== undefined) similarCache.delete(oldestKey);
      }
      similarCache.set(key, val);
    };

    const fetchGoodsList = async (kw, limit) => {
      try {
        const params = new URLSearchParams({
          platform: 'all',
          keyword: kw,
          sort_by: 'cost_performance',
          page: '1',
          page_size: String(limit),
        });
        const res = await api.get(`/api/goods/list?${params}`);
        const json = res && res.data ? res.data : {};
        if (res && res.ok && json.status === 'success' && Array.isArray(json.data)) {
          return { ok: true, items: json.data.filter(it => Boolean(itemCodeSafe(it))) };
        }
      } catch (_) {}
      return { ok: false, items: [] };
    };

    const fetchPddSearch = async kw => {
      try {
        const params = new URLSearchParams({
          platform: 'pdd',
          keyword: kw,
          page: '1',
          page_size: String(PDD_FALLBACK_PAGE_SIZE),
        });
        const res = await api.get(`/api/home/search?${params}`);
        const json = res && res.data ? res.data : {};
        if (res && res.ok && json.status === 'success' && Array.isArray(json.data)) {
          return { ok: true, items: json.data.filter(it => Boolean(itemCodeSafe(it))) };
        }
      } catch (_) {}
      return { ok: false, items: [] };
    };

    const probePddConvert = async deal => {
      const code = itemCodeSafe(deal);
      if (!code) return 'rejected';
      try {
        const res = await api.post('/api/promote/convert', { item_code: code });
        const json = res && res.data ? res.data : {};
        if (res && res.ok && json.status === 'success') {
          if (!json.is_fallback && String(json.link_type || '').includes('超级红包')) {
            return 'super_rp';
          }
          return 'normal';
        }
        if (res && res.status >= 400 && res.status < 500) {
          return 'rejected';
        }
      } catch (_) {}
      return 'error';
    };

    const pickFastestSuperRp = (probeList, gen) =>
      new Promise(resolve => {
        if (!probeList.length) {
          resolve(null);
          return;
        }
        let settled = false;
        let remaining = probeList.length;
        const normalResults = new Array(probeList.length).fill(null);
        let sawReachableNonRp = false;

        const finish = result => {
          if (settled) return;
          settled = true;
          resolve(result);
        };

        probeList.forEach((candItem, idx) => {
          probePddConvert(candItem).then(probeStatus => {
            if (settled) return;
            if (gen !== similarGeneration) {
              finish(null);
              return;
            }
            if (probeStatus === 'super_rp') {
              finish({ item: candItem, isSuperRp: true, cacheable: true });
              return;
            }
            if (probeStatus === 'normal') {
              normalResults[idx] = candItem;
              sawReachableNonRp = true;
            } else if (probeStatus === 'rejected') {
              sawReachableNonRp = true;
            }
            remaining -= 1;
            if (remaining <= 0) {
              finish({ item: normalResults.find(Boolean) || probeList[0], isSuperRp: false, cacheable: sawReachableNonRp });
            }
          });
        });
      });

    const clear = () => {
      generation += 1;
      lastKeyword = '';
      list.value = [];
      loading.value = false;
    };

    const clearSimilar = () => {
      similarGeneration += 1;
      similarGroupId.value = '';
      similarQuery.value = '';
      similarSource.value = '';
      similarGroupPrice.value = 0;
      similarList.value = [];
    };

    const search = async rawKeyword => {
      const kw = String(rawKeyword || '').trim();
      if (!isSearchableKeyword(kw)) {
        clear();
        return;
      }
      if (kw === lastKeyword && list.value.length > 0) return;

      const gen = ++generation;
      lastKeyword = kw;
      loading.value = true;
      try {
        const { items } = await fetchGoodsList(kw, REC_SEARCH_FETCH_LIMIT);
        if (gen !== generation) return;
        list.value = items.filter(isEligibleGroupHelpDeal).slice(0, REC_DEALS_LIMIT);
      } finally {
        if (gen === generation) {
          loading.value = false;
        }
      }
    };

    const matchForGroup = async groupData => {
      const ps = String((groupData && groupData.parse_status) || '').trim();
      if (!groupData || !groupData.group_order_id || ps === 'pending' || ps === 'uploading' || ps === 'failed') {
        return;
      }
      const gid = String(groupData.group_order_id).trim();
      if (!gid) return;

      const candidates = buildGroupSearchCandidates(groupData);
      const gen = ++similarGeneration;
      similarGroupId.value = gid;
      similarGroupPrice.value = Math.max(0, Number(groupData.group_price) || 0);
      if (candidates.length === 0) {
        similarQuery.value = '';
        similarSource.value = '';
        similarList.value = [];
        return;
      }

      const cacheKey = candidates[0].toLowerCase();
      if (similarCache.has(cacheKey)) {
        const cached = similarCache.get(cacheKey);
        similarList.value = cached.items;
        similarQuery.value = cached.query;
        similarSource.value = cached.source || '';
        return;
      }

      similarQuery.value = '';
      similarSource.value = '';
      similarList.value = [];
      let allOk = true;
      for (let i = 0; i < candidates.length; i += 1) {
        const cand = candidates[i];
        const { ok, items: rawItems } = await fetchGoodsList(cand, LOCAL_MATCH_FETCH_LIMIT);
        if (gen !== similarGeneration) return;
        allOk = allOk && ok;
        const matched = rawItems
          .filter(it => isEligibleGroupHelpDeal(it) && isSimilarDeal(cand, it))
          .slice(0, SIMILAR_DEALS_LIMIT);
        if (matched.length > 0) {
          setSimilarCache(cacheKey, { query: cand, items: matched, source: 'local' });
          similarList.value = matched;
          similarQuery.value = cand;
          similarSource.value = 'local';
          return;
        }
      }
      if (!allOk) return;

      const pddQuery = candidates[0];
      const { ok: pddOk, items: pddItems } = await fetchPddSearch(pddQuery);
      if (gen !== similarGeneration) return;
      if (pddOk && pddItems.length > 0) {
        const exactSet = new Set(pddItems.filter(it => candidates.some(c => isSimilarDeal(c, it))));
        const probeList = [
          ...pddItems.filter(it => exactSet.has(it)),
          ...pddItems.filter(it => !exactSet.has(it)),
        ].slice(0, MAX_PDD_RP_PROBES);
        const raceRes = await pickFastestSuperRp(probeList, gen);
        if (gen !== similarGeneration || !raceRes || !raceRes.item) return;
        const isExact = exactSet.has(raceRes.item);
        const src = isExact
          ? raceRes.isSuperRp
            ? 'pdd_exact_rp'
            : 'pdd_exact'
          : raceRes.isSuperRp
            ? 'pdd_top_rp'
            : 'pdd_top';
        const displayItem = raceRes.isSuperRp ? { ...raceRes.item, has_super_rp: true } : raceRes.item;
        if (raceRes.cacheable) {
          setSimilarCache(cacheKey, { query: pddQuery, items: [displayItem], source: src });
        }
        similarList.value = [displayItem];
        similarQuery.value = pddQuery;
        similarSource.value = src;
        return;
      }
      if (pddOk) {
        setSimilarCache(cacheKey, { query: '', items: [], source: '' });
      }
    };

    const openDeal = deal => {
      const code = itemCodeSafe(deal);
      if (!code) return;
      try {
        if (global.sessionStorage) {
          global.sessionStorage.setItem(
            `current_goods_summary:${session.scope()}:${code}`,
            JSON.stringify(deal)
          );
        }
      } catch (_) {}
      const targetUrl = buildDetailUrlSafe(code, { inviteCode: session.myInviteCode() });
      if (targetUrl && global.location) {
        global.location.href = targetUrl;
      }
    };

    const buildHomeSearchUrl = kw => {
      const clean = String(kw || '').trim();
      return clean ? `/?tab=home&keyword=${encodeURIComponent(clean)}` : '/?tab=home';
    };

    return {
      list,
      loading,
      search,
      clear,
      similarList,
      similarGroupId,
      similarQuery,
      similarSource,
      similarBanner,
      matchForGroup,
      clearSimilar,
      openDeal,
      buildHomeSearchUrl,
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
      const submittingFeedback = ref(false);

      const myGroups = ref([]);
      const joinedGroupIds = ref({});
      const clickedGroupIds = ref({});
      const claimedGroupIds = ref({});
      const dismissedRejectedClaims = ref({});
      const pendingClaimsByGroup = ref({});
      const mySubmittedClaims = ref([]);
      const mineSubTab = ref('claims'); // 'claims' | 'groups'
      let mineSubTabUserTouched = false;
      const showAllMyClaims = ref(false);
      const submittingReward = ref(false);
      const selectedGroup = ref(null);
      const copiedGroupId = ref('');
      const showRawToken = ref(false);
      const fullPosterUrl = ref('');
      const toastMsg = browser.toastMessage;
      const fileInputRef = ref(null);
      const searchInputRef = ref(null);

      const viewerGuard = ref({
        logged_in: false,
        uid: '',
        phone: '',
        can_takedown: false,
        strikes: 0,
        help_card_balance: 0,
        help_card_frozen: 0,
        has_used_help_card: false,
        pdd_nick: '',
        can_claim_help_card: true,
        pending_owner_claims_count: 0,
        reason: '',
      });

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

      const hasClaimedGroup = gid => {
        const cl = myClaimForGroup(gid);
        if (cl) {
          const st = getClaimStatus(cl);
          return st === 'pending' || st === 'confirmed';
        }
        return Boolean(gid && claimedGroupIds.value[gid]);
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
      const persistClaimedGroups = mapObj => persistKeyMap(CLAIMED_GROUPS_KEY, mapObj);
      const loadClaimedGroupsFromStorage = () => loadKeyMap(CLAIMED_GROUPS_KEY);
      const persistDismissedClaims = mapObj =>
        persistKeyMap(DISMISSED_CLAIMS_STORAGE_KEY, mapObj, v => String(v));
      const loadDismissedClaimsFromStorage = () => loadKeyMap(DISMISSED_CLAIMS_STORAGE_KEY);

      const loadSavedPddNick = () => {
        try {
          return String((global.localStorage && global.localStorage.getItem(scopedStorageKey(PDD_NICK_STORAGE_KEY))) || '').trim();
        } catch (_) {
          return '';
        }
      };

      const savePddNickToStorage = nick => {
        try {
          if (global.localStorage && nick) {
            global.localStorage.setItem(scopedStorageKey(PDD_NICK_STORAGE_KEY), String(nick).trim());
          }
        } catch (_) {}
      };

      const currentToken = () => String(session.token() || '').trim();

      let seenOwnerClaimIds = new Set();
      let prevSubmittedClaimStates = new Map();
      let centerHydrated = false;
      let pendingGuestOwnerTokens = {};

      const reloadScopedState = (resetCenter = true) => {
        removedLocalGids.clear();
        seenOwnerClaimIds = new Set();
        prevSubmittedClaimStates = new Map();
        centerHydrated = false;
        mineSubTabUserTouched = false;
        clearFastVerifyBurst();
        joinedGroupIds.value = loadJoinedGroupsFromStorage();
        clickedGroupIds.value = loadClickedGroupsFromStorage();
        claimedGroupIds.value = loadClaimedGroupsFromStorage();
        dismissedRejectedClaims.value = loadDismissedClaimsFromStorage();
        myGroups.value = loadMyGroupsFromStorage();
        ecoShare.seedFromMyGroups(myGroups.value);
        if (resetCenter) {
          pendingClaimsByGroup.value = {};
          mySubmittedClaims.value = [];
          liveClaimBanner.value = null;
          claimResultModal.value = { visible: false, kind: '', claim: null };
        }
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

      // 下架他人拼团未登录时的 10 秒快捷登录/注册弹窗（与主站账号完全互通）
      const authModal = ref({
        visible: false,
        isRegister: false,
        phone: '',
        password: '',
        submitting: false,
        errorMsg: '',
        pendingAction: '',
        pendingRemain: null,
        pendingReason: '', // 'takedown' | 'claim' | 'center' | 'boost'
        pendingGroup: null,
      });

      const authModalTitle = computed(() => {
        const reason = authModal.value.pendingReason;
        if (reason === 'claim') return '登录 / 注册后领必成卡';
        if (reason === 'boost' || reason === 'center') return '登录 / 注册账号';
        return '登录后提交状态';
      });

      const authModalDesc = computed(() => {
        const reason = authModal.value.pendingReason;
        if (reason === 'claim') {
          return '登录后保存必成卡（换手机不丢），以后自己发团用上大家抢着帮你拼：';
        }
        if (reason === 'boost' || reason === 'center') {
          return '登录后可保存必成卡，发团与帮拼记录换手机不丢：';
        }
        return '为防误标下架他人拼团，请先登录：';
      });

      const authModalSubmitText = computed(() => {
        if (authModal.value.submitting) return '提交中...';
        const reason = authModal.value.pendingReason;
        const reg = authModal.value.isRegister;
        if (reason === 'claim') return reg ? '注册并去领卡' : '登录并去领卡';
        if (reason === 'boost' || reason === 'center') return reg ? '新用户注册' : '立即登录';
        return reg ? '注册并提交' : '登录并提交';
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
        kind: '', // 'confirmed' | 'rejected' | 'hint_not_found'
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

      const helpCardIntroModal = ref({
        visible: false,
      });

      // 审核完成反馈 / 发现相同在拼商品选择弹窗
      const uploadResultModal = ref({
        visible: false,
        mode: '', // 'matched' | 'published'
        ownGroup: null,
        matchedGroup: null,
      });

      // 无图口令 / 官方链接直接发布弹窗
      const emptyAutoFilled = () => ({ goods_name: '', group_price: '', remain_people: null, total_people: '' });
      let lastAutoFilled = emptyAutoFilled();
      const textSubmitModal = ref({
        visible: false,
        step: 'input', // 'input' | 'confirm' | 'supplement'
        editingFields: false,
        supplementTip: '',
        share_text: '',
        goods_name: '',
        group_price: '',
        remain_people: 1,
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
      let focusSearchTimer = null;
      let fastBurstTimers = [];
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
          global.document.title = `【${rem}${price}】${shortName} - 多人团互助`;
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
      const recDeals = createRecommendedDealsController({ ref, computed, api, session, global });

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

      const closeTopmostModal = () => {
        if (fullPosterUrl.value) {
          fullPosterUrl.value = '';
          return 'history';
        }
        if (claimResultModal.value.visible) {
          return 'local';
        }
        if (authModal.value.visible) {
          authModal.value.visible = false;
          return 'local';
        }
        if (returnClaimModal.value.visible) {
          returnClaimModal.value.visible = false;
          return 'local';
        }
        if (actionDialog.value.visible && !actionDialog.value.submitting) {
          actionDialog.value.visible = false;
          return 'local';
        }
        if (resolveClaimModal.value.visible && !resolveClaimModal.value.submitting) {
          resolveClaimModal.value.visible = false;
          return 'local';
        }
        if (ecoShareModal.value.visible) {
          ecoShare.close();
          return 'local';
        }
        if (nickModal.value.visible && !nickModal.value.submitting) {
          nickModal.value.visible = false;
          return 'local';
        }
        if (rewardConfirmModal.value.visible && !rewardConfirmModal.value.submitting) {
          rewardConfirmModal.value.visible = false;
          return 'local';
        }
        if (claimModal.value.visible && !claimModal.value.submitting) {
          claimModal.value.visible = false;
          return 'history';
        }
        if (textSubmitModal.value.visible && !textSubmitModal.value.submitting) {
          textSubmitModal.value.visible = false;
          return 'history';
        }
        if (helpCardIntroModal.value.visible) {
          helpCardIntroModal.value.visible = false;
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
        if (helpModal.value.visible && !helpModal.value.mandatory) {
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
        closeTopmostModal();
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
        }
        myGroups.value = myGroups.value.filter(it => getRecordKey(it) !== key);
        saveMyGroupsToStorage(myGroups.value);
        showToast('已删除该条本地记录');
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

      const isJoinedBtnDisabled = group => {
        if (!group || submittingFeedback.value) return true;
        if (hasJoinedGroup(group.group_order_id)) return true;
        if (Number(group.remain_people) <= 1 && isTakedownBlockedForSelected.value) return true;
        return false;
      };

      const refreshMyGroups = async (showNotice = false, onlyPending = false) => {
        if (showNotice) {
          refreshMyCenter();
        }
        if (myGroups.value.length === 0) {
          if (showNotice) showToast('已同步最新状态');
          return;
        }
        const targets = myGroups.value.filter(it => {
          if (!it.group_order_id) return false;
          return onlyPending ? it.parse_status === 'pending' : true;
        });
        if (targets.length === 0) return;

        let newlyParsedGroup = null;
        let newlyFailedGroup = null;
        await Promise.all(
          targets.map(async item => {
            try {
              const res = await api.get(`/api/group_help/detail/${encodeURIComponent(item.group_order_id)}`);
              if (!res.ok) return;
              const json = res.data || {};
              if (json.status === 'success' && json.data) {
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
            const canShowModal =
              !textSubmitModal.value.visible &&
              !authModal.value.visible &&
              !uploadResultModal.value.visible;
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
            if (!textSubmitModal.value.visible && !authModal.value.visible && !uploadResultModal.value.visible) {
              openHelpGuide(newlyFailedGroup);
            } else {
              showToast('⚠️ 拼团图片未能通过核验，请点【我的团】查看原因', 3500);
            }
          } else if (showNotice) {
          showToast('已同步最新状态');
        }
        managePendingPoll();
      };

      const buildOwnerTokensMap = () => {
        const map = { ...pendingGuestOwnerTokens };
        myGroups.value.forEach(it => {
          if (it && it.group_order_id && it.owner_token) {
            map[String(it.group_order_id)] = String(it.owner_token);
          }
        });
        return map;
      };

      const clearMigratedGuestGroups = migratedGids => {
        try {
          if (!global.localStorage || !Array.isArray(migratedGids) || migratedGids.length === 0) return;
          const raw = global.localStorage.getItem(MY_GROUPS_STORAGE_KEY);
          if (!raw) return;
          const parsed = JSON.parse(raw);
          if (!Array.isArray(parsed)) return;
          const dropSet = new Set(migratedGids.map(x => String(x || '')));
          const kept = parsed.filter(it => !it || !dropSet.has(String(it.group_order_id || '')));
          global.localStorage.setItem(MY_GROUPS_STORAGE_KEY, JSON.stringify(kept));
        } catch (_) {}
      };

      const refreshMyCenter = async (fromPoll = false) => {
        const ownerTokens = buildOwnerTokensMap();
        const hasTokens = Object.keys(ownerTokens).length > 0;
        if (!currentToken() && !hasTokens) return;
        try {
          const res = await api.post(
            '/api/group_help/my_center',
            { owner_tokens: ownerTokens },
            { token: currentToken() }
          );
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.data) {
            const d = json.data;
            const snapshotGuestTokens = { ...pendingGuestOwnerTokens };
            const guestKeys = Object.keys(snapshotGuestTokens);
            if (d.viewer_guard) {
              applyViewerGuard(d.viewer_guard);
              if (d.viewer_guard.pdd_nick) {
                savePddNickToStorage(d.viewer_guard.pdd_nick);
              }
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
                        ? `✅ 已自动审核通过！+${cards} 张必成卡已到账，快去【我的】用上置顶`
                        : cl.auto_settled
                          ? `✅ 团长逾期未核对，系统已自动补发 +${cards} 张必成卡`
                          : `✅ 团长已核对通过！+${cards} 张必成卡已到账，快去【我的】用上置顶`,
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
                    auto_check_hint: String(cl.auto_check_hint || ''),
                  });
                }
              });
              prevSubmittedClaimStates = nextStates;
              mySubmittedClaims.value = d.my_submitted_claims;
              if (!mineSubTabUserTouched) {
                mineSubTab.value = resolveDefaultMineSubTab();
              }
              checkUnseenClaimResults(d.my_submitted_claims, oldPrevStates);
              const nextClaimed = { ...claimedGroupIds.value };
              d.my_submitted_claims.forEach(cl => {
                if (cl && cl.group_order_id) nextClaimed[cl.group_order_id] = 1;
              });
              claimedGroupIds.value = nextClaimed;
              persistClaimedGroups(nextClaimed);
            }
            if (Array.isArray(d.owner_groups)) {
              const existingGids = new Set(myGroups.value.map(it => it && it.group_order_id).filter(Boolean));
              d.owner_groups.forEach(og => {
                if (!og || !og.group_order_id) return;
                const guestOw = snapshotGuestTokens[og.group_order_id];
                const mergedOg = guestOw && !og.owner_token ? { ...og, owner_token: guestOw } : og;
                if (existingGids.has(og.group_order_id)) {
                  upsertMyGroup(mergedOg, false);
                } else if (
                  !removedLocalGids.has(og.group_order_id) &&
                  (Number(og.remaining_seconds || 0) > 0 ||
                    (nextPendingMap[og.group_order_id] &&
                      Array.isArray(nextPendingMap[og.group_order_id]) &&
                      nextPendingMap[og.group_order_id].length > 0))
                ) {
                  upsertMyGroup(mergedOg, false);
                }
              });
            }
            if (guestKeys.length > 0 && currentToken()) {
              clearMigratedGuestGroups(guestKeys);
              pendingGuestOwnerTokens = {};
            }
            centerHydrated = true;
            managePendingPoll();
          }
        } catch (_) {}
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
        loading.value = true;
        try {
          const offset = reset ? 0 : items.value.length;
          const apiFilter = filterMode.value === 'almost' ? 'almost' : 'active';
          const params = new URLSearchParams({
            keyword: activeKeyword.value,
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
            if (json.data.viewer_guard) {
              applyViewerGuard(json.data.viewer_guard);
            }
            syncSelectedGroup();
            managePendingPoll();
            if (reset) {
              if (activeKeyword.value) {
                recDeals.search(activeKeyword.value);
              } else {
                recDeals.clear();
              }
            }
          } else {
            showToast(json.error_msg || '加载列表失败');
          }
        } catch (_) {
          if (generation === listGeneration) {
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

      const managePendingPoll = () => {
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

        const hasOwnerWatch = myGroups.value.some(
          it =>
            it &&
            it.group_order_id &&
            ((it.group_status === 'active' &&
              Number(it.remaining_seconds || 0) > 0 &&
              Number(it.reward_per_helper || 0) > 0) ||
              pendingClaimsForGroup(it.group_order_id).length > 0)
        );
        const hasHelperPendingWatch = mySubmittedClaims.value.some(
          cl => cl && getClaimStatus(cl) === 'pending'
        );
        const shouldPollCenter =
          !isHidden &&
          (hasOwnerWatch || hasHelperPendingWatch || pendingOwnerClaimsCount.value > 0);
        if (shouldPollCenter && !centerPollTimer) {
          centerPollTimer = global.setInterval(() => {
            if (global.document && global.document.hidden) {
              global.clearInterval(centerPollTimer);
              centerPollTimer = null;
              return;
            }
            refreshMyCenter(true);
          }, 12000);
        } else if (!shouldPollCenter && centerPollTimer) {
          global.clearInterval(centerPollTimer);
          centerPollTimer = null;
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
        if (mode === 'mine') {
          liveClaimBanner.value = null;
          recDeals.clear();
          mineSubTabUserTouched = false;
          mineSubTab.value = resolveDefaultMineSubTab();
          refreshMyGroups(false, false);
          refreshMyCenter();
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
              if (!textSubmitModal.value.visible && !authModal.value.visible && !uploadResultModal.value.visible) {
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

      if (typeof watch === 'function') {
        watch(selectedGroup, val => {
          setBodyScrollLock(Boolean(val));
        });
      }

      const clearSelectedGroup = ({ popHistory = false, clearUrl = false } = {}) => {
        if (!selectedGroup.value) {
          setBodyScrollLock(false);
          return;
        }
        selectedGroup.value = null;
        copiedGroupId.value = '';
        showRawToken.value = false;
        setBodyScrollLock(false);
        syncGroupPageTitle(null);
        if (popHistory) {
          popModalHistorySilently();
        } else if (clearUrl) {
          clearDetailUrlIfNeeded();
        }
      };

      const openDetail = item => {
        if (!item) return;
        if (!selectedGroup.value) {
          pushModalHistory(item.group_order_id || '');
        }
        if (!selectedGroup.value || selectedGroup.value.group_order_id !== item.group_order_id) {
          copiedGroupId.value = '';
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
        recordClick(item.group_order_id);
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

        // 2. 还差人数：支持 "仅剩 1 个名额" / "还差 2 人" / "剩 1 人"
        const remainM = text.match(/(?:仅剩|还差|剩)\s*([0-9]{1,2})\s*(?:个名额|人)/);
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
        const buyM = text.match(/拼团购买\s*(.*?)(?:\.\.\.|…|[,，。\s]+(?:¥|￥|拼团价|实付|[0-9]+(?:\.[0-9]{1,2})?\s*元|[0-9]{1,2}\s*人团|仅剩|还差|剩)|$)/);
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
        const wasVisible = textSubmitModal.value.visible;
        lastAutoFilled = emptyAutoFilled();
        textSubmitModal.value = {
          visible: true,
          step: 'input',
          editingFields: false,
          supplementTip: '',
          share_text: '',
          goods_name: '',
          group_price: '',
          remain_people: 1,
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
        lastAutoFilled = emptyAutoFilled();
        const m = textSubmitModal.value;
        m.share_text = '';
        m.step = 'input';
        m.editingFields = false;
        m.supplementTip = '';
        m.goods_name = '';
        m.group_price = '';
        m.remain_people = 1;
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
        textSubmitModal.value.visible = false;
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

      const goSearchBeforeSubmit = () => {
        if (textSubmitModal.value.submitting) return;
        textSubmitModal.value.visible = false;
        focusHallSearch();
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

      const closeActionDialog = () => {
        if (actionDialog.value.submitting || !actionDialog.value.visible) return;
        const kind = actionDialog.value.kind;
        actionDialog.value.visible = false;
        if (kind === 'claim_success') {
          goToHallForCards();
        }
      };

      const copyActionDialogValue = () => {
        const val = String(actionDialog.value.copyValue || '').trim();
        if (!val) return null;
        actionDialog.value.copied = true;
        return copyShareText(val, `已复制客服微信号 ${val}，去微信添加并发送参团截图即可`);
      };

      const copyAppealSummary = () => {
        const txt = String(actionDialog.value.appealSummary || '').trim();
        if (!txt) return null;
        actionDialog.value.appealCopied = true;
        return copyShareText(txt, '已复制拼单信息，加微信后直接粘贴发给客服即可');
      };

      const confirmActionDialog = async () => {
        const d = actionDialog.value;
        if (d.submitting) return;
        if (d.kind === 'support_appeal') {
          copyActionDialogValue();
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
          lastAutoFilled = emptyAutoFilled();
          m.step = 'input';
          m.editingFields = false;
          m.supplementTip = '';
          m.goods_name = '';
          m.group_price = '';
          m.remain_people = 1;
          m.total_people = '';
          m.boostExpanded = false;
          m.extra_link = '';
          m.extraLinkStatus = 'empty';
          m.extraLinkHint = '';
          m.autoFilledTip = '';
          m.warningMsg = '';
          return;
        }
        m.warningMsg = detectLikelyWrongPddShare(raw);
        if (
          /⇥\s*[A-Za-z0-9]{6,28}\s*⇤/.test(raw) ||
          /group_order_id=/i.test(raw) ||
          /https?:\/\/file-link\.pinduoduo\.com\/[A-Za-z0-9]+/i.test(raw)
        ) {
          m.showGuide = false;
        }
        const parsed = smartParsePddShareText(raw);
        let filledCount = 0;
        [
          ['goods_name', parsed.goods_name || '', ''],
          ['group_price', parsed.group_price || '', ''],
          ['remain_people', parsed.remain_people || null, 1],
          ['total_people', parsed.total_people || '', ''],
        ].forEach(([key, parsedVal, defaultVal]) => {
          const cur = m[key];
          if (!cur || cur === defaultVal || cur === lastAutoFilled[key]) {
            m[key] = parsedVal || defaultVal;
            lastAutoFilled[key] = parsedVal;
            if (parsedVal) filledCount++;
          }
        });

        const priceNum = Number(m.group_price);
        const hasValidNameAndPrice =
          isValidGoodsTitle(m.goods_name) &&
          Number.isFinite(priceNum) &&
          priceNum > 0;
        if (m.step === 'confirm' && !hasValidNameAndPrice) {
          m.step = 'input';
          m.editingFields = false;
        }

        if (filledCount > 0 || (m.goods_name && m.group_price)) {
          const priceDisplay = m.group_price ? `¥${m.group_price}` : '';
          const remainDisplay = m.remain_people ? `差${m.remain_people}人` : '';
          m.autoFilledTip = `✨ 已为您自动识别商品信息${priceDisplay ? `（${priceDisplay}，${remainDisplay}）` : ''}，可直接核验上架！`;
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
        const hasPrice = Number.isFinite(priceNum) && priceNum > 0 && priceNum <= 50000;
        if (hasName && hasPrice) {
          f.step = 'confirm';
          f.editingFields = false;
          f.supplementTip = '';
        } else {
          const hasLink = /https?:\/\//i.test(f.share_text);
          f.step = 'supplement';
          f.editingFields = true;
          f.supplementTip =
            !hasName && !hasPrice
              ? (hasLink ? '链接不含商品名和价格，补填即可发布：' : '这条口令没带全商品名和价格，补填即可发布：')
              : !hasName
                ? '已识别价格，补填商品名称即可发布：'
                : '已识别商品名，补填拼团价即可发布：';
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
          f.step === 'confirm' &&
          !f.editingFields &&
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
        if (!Number.isFinite(priceNum) || priceNum <= 0 || priceNum > 50000) {
          f.step = 'supplement';
          f.editingFields = true;
          f.errorCode = 'invalid_field';
          f.errorMsg = '请填写正确的拼团价';
          return;
        }
        const remainNum = Number(f.remain_people);
        if (!Number.isInteger(remainNum) || remainNum < 1 || remainNum > 20) {
          f.step = 'supplement';
          f.editingFields = true;
          f.errorCode = 'invalid_field';
          f.errorMsg = '还差人数请填 1 到 20';
          return;
        }
        const totalNum = f.total_people ? Number(f.total_people) : 0;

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
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.data) {
            const ownerPatch = json.owner_token ? { owner_token: String(json.owner_token) } : {};
            upsertMyGroup({ ...json.data, ...ownerPatch }, true);
            f.visible = false;
            if (filterMode.value !== 'mine') {
              fetchGroups(true);
            }
            if (json.data.group_status === 'pending_confirm' && json.data.matched_group) {
              showToast(json.message || '发布成功！', 3400);
              openUploadResultModal(json.data);
            } else if (!ecoShare.checkOnPublish(json.data)) {
              showToast(json.message || '发布成功！', 3400);
              openDetail(json.data);
              maybeShowHelpCardIntro();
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

      const nextOnboardingStep = () => {
        const cur = Number(helpModal.value.step || 0);
        if (cur < ONBOARDING_TOTAL_STEPS - 1) {
          helpModal.value.step = cur + 1;
        }
      };

      const prevOnboardingStep = () => {
        const cur = Number(helpModal.value.step || 0);
        if (cur > 0) {
          helpModal.value.step = cur - 1;
        }
      };

      const goOnboardingStep = idx => {
        const target = Math.max(0, Math.min(ONBOARDING_TOTAL_STEPS - 1, Number(idx) || 0));
        if (helpModal.value.mandatory && target > Number(helpModal.value.step || 0)) {
          return;
        }
        helpModal.value.step = target;
      };

      const completeOnboardingGuide = () => {
        if (
          helpModal.value.mandatory &&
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
        if (filterMode.value !== 'active') {
          filterMode.value = 'active';
          fetchGroups(true);
        }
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
        if (item.group_status === 'pending_confirm' && item.matched_group) {
          uploadResultModal.value = {
            visible: true,
            mode: 'matched',
            ownGroup: { ...item },
            matchedGroup: { ...item.matched_group },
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
          directJoinGroup(matched);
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
              maybeShowHelpCardIntro();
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

      const isNumericGroupId = gid => /^[0-9]{10,28}$/.test(String(gid || ''));

      const resolveH5JoinUrl = item => {
        if (!item) return '';
        if (item.h5_join_url) return String(item.h5_join_url);
        if (isNumericGroupId(item.group_order_id)) {
          return `https://mobile.yangkeduo.com/group7.html?group_order_id=${encodeURIComponent(String(item.group_order_id))}`;
        }
        return '';
      };

      const resolveAppWakeUrl = item => {
        if (!item) return '';
        if (item.app_wake_url) return String(item.app_wake_url);
        if (isNumericGroupId(item.group_order_id)) {
          return `pinduoduo://com.xunmeng.pinduoduo/group7.html?group_order_id=${encodeURIComponent(String(item.group_order_id))}`;
        }
        return '';
      };

      const copyGroupToken = item => {
        if (!item) return null;
        const tokenText = String(item.share_text || (item.share_code ? `⇥${item.share_code}⇤` : '')).trim();
        if (!tokenText) {
          showToast('该拼团暂无可复制口令');
          return null;
        }
        recordClick(item.group_order_id);
        if (
          !isMyOwnGroup(item.group_order_id, item) &&
          item.group_status === 'active' &&
          Number(item.remaining_seconds || 0) > 0
        ) {
          rememberReturnGroup(item);
        }
        copiedGroupId.value = String(item.group_order_id || '');
        const revealIfCopyFailed = () => {
          if (String(toastMsg.value || '').includes('复制失败')) {
            showRawToken.value = true;
          }
        };
        const res = copyShareText(tokenText, '口令已复制，打开拼多多 App 即可自动参团');
        if (res && typeof res.then === 'function') {
          return res.then(
            val => {
              revealIfCopyFailed();
              return val;
            },
            err => {
              showRawToken.value = true;
              throw err;
            }
          );
        }
        revealIfCopyFailed();
        return res;
      };

      const openPddHomeApp = item => {
        if (!item) return;
        clearAppFallbackTimer();
        const copyPromise = copyGroupToken(item);
        rememberReturnGroup(item);
        let launched = false;
        const launchPdd = () => {
          if (launched) return;
          launched = true;
          if (pddAppWakeTimer) {
            global.clearTimeout(pddAppWakeTimer);
            pddAppWakeTimer = null;
          }
          if (!(global.document && global.document.hidden)) {
            global.location.href = 'pinduoduo://com.xunmeng.pinduoduo/index.html';
          }
        };
        if (copyPromise && typeof copyPromise.then === 'function') {
          pddAppWakeTimer = global.setTimeout(launchPdd, 150);
          copyPromise.then(launchPdd, launchPdd);
        } else {
          launchPdd();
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
        recordClick(item.group_order_id);

        const mobileBrowser = isMobileNonWeChat();
        rememberReturnGroup(item);

        // 1. 手机系统浏览器（非微信等内置 WebView）且由点击触发：优先唤醒拼多多 App，若未安装则在 800ms 后自动兜底直达 H5 参团页（无需二次点击）
        if (!preferH5Only && userGesture && mobileBrowser && appUrl) {
          global.location.href = appUrl;
          if (h5Url) {
            appFallbackTimer = global.setTimeout(() => {
              appFallbackTimer = null;
              if (!(global.document && global.document.hidden)) {
                global.location.href = h5Url;
              }
            }, APP_WAKE_FALLBACK_MS);
          }
          return;
        }

        // 2. 微信内置浏览器、其他内置 WebView 或降级直达：直接当前页访问拼团 H5 链接
        if (h5Url) {
          global.location.href = h5Url;
        }
      };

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

      const jumpToH5 = item => {
        jumpToGroup(item, { userGesture: true, preferH5Only: true });
      };

      // ==================== 10秒内联快捷登录/注册弹窗（与主站账号互通） ====================
      const openAuthModal = (action = '', remainPeople = null, reason = '', targetGroup = null) => {
        let resolvedReason = reason;
        if (!resolvedReason) {
          if (action === 'boost_group') resolvedReason = 'boost';
          else if (action === 'claim_card') resolvedReason = 'claim';
          else if (action === 'center') resolvedReason = 'center';
          else resolvedReason = 'takedown';
        }
        authModal.value = {
          visible: true,
          isRegister: resolvedReason === 'claim' || resolvedReason === 'center' || resolvedReason === 'boost',
          phone: '',
          password: '',
          submitting: false,
          errorMsg: '',
          pendingAction: action,
          pendingRemain: remainPeople,
          pendingReason: resolvedReason,
          pendingGroup: targetGroup ? { ...targetGroup } : null,
        };
      };

      const closeAuthModal = () => {
        authModal.value = {
          ...authModal.value,
          visible: false,
          submitting: false,
          errorMsg: '',
          pendingGroup: null,
        };
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const submitInlineAuth = async () => {
        if (authModal.value.submitting) return;
        const phone = String(authModal.value.phone || '').trim();
        const password = String(authModal.value.password || '').trim();
        if (!/^1[3-9]\d{9}$/.test(phone)) {
          authModal.value.errorMsg = '请输入有效的11位中国大陆手机号';
          return;
        }
        if (password.length < 6) {
          authModal.value.errorMsg = '密码长度不能少于6位';
          return;
        }
        authModal.value.errorMsg = '';
        authModal.value.submitting = true;
        try {
          const reqPayload = {
            phone,
            password,
            mode: authModal.value.isRegister ? 'register' : 'login',
          };
          if (authModal.value.isRegister) {
            const pendingInv = String(session.pendingInvite() || '').trim();
            if (/^[A-Za-z0-9_-]{3,32}$/.test(pendingInv)) {
              reqPayload.invite_code = pendingInv;
            }
          }
          const res = await api.post('/api/user/register_or_login', reqPayload);
          const json = res.data || {};
          if (res.ok && json.status === 'success' && json.user && json.user.auth_token) {
            const u = json.user;
            if (!currentToken()) {
              const guestMap = {};
              myGroups.value.forEach(it => {
                if (it && it.group_order_id && it.owner_token) {
                  guestMap[String(it.group_order_id)] = String(it.owner_token);
                }
              });
              if (Object.keys(guestMap).length > 0) {
                pendingGuestOwnerTokens = { ...pendingGuestOwnerTokens, ...guestMap };
              }
            }
            const pendingGroupSnapshot = authModal.value.pendingGroup ? { ...authModal.value.pendingGroup } : null;
            const guestClickedSnapshot = { ...clickedGroupIds.value };
            session.saveUser(u);
            session.clearPendingInvite();
            reloadScopedState(true);
            const mergedClicked = { ...clickedGroupIds.value };
            let clickedChanged = false;
            Object.keys(guestClickedSnapshot).forEach(k => {
              if (guestClickedSnapshot[k] && !mergedClicked[k]) {
                mergedClicked[k] = Number(guestClickedSnapshot[k]) || 1;
                clickedChanged = true;
              }
            });
            if (clickedChanged) {
              clickedGroupIds.value = mergedClicked;
              persistClickedGroups(mergedClicked);
            }
            const nextAction = authModal.value.pendingAction;
            const nextRemain = authModal.value.pendingRemain;
            closeAuthModal();
            try {
              const gRes = await api.get('/api/group_help/list?limit=1', { token: currentToken() });
              const gJson = gRes.data || {};
              if (gJson && gJson.data && gJson.data.viewer_guard) {
                applyViewerGuard(gJson.data.viewer_guard);
              }
            } catch (_) {}
            managePendingPoll();
            if (nextAction === 'claim_card') {
              await refreshMyCenter(false);
              const claimTarget = pendingGroupSnapshot || selectedGroup.value;
              if (claimTarget) {
                const gid = claimTarget.group_order_id;
                if (
                  gid &&
                  claimTarget.is_starter_reward &&
                  !claimTarget.has_custom_reward &&
                  viewerGuard.value.has_used_help_card
                ) {
                  try {
                    const dRes = await api.get(`/api/group_help/detail/${encodeURIComponent(gid)}`, {
                      token: currentToken(),
                    });
                    if (dRes && dRes.ok && dRes.data && dRes.data.data) {
                      if (selectedGroup.value && selectedGroup.value.group_order_id === gid) {
                        selectedGroup.value = dRes.data.data;
                        syncGroupPageTitle(selectedGroup.value);
                      }
                    }
                  } catch (_) {}
                  showToast('你已用过必成卡，请认准带「必成卡」置顶标志的团帮拼领卡', 3600);
                } else {
                  openClaimModal(claimTarget);
                }
              } else {
                showToast('登录成功！');
              }
            } else if (nextAction === 'boost_group') {
              await refreshMyCenter(false);
              const boostTargetGid =
                (pendingGroupSnapshot && pendingGroupSnapshot.group_order_id) ||
                (selectedGroup.value && selectedGroup.value.group_order_id) ||
                '';
              const synced = boostTargetGid
                ? myGroups.value.find(g => g && g.group_order_id === boostTargetGid)
                : null;
              if (selectedGroup.value && synced && selectedGroup.value.group_order_id === synced.group_order_id) {
                selectedGroup.value = { ...synced };
                syncGroupPageTitle(selectedGroup.value);
              }
              const boostTarget = synced || pendingGroupSnapshot || selectedGroup.value;
              const bal = Number(viewerGuard.value.help_card_balance || 0);
              const nextTier =
                boostTarget &&
                boostTarget.group_status === 'active' &&
                Number(boostTarget.remain_people || 0) > 0
                  ? nextBoostTier(boostTarget)
                  : 0;
              if (boostTarget && nextTier > 0 && bal > 0) {
                requestSetGroupReward(boostTarget, nextTier);
              } else {
                showToast(
                  bal > 0
                    ? `🎉 登录成功！当前有 ${bal} 张必成卡可用`
                    : '登录成功！去大厅帮带「必成卡」的团拼 1 单即可免费领卡',
                  3400
                );
              }
            } else if (nextAction === 'center') {
              await refreshMyCenter(false);
              showToast('登录成功！');
            } else if (nextAction) {
              refreshMyCenter(false);
              requestFeedback(nextAction, nextRemain);
            } else {
              await refreshMyCenter(false);
              showToast('登录成功！');
            }
          } else {
            authModal.value.errorMsg =
              (json && (json.detail || json.error_msg)) || '登录失败，请核对手机号与密码';
          }
        } catch (_) {
          authModal.value.errorMsg = '网络异常，请稍后重试';
        } finally {
          authModal.value.submitting = false;
        }
      };

      // ==================== 必成卡互助闭环交互（申请领卡、改昵称、固定档位放卡、团长核对红点、初次引导） ====================
      const maybeShowHelpCardIntro = () => {
        if (ecoShareModal.value.visible || uploadResultModal.value.visible) return;
        const introKey = scopedStorageKey(HELP_CARD_INTRO_ACK_KEY);
        try {
          if (global.localStorage && global.localStorage.getItem(introKey) === '1') {
            return;
          }
          if (global.localStorage) {
            global.localStorage.setItem(introKey, '1');
          }
        } catch (_) {}
        helpCardIntroModal.value.visible = true;
      };

      const closeHelpCardIntroModal = () => {
        helpCardIntroModal.value.visible = false;
      };

      const goToHallForCards = () => {
        helpCardIntroModal.value.visible = false;
        actionDialog.value.visible = false;
        keyword.value = '';
        activeKeyword.value = '';
        clearSelectedGroup({ popHistory: true, clearUrl: true });
        if (filterMode.value !== 'active') {
          filterMode.value = 'active';
        }
        fetchGroups(true);
      };

      const goToMineFromIntro = () => {
        helpCardIntroModal.value.visible = false;
        clearSelectedGroup({ popHistory: true, clearUrl: true });
        if (filterMode.value !== 'mine') {
          switchFilter('mine');
        } else {
          refreshMyCenter(false);
        }
      };

      const goEarnHelpCardsFromIntro = goToMineFromIntro;

      const handleHelpCardIntroPrimary = () => {
        helpCardIntroModal.value.visible = false;
        if (!viewerGuard.value.logged_in || Number(viewerGuard.value.help_card_balance || 0) <= 0) {
          goToHallForCards();
          return;
        }
        if (selectedGroup.value) {
          if (isMyOwnGroup(selectedGroup.value.group_order_id, selectedGroup.value) && !selectedGroup.value.has_custom_reward) {
            requestSetGroupReward(selectedGroup.value, 1);
          }
          return;
        }
        if (activeUnboostedOwnGroup.value) {
          openDetail(activeUnboostedOwnGroup.value);
          requestSetGroupReward(activeUnboostedOwnGroup.value, 1);
          return;
        }
        goToMineFromIntro();
      };

      const goToMineFromDetailBoost = () => {
        clearSelectedGroup({ popHistory: true, clearUrl: true });
        if (filterMode.value !== 'mine') {
          switchFilter('mine');
        } else {
          refreshMyCenter(false);
        }
      };

      const validatePddNickClient = raw => {
        const clean = String(raw || '').replace(/\s+/g, ' ').trim();
        if (!clean || clean.length > 32) {
          return { ok: false, errorMsg: '请填写 1~32 个字的拼多多名字，方便核对' };
        }
        if (/https?:\/\//i.test(clean)) {
          return { ok: false, errorMsg: '拼多多名字里不能包含网址链接' };
        }
        if (/⇥\s*[A-Za-z0-9]{6,28}\s*⇤/.test(clean) || (/拼团购买/.test(clean) && /(?:仅剩|还差|人团)/.test(clean))) {
          return { ok: false, errorMsg: '你贴成了拼团口令！这里请填你自己的拼多多名字（个人中心头像旁）' };
        }
        const lowered = clean.toLowerCase();
        if (PLACEHOLDER_PDD_NICKS.has(lowered)) {
          return { ok: false, errorMsg: `不能填「${clean}」，请去拼多多右下角【个人中心】看头像旁的名字原样填进来` };
        }
        if (/^\d{4}$/.test(clean)) {
          return { ok: false, errorMsg: '不要只填手机后4位！如果拼多多显示 187****4039，请填完整 187****4039 或完整 11 位手机号' };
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
        if (st === 'pending' && cl.auto_check_hint === 'not_found_in_pdd') {
          return `hint_not_found:${Number(cl.nick_edit_count || 0)}`;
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
        if (
          claimResultModal.value.visible ||
          authModal.value.visible ||
          textSubmitModal.value.visible ||
          claimModal.value.visible ||
          nickModal.value.visible
        ) {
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
          const hintAppeared = Boolean(
            prev &&
              prev.status === 'pending' &&
              prev.auto_check_hint !== 'not_found_in_pdd' &&
              cl.auto_check_hint === 'not_found_in_pdd'
          );
          if (st === 'confirmed' || st === 'rejected') {
            const resAt = Number(cl.resolved_at || 0);
            const isRecentOffline = resAt > 0 && nowSec - resAt <= 7 * 86400;
            if (!wasPending && !isRecentOffline) return;
            candidates.push({
              priority: st === 'rejected' ? 0 : 2,
              kind: st,
              claim: cl,
            });
          } else if (st === 'pending' && cl.auto_check_hint === 'not_found_in_pdd') {
            const chkAt = Number(cl.auto_checked_at || 0);
            const isRecentOffline = chkAt > 0 && nowSec - chkAt <= 7 * 86400;
            if (!hintAppeared && !isRecentOffline) return;
            candidates.push({
              priority: 1,
              kind: 'hint_not_found',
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
        if (kind === 'hint_not_found') {
          openPendingNickEditModal(cl);
          return;
        }
        if (kind === 'rejected') {
          if (cl.can_resubmit) {
            resubmitRejectedClaimFromCenter(cl);
          } else {
            openSupportAppealModal(cl);
          }
        }
      };

      const clearFastVerifyBurst = () => {
        if (fastBurstTimers.length > 0) {
          fastBurstTimers.forEach(id => global.clearTimeout(id));
          fastBurstTimers = [];
        }
      };

      const scheduleFastVerifyBurst = () => {
        clearFastVerifyBurst();
        [8000, 18000, 30000, 45000].forEach(delayMs => {
          const tid = global.setTimeout(() => {
            if (global.document && global.document.hidden) return;
            const hasPend = mySubmittedClaims.value.some(c => c && getClaimStatus(c) === 'pending');
            if (!hasPend) {
              clearFastVerifyBurst();
              return;
            }
            refreshMyCenter(true);
          }, delayMs);
          fastBurstTimers.push(tid);
        });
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
          : String(viewerGuard.value.pdd_nick || fallbackNick || loadSavedPddNick() || '').trim();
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
        if (!currentToken()) {
          openAuthModal('center', null, 'center');
          return;
        }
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
          cancelText: '我知道了',
          confirmText: '一键复制微信号',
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
            if (!currentToken()) {
              openAuthModal('claim_card', null, 'claim');
              return;
            }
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
          showToast('请先点击上方按钮去拼多多参团，拼完回来即可领必成卡', 3200);
          return;
        }
        if (!currentToken()) {
          openAuthModal('claim_card', null, 'claim', target);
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
            const json = res.data || {};
            if (res.status === 401 || (json && json.error_code === 'auth_required')) {
              hideClaimModal(true);
              clearExpiredAuth();
              openAuthModal('center', null, 'center');
              return;
            }
            if (json && json.error_code === 'claim_needs_support') {
              hideClaimModal(true);
              openSupportAppealModal(m.group, json.error_msg);
              return;
            }
            if (res.ok && json.status === 'success') {
              savePddNickToStorage(cleanNick);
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
                  auto_check_hint: '',
                });
              }
              hideClaimModal(true);
              scheduleFastVerifyBurst();
              managePendingPoll();
              openActionDialog({
                kind: 'claim_success',
                title: '✅ 名字已修改，正在重新查账',
                body: `已按「${cleanNick}」重新查账，你可以先自由逛大厅。`,
                note: '结果出来会自动弹窗！也能随时点顶部「我的」看状态或改名字。',
                cancelText: '继续逛大厅',
                confirmText: '去「我的」看进度',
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
          const json = res.data || {};
          if (res.status === 401 || (json && json.error_code === 'auth_required')) {
            hideClaimModal(true);
            clearExpiredAuth();
            openAuthModal('claim_card', null, 'claim');
            return;
          }
          if (json && json.error_code === 'claim_needs_support') {
            hideClaimModal(true);
            openSupportAppealModal(
              { ...m.group, helper_pdd_nick: cleanNick },
              json.error_msg
            );
            return;
          }
          if (res.ok && json.status === 'success') {
            savePddNickToStorage(cleanNick);
            const nextClaimed = { ...claimedGroupIds.value, [gid]: 1 };
            claimedGroupIds.value = nextClaimed;
            persistClaimedGroups(nextClaimed);
            if (json.viewer_guard) applyViewerGuard(json.viewer_guard);
            if (json.claim) {
              clearClaimAcked(json.claim.claim_id);
              if (dismissedRejectedClaims.value[json.claim.claim_id]) {
                const nextDismissed = { ...dismissedRejectedClaims.value };
                delete nextDismissed[json.claim.claim_id];
                dismissedRejectedClaims.value = nextDismissed;
                persistDismissedClaims(nextDismissed);
              }
              mySubmittedClaims.value = [
                json.claim,
                ...mySubmittedClaims.value.filter(c => c && c.claim_id !== json.claim.claim_id),
              ];
              prevSubmittedClaimStates.set(json.claim.claim_id, {
                status: getClaimStatus(json.claim) || 'pending',
                resubmit_count: Number(json.claim.resubmit_count || 0),
                nick_edit_count: Number(json.claim.nick_edit_count || 0),
                auto_check_hint: String(json.claim.auto_check_hint || ''),
              });
              centerHydrated = true;
            }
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
              note: '结果出来会自动弹窗！也能随时点顶部「我的」看状态或改名字。',
              cancelText: '继续逛大厅',
              confirmText: '去「我的」看进度',
            });
            managePendingPoll();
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
        if (!currentToken()) {
          openAuthModal('center', null, 'center');
          return;
        }
        nickModal.value = {
          visible: true,
          pdd_nick: String(viewerGuard.value.pdd_nick || loadSavedPddNick() || '').trim(),
          submitting: false,
          errorMsg: '',
        };
      };

      const closeNickModal = () => {
        if (nickModal.value.submitting || !nickModal.value.visible) return;
        nickModal.value.visible = false;
        checkUnseenClaimResults(mySubmittedClaims.value, prevSubmittedClaimStates);
      };

      const submitNickModal = async () => {
        const m = nickModal.value;
        if (m.submitting) return;
        const cleanNick = String(m.pdd_nick || '').replace(/\s+/g, ' ').trim();
        if (!cleanNick || cleanNick.length > 32) {
          m.errorMsg = '请填写 1~32 个字的拼多多昵称';
          return;
        }
        m.errorMsg = '';
        m.submitting = true;
        try {
          const res = await api.post(
            '/api/group_help/profile/pdd_nick',
            { pdd_nick: cleanNick },
            { token: currentToken() }
          );
          const json = res.data || {};
          if (res.status === 401 || (json && json.error_code === 'auth_required')) {
            m.visible = false;
            clearExpiredAuth();
            openAuthModal('center', null, 'center');
            return;
          }
          if (res.ok && json.status === 'success') {
            savePddNickToStorage(cleanNick);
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

      const needCardsForTier = (item, tier) => {
        const rem = Math.max(1, Number((item && item.remain_people) || 1));
        const curEscrow = Math.max(0, Number((item && item.escrow_cards) || 0));
        return Math.max(0, rem * Number(tier) - curEscrow);
      };

      const canBoostTierOneNow = item =>
        Boolean(
          item &&
            viewerGuard.value.logged_in &&
            Number(viewerGuard.value.help_card_balance || 0) >= needCardsForTier(item, 1)
        );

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
          return {
            tier: 1,
            need,
            main: '⚡ 用必成卡 · 24小时100%拼成',
            pill: `用${need}张 ›`,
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

      const boostActionButtonText = item => {
        const meta = boostActionMeta(item);
        if (!meta) return '';
        return `${meta.main}（${meta.pill.replace(/\s*›$/, '')}）`;
      };

      const hallCardCtaText = item => {
        if (!item) return '去参团';
        const rewardCards = Math.max(0, Number(item.help_reward_cards || 0));
        const isOwn = isMyOwnGroup(item.group_order_id, item);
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

      const isRewardTierDisabled = (item, tier) => {
        if (!item || submittingReward.value) return true;
        const curReward = Math.max(0, Number(item.reward_per_helper || 0));
        if (Number(tier) <= curReward) return true;
        if (!viewerGuard.value.logged_in) return true;
        return Number(viewerGuard.value.help_card_balance || 0) < needCardsForTier(item, tier);
      };

      const canSuggestEarnMoreCards = item => {
        if (!item || !viewerGuard.value.logged_in) return false;
        if (item.group_status !== 'active' || Number(item.remaining_seconds || 0) <= 0 || Number(item.remain_people || 0) <= 0) {
          return false;
        }
        const curReward = Math.max(0, Number(item.reward_per_helper || 0));
        if (curReward >= 3) return false;
        const nextTier = Math.min(3, curReward + 1);
        return Number(viewerGuard.value.help_card_balance || 0) < needCardsForTier(item, nextTier);
      };

      const requestSetGroupReward = (item, tier) => {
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
          const h5Url = resolveH5JoinUrl(g);
          const appUrl = resolveAppWakeUrl(g);
          if (h5Url || appUrl) {
            if (isMobileNonWeChat() && appUrl) {
              global.location.href = appUrl;
              if (h5Url) {
                appFallbackTimer = global.setTimeout(() => {
                  appFallbackTimer = null;
                  if (!(global.document && global.document.hidden)) {
                    global.location.href = h5Url;
                  }
                }, APP_WAKE_FALLBACK_MS);
              }
              return;
            }
            if (h5Url) {
              global.location.href = h5Url;
              return;
            }
          }
          const tokenText = String(g.share_text || (g.share_code ? `⇥${g.share_code}⇤` : '')).trim();
          if (tokenText) {
            const copyPromise = copyShareText(
              tokenText,
              isMobileNonWeChat()
                ? '已复制本团口令，正在打开拼多多核对'
                : '已复制本团口令，打开拼多多即可核对拼团成员'
            );
            if (isMobileNonWeChat()) {
              let launched = false;
              const launchPdd = () => {
                if (launched) return;
                launched = true;
                if (pddAppWakeTimer) {
                  global.clearTimeout(pddAppWakeTimer);
                  pddAppWakeTimer = null;
                }
                if (!(global.document && global.document.hidden)) {
                  global.location.href = 'pinduoduo://com.xunmeng.pinduoduo/index.html';
                }
              };
              if (copyPromise && typeof copyPromise.then === 'function') {
                pddAppWakeTimer = global.setTimeout(launchPdd, 150);
                copyPromise.then(launchPdd, launchPdd);
              } else {
                launchPdd();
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
        if (item.full_claim_grace_active && hasClickedGroup(item.group_order_id)) {
          return Math.max(0, Number(item.grace_reward_cards || 0));
        }
        return 0;
      };

      const confirmSetGroupReward = async () => {
        const m = rewardConfirmModal.value;
        if (m.submitting || !m.group) return;
        const needCards = Number(m.needCards || needCardsForTier(m.group, m.tier));
        if (!viewerGuard.value.logged_in) {
          m.visible = false;
          openAuthModal('boost_group', null, 'boost', m.group);
          return;
        }
        const bal = Number(viewerGuard.value.help_card_balance || 0);
        if (bal < needCards) {
          const shortCards = Math.max(1, needCards - bal);
          m.visible = false;
          openActionDialog({
            kind: 'insufficient_cards',
            title: `还差 ${shortCards} 张必成卡`,
            body: '必成卡纯靠大家「你帮我、我帮你」拼单获得。',
            note: `去大厅找带「必成卡」标志的团，帮拼 ${shortCards} 单马上凑够！`,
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
                      body: '每人拼成可得 2 张必成卡，提速约 3 倍，大家会抢着优先帮你拼！',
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
        const isTakedown =
          action === 'mark_full' ||
          action === 'mark_expired' ||
          (action === 'set_remain' && remainPeople !== null && Number(remainPeople) <= 0) ||
          (action === 'joined_one' && Number(selectedGroup.value.remain_people) <= 1);

        if (isTakedown && !isMyOwnGroup(gid, selectedGroup.value)) {
          if (!currentToken()) {
            openAuthModal(action, remainPeople);
            return;
          }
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
          if (json && json.viewer_guard) {
            applyViewerGuard(json.viewer_guard);
          }
          if (res.status === 401 || (json && json.error_code === 'auth_required')) {
            clearExpiredAuth();
            openAuthModal(action, remainPeople);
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
          refreshMyGroups(false, false);
          return;
        }
        const hasCardsOrPending =
          Number(item.escrow_cards || 0) > 0 || pendingClaimsForGroup(item.group_order_id).length > 0;
        openActionDialog({
          kind: 'takedown_confirm',
          title: '确认将该团设为已满下架？',
          body: hasCardsOrPending
            ? '下架后大厅不再展示，没发完的必成卡会自动退回（待核对的会先帮你留着）。'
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
          refreshMyGroups(false, false);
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
            if (Number(item.escrow_cards || 0) > 0 && Number(json.data.escrow_cards || 0) === 0) {
              showToast('已将该团下架，未发出的必成卡已自动退回');
            } else {
              showToast('已将该团下架');
            }
          } else {
            showToast((json && json.error_msg) || '操作失败');
            refreshMyGroups(false, false);
          }
        } catch (_) {
          showToast('操作失败');
        }
      };

      const quickMyGroupRelist = async item => {
        if (!item || !item.group_order_id) return;
        if (item.remaining_seconds <= 0) {
          showToast('该拼团已超过24小时有效期失效，无法重新上架');
          refreshMyGroups(false, false);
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
            refreshMyGroups(false, false);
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
        if (
          claimModal.value.visible ||
          claimResultModal.value.visible ||
          authModal.value.visible ||
          helpModal.value.visible
        ) {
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

      const closeReturnClaimModal = () => {
        consumeReturnGroup();
        returnClaimModal.value = { visible: false, group: null };
      };

      const confirmReturnClaimModal = () => {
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
                const nextClaimed = { ...claimedGroupIds.value, [json.my_claim.group_order_id]: 1 };
                claimedGroupIds.value = nextClaimed;
                persistClaimedGroups(nextClaimed);
              }
              latestGroup = json.data;
              openDetail(json.data);
            }
          }
        } catch (_) {}
        if (latestGroup) {
          maybePromptReturnClaim({ ...returned, snapshot: latestGroup });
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
        consumeReturnGroup();
        if (!fromModalHistory) {
          try {
            if (global.history && typeof global.history.replaceState === 'function') {
              global.history.replaceState(null, '', '/group_help');
            }
          } catch (_) {}
        }
        try {
          const res = await api.get(`/api/group_help/detail/${encodeURIComponent(gid)}`, {
            token: currentToken(),
          });
          const json = res.data || {};
          if (res.ok && json && json.status === 'success' && json.data) {
            const d = json.data;
            if (json.my_claim && json.my_claim.group_order_id) {
              const nextClaimed = { ...claimedGroupIds.value, [json.my_claim.group_order_id]: 1 };
              claimedGroupIds.value = nextClaimed;
              persistClaimedGroups(nextClaimed);
              if (
                json.my_claim.claim_id &&
                !mySubmittedClaims.value.some(c => c && c.claim_id === json.my_claim.claim_id)
              ) {
                mySubmittedClaims.value = [json.my_claim, ...mySubmittedClaims.value];
              }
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
                openDetail(d);
              }
              return;
            }
          }
          if (fromModalHistory) {
            try {
              if (global.history && typeof global.history.replaceState === 'function') {
                global.history.replaceState(null, '', '/group_help');
              }
            } catch (_) {}
          }
          showToast('该拼团刚刚拼满或已结束，快看看大厅其他正在凑人的好价拼团吧！', 3800);
        } catch (_) {}
      };

      const onDocumentVisibilityChange = () => {
        if (global.document && global.document.hidden) {
          lastHiddenAt = Date.now();
          clearAppFallbackTimer();
          managePendingPoll();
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
            const consumed = consumeReturnGroup();
            if (consumed) {
              maybePromptReturnClaim(consumed);
            }
          }
        } else {
          lastHiddenAt = 0;
        }
      };

      const onWindowPageShow = event => {
        clearAppFallbackTimer();
        if (event && event.persisted) {
          const returned = consumeReturnGroup();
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
        if (global.document && typeof global.document.addEventListener === 'function') {
          global.document.addEventListener('visibilitychange', onDocumentVisibilityChange);
        }
        let deepGid = '';
        let fromModalHistory = false;
        try {
          const params = new URLSearchParams((global.location && global.location.search) || '');
          const inv = String(params.get('invite_code') || '').trim();
          if (/^[A-Za-z0-9_-]{3,32}$/.test(inv)) {
            session.savePendingInvite(inv);
          }
          deepGid = String(params.get('gid') || '').trim();
          fromModalHistory = Boolean(global.history && global.history.state && global.history.state.ghModal);
        } catch (_) {}
        currentToken();
        reloadScopedState(false);
        fetchGroups(true);
        if (deepGid) {
          openDeepLinkedGroup(deepGid, fromModalHistory);
        } else {
          const returned = consumeReturnGroup();
          if (returned && returned.gid) {
            restoreReturnedGroupDetail(returned);
          } else if (!hasAckedOnboarding()) {
            openMandatoryOnboarding();
          }
        }
        if (myGroups.value.length > 0) {
          refreshMyGroups(false, false);
        }
        if (currentToken()) {
          refreshMyCenter(false);
        }
      });

      onUnmounted(() => {
        global.removeEventListener('popstate', onWindowPopState);
        global.removeEventListener('keydown', onWindowKeyDown);
        global.removeEventListener('pagehide', clearAppFallbackTimer);
        global.removeEventListener('pageshow', onWindowPageShow);
        if (global.document && typeof global.document.removeEventListener === 'function') {
          global.document.removeEventListener('visibilitychange', onDocumentVisibilityChange);
        }
        clearAppFallbackTimer();
        clearFastVerifyBurst();
        if (focusSearchTimer) {
          global.clearTimeout(focusSearchTimer);
          focusSearchTimer = null;
        }
        if (pollTimer) global.clearInterval(pollTimer);
        if (centerPollTimer) global.clearInterval(centerPollTimer);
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
        submittingFeedback,
        submittingReward,
        myGroups,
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
        canBoostTierOneNow,
        showAllMyClaims,
        pendingOwnerClaimsCount,
        selectedGroup,
        copiedGroupId,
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
        isJoinedBtnDisabled,
        canWakeNativeApp,
        helpModal,
        creditWarnModal,
        authModal,
        authModalTitle,
        authModalDesc,
        authModalSubmitText,
        openAuthModal,
        closeAuthModal,
        submitInlineAuth,
        DEAL_FALLBACK_IMG,
        claimModal,
        returnClaimModal,
        claimResultModal,
        nickModal,
        rewardConfirmModal,
        actionDialog,
        liveClaimBanner,
        resolveClaimModal,
        helpCardIntroModal,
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
        nextBoostTier,
        boostActionMeta,
        boostActionButtonText,
        hallCardCtaText,
        boostStatusText,
        effectiveClaimRewardCards,
        isRewardTierDisabled,
        canSuggestEarnMoreCards,
        requestSetGroupReward,
        openGroupInPddToVerify,
        goToHallForCards,
        goToMineFromIntro,
        closeRewardConfirmModal,
        confirmSetGroupReward,
        pendingClaimsForGroup,
        formatClockTime,
        claimStatusText,
        requestResolveClaim,
        closeResolveClaimModal,
        confirmResolveClaim,
        maybeShowHelpCardIntro,
        closeHelpCardIntroModal,
        goEarnHelpCardsFromIntro,
        handleHelpCardIntroPrimary,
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
        nextOnboardingStep,
        prevOnboardingStep,
        goOnboardingStep,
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
        goSearchBeforeSubmit,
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
        jumpToH5,
        requestFeedback,
        cancelCreditWarn,
        confirmCreditWarnAndSubmit,
        submitFeedback,
      };
    },
  }).mount('#group-help-app');
})(window);

