var test = require('node:test');
var assert = require('node:assert');
var wf = require('./weather-forecasting');

test('weather-forecasting · heavy rain impact analysis', function (t) {
  var weather = {
    rain_prob: 85,
    weather_type: '暴雨转大雨',
    temp_high: 20,
    temp_low: 16
  };

  var report = wf.analyzeWeatherImpact(weather);
  assert.strictEqual(report.riskLevel, 'SEVERE');
  assert.strictEqual(report.actionCode, 'RAIN_GUARD');
  assert.strictEqual(report.priceHikePct, 20);
  assert.ok(report.leafyAdvice.includes('下调 15%'));
  assert.ok(report.rootAdvice.includes('加备'));
});

test('weather-forecasting · normal weather analysis', function (t) {
  var weather = {
    rain_prob: 10,
    weather_type: '多云',
    temp_high: 22,
    temp_low: 15
  };

  var report = wf.analyzeWeatherImpact(weather);
  assert.strictEqual(report.riskLevel, 'NORMAL');
  assert.strictEqual(report.actionCode, 'STABLE');
  assert.strictEqual(report.priceHikePct, 0);
});

test('weather-forecasting · generate three key tasks aggregation', function (t) {
  var weather = { rain_prob: 80, weather_type: '雷阵雨' };
  var inventory = { expiringCount: 3 };
  var credit = { overdueCount: 2, totalDebtAmount: 450.0 };

  var tasks = wf.generateThreeKeyTasks(weather, inventory, credit);
  assert.strictEqual(tasks.length, 3);

  // Task 1: 暴雨采购
  assert.strictEqual(tasks[0].id, 'TASK_PURCHASE');
  assert.strictEqual(tasks[0].level, 'danger');
  assert.ok(tasks[0].title.includes('抗雨'));

  // Task 2: FEFO 出清
  assert.strictEqual(tasks[1].id, 'TASK_FEFO');
  assert.strictEqual(tasks[1].level, 'warning');
  assert.ok(tasks[1].desc.includes('3 项'));

  // Task 3: 赊销催收
  assert.strictEqual(tasks[2].id, 'TASK_CREDIT');
  assert.strictEqual(tasks[2].level, 'danger');
  assert.ok(tasks[2].desc.includes('2 笔'));
  assert.ok(tasks[2].desc.includes('450.00'));
});
