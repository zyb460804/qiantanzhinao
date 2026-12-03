/**
 * new-features.adversarial.test.js
 * 针对新开发扩展功能的对抗性极端边界、异常注入与容灾稳定性深度测试
 * 
 * 覆盖模块：
 *   1. thermal-printer.js (ESC/POS 协议打印驱动)
 *   2. esl-sync.js (电子价签 BLE 同步与 CRC16 校验)
 *   3. debt-poster.js (熟客对账小票海报生成与文案排版)
 *   4. weather-forecasting.js (环境气象进价传导推演与明日三件事)
 *   5. broadcast.js (Voice A11y 适老语音复读与互斥队列)
 */

var test = require('node:test');
var assert = require('node:assert');

var printer = require('./thermal-printer');
var esl = require('./esl-sync');
var debtPoster = require('./debt-poster');
var weatherForecasting = require('./weather-forecasting');
var broadcast = require('./broadcast');

test('Adversarial · thermal-printer 极端边界与容灾测试', function (t) {
  // 1. 空输入与防御性容错
  assert.strictEqual(printer.getDisplayWidth(null), 0);
  assert.strictEqual(printer.getDisplayWidth(undefined), 0);
  assert.strictEqual(printer.getDisplayWidth(12345), 5);

  // 2. 超长文本与双列排版折行
  var longName = '超级无敌高山有机纯天然无公害超长名字大西瓜（礼盒特选装）';
  var lineWrap = printer.formatTwoColumns(longName, '¥999.00', 32);
  assert.ok(lineWrap.includes('\n'), '超长品名应自动安全折行');
  assert.ok(lineWrap.endsWith('¥999.00'), '折行后右侧金额仍需对齐在右边界');

  // 3. 空小票对象与缺省字段容灾
  var emptyReceipt = printer.buildReceiptBuffer({}, { paperWidth: 58 });
  assert.ok(emptyReceipt instanceof Uint8Array);
  assert.ok(emptyReceipt.length > 50);

  // 4. 极端数据：包含 200 件商品的大单吞吐与性能
  var massiveItems = [];
  for (var i = 0; i < 200; i++) {
    massiveItems.push({
      name: '商品#' + i,
      spec: '规格A',
      price: 1.5,
      quantity: 10,
      total: 15.0
    });
  }
  var t0 = Date.now();
  var massiveBuffer = printer.buildReceiptBuffer({
    stallName: '高并发测试摊位',
    items: massiveItems,
    totalAmount: 3000.0,
    paidAmount: 3000.0
  }, { paperWidth: 80 });
  var elapsed = Date.now() - t0;

  assert.ok(massiveBuffer.length > 3000, '200件商品的大单缓冲区应完整生成');
  assert.ok(elapsed < 200, '200件商品的小票二进制构建应在 200ms 内极速完成（实测: ' + elapsed + 'ms）');

  // 5. 浮点数、NaN、负数优惠边界
  var badMathReceipt = printer.buildReceiptBuffer({
    totalAmount: NaN,
    discountAmount: -20, // 非法负数优惠
    paidAmount: '无效金额',
    items: [{ name: '测试品', price: 0.0001, quantity: '0.003斤', total: 0.0000003 }]
  });
  assert.ok(badMathReceipt instanceof Uint8Array, '包含异常数值输入时不应抛出未捕获异常');
});

test('Adversarial · esl-sync 电子价签协议对抗与位运算边界', function (t) {
  // 1. Tag ID 越界溢出防护 (Tag ID 限制在 16-bit 0~65535)
  var packetOverflow = esl.buildEslPacket({ tagId: 70000 });
  assert.strictEqual(packetOverflow.length, 20);
  assert.strictEqual(packetOverflow[0], 0xAA);
  assert.strictEqual(packetOverflow[1], 0x55);

  // 2. 价格浮点精度陷阱 (例如 1.005 * 100 = 100.49999999999999)
  var packetFloat = esl.buildEslPacket({ originalPrice: 1.005, currentPrice: 0.07 });
  // 1.005 应该四舍五入为 101 分 (0x0065)
  assert.strictEqual(packetFloat[4], 0x00);
  assert.strictEqual(packetFloat[5], 0x65);
  // 0.07 应该为 7 分 (0x0007)
  assert.strictEqual(packetFloat[6], 0x00);
  assert.strictEqual(packetFloat[7], 0x07);

  // 3. 未知单位 fallback
  var packetUnknownUnit = esl.buildEslPacket({ unit: '火星单位' });
  assert.strictEqual(packetUnknownUnit[8], 0x01, '未知生鲜单位应平稳降级为 0x01(斤)');

  // 4. 超长汉字商品名截断
  var packetLongName = esl.buildEslPacket({ name: '超级无敌长的大番茄' });
  assert.strictEqual(packetLongName.length, 20, '任何长名称数据包长度必须严格保持 20 字节');

  // 5. 批量出清输入异常：null、空数组、非法折扣比率
  var batchEmpty = esl.buildBatchClearancePackets(null, -0.5);
  assert.deepStrictEqual(batchEmpty, []);

  var batchWeirdRate = esl.buildBatchClearancePackets([{ name: '土豆', price: 10 }], 1.5);
  // 传入非法 >1 折扣率时，应回退默认 0.8
  assert.strictEqual(batchWeirdRate[0].discountedPrice, 8.0);
});

