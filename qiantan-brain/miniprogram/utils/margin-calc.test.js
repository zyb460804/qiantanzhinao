const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const marginCalc = require('./margin-calc');

describe('margin-calc · 生鲜损耗与毛利保本测算器', () => {
  it('预设品类覆盖主流生鲜，包含蔬菜、水果、水产与肉禽', () => {
    assert.ok(marginCalc.PRESET_CATEGORIES.length >= 6);
    const ids = marginCalc.PRESET_CATEGORIES.map((c) => c.id);
    assert.ok(ids.includes('leafy'));
    assert.ok(ids.includes('fruits'));
    assert.ok(ids.includes('seafood'));
    assert.ok(ids.includes('meat'));
  });

  it('有效成本测算：进价 2.00 元/斤，损耗 15% 时，真实有效保本底价为 2.35 元/斤', () => {
    // 2.0 / (1 - 0.15) = 2.0 / 0.85 = 2.3529... ≈ 2.35
    const eff = marginCalc.calculateEffectiveCost(2.0, 0.15);
    assert.equal(eff, 2.35);
  });

  it('建议售价测算：有效成本 2.35 元/斤，目标毛利率 30% 时，建议售价为 3.36 元/斤', () => {
    // 2.35 / (1 - 0.30) = 2.35 / 0.70 = 3.3571... ≈ 3.36
    const suggested = marginCalc.calculateSuggestedPrice(2.0, 0.15, 0.30);
    assert.equal(suggested, 3.36);
  });

  it('边界容错：进价为 0 或负数时，返回 0 而不产生 NaN 或除以零异常', () => {
    assert.equal(marginCalc.calculateEffectiveCost(0, 0.15), 0);
    assert.equal(marginCalc.calculateEffectiveCost(-5, 0.15), 0);
    assert.equal(marginCalc.calculateSuggestedPrice(0, 0.15, 0.3), 0);
  });

  it('边界容错：极端损耗率（>=95%）或负损耗率安全归一化', () => {
    const rate1 = marginCalc.normalizeRate(-0.1, 0.05);
    assert.equal(rate1, 0.05);

    const rate2 = marginCalc.normalizeRate(0.99);
    assert.equal(rate2, 0.95);
  });

  it('calculateMarginMetrics 输出完整指标卡片字段', () => {
    const metrics = marginCalc.calculateMarginMetrics({
      costPrice: 4.5,
      lossRate: 0.10,
      targetMarginRate: 0.25
    });

    assert.equal(metrics.costPrice, 4.5);
    assert.equal(metrics.lossPercentText, '10%');
    assert.equal(metrics.targetMarginPercentText, '25%');
    // 4.5 / 0.9 = 5.00
    assert.equal(metrics.breakevenPrice, 5.0);
    assert.equal(metrics.breakevenText, '5.00');
    // 5.0 / 0.75 = 6.67
    assert.equal(metrics.suggestedPrice, 6.67);
    assert.equal(metrics.suggestedText, '6.67');
    assert.equal(metrics.profitPerUnit, 1.67);
    assert.equal(metrics.profitPerUnitText, '1.67');
    assert.ok(metrics.actualMarginRate > 24 && metrics.actualMarginRate <= 26);
    assert.ok(typeof metrics.clearanceText === 'string');
  });

  it('清仓测算：上午出货已覆盖总进货成本时，晚市清仓保本线标记为 0（任意卖皆净赚）', () => {
    // 进价 2.0，损耗 10%，卖价 5.0（高毛利）
    const metrics = marginCalc.calculateMarginMetrics({
      costPrice: 2.0,
      lossRate: 0.10,
      targetMarginRate: 0.50
    });
    // 0.7 * 0.9 * 5.0 = 3.15 > 2.0 (已收回成本)
    assert.equal(metrics.clearanceBreakeven, 0);
    assert.ok(metrics.clearanceText.includes('已收回成本'));
  });
});
