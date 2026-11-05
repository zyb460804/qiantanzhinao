/**
 * 金额格式化工具 —— 千分位 + 两位小数。
 * 用法（JS 层先格式化再 setData，WXML 不能直接调函数）：
 *   var fmt = require('../../utils/format');
 *   this.setData({ payableText: fmt.money(payable) });
 */
function money(v) {
  var n = Number(v);
  if (!isFinite(n)) {
    // 数值型 NaN/Infinity 显示 0.00；非数字字符串原样返回便于定位坏数据
    if (v === undefined || v === null || v === '' || typeof v === 'number') return '0.00';
    return String(v);
  }
  var neg = n < 0;
  // 与 POS/采购的 money() 同口径：EPSILON 规避 1.005 这类浮点边界
  var s = (Math.round((Math.abs(n) + Number.EPSILON) * 100) / 100).toFixed(2);
  var parts = s.split('.');
  parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return (neg ? '-' : '') + parts.join('.');
}

/** 价格异常判定：单价 ≥1万元，或 ≥ 成本价 1000 倍（成本>0 时） */
function isAbnormalPrice(salePrice, avgCost) {
  var p = Number(salePrice);
  if (!isFinite(p) || p <= 0) return false;
  if (p >= 10000) return true;
  var c = Number(avgCost);
  if (isFinite(c) && c > 0 && p >= c * 1000) return true;
  return false;
}

module.exports = {
  money: money,
  isAbnormalPrice: isAbnormalPrice,
};
