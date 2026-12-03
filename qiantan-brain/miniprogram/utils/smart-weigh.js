/**
 * 生鲜收银「定额反算斤两 & 智能抹零凑整」引擎 (Phase 3 · Round 8)
 *
 * 业务场景对标（银豹生鲜 / 有赞零售生鲜称重 / 微信商业版）：
 *   1. 定额反算斤两 (calcReverseWeight)：
 *      菜市买菜高频话术："老板，给我拿 10 块钱的排骨 / 5 块钱的圣女果"。
 *      输入顾客目标金额 (targetAmount) 与单价 (unitPrice，元/斤)，
 *      自动反算：
 *        - 精确称重斤数 weightJin（保留 3 位小数，对接电子秤克数）
 *        - 克数 weightGrams（1 斤 = 500g，四舍五入到整克）
 *        - 市井口语化斤两提示 colloquialText（如 "约 2斤8两半"）
 *        - 复核小计金额 subtotal（锁定等于 targetAmount，消除浮点找零尾差）
 *   2. 智能抹零凑整方案生成 (buildSmartRoundingOptions)：
 *      根据应收金额 payableAmount 与成本底线 costTotal，生成：
 *        - 抹分（保留到角 / 整元）
 *        - 抹角凑整元
 *        - 凑整 5 元 / 10 元档
 *      并标注每档让利金额 discount 与毛利安全标记 safe（finalAmount >= costTotal）。
 */

function roundTo(val, digits) {
  var factor = Math.pow(10, digits || 2);
  return Math.round((Number(val) || 0) * factor) / factor;
}

/**
 * 将斤数转换为市井口语称呼（如 2.857 斤 -> "约 2斤8两半"）
 * @param {number} weightJin
 * @returns {string}
 */
function formatColloquialWeight(weightJin) {
  var w = Number(weightJin);
  if (!isFinite(w) || w <= 0) return '0两';
  var totalLiang = Math.round(w * 10 * 2) / 2; // 精确到半两 (0.5两)
  var jin = Math.floor(totalLiang / 10);
  var remLiang = totalLiang - jin * 10;
  var wholeLiang = Math.floor(remLiang);
  var hasHalf = (remLiang - wholeLiang) >= 0.4;

  var parts = [];
  if (jin > 0) parts.push(jin + '斤');
  if (wholeLiang > 0) {
    parts.push(wholeLiang + '两' + (hasHalf ? '半' : ''));
  } else if (hasHalf) {
    parts.push(jin > 0 ? '半两' : '半两');
  }
  if (!parts.length) return '不足半两';
  return '约 ' + parts.join('');
}

/**
 * 定额反算斤两
 * @param {number|string} targetAmount 顾客期望消费金额（元）
 * @param {number|string} unitPrice 商品单价（元/斤）
 * @returns {Object}
 */
function calcReverseWeight(targetAmount, unitPrice) {
  var amt = Number(targetAmount);
  var price = Number(unitPrice);
  if (!isFinite(amt) || amt <= 0) {
    return { ok: false, reason: 'invalid_amount', message: '请输入大于 0 的目标金额' };
  }
  if (amt > 100000) {
    return { ok: false, reason: 'amount_too_large', message: '单笔定额不能超过 100000 元' };
  }
  if (!isFinite(price) || price <= 0) {
    return { ok: false, reason: 'invalid_price', message: '商品单价必须大于 0' };
  }

  var rawJin = amt / price;
  var weightJin = roundTo(rawJin, 3);
  if (weightJin <= 0) {
    return { ok: false, reason: 'weight_too_small', message: '反算重量过小，无法称重' };
  }
  var weightGrams = Math.round(rawJin * 500);
  var subtotal = roundTo(amt, 2);

  return {
    ok: true,
    targetAmount: subtotal,
    unitPrice: roundTo(price, 2),
    weightJin: weightJin,
    weightJinText: weightJin.toFixed(3).replace(/\.?0+$/, ''),
    weightGrams: weightGrams,
    colloquialText: formatColloquialWeight(weightJin),
    subtotal: subtotal
  };
}

/**
 * 智能抹零凑整建议生成
 * @param {number|string} payableAmount 当前应收金额
 * @param {number|string} [costTotal=0] 当前整单成本底线（可选，用于保护不亏本）
 * @returns {Array<Object>}
 */
function buildSmartRoundingOptions(payableAmount, costTotal) {
  var payable = roundTo(payableAmount, 2);
  var cost = Math.max(0, roundTo(costTotal, 2));
  if (!isFinite(payable) || payable <= 0) return [];

  var candidates = [];
  var seen = {};

  function pushOption(key, label, finalAmt) {
    var f = roundTo(finalAmt, 2);
    if (f <= 0 || f >= payable) return;
    var disc = roundTo(payable - f, 2);
    if (disc <= 0) return;
    // 抹零幅度不超过应收金额的 30% 且不超过 10 元，防止误点巨额亏本
    if (disc > 10 || disc > payable * 0.3) return;
    var sig = f.toFixed(2);
    if (seen[sig]) return;
    seen[sig] = true;
    candidates.push({
      key: key,
      label: label,
      finalAmount: f,
      finalAmountText: f.toFixed(2),
      discount: disc,
      discountText: disc.toFixed(2),
      safe: cost <= 0 ? true : (f >= cost)
    });
  }

  // 1. 抹分（如有分位，抹到角）
  var jiaoFloor = Math.floor(payable * 10 + 1e-9) / 10;
  if (roundTo(payable - jiaoFloor, 2) >= 0.01) {
    pushOption('drop_fen', '抹分收 ¥' + jiaoFloor.toFixed(1), jiaoFloor);
  }

  // 2. 抹角凑整元
  var yuanFloor = Math.floor(payable + 1e-9);
  if (yuanFloor >= 1 && roundTo(payable - yuanFloor, 2) >= 0.05) {
    pushOption('drop_jiao', '抹零收 ¥' + yuanFloor, yuanFloor);
  }

  // 3. 凑整 5 元 / 10 元档（如 21.3 -> 20，16.2 -> 15）
  var fiveFloor = Math.floor(payable / 5) * 5;
  if (fiveFloor >= 5 && fiveFloor < yuanFloor) {
    pushOption('round_five', '凑整收 ¥' + fiveFloor, fiveFloor);
  }

  return candidates;
}

module.exports = {
  formatColloquialWeight: formatColloquialWeight,
  calcReverseWeight: calcReverseWeight,
  buildSmartRoundingOptions: buildSmartRoundingOptions
};
