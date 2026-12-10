(function () {
  'use strict';

  const SITE_ORIGIN = 'https://www.shop.easyeverything.cn';
  const STORAGE_KEY = 'easyshop_compare_items_v1';

  const titleInput = document.getElementById('prodTitle');
  const priceInput = document.getElementById('prodPrice');
  const catHint = document.getElementById('catHint');
  const unitResult = document.getElementById('unitResult');
  const compareListEl = document.getElementById('compareList');
  const compareEmptyEl = document.getElementById('compareEmpty');

  let currentComputed = null;

  function renderCalculation() {
    const title = titleInput.value.trim();
    const price = Number(priceInput.value);
    const computed = globalThis.EasyShopUnitPrice.computeUnitPrice({
      title,
      price,
      categoryHint: catHint.value,
    });
    currentComputed = computed;
    if (!title) {
      unitResult.textContent = '输入或读取商品名称（含规格如 100抽*24包 / 250ml*24盒）即可算单价';
      return;
    }
    if (!(price > 0)) {
      unitResult.textContent = '请填写大于 0 的券后实付价';
      return;
    }
    if (!computed) {
      unitResult.textContent = '未能从标题识别出重量/容量/抽数，可直接点右侧去官网查隐藏券';
      return;
    }
    unitResult.innerHTML = '';
    const line1 = document.createElement('div');
    line1.textContent = '识别总规格：' + computed.totalText + '（实付 ¥' + computed.price.toFixed(2) + '）';
    const line2 = document.createElement('div');
    line2.appendChild(document.createTextNode('折合单价：'));
    const strong = document.createElement('strong');
    strong.textContent = computed.unitPrice.toFixed(2) + ' ' + computed.unitLabel;
    line2.appendChild(strong);
    unitResult.appendChild(line1);
    unitResult.appendChild(line2);
  }

  function renderCompareList(items) {
    compareListEl.innerHTML = '';
    if (!Array.isArray(items) || items.length === 0) {
      compareEmptyEl.style.display = '';
      return;
    }
    compareEmptyEl.style.display = 'none';
    const sorted = [...items].sort((a, b) => Number(a.unitPrice) - Number(b.unitPrice));
    sorted.forEach(function (item) {
      const li = document.createElement('li');
      li.className = 'p-compare-item';
      const nameSpan = document.createElement('span');
      nameSpan.className = 'p-compare-name';
      nameSpan.title = item.title;
      nameSpan.textContent = item.title;
      const priceSpan = document.createElement('span');
      priceSpan.className = 'p-compare-price';
      priceSpan.textContent = Number(item.unitPrice).toFixed(2) + ' ' + item.unitLabel;
      li.appendChild(nameSpan);
      li.appendChild(priceSpan);
      compareListEl.appendChild(li);
    });
  }

  function loadCompareList() {
    if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.local) {
      chrome.storage.local.get([STORAGE_KEY], function (data) {
        renderCompareList(data[STORAGE_KEY] || []);
      });
    }
  }

  function addCurrentToCompare() {
    if (!currentComputed) {
      renderCalculation();
      if (!currentComputed) return;
    }
    if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.local) {
      chrome.storage.local.get([STORAGE_KEY], function (data) {
        const list = Array.isArray(data[STORAGE_KEY]) ? data[STORAGE_KEY] : [];
        const deduped = list.filter(it => it.title !== currentComputed.title);
        deduped.unshift({
          title: currentComputed.title,
          unitPrice: currentComputed.unitPrice,
          unitLabel: currentComputed.unitLabel,
        });
        const trimmed = deduped.slice(0, 10);
        chrome.storage.local.set({ [STORAGE_KEY]: trimmed }, function () {
          renderCompareList(trimmed);
        });
      });
    }
  }

  function openTab(url) {
    if (typeof chrome !== 'undefined' && chrome.tabs && chrome.tabs.create) {
      chrome.tabs.create({ url });
    } else {
      window.open(url, '_blank', 'noopener');
    }
  }

  document.getElementById('btnAddCompare').addEventListener('click', addCurrentToCompare);
  document.getElementById('btnClearCompare').addEventListener('click', function () {
    if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.local) {
      chrome.storage.local.set({ [STORAGE_KEY]: [] }, function () {
        renderCompareList([]);
      });
    }
  });
  document.getElementById('btnSearchCoupon').addEventListener('click', function () {
    const q = titleInput.value.trim().slice(0, 50);
    const target = q ? `${SITE_ORIGIN}/?q=${encodeURIComponent(q)}` : `${SITE_ORIGIN}/`;
    openTab(target);
  });
  document.getElementById('btnGroupHelp').addEventListener('click', function () {
    openTab(`${SITE_ORIGIN}/group_help`);
  });
  document.getElementById('btnCalcPage').addEventListener('click', function () {
    openTab(`${SITE_ORIGIN}/guide/manjian-coudan.html`);
  });

  [titleInput, priceInput, catHint].forEach(el => {
    el.addEventListener('input', renderCalculation);
    el.addEventListener('change', renderCalculation);
  });

  loadCompareList();
  if (typeof chrome !== 'undefined' && chrome.tabs && chrome.tabs.query) {
    chrome.tabs.query({ active: true, currentWindow: true }, function (tabs) {
      const tab = tabs && tabs[0];
      if (!tab || !tab.id) return renderCalculation();
      chrome.tabs.sendMessage(tab.id, { type: 'EASYSHOP_READ_PRODUCT' }, function (resp) {
        if (chrome.runtime && chrome.runtime.lastError) {
          renderCalculation();
          return;
        }
        if (resp && resp.title) titleInput.value = resp.title;
        if (resp && resp.price > 0) priceInput.value = String(resp.price);
        renderCalculation();
      });
    });
  } else {
    renderCalculation();
  }
})();
