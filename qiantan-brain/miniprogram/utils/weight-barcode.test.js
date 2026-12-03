const { describe, it } = require('node:test');
const assert = require('node:assert');
const wb = require('./weight-barcode');

// 独立实现 MOD-10（与被测模块不共用函数），用于构造合法计价码，确保校验位测试真实有效。
function independentCheckDigit(first12) {
  let sum = 0;
  for (let i = 0; i < 12; i++) sum += Number(first12[i]) * (i % 2 === 0 ? 1 : 3);
  return (10 - (sum % 10)) % 10;
}

// prefix2: 2 位前缀；sku5: 5 位商品码；payload5: 5 位重量/数量位
function makeCode(prefix2, sku5, payload5) {
  const body = prefix2 + sku5 + payload5;
  return body + independentCheckDigit(body);
}

describe('parseWeightBarcode · 合法 EAN-13 生鲜计价码', () => {
  it('前缀 20：商品码 / 重量 / 校验位均正确解析', () => {
    const raw = makeCode('20', '12345', '01250');
    const r = wb.parseWeightBarcode(raw);
    assert.equal(r.ok, true);
    assert.equal(r.reason, '');
    assert.equal(r.barcode, raw);
    assert.equal(r.skuCode, '12345');
    assert.equal(r.qty, 1.25);
    // 金额位一律忽略：返回值不得出现金额/单价字段
    assert.equal(r.amount, undefined);
    assert.equal(r.price, undefined);
    assert.equal(Object.prototype.hasOwnProperty.call(r, 'amount'), false);
  });

  it('前缀 29 同样合法（20-29 全区间）', () => {
    const r = wb.parseWeightBarcode(makeCode('29', '00007', '00500'));
    assert.equal(r.ok, true);
    assert.equal(r.skuCode, '00007');
    assert.equal(r.qty, 0.5);
  });

  it('重量精度：5 位数据位按 3 位小数解析', () => {
    assert.equal(wb.parseWeightBarcode(makeCode('21', '00001', '00125')).qty, 0.125);
    assert.equal(wb.parseWeightBarcode(makeCode('22', '00001', '00001')).qty, 0.001);
    assert.equal(wb.parseWeightBarcode(makeCode('23', '00001', '99999')).qty, 99.999);
  });

  it('商品码前导零不被吞掉（字符串而非数字）', () => {
    const r = wb.parseWeightBarcode(makeCode('20', '00042', '01000'));
    assert.equal(r.skuCode, '00042');
    assert.equal(typeof r.skuCode, 'string');
  });

  it('带前后空白可容错（扫码结果常夹换行/空格）', () => {
    const raw = makeCode('20', '12345', '01250');
    const r = wb.parseWeightBarcode('  ' + raw + '\n');
    assert.equal(r.ok, true);
    assert.equal(r.barcode, raw);
    assert.equal(r.qty, 1.25);
  });

  it('MOD-10 校验位实现与 EAN-13 标准样例一致', () => {
    // 标准样例 4006381333931，校验位为 1
    assert.equal(wb.mod10CheckDigit('400638133393'), 1);
    assert.equal(wb.WEIGHT_SCALE, 1000);
  });
});

describe('parseWeightBarcode · 失败路径（优雅返回 ok:false + 中文 reason）', () => {
  it('校验位错误 → 中文原因含「校验」', () => {
    const good = makeCode('20', '12345', '01250');
    const bad = good.slice(0, 12) + ((Number(good[12]) + 1) % 10);
    const r = wb.parseWeightBarcode(bad);
    assert.equal(r.ok, false);
    assert.equal(r.qty, 0);
    assert.match(r.reason, /校验/);
  });

  it('非法前缀（13 位且校验位正确，但非 20-29）→ 原因含「前缀」', () => {
    const r = wb.parseWeightBarcode(makeCode('19', '12345', '01250'));
    assert.equal(r.ok, false);
    assert.match(r.reason, /前缀/);
  });

  it('非数字（含字母 / 符号）→ 原因含「纯数字」', () => {
    const r = wb.parseWeightBarcode('20abc1234501250');
    assert.equal(r.ok, false);
    assert.match(r.reason, /纯数字/);
    assert.equal(wb.parseWeightBarcode('2012345-01250X').ok, false);
  });

  it('超长（>13 位）→ 原因含「超长」', () => {
    const r = wb.parseWeightBarcode('20123450125000'); // 14 位纯数字
    assert.equal(r.ok, false);
    assert.match(r.reason, /超长/);
  });

  it('长度不足（<13 位）→ 原因含「不足」', () => {
    const r = wb.parseWeightBarcode('201234501250');
    assert.equal(r.ok, false);
    assert.match(r.reason, /不足/);
  });

  it('空串 / 纯空白 / null / undefined → 优雅失败', () => {
    for (const v of ['', '   ', null, undefined]) {
      const r = wb.parseWeightBarcode(v);
      assert.equal(r.ok, false);
      assert.equal(r.qty, 0);
      assert.ok(r.reason.length > 0);
    }
  });

  it('重量位为 0 → 拒绝加购（中文原因含「0」）', () => {
    const r = wb.parseWeightBarcode(makeCode('20', '12345', '00000'));
    assert.equal(r.ok, false);
    assert.equal(r.qty, 0);
    assert.match(r.reason, /0/);
  });
});
