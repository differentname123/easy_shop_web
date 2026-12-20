// Account, platform authorization and order controller shared by the homepage tabs.
(function (global) {
  'use strict';
  const shop = global.EasyShop = global.EasyShop || {};
  const DEFAULT_AVATAR = 'data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="32" fill="%23f0f2f5"/><circle cx="32" cy="24" r="12" fill="%23cbd5e1"/><path d="M14 54c0-10 8-18 18-18s18 8 18 18" fill="%23cbd5e1"/></svg>';
  const DEFAULT_ORDER_THUMB = 'data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="12" fill="%23f1f5f9"/><path d="M20 22h24l-2 22H22L20 22zm7 0v-2a5 5 0 0 1 10 0v2" fill="none" stroke="%2394a3b8" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  shop.createAccount = function ({ ref, api, session, getPlatforms = () => [], copyText = () => {}, showToast, onSearchKeyword = null, shouldBlockDirectJump = () => false, composeCopyContent = null, navigateCurrentWindow = null, onLoginSuccess = null, onAuthorizedSuccess = null }) {
    const emptyProfile = () => ({ uid: '', phone: '', has_phone: false, help_card_balance: 0, pending_owner_claims_count: 0, nickname: '未登录', avatar: DEFAULT_AVATAR,
      invite_code: '', promoter_mode: false, auth_status: {} });
    const emptyOrders = () => ({ total_commission: 0, settled_commission: 0, refund_commission: 0, refund_count: 0, order_list: [] });
    const isLoggedIn = ref(false), hasPhone = ref(false), uid = ref(''), userProfile = ref(emptyProfile());
    const isPromoterMode = ref(session.promoterMode ? session.promoterMode() : false);
    const isTogglingPromoterMode = ref(false);
    const isRegisterMode = ref(false), showInviteField = ref(false), switchConfirmPending = ref(false), formPhone = ref(''), formPassword = ref(''), formNickname = ref(''), formInviteCode = ref('');
    const isSubmittingAuth = ref(false), isAuthModalOpen = ref(false), currentAuthInfo = ref(null), isCheckingAuth = ref(false);
    const orderPlatform = ref('pdd'), orderDays = ref(7), isSyncingOrders = ref(false), userOrdersData = ref(emptyOrders());
    const orderMessage = ref('');
    let orderGeneration = 0, authGeneration = 0, universalGeneration = 0, disposed = false, authSnapshot = null, orderPollTimer = null;
    let knownToken = session.token();
    let universalSuggestedPlatform = '';
    const universalInput = ref(''), universalPlatform = ref('auto'), universalLoading = ref(false);
    const universalResult = ref(null), universalError = ref(''), universalSuggestedKeyword = ref('');
    const universalGuideModal = ref({ visible: false, text: '', platformName: '淘宝' });
    const closeUniversalGuideModal = () => {
      universalGuideModal.value = { visible: false, text: '', platformName: '淘宝' };
    };
    const copyUniversalGuideFromModal = () => {
      if (!universalGuideModal.value.text) return;
      copyText(
        universalGuideModal.value.text,
        `已复制，打开${universalGuideModal.value.platformName || '平台'} App 即可购买`,
      );
    };
    const resolveUniversalCopyText = (res, fallbackUrl = '') => {
      if (typeof composeCopyContent === 'function') return composeCopyContent(res, fallbackUrl);
      if (!res || typeof res !== 'object') return String(fallbackUrl || '').trim();
      return String(res.command_text || res.promotion_token || res.short_url || res.final_link || res.url || fallbackUrl || '').trim();
    };
    const navigateSafeUrl = url => {
      if (typeof navigateCurrentWindow === 'function') return navigateCurrentWindow(url);
      if (url && /^https?:\/\//i.test(String(url).trim()) && global.location) {
        global.location.href = String(url).trim();
        return true;
      }
      return false;
    };
    const clearUniversalConvert = () => {
      universalGeneration += 1;
      universalInput.value = '';
      universalResult.value = null;
      universalError.value = ''; universalSuggestedKeyword.value = ''; universalSuggestedPlatform = '';
      universalLoading.value = false;
      closeUniversalGuideModal();
    };
    const stopOrderPoll = () => {
      if (orderPollTimer !== null) {
        global.clearTimeout(orderPollTimer);
        orderPollTimer = null;
      }
    };
    const descriptor = platform => getPlatforms().find(item => item.code === platform);
    const platformName = platform => descriptor(platform)?.name || platform;
    const supportsPlatform = (platform, capability) => shop.platformCapability(descriptor(platform), capability);
    // An unavailable authorization endpoint is not evidence that a platform needs no authorization.
    const requiresAuthorization = platform => !(descriptor(platform)?.active && descriptor(platform)?.authorization_required === false);
    const orderAmountLabel = order => ({ paid: '实付', commissionable: '计佣金额' }[order.order_amount_basis] || '订单金额');
    const orderTimeLabel = order => ({ paid: '付款时间', created: '下单时间' }[order.order_time_basis] || '订单时间');
    const orderTimeText = order => order.order_time_str || (order.order_time_basis !== 'created' && order.order_pay_time_str) || '未提供';
    const applyUser = user => {
      const promoterEnabled = Boolean(user?.promoter_mode);
      const boundPhone = Boolean(user?.has_phone || String(user?.phone || '').trim());
      userProfile.value = {
        ...emptyProfile(),
        ...user,
        has_phone: boundPhone,
        help_card_balance: Math.max(0, Number(user?.help_card_balance || 0)),
        pending_owner_claims_count: Math.max(0, Number(user?.pending_owner_claims_count || 0)),
        promoter_mode: promoterEnabled,
        avatar: user.avatar || DEFAULT_AVATAR,
      };
      uid.value = user.uid; isLoggedIn.value = true; hasPhone.value = boundPhone;
      if (!boundPhone && !formPhone.value.trim()) isRegisterMode.value = true;
      knownToken = session.token();
      isPromoterMode.value = promoterEnabled;
      if (session.setPromoterMode) session.setPromoterMode(promoterEnabled);
    };
    const syncPromoterModeFromSession = () => {
      if (!isLoggedIn.value || !session.promoterMode) {
        isPromoterMode.value = false;
        return;
      }
      const stored = session.promoterMode();
      if (isPromoterMode.value !== stored) {
        isPromoterMode.value = stored;
        userProfile.value = { ...userProfile.value, promoter_mode: stored };
      }
    };
    const closeAccountAuth = () => {
      authGeneration += 1; authSnapshot = null; recheck.stop();
      isAuthModalOpen.value = false; currentAuthInfo.value = null; isCheckingAuth.value = false;
    };
    const handleLogout = (notify = true) => {
      const wasLoggedIn = isLoggedIn.value;
      session.clear(); knownToken = ''; orderGeneration += 1; stopOrderPoll(); closeAccountAuth();
      isLoggedIn.value = false; hasPhone.value = false; uid.value = ''; userProfile.value = emptyProfile();
      isPromoterMode.value = false; isTogglingPromoterMode.value = false;
      userOrdersData.value = emptyOrders(); isSyncingOrders.value = false; orderMessage.value = '';
      if (notify || wasLoggedIn) {
        clearUniversalConvert();
        formPassword.value = ''; formNickname.value = ''; formInviteCode.value = '';
        isRegisterMode.value = false; showInviteField.value = false; switchConfirmPending.value = false;
      }
      if (notify && !disposed) showToast('已安全退出登录');
    };
    const invalidSession = () => { handleLogout(false); if (!disposed) showToast('登录凭证已过期，请重新登录'); };
    const applyAuthorization = (data, snapshot, checkOnly = false) => {
      if (disposed || !session.isCurrent(snapshot)) return;
      const platform = data.platform;
      if (!platform) return;
      const previous = currentAuthInfo.value;
      const keepUrl = checkOnly && !data.is_authorized && authSnapshot && session.isCurrent(authSnapshot) &&
        authSnapshot.generation === snapshot.generation && authSnapshot.token === snapshot.token && previous?.platform === platform;
      // A status-only negative response must not discard this session/platform's existing invitation.
      const urls = keepUrl ? { auth_url: previous.auth_url, short_url: previous.short_url } : {};
      currentAuthInfo.value = { ...data, ...urls, platform, platform_name: data.platform_name || platformName(platform) };
      authSnapshot = snapshot;
      userProfile.value = { ...userProfile.value, auth_status: { ...userProfile.value.auth_status,
        [platform]: { ...userProfile.value.auth_status?.[platform], is_authorized: data.is_authorized, bind: data.bind } } };
      if (data.is_authorized) {
        session.forgetPendingAuthorization(platform);
        showToast(`${currentAuthInfo.value.platform_name} 已成功备案`);
        if (typeof onAuthorizedSuccess === 'function') onAuthorizedSuccess(platform);
      }
    };
    const recheck = shop.createAuthRecheck({ api, session, onResult: (data, snapshot) => applyAuthorization(data, snapshot, true), onInvalid: invalidSession,
      onError: () => { if (!disposed) showToast('授权复查失败，可点击重新校验'); } });
    const fetchUserInfo = async () => {
      if (disposed) return false;
      try {
        const result = await session.restore(api);
        if (disposed || result.stale) return false;
        if (result.user && session.isCurrent(result.session)) { applyUser(result.user); return true; }
        if (result.missing || result.invalid) handleLogout(false);
      } catch (error) { global.console.error('获取用户信息失败:', error); }
      return false;
    };
    const syncAndQueryOrders = async (force = false, pollCount = 0) => {
      if (disposed || !isLoggedIn.value || !uid.value || !session.token()) return;
      stopOrderPoll();
      const snapshot = session.capture(), generation = ++orderGeneration;
      const platform = orderPlatform.value, days = orderDays.value;
      if (!supportsPlatform(platform, 'orders')) {
        userOrdersData.value = emptyOrders(); isSyncingOrders.value = false;
        orderMessage.value = `${platformName(platform)}订单能力未配置或暂不可用`;
        return;
      }
      orderMessage.value = ''; isSyncingOrders.value = true;
      try {
        const query = new URLSearchParams({ platform, days });
        const response = await api.post(`/api/order/sync_and_query?${query}`, undefined, { token: snapshot.token });
        if (disposed || generation !== orderGeneration || !session.isCurrent(snapshot) || platform !== orderPlatform.value || days !== orderDays.value) return;
        if (response.ok && response.data.status === 'success' && response.data.data) {
          userOrdersData.value = response.data.data;
          if (force && pollCount === 0) {
            const cooldown = Number(response.data.data.sync_cooldown_remaining || 0);
            if (response.data.data.sync_status !== 'running' && cooldown > 0) {
              showToast(`已刷新本地订单，${cooldown}秒后可再次向平台同步`);
            } else {
              const messages = { running: '已刷新本地订单，后台同步进行中', success: '订单已刷新',
                partial: '订单已刷新，后台同步尚未完成', error: '订单已刷新，后台同步失败，请稍后重试' };
              showToast(messages[response.data.data.sync_status] || '已刷新本地订单');
            }
          } else if (force && pollCount > 0 && response.data.data.sync_status === 'success') {
            showToast('后台订单同步已完成');
          }
          if (response.data.data.sync_status === 'running' && pollCount < 2) {
            orderPollTimer = global.setTimeout(() => {
              if (!disposed && generation === orderGeneration && session.isCurrent(snapshot) && platform === orderPlatform.value && days === orderDays.value) {
                syncAndQueryOrders(force, pollCount + 1);
              } else {
                stopOrderPoll();
              }
            }, 2000);
          }
        } else if (response.status === 401) invalidSession();
        else { orderMessage.value = response.data.detail || response.data.error_msg || '订单查询失败，请重试'; showToast(orderMessage.value); }
      } catch (_) {
        if (!disposed && generation === orderGeneration && session.isCurrent(snapshot)) { orderMessage.value = '订单同步异常，请重试'; showToast(orderMessage.value); }
      } finally { if (generation === orderGeneration) isSyncingOrders.value = false; }
    };
    const handleRegisterOrLogin = async () => {
      if (disposed || isSubmittingAuth.value) return;
      const phone = formPhone.value.trim(), password = formPassword.value.trim();
      if (!phone) return showToast('请输入手机号');
      if (!/^1[3-9]\d{9}$/.test(phone)) return showToast('请输入有效的11位中国大陆手机号');
      if (!password || password.length < 6) return showToast('密码长度不能少于6位');
      const liveTok = session.token();
      if (liveTok && liveTok !== knownToken) {
        isSubmittingAuth.value = true;
        try {
          await fetchUserInfo();
        } finally {
          isSubmittingAuth.value = false;
        }
        knownToken = session.token();
        if (disposed) return;
      }
      const wasUnboundInitial = isLoggedIn.value && !hasPhone.value;
      if (wasUnboundInitial && !isRegisterMode.value && !switchConfirmPending.value) {
        switchConfirmPending.value = true;
        return showToast('当前账号还没绑手机号，切换后本机正在拼的团和必成卡都会找不回（要保留请改点绑定新手机号）。再次点击确认切换', 4200);
      }
      const snapshot = session.capture(); isSubmittingAuth.value = true;
      try {
        const curTok = session.token();
        const postOpts = (wasUnboundInitial && isRegisterMode.value && curTok) ? { token: curTok } : undefined;
        const response = await api.post('/api/user/register_or_login', {
          phone, password, nickname: formNickname.value.trim() || null, invite_code: formInviteCode.value.trim() || null,
          mode: isRegisterMode.value ? 'register' : 'login',
        }, postOpts);
        if (disposed || !session.isCurrent(snapshot)) return;
        const data = response.data;
        if (response.ok && data.status === 'success' && data.user) {
          switchConfirmPending.value = false;
          orderGeneration += 1; closeAccountAuth(); userOrdersData.value = emptyOrders();
          session.saveUser(data.user); applyUser(data.user);
          if (session.clearPendingInvite) session.clearPendingInvite();
          const act = data.action || (isRegisterMode.value ? 'registered' : 'logged_in');
          showToast(
            act === 'bound'
              ? '手机号绑定成功，必成卡与拼团记录已保留！'
              : act === 'registered'
                ? '注册并登录成功！'
                : (wasUnboundInitial ? '已切换至该手机号账号！' : '登录成功！')
          );
          formPassword.value = '';
          if (typeof onLoginSuccess === 'function' && onLoginSuccess(data.user)) return;
          if (isPromoterMode.value) syncAndQueryOrders(false);
        } else showToast(data.detail || data.error_msg || '操作失败');
      } catch (_) { if (!disposed && session.isCurrent(snapshot)) showToast('网络连接异常'); }
      finally { isSubmittingAuth.value = false; }
    };
    const togglePromoterMode = async () => {
      if (disposed || !isLoggedIn.value || !uid.value || isTogglingPromoterMode.value) return;
      const token = session.token();
      if (!token) return invalidSession();
      const snapshot = session.capture();
      const target = !isPromoterMode.value;
      isTogglingPromoterMode.value = true;
      try {
        const response = await api.post('/api/user/promoter_mode', { enabled: target }, { token });
        if (disposed || !session.isCurrent(snapshot)) return;
        if (response.status === 401) {
          invalidSession();
          return;
        }
        if (response.ok && response.data?.status === 'success') {
          const nextMode = Boolean(response.data.promoter_mode);
          isPromoterMode.value = nextMode;
          userProfile.value = { ...userProfile.value, promoter_mode: nextMode };
          if (session.setPromoterMode) session.setPromoterMode(nextMode);
          if (nextMode) {
            showToast('已开启推手模式，可查看佣金并按需完成渠道备案');
            syncAndQueryOrders(false);
          } else {
            closeAccountAuth();
            orderGeneration += 1;
            stopOrderPoll();
            isSyncingOrders.value = false;
            showToast('已切回买家模式：隐藏列表佣金且下单不要求备案');
          }
        } else {
          showToast(response.data?.detail || response.data?.error_msg || '设置失败，请稍后重试');
        }
      } catch (_) {
        if (!disposed && session.isCurrent(snapshot)) showToast('网络请求异常，请稍后重试');
      } finally {
        if (!disposed) isTogglingPromoterMode.value = false;
      }
    };
    const handleCheckAndGetAuth = async (platform, checkOnly = false) => {
      if (disposed) return;
      if (!requiresAuthorization(platform)) return showToast(`${platformName(platform)}无需授权`);
      if (!supportsPlatform(platform, 'authorization')) return showToast(`${platformName(platform)}授权暂未接入或未配置`);
      if (!isLoggedIn.value || !uid.value) { try { global.document?.querySelector?.('.auth-reg-card')?.scrollIntoView?.({ behavior: 'smooth', block: 'center' }); } catch (_) {} return showToast('请先完成手机号登记注册'); }
      if (!session.token()) return invalidSession();
      const snapshot = session.capture(), generation = ++authGeneration;
      recheck.stop(); isCheckingAuth.value = true;
      try {
        const params = new URLSearchParams({ platform });
        if (checkOnly) { params.set('force', 'true'); params.set('check_only', 'true'); }
        const response = await api.get(`/api/user/auth?${params}`, { token: snapshot.token });
        if (disposed || generation !== authGeneration || !session.isCurrent(snapshot)) return;
        if (response.ok && response.data.status === 'success' && (!response.data.platform || response.data.platform === platform)) {
          applyAuthorization({ ...response.data, platform }, snapshot, checkOnly); isAuthModalOpen.value = true;
        } else if (response.status === 401) invalidSession();
        else showToast(response.data.error_msg || response.data.detail || '获取授权状态失败');
      } catch (_) { if (!disposed && generation === authGeneration && session.isCurrent(snapshot)) showToast('网络请求异常'); }
      finally { if (generation === authGeneration) isCheckingAuth.value = false; }
    };
    const handleRecheckAuth = platform => handleCheckAndGetAuth(platform, true);
    const isCurrentAuthWeChatBlocked = () => {
      const info = currentAuthInfo.value;
      const url = info?.auth_url || info?.short_url || '';
      return Boolean(url && shouldBlockDirectJump({ url }, url));
    };
    const openAccountAuth = (copyOnly = false) => {
      if (disposed || !authSnapshot || !session.isCurrent(authSnapshot)) { closeAccountAuth(); return; }
      const info = currentAuthInfo.value, url = info?.auth_url || info?.short_url;
      if (!url) return;
      session.rememberAuthorization(info.platform, authSnapshot);
      const blockedInWeChat = shouldBlockDirectJump({ url }, url);
      copyText(
        url,
        blockedInWeChat
          ? '微信内无法直接打开该授权页，链接已复制，请粘贴到手机自带浏览器打开'
          : '授权链接已复制，可前往平台完成授权',
      );
      recheck.start(info.platform, authSnapshot);
      if (!copyOnly && !blockedInWeChat) {
        navigateSafeUrl(url);
      }
      return url;
    };
    const resumePendingAuthorization = () => {
      if (disposed || !isLoggedIn.value || !uid.value || !session.token()) return;
      const snapshot = session.capture();
      const platform = session.consumePendingAuthorization(snapshot);
      if (!platform || !requiresAuthorization(platform) || !supportsPlatform(platform, 'authorization')) return;
      recheck.start(platform, snapshot);
      return recheck.refresh();
    };
    const switchOrderDays = days => {
      orderDays.value = days; userOrdersData.value = emptyOrders(); return syncAndQueryOrders(false);
    };
    const switchOrderPlatform = platform => {
      if (!descriptor(platform)) return;
      orderPlatform.value = platform; userOrdersData.value = emptyOrders(); return syncAndQueryOrders(false);
    };
    const initializeOrderPlatform = preferred => {
      orderPlatform.value = getPlatforms().find(item => item.code === preferred)?.code || getPlatforms().find(item => item.active)?.code || '';
    };
    const handleUniversalConvert = async () => {
      if (disposed || universalLoading.value) return;
      const text = (universalInput.value || '').trim();
      if (!text) return showToast('请先粘贴商品链接或分享口令文案');
      if (typeof shop.extractInternalShareRoute === 'function') {
        const internalRoute = shop.extractInternalShareRoute(text, global.location ? global.location.origin : '');
        if (internalRoute) {
          universalInput.value = '';
          if (global.location) global.location.href = internalRoute;
          return;
        }
      }
      const generation = ++universalGeneration;
      universalLoading.value = true;
      universalError.value = ''; universalSuggestedKeyword.value = ''; universalSuggestedPlatform = '';
      universalResult.value = null;
      try {
        const token = session.token();
        const body = {
          text,
          platform: universalPlatform.value || 'auto',
          uid: (isLoggedIn.value && isPromoterMode.value && uid.value) ? uid.value : null,
        };
        const response = await api.post('/api/promote/universal', body, token ? { token } : {});
        if (disposed || generation !== universalGeneration) return;
        const data = response.data || {};
        if (response.ok && data.status === 'success') {
          universalResult.value = data;
          if (data.need_auth && data.auth_msg) {
            showToast(data.auth_msg);
          } else if (data.resolution_kind === 'degraded_product') {
            showToast('已生成下单通道，商品卡片因上游限流暂未返回，可稍后重试详情');
          } else if (data.resolution_kind === 'coupon_or_venue') {
            showToast('已为您找到官方领券或活动会场入口');
          } else {
            showToast('已查到优惠与官方下单入口！');
          }
        } else if (response.status === 401) {
          invalidSession();
        } else {
          const msg = data.error_msg || data.detail || '未能解析或转换该内容，请检查输入格式';
          universalError.value = msg; universalSuggestedKeyword.value = data.suggested_keyword || ''; universalSuggestedPlatform = data.suggested_platform || '';
        }
      } catch (_) {
        if (!disposed && generation === universalGeneration) {
          universalError.value = '网络请求异常，请稍后重试';
        }
      } finally {
        if (generation === universalGeneration) universalLoading.value = false;
      }
    };
    const copyUniversalCommand = () => {
      const res = universalResult.value;
      if (!res) return;
      const text = resolveUniversalCopyText(res);
      if (text) copyText(text, '领券口令/文案已复制！');
    };
    const copyUniversalShortLink = () => {
      const res = universalResult.value;
      if (!res) return;
      const link = res.short_url || res.final_link || res.url;
      if (link) copyText(link, '领券短链已复制！');
    };
    const buyUniversalProduct = () => {
      const res = universalResult.value;
      if (!res) return;
      const link = res.final_link || res.short_url || res.url;
      const content = resolveUniversalCopyText(res, link);
      const platCode = String(res.platform || res.product?.platform || '').trim().toLowerCase();
      const platLabel = res.platform_name || res.product?.platform_name || platformName(platCode) || '淘宝';
      if (shouldBlockDirectJump(res, link)) {
        if (content) {
          universalGuideModal.value = { visible: true, text: content, platformName: platLabel };
          copyText(content, `已复制，打开${platLabel} App 即可购买`);
        } else {
          showToast('暂无有效跳转链接或口令');
        }
        return;
      }
      if (content && res.promotion_token) {
        copyText(content, '口令已自动复制，正在打开购买页...');
      }
      if (link) {
        navigateSafeUrl(link);
      }
    };
    const searchUniversalKeyword = () => { if (universalSuggestedKeyword.value && typeof onSearchKeyword === 'function') onSearchKeyword(universalSuggestedKeyword.value, universalSuggestedPlatform); };
    const shareSiteInvite = () => {
      const origin = (global.location && global.location.origin) || '';
      const code = isLoggedIn.value ? (userProfile.value.invite_code || (session.myInviteCode ? session.myInviteCode() : '') || '') : '';
      const text = shop.buildSiteShareText(origin, code);
      copyText(text, code ? '✅ 专属邀请链接已复制，好友打开注册即自动填写邀请码！' : '✅ 网站推荐链接已复制，快发给微信好友吧！');
    };
    const handleAvatarError = event => { if (event?.target) event.target.src = DEFAULT_AVATAR; };
    const handleOrderThumbError = event => {
      const el = event?.target;
      if (!el) return;
      if (el.src && el.src.startsWith('http://') && global.location?.protocol === 'https:') {
        el.src = el.src.replace(/^http:\/\//, 'https://');
        return;
      }
      if (el.src !== DEFAULT_ORDER_THUMB) el.src = DEFAULT_ORDER_THUMB;
    };
    return {
      isLoggedIn, hasPhone, uid, userProfile, isPromoterMode, isTogglingPromoterMode, togglePromoterMode, syncPromoterModeFromSession,
      isRegisterMode, showInviteField, switchConfirmPending, formPhone, formPassword, formNickname, formInviteCode,
      isSubmittingAuth, handleRegisterOrLogin, handleLogout, fetchUserInfo, shareSiteInvite,
      isAuthModalOpen, currentAuthInfo, isCheckingAuth, handleCheckAndGetAuth, handleRecheckAuth, closeAccountAuth, openAccountAuth, isCurrentAuthWeChatBlocked,
      refreshAuthorization: recheck.refresh, resumePendingAuthorization, supportsPlatform, requiresAuthorization,
      orderAmountLabel, orderTimeLabel, orderTimeText,
      orderPlatform, orderDays, orderMessage, isSyncingOrders, userOrdersData, syncAndQueryOrders, switchOrderDays,
      switchOrderPlatform, initializeOrderPlatform,
      universalInput, universalPlatform, universalLoading, universalResult, universalError, universalSuggestedKeyword,
      universalGuideModal, closeUniversalGuideModal, copyUniversalGuideFromModal, resolveUniversalCopyText,
      handleUniversalConvert, clearUniversalConvert, copyUniversalCommand, copyUniversalShortLink, buyUniversalProduct, searchUniversalKeyword,
      orderKey: order => shop.orderKey({ ...order, platform: order.platform || orderPlatform.value }),
      defaultAvatar: DEFAULT_AVATAR, handleAvatarError, defaultOrderThumb: DEFAULT_ORDER_THUMB, handleOrderThumbError,
      dispose: () => { disposed = true; orderGeneration += 1; universalGeneration += 1; stopOrderPoll(); closeAccountAuth(); closeUniversalGuideModal(); },
    };
  };
})(globalThis);
