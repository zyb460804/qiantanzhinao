var test = require('node:test');
var assert = require('node:assert/strict');
var smartWeigh = require('./smart-weigh');

test('calcReverseWeight: 10元买3.5元/斤生鲜 -> 2.857斤 (约 2斤8两半, 1429g)', function () {
  var res = smartWeigh.calcReverseWeight(10, 3.5);
  assert.equal(res.ok, true);
  assert.equal(res.weightJin, 2.857);
  assert.equal(res.weightGrams, 1429);
  assert.equal(res.subtotal, 10);
  assert.equal(res.colloquialText, '约 2斤8两半');
});

test('calcReverseWeight: 5元买10元/斤 -> 0.5斤 (约 5两, 250g)', function () {
  var res = smartWeigh.calcReverseWeight(5, 10);
  assert.equal(res.ok, true);
  assert.equal(res.weightJin, 0.5);
  assert.equal(res.weightJinText, '0.5');
  assert.equal(res.weightGrams, 250);
  assert.equal(res.colloquialText, '约 5两');
});

test('calcReverseWeight: 非法金额或单价拦截', function () {
  assert.equal(smartWeigh.calcReverseWeight(0, 5).ok, false);
  assert.equal(smartWeigh.calcReverseWeight(-10, 5).ok, false);
  assert.equal(smartWeigh.calcReverseWeight(20, 0).ok, false);
  assert.equal(smartWeigh.calcReverseWeight('abc', 5).ok, false);
  assert.equal(smartWeigh.calcReverseWeight(200000, 5).reason, 'amount_too_large');
});

test('buildSmartRoundingOptions: 生成抹分、抹角凑整元与凑整5元档并校验成本保护线', function () {
  var opts = smartWeigh.buildSmartRoundingOptions(21.36, 20.5);
  assert.equal(opts.length, 3);
  assert.equal(opts[0].key, 'drop_fen');
  assert.equal(opts[0].finalAmount, 21.3);
  assert.equal(opts[0].safe, true);

  assert.equal(opts[1].key, 'drop_jiao');
  assert.equal(opts[1].finalAmount, 21);
  assert.equal(opts[1].safe, true);

  assert.equal(opts[2].key, 'round_five');
  assert.equal(opts[2].finalAmount, 20);
  assert.equal(opts[2].safe, false); // 20 < 20.5 成本底线
});
