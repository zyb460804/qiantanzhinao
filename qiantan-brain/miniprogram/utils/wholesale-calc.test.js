var test = require('node:test');
var assert = require('node:assert/strict');
var wholesaleCalc = require('./wholesale-calc');

test('calcBoxToNet: 120元/箱, 毛重34斤, 皮重4斤, 损耗5%, 历史均价3.2元 -> 净重30斤, 净单价4.00元/斤, 大涨预警', function () {
  var res = wholesaleCalc.calcBoxToNet({
    boxPrice: 120,
    boxCount: 1,
    grossWeight: 34,
    tareWeight: 4,
    lossRate: 5,
    historyAvgCost: 3.2
  });
  assert.equal(res.ok, true);
  assert.equal(res.netWeight, 30);
  assert.equal(res.netUnitCost, 4);
  assert.equal(res.sellableWeight, 28.5);
  assert.equal(res.effectiveBreakevenCost, 4.21);
  assert.equal(res.priceSpikeLevel, 'high_alert');
  assert.equal(res.priceDeltaPct, 25);
});

test('calcBoxToNet: 多箱进货与低价红利识别', function () {
  var res = wholesaleCalc.calcBoxToNet({
    boxPrice: 45,
    boxCount: 2,
    grossWeight: 22,
    tareWeight: 2,
    lossRate: 0,
    historyAvgCost: 3.0
  });
  assert.equal(res.ok, true);
  assert.equal(res.totalCost, 90);
  assert.equal(res.netWeight, 40);
  assert.equal(res.netUnitCost, 2.25);
  assert.equal(res.priceSpikeLevel, 'drop_opportunity');
  assert.equal(res.priceDeltaPct, -25);
});

test('calcBoxToNet: 边界与非法参数校验（皮重>=毛重、零或负价格）', function () {
  assert.equal(wholesaleCalc.calcBoxToNet({ boxPrice: 0, grossWeight: 20 }).ok, false);
  assert.equal(wholesaleCalc.calcBoxToNet({ boxPrice: 100, grossWeight: 10, tareWeight: 10 }).reason, 'tare_exceeds_gross');
  assert.equal(wholesaleCalc.calcBoxToNet({ boxPrice: 100, grossWeight: 10, tareWeight: 12 }).reason, 'tare_exceeds_gross');
  assert.equal(wholesaleCalc.calcBoxToNet({ boxPrice: 100, grossWeight: 10, tareWeight: 1, lossRate: 90 }).reason, 'invalid_loss_rate');
});
