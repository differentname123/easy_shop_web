// ==UserScript==
// @name         好价商品 · 淘宝京东拼多多单价折算与查隐藏券助手
// @namespace    https://www.shop.easyeverything.cn/
// @version      1.0.0
// @description  本地自动折算商品页每百抽/每升/每斤单价，并一键前往好价商品官网查询隐藏优惠券或拼多多多人团互助。
// @author       好价商品
// @match        https://item.taobao.com/*
// @match        https://detail.tmall.com/*
// @match        https://detail.tmall.hk/*
// @match        https://item.jd.com/*
// @match        https://item.yiyaojd.com/*
// @match        https://npcitem.jd.hk/*
// @match        https://mobile.yangkeduo.com/*
// @match        https://yangkeduo.com/*
// @grant        none
// @antifeature  referral-link 点击跳转按钮后前往好价商品官网查券，部分官网导购链接含合规电商推广分成。
// @license      MIT
// ==/UserScript==

(function () {
  'use strict';

  const SITE_ORIGIN = 'https://www.shop.easyeverything.cn';

  function cleanTitle(raw) {
    return String(raw || '')
      .replace(/【[^】]{1,24}】/g, ' ')
      .replace(/\[[^\]]{1,24}\]/g, ' ')
      .replace(/(kg|g|ml|l|斤|抽|片)\s*[（(]\s*\d+(?:\.\d+)?\s*(?:斤|g|kg|ml|l|张)\s*[）)]/gi, '$1')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function sumSpecs(text, unitRe, mulFn) {
    let w = text;
    let total = 0;
    w = w.replace(new RegExp('(\\d+(?:\\.\\d+)?)\\s*(?:包|盒|瓶|袋|桶|罐|听|箱|提|卷)\\s*[*×xX·/]\\s*(\\d+(?:\\.\\d+)?)\\s*(' + unitRe + ')', 'gi'),
      (_, c, s, u) => { total += Number(c) * Number(s) * mulFn(u); return ' '; });
    w = w.replace(new RegExp('(\\d+(?:\\.\\d+)?)\\s*(' + unitRe + ')\\s*[*×xX]\\s*(\\d+(?:\\.\\d+)?)\\s*(?:包|盒|瓶|袋|桶|罐|听|箱|提|卷)?', 'gi'),
      (_, s, u, c) => { total += Number(s) * mulFn(u) * Number(c); return ' '; });
    w = w.replace(new RegExp('(\\d+(?:\\.\\d+)?)\\s*(' + unitRe + ')(?![A-Za-z0-9])', 'gi'),
      (_, s, u) => { total += Number(s) * mulFn(u); return ' '; });
    return total;
  }

  function calcSummary(rawTitle, price) {
    if (!rawTitle || !(price > 0)) return '';
    const t = cleanTitle(rawTitle);
    if (/抽纸|面巾纸|软抽/.test(t) && !/卷纸/.test(t)) {
      const draws = sumSpecs(t, '抽', () => 1);
      if (draws > 0) return `${(price / (draws / 100)).toFixed(2)} 元/100抽`;
    }
    if (/(?:ml|mL|升|L(?![A-Za-z]))/i.test(t)) {
      const ml = sumSpecs(t, 'ml|升|l', u => (/^(?:l|升)$/i.test(u) ? 1000 : 1));
      if (ml > 0) return `${(price / (ml / 1000)).toFixed(2)} 元/升`;
    }
    const g = sumSpecs(t, 'kg|千克|公斤|g|克|斤', u => (/^(?:kg|千克|公斤)$/i.test(u) ? 1000 : (u === '斤' ? 500 : 1)));
    if (g > 0) return `${(price / (g / 500)).toFixed(2)} 元/斤`;
    return '';
  }

  function readPageInfo() {
    const pick = sels => {
      for (const s of sels) {
        const el = document.querySelector(s);
        if (el && el.textContent && el.textContent.trim()) return el.textContent.replace(/\s+/g, ' ').trim();
      }
      return '';
    };
    const title = pick(['h1[class*="mainTitle"]', 'div[class*="ItemHeader--mainTitle"]', '.tb-main-title', '.sku-name', 'h1'])
      || document.title.replace(/[-–—|｜]\s*(?:淘宝网|天猫|京东|拼多多).*$/i, '').trim();
    const pText = pick(['[class*="SecurityPrice"] [class*="priceText"]', '.tm-price', '.tb-rmb-num', '.p-price .price']);
    const m = pText.match(/(\d+(?:\.\d{1,2})?)/);
    return { title: title.slice(0, 80), price: m ? Number(m[1]) : 0 };
  }

  function mountWidget() {
    if (document.getElementById('easyshop-unit-pill')) return;
    const info = readPageInfo();
    const unitText = calcSummary(info.title, info.price);

    const wrap = document.createElement('div');
    wrap.id = 'easyshop-unit-pill';
    wrap.style.cssText = 'position:fixed;right:14px;bottom:84px;z-index:2147483640;background:#fff;border:1px solid #f3b5b1;border-radius:10px;box-shadow:0 4px 16px rgba(0,0,0,.12);padding:8px 11px;font-family:-apple-system,PingFang SC,Microsoft YaHei,sans-serif;font-size:12px;color:#222;max-width:210px;';

    const head = document.createElement('div');
    head.style.cssText = 'display:flex;justify-content:space-between;align-items:center;gap:8px;font-weight:700;color:#e02e24;';
    head.textContent = unitText ? `单价≈${unitText}` : '好价商品助手';

    const closeBtn = document.createElement('span');
    closeBtn.textContent = '×';
    closeBtn.style.cssText = 'cursor:pointer;color:#999;font-size:14px;padding:0 2px;';
    closeBtn.onclick = () => wrap.remove();
    head.appendChild(closeBtn);
    wrap.appendChild(head);

    const btn = document.createElement('a');
    btn.href = info.title ? `${SITE_ORIGIN}/?q=${encodeURIComponent(info.title.slice(0, 50))}` : `${SITE_ORIGIN}/`;
    btn.target = '_blank';
    btn.rel = 'noopener noreferrer';
    btn.textContent = '查隐藏券与同款底价 ›';
    btn.style.cssText = 'display:block;margin-top:6px;padding:5px 8px;background:#e02e24;color:#fff;border-radius:6px;text-align:center;text-decoration:none;font-weight:600;';
    wrap.appendChild(btn);

    document.body.appendChild(wrap);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => setTimeout(mountWidget, 1200));
  } else {
    setTimeout(mountWidget, 1200);
  }
})();
