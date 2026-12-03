/**
 * 农批进货「整箱去皮折算与进价异动预警」计算器 (Phase 3 · Round 9)
 *
 * 业务场景对标（美团快驴 / 秦丝进销存 / 望家欢农批采购系统）：
 *   凌晨农批市场拿货大多按「整箱 / 整筐 / 整袋」统算总价（如：一箱番茄 120 元，
 *   连箱毛重 34 斤，塑料筐皮重 4 斤，预计挑拣烂果损耗 5%）。
 *   摊主口算「去皮净重」与「每斤真实落袋成本」极易算错，导致定售价亏本。
 *
 * 核心能力：
 *   1. calcBoxToNet({ boxPrice, boxCount, grossWeight, tareWeight, lossRate, historyAvgCost })
 *      - 计算总毛重、总皮重、去皮净重 netWeight（斤）
 *      - 计算去皮折合进货单价 netUnitCost（元/斤）
 *      - 计算含损耗保本底线价 effectiveBreakevenCost（元/斤）
 *      - 对比历史平均进价 historyAvgCost，输出进价异动幅度与预警等级：
 *        * >= +15%: 'high_alert'（大涨预警，建议同步上调零售价）
 *        * <= -15%: 'drop_opportunity'（低价红利，建议主推促量）
 *        * 其余: 'normal'
 */

function roundTo(val, digits) {
  var factor = Math.pow(10, digits == null ? 2 : digits);
  return Math.round((Number(val) || 0) * factor) / factor;
}

/**
 * 整箱去皮折算与进价异动评估
 * @param {Object} params
 * @param {number|string} params.boxPrice 单箱/总拿货金额（元）；若传 boxCount > 1 则代表单箱价，总价 = boxPrice * boxCount
 * @param {number|string} [params.boxCount=1] 件数/箱数（默认 1）
 * @param {number|string} params.grossWeight 单箱毛重（斤）
 * @param {number|string} [params.tareWeight=0] 单箱皮重（斤，泡沫箱/塑料筐/冰瓶重）
 * @param {number|string} [params.lossRate=0] 预计自然损耗率（支持 0~0.8 小数或 0~80 百分数）
 * @param {number|string} [params.historyAvgCost=0] 历史均价（元/斤，可选，用于异动预警）
 * @returns {Object}
 */
function calcBoxToNet(params) {
  var p = params || {};
  var boxPrice = Number(p.boxPrice);
  var boxCount = p.boxCount != null && p.boxCount !== '' ? Number(p.boxCount) : 1;
  var grossWeight = Number(p.grossWeight);
  var tareWeight = p.tareWeight != null && p.tareWeight !== '' ? Number(p.tareWeight) : 0;
  var rawLoss = p.lossRate != null && p.lossRate !== '' ? Number(p.lossRate) : 0;
  var historyAvgCost = p.historyAvgCost != null && p.historyAvgCost !== '' ? Number(p.historyAvgCost) : 0;

  if (!isFinite(boxPrice) || boxPrice <= 0) {
    return { ok: false, reason: 'invalid_box_price', message: '整箱进价必须大于 0' };
  }
  if (!isFinite(boxCount) || boxCount <= 0 || boxCount > 10000) {
    return { ok: false, reason: 'invalid_box_count', message: '箱数必须在 1~10000 之间' };
  }
  if (!isFinite(grossWeight) || grossWeight <= 0) {
    return { ok: false, reason: 'invalid_gross_weight', message: '毛重必须大于 0' };
  }
  if (!isFinite(tareWeight) || tareWeight < 0) {
    return { ok: false, reason: 'invalid_tare_weight', message: '皮重不能为负数' };
  }
  if (tareWeight >= grossWeight) {
    return { ok: false, reason: 'tare_exceeds_gross', message: '皮重不能大于或等于毛重' };
  }

  var lossRatio = 0;
  if (isFinite(rawLoss) && rawLoss > 0) {
    lossRatio = rawLoss >= 1 ? rawLoss / 100 : rawLoss;
  }
  if (lossRatio < 0 || lossRatio >= 0.8) {
    return { ok: false, reason: 'invalid_loss_rate', message: '损耗率需在 0%~80% 之间' };
  }

  var totalCost = roundTo(boxPrice * boxCount, 2);
  var singleNet = grossWeight - tareWeight;
  var netWeight = roundTo(singleNet * boxCount, 2);
  var netUnitCost = roundTo(totalCost / netWeight, 2);
  var sellableWeight = roundTo(netWeight * (1 - lossRatio), 2);
  var effectiveBreakevenCost = sellableWeight > 0
    ? roundTo(totalCost / sellableWeight, 2)
    : netUnitCost;

  var priceSpikeLevel = 'normal';
  var priceDeltaPct = 0;
  var alertText = '';

  if (isFinite(historyAvgCost) && historyAvgCost > 0) {
    priceDeltaPct = roundTo(((netUnitCost - historyAvgCost) / historyAvgCost) * 100, 1);
    if (priceDeltaPct >= 15) {
      priceSpikeLevel = 'high_alert';
      alertText = '较历史均价上涨 ' + priceDeltaPct + '%，建议同步上调今日零售价';
    } else if (priceDeltaPct <= -15) {
      priceSpikeLevel = 'drop_opportunity';
      alertText = '较历史均价下降 ' + Math.abs(priceDeltaPct) + '%，可做今日引流特价';
    } else {
      alertText = '与历史进价基本持平（波动 ' + (priceDeltaPct >= 0 ? '+' : '') + priceDeltaPct + '%）';
    }
  }

  return {
    ok: true,
    boxCount: roundTo(boxCount, 2),
    totalCost: totalCost,
    netWeight: netWeight,
    sellableWeight: sellableWeight,
    netUnitCost: netUnitCost,
    effectiveBreakevenCost: effectiveBreakevenCost,
    suggestedRetailPrice: roundTo(effectiveBreakevenCost * 1.35, 1),
    lossRatio: roundTo(lossRatio, 4),
    priceSpikeLevel: priceSpikeLevel,
    priceDeltaPct: priceDeltaPct,
    alertText: alertText
  };
}

module.exports = {
  calcBoxToNet: calcBoxToNet
};
