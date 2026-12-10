// 仅响应扩展弹窗查询当前商品页公开标题与展示价格，零网络请求、零篡改页面、零暗刷 Cookie
(function () {
  'use strict';

  function pickFirstText(selectors) {
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el && el.textContent) {
        const txt = el.textContent.replace(/\s+/g, ' ').trim();
        if (txt) return txt;
      }
    }
    return '';
  }

  function extractPriceNumber(text) {
    const m = String(text || '').match(/(\d+(?:\.\d{1,2})?)/);
    return m ? Number(m[1]) : 0;
  }

  function readProductSnapshot() {
    const host = (location.hostname || '').toLowerCase();
    let title = pickFirstText([
      'h1[class*="mainTitle"]',
      'div[class*="ItemHeader--mainTitle"]',
      '.tb-main-title',
      '.sku-name',
      '#sku-name',
      'h1',
    ]);
    if (!title) {
      title = String(document.title || '')
        .replace(/[-–—|｜]\s*(?:淘宝网|天猫|京东|拼多多).*$/i, '')
        .trim();
    }

    const priceText = pickFirstText([
      '[class*="SecurityPrice"] [class*="priceText"]',
      '[class*="OriginPrice"] [class*="priceText"]',
      '.tm-price',
      '.tb-rmb-num',
      '.p-price .price',
      '.J-p-100',
      '[class*="price-wrap"] [class*="price"]',
    ]);
    const price = extractPriceNumber(priceText);

    let platform = '电商';
    if (host.includes('jd.com') || host.includes('jd.hk')) platform = '京东';
    else if (host.includes('taobao.com') || host.includes('tmall.')) platform = '淘宝/天猫';
    else if (host.includes('pinduoduo.com') || host.includes('yangkeduo.com')) platform = '拼多多';

    return {
      title: title.slice(0, 120),
      price: Number.isFinite(price) && price > 0 ? price : 0,
      platform,
      url: location.href,
    };
  }

  if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.onMessage) {
    chrome.runtime.onMessage.addListener(function (msg, _sender, sendResponse) {
      if (msg && msg.type === 'EASYSHOP_READ_PRODUCT') {
        sendResponse(readProductSnapshot());
      }
    });
  }
})();
