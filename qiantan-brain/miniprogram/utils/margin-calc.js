/**
 * 生鲜损耗与保鲜毛利测算器 (Fresh Waste & Margin Calculator)
 * 标杆参考：美团开店宝、微信收款商业版商户端、有赞零售生鲜版。
 * 
 * 解决痛点：
 * 菜市场摊主进货通常整筐整箱（如 100 斤青菜进价 2.0 元/斤，总成本 200 元）；
 * 但生鲜在运输、摘烂叶、脱水、切根过程存在自然损耗率（通常 5%~25%）。
 * 摊主不能用单纯进价加价，否则损耗会导致实际毛利断崖式缩水甚至亏本。
 * 本模块提供：
 * 1. 真实有效成本与保本底价测算
 * 2. 目标毛利建议售价与单斤利润测算
 * 3. 晚市甩卖清仓保本底线测算
 * 4. 常见品类经验损耗率预设
 */

var PRESET_CATEGORIES = [
  { id: 'leafy', name: '绿叶蔬菜', defaultLossRate: 0.15, hint: '摘黄叶切根脱水折损大，经验损耗 12%~18%' },
  { id: 'fruit_veg', name: '茄果瓜豆', defaultLossRate: 0.08, hint: '番茄黄瓜豆角磕碰压损，经验损耗 6%~10%' },
  { id: 'root', name: '根茎薯芋', defaultLossRate: 0.04, hint: '土豆萝卜耐储耐放，泥沙去皮折损约 3%~5%' },
  { id: 'fruits', name: '时令水果', defaultLossRate: 0.18, hint: '浆果与熟果碰伤腐烂较快，经验损耗 15%~22%' },
  { id: 'seafood', name: '鲜活水产', defaultLossRate: 0.12, hint: '吐水沥水与死耗折损，经验损耗 8%~15%' },
  { id: 'meat', name: '生鲜肉禽', defaultLossRate: 0.05, hint: '剔骨修脂与血水挥发，经验损耗 4%~8%' },
];

/** 金额精度四舍五入到分 */
function roundMoney(val) {
  var n = Number(val);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return Math.round((n + Number.EPSILON) * 100) / 100;
}

/**
 * 校验并限制损耗率在安全范围 [0, 0.9]
 */
function normalizeRate(rate, defaultVal) {
  var r = Number(rate);
  if (!Number.isFinite(r) || r < 0) return defaultVal || 0;
  if (r >= 0.95) return 0.95; // 超过 95% 视为极端损毁
  return r;
}

/**
 * 1. 计算实际有效成本（即摊上可售部分的实际进货底价）
 * 有效成本 = 进货单价 / (1 - 损耗率)
 * @param {number} costPrice 进货单价（元/斤）
 * @param {number} lossRate 损耗率（0~1，如 0.15 表示 15%）
 * @returns {number} 保本底价
 */
function calculateEffectiveCost(costPrice, lossRate) {
  var cost = Number(costPrice);
  if (!Number.isFinite(cost) || cost <= 0) return 0;
  var rate = normalizeRate(lossRate, 0);
  if (rate >= 1) return cost;
  return roundMoney(cost / (1 - rate));
}

/**
 * 2. 计算目标毛利建议售价
 * 毛利率 = (售价 - 有效成本) / 售价  =>  售价 = 有效成本 / (1 - 目标毛利率)
 * @param {number} costPrice 进货单价
 * @param {number} lossRate 损耗率
 * @param {number} targetMarginRate 目标毛利率（0~0.9，如 0.30 表示 30%）
 * @returns {number} 建议售价
 */
function calculateSuggestedPrice(costPrice, lossRate, targetMarginRate) {
  var effCost = calculateEffectiveCost(costPrice, lossRate);
  if (effCost <= 0) return 0;
  var margin = normalizeRate(targetMarginRate, 0.25);
  if (margin >= 0.9) margin = 0.89; // 上限保护
  return roundMoney(effCost / (1 - margin));
}

/**
 * 3. 完整指标卡片测算
 * @param {Object} params
 * @param {number} params.costPrice 进货单价 (元/斤)
 * @param {number} [params.lossRate=0.10] 损耗率
 * @param {number} [params.targetMarginRate=0.30] 目标毛利率
 * @returns {Object} 包含有效成本、保本价、建议售价、单斤毛利、晚市保本线
 */
function calculateMarginMetrics(params) {
  params = params || {};
  var cost = Number(params.costPrice) || 0;
  var lossRate = normalizeRate(params.lossRate, 0.10);
  var targetMargin = normalizeRate(params.targetMarginRate, 0.30);

  var breakevenPrice = calculateEffectiveCost(cost, lossRate);
  var suggestedPrice = calculateSuggestedPrice(cost, lossRate, targetMargin);
  var profitPerUnit = suggestedPrice > breakevenPrice ? roundMoney(suggestedPrice - breakevenPrice) : 0;
  var actualMarginRate = suggestedPrice > 0 ? roundMoney((profitPerUnit / suggestedPrice) * 100) : 0;

  // 晚市清仓保本底线：假设上午正常售价已出货 70%，剩余 30% 只要覆盖未收回总成本即可
  // 总成本 = cost; 已收回 = 0.7 * (1 - lossRate) * suggestedPrice
  var sellableRate = 1 - lossRate;
  var morningSoldRate = 0.7 * sellableRate;
  var morningRevenue = morningSoldRate * suggestedPrice;
  var remainingRate = 0.3 * sellableRate;
  var clearanceBreakeven = 0;

  if (morningRevenue >= cost) {
    // 已经收回总成本，晚市出多少都是净赚，底线 0
    clearanceBreakeven = 0;
  } else if (remainingRate > 0) {
    clearanceBreakeven = roundMoney((cost - morningRevenue) / remainingRate);
  }

  return {
    costPrice: roundMoney(cost),
    lossRate: lossRate,
    lossPercentText: Math.round(lossRate * 100) + '%',
    targetMarginRate: targetMargin,
    targetMarginPercentText: Math.round(targetMargin * 100) + '%',
    breakevenPrice: breakevenPrice,
    breakevenText: breakevenPrice.toFixed(2),
    suggestedPrice: suggestedPrice,
    suggestedText: suggestedPrice.toFixed(2),
    profitPerUnit: profitPerUnit,
    profitPerUnitText: profitPerUnit.toFixed(2),
    actualMarginRate: actualMarginRate,
    actualMarginText: actualMarginRate.toFixed(1) + '%',
    clearanceBreakeven: clearanceBreakeven,
    clearanceText: clearanceBreakeven > 0 ? clearanceBreakeven.toFixed(2) : '已收回成本(任意甩卖)'
  };
}

module.exports = {
  PRESET_CATEGORIES: PRESET_CATEGORIES,
  calculateEffectiveCost: calculateEffectiveCost,
  calculateSuggestedPrice: calculateSuggestedPrice,
  calculateMarginMetrics: calculateMarginMetrics,
  roundMoney: roundMoney,
  normalizeRate: normalizeRate
};
