// 纯本地商品标题规格解析与单价计算内核（扩展与测试共用，零网络请求）
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.EasyShopUnitPrice = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  function cleanTitleText(raw) {
    return String(raw || '')
      .replace(/【[^】]{1,24}】/g, ' ')
      .replace(/\[[^\]]{1,24}\]/g, ' ')
      .replace(/（[^）]*[约折≈每合=][^）]*）/g, ' ')
      .replace(/\([^)]*[约折≈每合=][^)]*\)/g, ' ')
      // 去掉如 10kg(20斤) 或 500g(1斤) 括号内重复换算，防止双倍累加
      .replace(/(kg|g|ml|l|斤|抽|片)\s*[（(]\s*\d+(?:\.\d+)?\s*(?:斤|g|kg|ml|l|张)\s*[）)]/gi, '$1')
      // 抽纸标题常见 "100抽300张*24包"，剥离中间的 "300张" 避免拆散抽数与包数且避免误按张数算
      .replace(/(\d+(?:\.\d+)?\s*抽)\s*\d+(?:\.\d+)?\s*张/gi, '$1')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function detectCategory(title) {
    const t = String(title || '');
    if (/湿厕纸/.test(t)) return 'wipes_toilet';
    if (/湿巾|柔湿巾|手口湿巾/.test(t)) return 'wipes';
    if (/抽纸|面巾纸|软抽|纸巾/.test(t) && !/卷纸/.test(t)) return 'tissue';
    if (/卷纸|卫生纸/.test(t)) return 'roll_paper';
    if (/纯牛奶|牛奶|酸奶|矿泉水|纯净水|饮用水|可乐|雪碧|气泡水|啤酒|食用油|花生油|玉米油|葵花籽油/.test(t)) {
      return 'liquid';
    }
    if (/洗衣液|洗洁精|柔顺剂|大米|猫粮|狗粮|洗衣粉/.test(t)) {
      return 'weight';
    }
    return 'auto';
  }

  function sumPackSpecs(text, unitRegexStr, unitConverter) {
    // 匹配 "100抽*24包" / "24包*100抽" / "250ml×24盒" / "2kg*2瓶+500g*2袋"
    let working = text;
    let total = 0;

    // 1. 先匹配 数量 + 包装词 * 规格 + 单位，如 "24包*100抽"、"24盒x250ml"
    const countFirstRe = new RegExp(
      '(\\d+(?:\\.\\d+)?)\\s*(?:包|盒|瓶|袋|桶|罐|听|箱|提|卷)\\s*[*×xX·/]\\s*(\\d+(?:\\.\\d+)?)\\s*(' + unitRegexStr + ')',
      'gi'
    );
    working = working.replace(countFirstRe, function (_m, cnt, spec, unit) {
      const val = Number(cnt) * Number(spec) * unitConverter(unit);
      if (Number.isFinite(val) && val > 0) total += val;
      return ' ';
    });

    // 2. 再匹配 规格 + 单位 * 数量，如 "100抽*24包"、"250ml*24"、"2kg×2瓶"
    const specFirstRe = new RegExp(
      '(\\d+(?:\\.\\d+)?)\\s*(' + unitRegexStr + ')\\s*[*×xX]\\s*(\\d+(?:\\.\\d+)?)\\s*(?:包|盒|瓶|袋|桶|罐|听|箱|提|卷)?',
      'gi'
    );
    working = working.replace(specFirstRe, function (_m, spec, unit, cnt) {
      const val = Number(spec) * unitConverter(unit) * Number(cnt);
      if (Number.isFinite(val) && val > 0) total += val;
      return ' ';
    });

    // 3. 处理同句中的独立规格 + 数量，如 "100抽24包"、"250ml 24盒"（中间无乘号）
    const adjSpecCountRe = new RegExp(
      '(\\d+(?:\\.\\d+)?)\\s*(' + unitRegexStr + ')\\s*(\\d+(?:\\.\\d+)?)\\s*(?:包|盒|瓶|袋|桶|罐|听|卷)',
      'gi'
    );
    working = working.replace(adjSpecCountRe, function (_m, spec, unit, cnt) {
      const val = Number(spec) * unitConverter(unit) * Number(cnt);
      if (Number.isFinite(val) && val > 0) total += val;
      return ' ';
    });

    // 4. 处理剩余单个或 "+" 连接的净规格，如 "2kg+500g"、"5kg"、"100抽"
    const singleRe = new RegExp('(\\d+(?:\\.\\d+)?)\\s*(' + unitRegexStr + ')(?![A-Za-z0-9])', 'gi');
    working.replace(singleRe, function (_m, spec, unit) {
      const val = Number(spec) * unitConverter(unit);
      if (Number.isFinite(val) && val > 0) total += val;
      return ' ';
    });

    return total;
  }

  function parseUnitQuantity(rawTitle, categoryHint) {
    const clean = cleanTitleText(rawTitle);
    const cat = categoryHint && categoryHint !== 'auto' ? categoryHint : detectCategory(clean);

    // 抽纸绝不把 "张" 当成 "抽"
    if (cat === 'tissue' || (cat === 'auto' && /抽/.test(clean))) {
      const totalDraws = sumPackSpecs(clean, '抽', () => 1);
      if (totalDraws > 0) {
        return {
          category: 'tissue',
          divisor: 100,
          totalBase: totalDraws,
          totalText: `${Math.round(totalDraws)} 抽`,
          unitLabel: '元/100抽',
        };
      }
    }

    if (cat === 'wipes_toilet' || cat === 'wipes') {
      const unitStr = cat === 'wipes_toilet' ? '片|抽' : '抽|片';
      const totalCount = sumPackSpecs(clean, unitStr, () => 1);
      if (totalCount > 0) {
        return {
          category: cat,
          divisor: 80,
          totalBase: totalCount,
          totalText: `${Math.round(totalCount)} ${cat === 'wipes_toilet' ? '片' : '抽'}`,
          unitLabel: cat === 'wipes_toilet' ? '元/80片' : '元/80抽',
        };
      }
    }

    if (cat === 'liquid' || (cat === 'auto' && /(?:ml|mL|升|L(?![A-Za-z]))/i.test(clean))) {
      const totalMl = sumPackSpecs(clean, 'ml|升|l', u => {
        const lower = String(u).toLowerCase();
        return (lower === 'l' || lower === '升') ? 1000 : 1;
      });
      if (totalMl > 0) {
        const liters = totalMl / 1000;
        return {
          category: 'liquid',
          divisor: 1000,
          totalBase: totalMl,
          totalText: `${Number(liters.toFixed(2))} L`,
          unitLabel: '元/升(L)',
        };
      }
    }

    // 固液重量折算（斤）
    const totalGrams = sumPackSpecs(clean, 'kg|千克|公斤|g|克|斤', u => {
      const lower = String(u).toLowerCase();
      if (lower === 'kg' || lower === '千克' || lower === '公斤') return 1000;
      if (lower === '斤') return 500;
      return 1;
    });
    if (totalGrams > 0) {
      const jin = totalGrams / 500;
      return {
        category: cat === 'auto' ? 'weight' : cat,
        divisor: 500,
        totalBase: totalGrams,
        totalText: `${Number(jin.toFixed(2))} 斤`,
        unitLabel: '元/斤',
      };
    }

    return null;
  }

  function computeUnitPrice(options) {
    const opts = options || {};
    const title = String(opts.title || '').trim();
    const price = Number(opts.price);
    if (!title || !Number.isFinite(price) || price <= 0) return null;

    const parsed = parseUnitQuantity(title, opts.categoryHint || 'auto');
    if (!parsed || !(parsed.totalBase > 0)) return null;

    const qtyUnits = parsed.totalBase / parsed.divisor;
    if (!(qtyUnits > 0)) return null;

    const unitPrice = price / qtyUnits;
    return {
      title,
      price,
      category: parsed.category,
      totalText: parsed.totalText,
      unitLabel: parsed.unitLabel,
      unitPrice: Number(unitPrice.toFixed(2)),
    };
  }

  function calculateDirect(mode, price, count, specVal, specUnit) {
    const p = Number(price);
    const c = Number(count);
    const s = Number(specVal);
    if (!(p > 0 && c > 0 && s > 0)) return null;
    if (mode === 'tissue') {
      const total = c * s;
      return {
        totalText: `${Math.round(total)} 抽`,
        unitLabel: '元/100抽',
        unitPrice: Number((p / (total / 100)).toFixed(2)),
      };
    }
    if (mode === 'liquid') {
      const mul = (specUnit === 'l' || specUnit === 'kg') ? 1000 : (specUnit === 'jin' ? 500 : 1);
      const totalMl = c * s * mul;
      return {
        totalText: `${Number((totalMl / 1000).toFixed(2))} L`,
        unitLabel: '元/升(L)',
        unitPrice: Number((p / (totalMl / 1000)).toFixed(2)),
      };
    }
    const mul = (specUnit === 'kg' || specUnit === 'l') ? 1000 : (specUnit === 'jin' ? 500 : 1);
    const totalG = c * s * mul;
    return {
      totalText: `${Number((totalG / 500).toFixed(2))} 斤`,
      unitLabel: '元/斤',
      unitPrice: Number((p / (totalG / 500)).toFixed(2)),
    };
  }

  return {
    cleanTitleText,
    detectCategory,
    parseUnitQuantity,
    computeUnitPrice,
    calculateDirect,
  };
});
