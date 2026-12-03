var test = require('node:test');
var assert = require('node:assert');
var debtPoster = require('./debt-poster');

test('debt-poster · builds full debt poster specification', function (t) {
  var spec = debtPoster.buildDebtPosterSpec({
    customerName: '李老板（川湘菜馆）',
    stallName: '老张晨光生鲜摊',
    amount: 380.50,
    dueDate: '2026-11-20',
    dateStr: '2026-11-16'
  });

  assert.ok(spec);
  assert.strictEqual(spec.canvas.width, 640);
  assert.strictEqual(spec.canvas.height, 920);

  // 验证熟客信息与金额
  assert.strictEqual(spec.debtInfo.customerName, '李老板（川湘菜馆）');
  assert.strictEqual(spec.debtInfo.amountText, '¥380.50');
  assert.strictEqual(spec.debtInfo.amount, 380.50);

  // 验证红印章
  assert.strictEqual(spec.stamp.text, '待结清');
  assert.strictEqual(spec.stamp.color, '#CB3122');

  // 验证二维码矩阵生成（113 字节链接按 ISO/IEC 18004 自动升维至适配版本，如 V6 = 41x41）
  assert.ok(Array.isArray(spec.qrCode.matrix));
  var qrSize = spec.qrCode.matrix.length;
  assert.ok(qrSize >= 25 && (qrSize - 17) % 4 === 0, 'QR matrix size must satisfy 4*V + 17');
  assert.strictEqual(spec.qrCode.matrix[0].length, qrSize);
  assert.strictEqual(spec.qrCode.matrix[0][qrSize - 1], 1);
  assert.strictEqual(spec.qrCode.matrix[qrSize - 1][0], 1);
});

test('debt-poster · formats courteous debt share message', function (t) {
  var msg = debtPoster.formatDebtShareMessage('张姐', 45.0, '老王蔬菜摊');
  assert.ok(msg.includes('老王蔬菜摊'));
  assert.ok(msg.includes('张姐'));
  assert.ok(msg.includes('¥45.00'));
  assert.ok(msg.includes('生鲜微利经营'));

  var msgObj = debtPoster.formatDebtShareMessage({ customerName: '陈哥', amount: 88.5, stallName: '阿明水产' });
  assert.ok(msgObj.includes('陈哥'));
  assert.ok(msgObj.includes('¥88.50'));
});

test('debt-poster · synthesizes itemized WeChat customer statement text', function (t) {
  var text = debtPoster.formatCustomerStatementText({
    customerName: '李老板',
    stallName: '老张晨光生鲜摊',
    totalCharge: 520,
    totalRepay: 200,
    balance: 320,
    items: [
      { direction: 'charge', amount: 320, created_at_text: '11-15 08:30', note: '五花肉20斤' },
      { direction: 'repay', amount: 200, created_at_text: '11-16 17:00', note: '微信转账' }
    ]
  });
  assert.ok(text.includes('【老张晨光生鲜摊 · 熟客往来对账单】'));
  assert.ok(text.includes('客户：李老板'));
  assert.ok(text.includes('累计赊账：¥520.00'));
  assert.ok(text.includes('累计回款：¥200.00'));
  assert.ok(text.includes('当前待结：¥320.00'));
  assert.ok(text.includes('1. [赊账] +¥320.00 · 11-15 08:30 (五花肉20斤)'));
  assert.ok(text.includes('2. [回款] -¥200.00 · 11-16 17:00 (微信转账)'));
});

test('debt-poster · evaluates debt aging & credit limit health', function (t) {
  var h1 = debtPoster.evaluateDebtHealth({ balance: 150, creditLimit: 500, overdueDays: 3 });
  assert.strictEqual(h1.level, 'healthy');
  assert.strictEqual(h1.utilizationPct, 30);

  var h2 = debtPoster.evaluateDebtHealth({ balance: 600, creditLimit: 500, overdueDays: 5 });
  assert.strictEqual(h2.level, 'over_limit');
  assert.strictEqual(h2.utilizationPct, 120);

  var h3 = debtPoster.evaluateDebtHealth({ balance: 300, creditLimit: 500, overdueDays: 35, isOverdue: true });
  assert.strictEqual(h3.level, 'high_risk');

  var h4 = debtPoster.evaluateDebtHealth({ balance: 200, creditLimit: 500, isBlocked: true });
  assert.strictEqual(h4.level, 'blocked');
});
