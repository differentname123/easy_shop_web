// 拼多多多人团互助独立推荐子控制器：搜索与拼团详情站内同款单买好价 & 拼多多超级红包并发探测
// （保持独立模块边界与有界缓存，故障完全隔离，不阻塞互助拼团主流程）
(function (global) {
  'use strict';

  const shop = (global.EasyShop = global.EasyShop || {});

  const REC_DEALS_LIMIT = 6;
  const REC_SEARCH_FETCH_LIMIT = 12;
  const SIMILAR_DEALS_LIMIT = 3;
  const LOCAL_MATCH_FETCH_LIMIT = 20;
  const MAX_SIMILAR_CACHE = 30;
  const PDD_FALLBACK_PAGE_SIZE = 10;
  const MAX_PDD_RP_PROBES = 5;

  const INVALID_GROUP_NAME_RE = /正在识别|未识别|上传未成功|拼多多多人团商品|拼多多拼团商品|未知商品/;
  const PROMO_NOISE_RE = /拼多多|百亿补贴|多人团|官方正品|官方旗舰店|旗舰店|假一赔十|限时秒杀|限时特惠|秒杀|特惠|包邮|整箱|实惠装|家庭装|家用|热卖|爆款|正品保障|新品/gi;
  const SPEC_CHUNK_RE = /\d+(?:\.\d+)?\s*(?:[*×xX]\s*\d+(?:\.\d+)?\s*)?(?:(?:kg|ml|cm|mm|mah|g|l|w)(?![a-z])|[层抽包卷片支瓶罐盒袋桶斤两克升件个组箱提张米寸枚粒颗双条套只本节块]|毫升|英寸)/gi;
  const GENERIC_QUERY_STOP = new Set([
    '商品', '好物', '拼团', '拼多多', '百亿补贴', '零食', '食品',
    '水果', '日用品', '家居', '服饰', '数码', '家电', '美妆', '母婴',
  ]);

  const itemCodeSafe = g =>
    typeof shop.itemCode === 'function'
      ? shop.itemCode(g)
      : String((typeof g === 'string' ? g : g && g.item_code) || '').trim();

  const buildDetailUrlSafe = (g, opts) => {
    if (typeof shop.buildDetailUrl === 'function') {
      return shop.buildDetailUrl(g, opts);
    }
    const code = itemCodeSafe(g);
    return code ? `/detail?item=${encodeURIComponent(code)}` : '';
  };

  function createGroupHelpRecsController({ ref, computed, api, session, global: win }) {
    const runtime = win || global;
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
          sub: '点开领隐藏红包 · ',
          subHighlight: '实付比标价更低',
          isRp: true,
        };
      }
      if (similarSource.value === 'pdd_top_rp') {
        return {
          badge: '隐藏红包',
          title: '拼多多单买，不用拼团',
          sub: '点开领隐藏红包 · ',
          subHighlight: '实付比标价更低',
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
        if (runtime.sessionStorage) {
          runtime.sessionStorage.setItem(
            `current_goods_summary:${session.scope()}:${code}`,
            JSON.stringify(deal)
          );
        }
      } catch (_) {}
      const targetUrl = buildDetailUrlSafe(code, { inviteCode: session.myInviteCode() });
      if (targetUrl && runtime.location) {
        runtime.location.href = targetUrl;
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

  shop.createGroupHelpRecsController = createGroupHelpRecsController;
})(window);
