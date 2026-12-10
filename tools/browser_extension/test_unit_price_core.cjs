'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const core = require('./unit_price_core.js');

test('tissue parsing never confuses 张数 with 抽数', () => {
  const res = core.computeUnitPrice({
    title: '维达抽纸超韧3层100抽300张*24包整箱装',
    price: 29.9,
  });
  assert.ok(res);
  assert.equal(res.category, 'tissue');
  assert.equal(res.unitLabel, '元/100抽');
  assert.equal(res.totalText, '2400 抽');
  assert.equal(res.unitPrice, 1.25);
});

test('liquid parsing handles ml*count and liter specs', () => {
  const milk = core.computeUnitPrice({
    title: '伊利纯牛奶250ml*24盒整箱',
    price: 49.9,
  });
  assert.ok(milk);
  assert.equal(milk.category, 'liquid');
  assert.equal(milk.totalText, '6 L');
  assert.equal(milk.unitLabel, '元/升(L)');
  assert.equal(milk.unitPrice, 8.32);
});

test('weight parsing avoids double counting parenthesized conversions and sums + combos', () => {
  const rice = core.computeUnitPrice({
    title: '金龙鱼东北大米10kg（20斤）家庭装',
    price: 48.0,
  });
  assert.ok(rice);
  assert.equal(rice.totalText, '20 斤');
  assert.equal(rice.unitPrice, 2.4);

  const laundry = core.computeUnitPrice({
    title: '蓝月亮洗衣液2kg*2瓶+500g*2袋补充装',
    price: 39.9,
  });
  assert.ok(laundry);
  assert.equal(laundry.totalText, '10 斤');
  assert.equal(laundry.unitPrice, 3.99);
});

test('direct calculation helper matches guide formulas', () => {
  const r1 = core.calculateDirect('tissue', 24, 20, 100, 'draw');
  assert.equal(r1.unitPrice, 1.2);
  const r2 = core.calculateDirect('liquid', 48, 24, 250, 'ml');
  assert.equal(r2.unitPrice, 8.0);
  const r3 = core.calculateDirect('weight', 30, 2, 2.5, 'kg');
  assert.equal(r3.unitPrice, 3.0);
});
