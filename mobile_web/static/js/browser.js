// Browser-only effects, kept apart from API/session/product business rules.
(function (global) {
  'use strict';
  const shop = global.EasyShop = global.EasyShop || {};
  shop.createBrowserTools = function ({ ref, enableDesktopBanner = true }) {
    const toastMessage = ref('');
    let toastTimer = null;
    let sloganTimer = null;
    let sloganFadeTimer = null;
    const smartLoading = ref({ visible: false, title: '', currentSlogan: '', fadeClass: 'fade-in' });
    const showToast = (message, duration = 2000) => {
      toastMessage.value = message;
      global.clearTimeout(toastTimer);
      toastTimer = global.setTimeout(() => { toastMessage.value = ''; }, duration);
    };
    const fallbackCopy = (text, successTip) => {
      const input = global.document.createElement('textarea');
      input.value = text;
      input.readOnly = true;
      if (input.style) {
        input.style.position = 'fixed';
        input.style.top = '-9999px';
        input.style.left = '-9999px';
        input.style.opacity = '0';
      }
      global.document.body.appendChild(input);
      input.select();
      if (typeof input.setSelectionRange === 'function') {
        try { input.setSelectionRange(0, String(text).length); } catch (_) {}
      }
      try {
        if (global.document.execCommand('copy')) {
          showToast(successTip);
          return true;
        }
        showToast('复制失败，请长按手动复制');
        return false;
      } catch (_) {
        showToast('复制失败，请长按手动复制');
        return false;
      } finally {
        global.document.body.removeChild(input);
      }
    };
    const copyText = (text, successTip = '已复制到剪贴板') => {
      if (!text) return false;
      if (global.navigator.clipboard && global.navigator.clipboard.writeText) {
        return global.navigator.clipboard.writeText(text)
          .then(() => { showToast(successTip); return true; })
          .catch(() => fallbackCopy(text, successTip));
      }
      return fallbackCopy(text, successTip);
    };
    const stopSmartLoading = () => {
      smartLoading.value.visible = false;
      global.clearInterval(sloganTimer);
      global.clearTimeout(sloganFadeTimer);
      sloganTimer = null;
      sloganFadeTimer = null;
    };
    const startSmartLoading = (title, slogans) => {
      stopSmartLoading();
      const list = slogans && slogans.length ? slogans : [
        '正在直连官方查询隐藏券与当前库存...',
        '正在核对券后到手价与限购门槛...',
        '正在生成直达官方平台的领券通道...',
        '实际优惠与付款金额请以官方结算页为准...',
      ];
      let index = 0;
      smartLoading.value = {
        visible: true, title: title || '正在智能比价与核验福利...',
        currentSlogan: list[0], fadeClass: 'fade-in',
      };
      sloganTimer = global.setInterval(() => {
        smartLoading.value.fadeClass = 'fade-out';
        sloganFadeTimer = global.setTimeout(() => {
          index = (index + 1) % list.length;
          smartLoading.value.currentSlogan = list[index];
          smartLoading.value.fadeClass = 'fade-in';
        }, 220);
      }, 1300);
    };
    const isWeChatBrowser = () => /micromessenger/i.test(String((global.navigator && global.navigator.userAgent) || ''));
    const isSafeWebJumpUrl = rawUrl => {
      const s = String(rawUrl || '').trim();
      if (!s) return false;
      if (s.startsWith('/') && !s.startsWith('//')) return true;
      return /^https?:\/\//i.test(s);
    };
    const isSafeSchemaUrl = rawUrl => {
      const s = String(rawUrl || '').trim();
      if (!s || /^(?:javascript|data|vbscript|file|blob):/i.test(s)) return false;
      return /^[a-z][a-z0-9+.-]*:\/\//i.test(s);
    };
    const composeCopyContent = (linkInfo, fallbackUrl = '') => {
      if (!linkInfo || typeof linkInfo !== 'object') return String(fallbackUrl || '').trim();
      const cmd = typeof linkInfo.command_text === 'string' ? linkInfo.command_text.trim() : '';
      if (cmd) return cmd;
      const token = typeof linkInfo.promotion_token === 'string' ? linkInfo.promotion_token.trim() : '';
      const shortUrl = typeof linkInfo.short_url === 'string' ? linkInfo.short_url.trim() : '';
      const finalLink = typeof (linkInfo.final_link || linkInfo.url || fallbackUrl) === 'string'
        ? (linkInfo.final_link || linkInfo.url || fallbackUrl).trim()
        : '';
      const url = shortUrl || finalLink;
      if (token && url && !token.includes(url) && url.length <= 120) {
        return `${token}\n${url}`;
      }
      return token || url;
    };
    const navigateCurrentWindow = rawUrl => {
      const safe = isSafeWebJumpUrl(rawUrl) ? String(rawUrl).trim() : '';
      if (!safe || !global.location) return false;
      global.location.href = safe;
      return true;
    };
    const jumpToLink = (linkInfo, fallbackUrl = '', canNavigate = () => true) => {
      const rawTarget = (linkInfo && (linkInfo.final_link || linkInfo.short_url || linkInfo.url)) || fallbackUrl;
      const target = isSafeWebJumpUrl(rawTarget) ? rawTarget : '';
      const schemaUrl = linkInfo && isSafeSchemaUrl(linkInfo.schema_url) ? linkInfo.schema_url : '';
      const ua = String(global.navigator?.userAgent || '').toLowerCase();
      const trySchema = Boolean(schemaUrl && ua.includes('mobile') && !isWeChatBrowser());
      global.setTimeout(() => {
        if (!canNavigate()) return;
        if (trySchema) {
          global.location.href = schemaUrl;
        } else if (target) {
          global.location.href = target;
        }
      }, 400);
      return { mode: trySchema ? 'schema' : (target ? 'web' : 'none'), target, schemaUrl };
    };
    const DESKTOP_INSTALLED_KEY = 'easy_shop_desktop_installed';
    const DESKTOP_DISMISSED_KEY = 'easy_shop_desktop_banner_dismissed';
    const DESKTOP_SESSION_START_KEY = 'easy_shop_session_start_at';
    const DESKTOP_BANNER_DELAY_MS = 45000;
    const safeGetStorage = key => {
      try { return global.localStorage ? global.localStorage.getItem(key) : null; } catch (_) { return null; }
    };
    const safeSetStorage = (key, val) => {
      try { if (global.localStorage) global.localStorage.setItem(key, val); } catch (_) {}
    };
    const getSessionElapsedMs = () => {
      try {
        const now = Date.now();
        if (!global.sessionStorage) return 0;
        const raw = global.sessionStorage.getItem(DESKTOP_SESSION_START_KEY);
        const startAt = raw ? Number(raw) : NaN;
        if (Number.isFinite(startAt) && startAt > 0 && now >= startAt) {
          return now - startAt;
        }
        global.sessionStorage.setItem(DESKTOP_SESSION_START_KEY, String(now));
      } catch (_) {}
      return 0;
    };
    const detectStandalone = () => {
      try {
        if (typeof global.matchMedia === 'function' && global.matchMedia('(display-mode: standalone)').matches) return true;
        if (global.navigator && global.navigator.standalone === true) return true;
        if (global.location && typeof global.location.search === 'string') {
          const from = new URLSearchParams(global.location.search).get('from');
          if (from === 'desktop' || from === 'homescreen' || from === 'pwa') return true;
        }
      } catch (_) {}
      return false;
    };
    const detectGuidePlatform = () => {
      const ua = String((global.navigator && global.navigator.userAgent) || '').toLowerCase();
      if (ua.includes('micromessenger')) return 'wechat';
      if (/iphone|ipad|ipod/.test(ua)) return 'ios';
      return 'android';
    };

    const initialStandalone = detectStandalone();
    if (initialStandalone) safeSetStorage(DESKTOP_INSTALLED_KEY, '1');
    const isStandalone = ref(initialStandalone);
    const desktopGuidePlatform = ref(detectGuidePlatform());
    const isDesktopGuideOpen = ref(false);
    const canShowBanner = enableDesktopBanner && !initialStandalone && !isWeChatBrowser() &&
      safeGetStorage(DESKTOP_INSTALLED_KEY) !== '1' &&
      safeGetStorage(DESKTOP_DISMISSED_KEY) !== '1';
    const elapsedMs = canShowBanner ? getSessionElapsedMs() : 0;
    const showDesktopBanner = ref(Boolean(canShowBanner && elapsedMs >= DESKTOP_BANNER_DELAY_MS));
    let bannerDelayTimer = null;
    if (canShowBanner && !showDesktopBanner.value) {
      bannerDelayTimer = global.setTimeout(() => {
        bannerDelayTimer = null;
        if (!isStandalone.value && safeGetStorage(DESKTOP_INSTALLED_KEY) !== '1' && safeGetStorage(DESKTOP_DISMISSED_KEY) !== '1') {
          showDesktopBanner.value = true;
        }
      }, Math.max(0, DESKTOP_BANNER_DELAY_MS - elapsedMs));
    }

    const dismissDesktopBanner = () => {
      global.clearTimeout(bannerDelayTimer);
      bannerDelayTimer = null;
      showDesktopBanner.value = false;
      safeSetStorage(DESKTOP_DISMISSED_KEY, '1');
    };
    const closeDesktopGuide = (hideBanner = false) => {
      isDesktopGuideOpen.value = false;
      if (hideBanner) dismissDesktopBanner();
    };
    const triggerAddToDesktop = () => {
      desktopGuidePlatform.value = detectGuidePlatform();
      isDesktopGuideOpen.value = true;
    };

    const shouldBlockDirectJump = (linkInfo, fallbackUrl = '') => {
      const target = (linkInfo && (linkInfo.final_link || linkInfo.short_url || linkInfo.url)) || fallbackUrl || '';
      if (!target) return true;
      if (!isWeChatBrowser()) return false;
      return /(?:^|\/\/|\.)(?:taobao\.com|tmall\.com|tb\.cn|alimama\.com)(?:\/|\?|$)/i.test(target);
    };
    const VALUE_GUIDE_DISMISSED_KEY = 'easy_shop_value_guide_dismissed';
    const showValueGuide = ref(safeGetStorage(VALUE_GUIDE_DISMISSED_KEY) !== '1');
    const dismissValueGuide = () => {
      showValueGuide.value = false;
      safeSetStorage(VALUE_GUIDE_DISMISSED_KEY, '1');
    };

    const isCommissionHelpOpen = ref(false);
    const openCommissionHelp = () => { isCommissionHelpOpen.value = true; };
    const closeCommissionHelp = () => { isCommissionHelpOpen.value = false; };
    const commissionFaqSections = [
      {
        title: '怎么通过分享好价与使用平台获得奖励？',
        items: [
          '好价爆料奖励（所有人可用，无需开推手模式）：在商品详情页提交真实到手价与截图凭证，审查上架后的有效展示期（72小时）内，其他买家参考你的攻略从默认通道购买成交，奖励计入爆料人。',
          '自购 / 分享赚（仅开启「推手模式」后启用）：在「我的」主动开启推手模式并完成平台授权后，本人下单或分享生成的专属链接成交，佣金计入本人推广订单。',
        ],
      },
      {
        title: '奖励金从哪来，会不会让商品变贵？',
        items: [
          '奖励来源于电商平台与商家的正常广告推广分成，不会抬高商品售价或额外向买家收费；普通买东西不会有任何隐形扣费。',
          '订单付款后先展示当期参考金额；需等待买家确认收货、度过售后维权期，且对应电商平台完成账期结算后，系统再按平台最终结算金额统一核算。',
        ],
      },
      {
        title: '为什么有时没有记录或金额有变化？',
        items: [
          '未开启推手模式或未完成平台授权时：个人下单按默认买手通道成交，不计入本人自购推广订单；若分享了有效的「好价爆料」则照常计入爆料奖励。',
          '下单链路被覆盖：下单前切去别人分享、直播间、签到页或叠加站外红包，可能由其他渠道归因。',
          '退单或售后：已退款、取消、未付款、失效订单不计；用券或红包抵扣后实付减少时，平台分成也会按实付金额相应调整。',
          '审核与复核未通过：爆料需经人工核验真实性，严禁盗图P图、虚报低价或恶意覆盖在架攻略，违规将取消奖励并限制账号。',
        ],
      },
    ];

    const dispose = () => {
      stopSmartLoading();
      global.clearTimeout(toastTimer);
      global.clearTimeout(bannerDelayTimer);
      bannerDelayTimer = null;
      isCommissionHelpOpen.value = false;
    };
    return {
      toastMessage, smartLoading, showToast, copyText, startSmartLoading, stopSmartLoading, jumpToLink,
      isWeChatBrowser, isSafeWebJumpUrl, composeCopyContent, navigateCurrentWindow,
      shouldBlockDirectJump, showValueGuide, dismissValueGuide,
      isCommissionHelpOpen, openCommissionHelp, closeCommissionHelp, commissionFaqSections,
      isStandalone, desktopGuidePlatform, isDesktopGuideOpen, showDesktopBanner,
      triggerAddToDesktop, dismissDesktopBanner, closeDesktopGuide, dispose,
    };
  };

  shop.createImeGuard = function () {
    const syncElementToRef = (modelRef, el, forceFromDom = false) => {
      if (!el || typeof el.value !== 'string' || !modelRef) return;
      if (forceFromDom || (!String(modelRef.value || '').trim() && el.value.trim())) {
        if (el.composing) el.composing = false;
        if (modelRef.value !== el.value) modelRef.value = el.value;
      }
    };
    const clearElementAndRef = (modelRef, el) => {
      if (el) {
        if (el.composing) el.composing = false;
        if (typeof el.value === 'string') el.value = '';
      }
      if (modelRef) modelRef.value = '';
    };
    const onEnterKeydown = (modelRef, el, submitFn, event) => {
      const eventComposing = Boolean(
        event && (event.isComposing || ((event.keyCode === 229 || event.which === 229) && event.target && event.target.composing))
      );
      if (eventComposing) return false;
      const targetEl = (event && event.target) || el;
      syncElementToRef(modelRef, targetEl, true);
      if (event && typeof event.preventDefault === 'function') event.preventDefault();
      if (typeof submitFn === 'function') submitFn();
      return true;
    };
    return { syncElementToRef, clearElementAndRef, onEnterKeydown };
  };
})(globalThis);
