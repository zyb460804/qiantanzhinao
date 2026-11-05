/**
 * 每日营收目标进度（纯函数）。
 * 单独抽出便于 node:test 覆盖，页面只负责拿目标值和今日营收。
 */
var fmt = require('./format');

function build(target, revenue) {
  var t = Number(target) || 0;
  var rev = Number(revenue) || 0;
  if (!(t > 0)) {
    return {
      dailyTargetText: '0',
      dailyTargetPct: 0,
      dailyTargetBarPct: 0,
      dailyTargetRemainText: '0.00',
      dailyTargetAchieved: false,
    };
  }
  var pct = Math.round((rev / t) * 100);
  return {
    dailyTargetText: fmt.money(t),
    // 负营收（退款大于销售）不出负数百分比；目标极小时防百分比溢出布局
    dailyTargetPct: Math.max(0, Math.min(pct, 999)),
    dailyTargetBarPct: Math.max(0, Math.min(100, pct)),
    dailyTargetRemainText: fmt.money(Math.max(0, t - rev)),
    dailyTargetAchieved: rev >= t,
  };
}

module.exports = { build: build };