test('Adversarial · debt-poster 催款对账海报边界与防注入', function (t) {
  // 1. 空输入防御
  var specEmpty = debtPoster.buildDebtPosterSpec(null);
  assert.ok(specEmpty);
  assert.strictEqual(specEmpty.debtInfo.customerName, '熟客');
  assert.strictEqual(specEmpty.debtInfo.amount, 0);
  assert.strictEqual(specEmpty.debtInfo.amountText, '¥0.00');

  // 2. 恶意特殊字符与脚本注入防御 (XSS / SQLi 样本文本)
  var specXss = debtPoster.buildDebtPosterSpec({
    customerName: '<script>alert(1)</script>王总',
    amount: 128.555,
    stallName: 'DELETE FROM stalls;--'
  });
  assert.strictEqual(specXss.debtInfo.amount, 128.555);
  assert.strictEqual(specXss.debtInfo.amountText, '¥128.56', '金额应严格两位四舍五入');
  assert.ok(specXss.debtInfo.customerName.length <= 12, '姓名长度必须做安全截断');

  // 3. 巨额欠款格式化
  var specHuge = debtPoster.buildDebtPosterSpec({ amount: 999999.99 });
  assert.strictEqual(specHuge.debtInfo.amountText, '¥999999.99');

  // 4. 催款文案格式化边界
  var msgNull = debtPoster.formatDebtShareMessage(null, undefined, null);
  assert.ok(msgNull.includes('老朋友'));
  assert.ok(msgNull.includes('¥0.00'));
  assert.ok(msgNull.includes('千摊摊位'));
});

test('Adversarial · weather-forecasting 极端气象边界与缺失值容灾', function (t) {
  // 1. 全部字段缺失防御
  var reportNull = weatherForecasting.analyzeWeatherImpact(null);
  assert.strictEqual(reportNull.riskLevel, 'NORMAL');
  assert.strictEqual(reportNull.actionCode, 'STABLE');

  // 2. 酷热天气 (气温 >= 35)
  var reportHot = weatherForecasting.analyzeWeatherImpact({ temp_high: 38, weather_type: '晴热大风' });
  assert.strictEqual(reportHot.riskLevel, 'HIGH');
  assert.strictEqual(reportHot.actionCode, 'HEAT_CLEAR');

  // 3. 极寒暴跌 (气温 <= 5 或骤降 >= 8)
  var reportCold = weatherForecasting.analyzeWeatherImpact({ temp_low: -2, temp_drop: 10, weather_type: '大雪' });
  assert.strictEqual(reportCold.riskLevel, 'HIGH');
  assert.strictEqual(reportCold.actionCode, 'COLD_BOOST');
  assert.ok(reportCold.leafyAdvice.includes('茼蒿'));

  // 4. 明日三件事全零/负数/缺失入参
  var tasksEmpty = weatherForecasting.generateThreeKeyTasks(null, null, null);
  assert.strictEqual(tasksEmpty.length, 3);
  assert.strictEqual(tasksEmpty[0].id, 'TASK_PURCHASE');
  assert.strictEqual(tasksEmpty[1].id, 'TASK_FEFO');
  assert.strictEqual(tasksEmpty[2].id, 'TASK_CREDIT');

  // 5. 极端逾期欠款高压态
  var tasksHighPressure = weatherForecasting.generateThreeKeyTasks(
    { rain_prob: 90, weather_type: '暴雨' },
    { expiringCount: 15 },
    { overdueCount: 8, totalDebtAmount: 12500 }
  );
  assert.strictEqual(tasksHighPressure[0].level, 'danger');
  assert.strictEqual(tasksHighPressure[1].level, 'warning');
  assert.strictEqual(tasksHighPressure[2].level, 'danger');
  assert.ok(tasksHighPressure[2].desc.includes('12500.00'));
});

test('Adversarial · broadcast 长辈语音复读与高并发防叠音互斥', function (t) {
  // 1. 长辈语音复读空串与特殊字符容错
  var p1 = broadcast.speakAssistance('');
  assert.ok(p1 instanceof Promise);

  // 2. 模拟高并发同时调用收款与语音复读，高优先级收款绝不被顶替
  var eventsEmitted = [];
  var unsub = broadcast.onBroadcast(function (data) {
    eventsEmitted.push(data);
  });

  return Promise.all([
    broadcast.speakAssistance('长辈点击单价四块五'),
    broadcast.announcePayment(88.0),
    broadcast.speakAssistance('长辈输入两斤')
  ]).then(function () {
    unsub();
    assert.ok(eventsEmitted.length >= 3);
    var paymentEvents = eventsEmitted.filter(function (e) { return e.event === 'PAYMENT_RECEIVED'; });
    assert.strictEqual(paymentEvents.length, 1);
    assert.strictEqual(paymentEvents[0].amount, '88');
  });
});
