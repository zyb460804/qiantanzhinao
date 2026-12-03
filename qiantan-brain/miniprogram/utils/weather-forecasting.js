/**
 * 极端天气进货博弈预测与「明日三件事」决策引擎 — utils/weather-forecasting.js
 *
 * 核心特性：
 *   1. 纯前端环境感知推演算法：结合气象参数（降雨概率、气温突变、极端酷热/寒潮），
 *      精准推演对生鲜批发大盘进价波动与摊位损耗率的传导影响。
 *   2. 自动生成面向小微商户的「明日三件事」结构化行动建议（进货防损、FEFO 出清、熟客账单催收）。
 *   3. 零外部网络依赖，单机离线运行，保障断网环境下的决策自主性。
 */

/**
 * 分析气象特征与市场传导效应
 * @param {Object} weather 天气数据对象
 * @returns {Object} 包含风险等级、进价预测和品类建议
 */
function analyzeWeatherImpact(weather) {
  var w = weather || {};
  var rainProb = Number(w.rain_prob || 0);
  var tempHigh = Number(w.temp_high !== undefined ? w.temp_high : 22);
  var tempLow = Number(w.temp_low !== undefined ? w.temp_low : 15);
  var weatherType = String(w.weather_type || '').trim();

  var isHeavyRain = rainProb >= 60 || weatherType.includes('暴雨') || weatherType.includes('大雨') || weatherType.includes('雷阵雨');
  var isColdWave = tempLow <= 5 || (w.temp_drop && w.temp_drop >= 8);
  var isHeatWave = tempHigh >= 35 || weatherType.includes('高温') || weatherType.includes('酷热');

  var report = {
    riskLevel: 'NORMAL',     // NORMAL | HIGH | SEVERE
    summary: '天气温和，按常规早市节奏备货进销。',
    priceHikePct: 0,         // 批发市场预计涨价百分比
    leafyAdvice: '常规备货',
    rootAdvice: '常规备货',
    actionCode: 'STABLE'
  };

  if (isHeavyRain) {
    report.riskLevel = 'SEVERE';
    report.priceHikePct = 20; // 预计大盘上涨 20%
    report.summary = '明日有强降雨，采摘运输受阻，批发大盘叶菜进价预计上涨 15%~25%，客流向社区菜摊集中。';
    report.leafyAdvice = '叶菜进货量下调 15%，早市抢鲜快销，中午前完成二次喷雾保鲜。';
    report.rootAdvice = '土豆、胡萝卜、洋葱等耐储根茎类加备 30%~40%，锁定稳定毛利。';
    report.actionCode = 'RAIN_GUARD';
  } else if (isColdWave) {
    report.riskLevel = 'HIGH';
    report.priceHikePct = 10;
    report.summary = '降温剧烈，暖汤与火锅类生鲜需求激增。';
    report.leafyAdvice = '茼蒿、生菜、金针菇适当加码 20%。';
    report.rootAdvice = '耐寒根茎类维持充足库存。';
    report.actionCode = 'COLD_BOOST';
  } else if (isHeatWave) {
    report.riskLevel = 'HIGH';
    report.summary = '高温炎热，叶菜易失水发蔫，晚市前损耗风险极高。';
    report.leafyAdvice = '减少单次进货批次，启用少量多次补货，17:00 提前开启打折出清。';
    report.rootAdvice = '注意阴凉通风防晒。';
    report.actionCode = 'HEAT_CLEAR';
  }

  return report;
}

/**
 * 聚合环境感知、进销存状态与赊销账目，生成首页「明日三件事」大字决策清单
 * @param {Object} weather 天气数据
 * @param {Object} inventoryStats 库存统计 (如 expiringCount, stockoutCount)
 * @param {Object} creditStats 赊销欠款统计 (如 overdueCount, totalDebtAmount)
 * @returns {Array<Object>} 三件核心任务清单
 */
function generateThreeKeyTasks(weather, inventoryStats, creditStats) {
  var inv = inventoryStats || {};
  var cr = creditStats || {};
  var weatherAnalysis = analyzeWeatherImpact(weather);

  var tasks = [];

  // 第一件事：环境与进货决策
  tasks.push({
    id: 'TASK_PURCHASE',
    title: weatherAnalysis.actionCode === 'RAIN_GUARD' ? '🌧️ 抗雨防损采购预备' : '🥬 晨光优选采购决策',
    level: weatherAnalysis.riskLevel === 'SEVERE' ? 'danger' : 'normal',
    desc: weatherAnalysis.leafyAdvice + ' ' + weatherAnalysis.rootAdvice,
    badge: weatherAnalysis.priceHikePct > 0 ? ('批价预计 +' + weatherAnalysis.priceHikePct + '%') : '供需平稳'
  });

  // 第二件事：FEFO 临期出清
  var expiringCount = Number(inv.expiringCount || 0);
  if (expiringCount > 0) {
    tasks.push({
      id: 'TASK_FEFO',
      title: '🏷️ 晚市 FEFO 阶梯出清',
      level: 'warning',
      desc: '当前有 ' + expiringCount + ' 项易损菜品临近最佳保鲜期，建议 17:30 启动 8 折出清。',
      badge: expiringCount + ' 品告急'
    });
  } else {
    tasks.push({
      id: 'TASK_FEFO',
      title: '📦 晚市保鲜与盘点',
      level: 'normal',
      desc: '当前库存保鲜状态良好，闭市前常规清点冷库结存。',
      badge: '保鲜良好'
    });
  }

  // 第三件事：熟客欠款催收与对账
  var overdueCount = Number(cr.overdueCount || 0);
  var totalDebt = Number(cr.totalDebtAmount || 0);
  if (overdueCount > 0 || totalDebt > 0) {
    tasks.push({
      id: 'TASK_CREDIT',
      title: '📋 熟客赊销催收对账',
      level: overdueCount > 0 ? 'danger' : 'normal',
      desc: overdueCount > 0
        ? ('有 ' + overdueCount + ' 笔熟客账目超期未结（共 ¥' + totalDebt.toFixed(2) + '），建议发送小票对账单。')
        : ('当前待结算款项合计 ¥' + totalDebt.toFixed(2) + '，月末前适时提醒。'),
      badge: overdueCount > 0 ? '建议催收' : '账目正常'
    });
  } else {
    tasks.push({
      id: 'TASK_CREDIT',
      title: '🤝 熟客私域维系',
      level: 'normal',
      desc: '无逾期欠款，可为前 5 名常客发送晨间精选预留通知。',
      badge: '信誉良好'
    });
  }

  return tasks;
}

module.exports = {
  analyzeWeatherImpact: analyzeWeatherImpact,
  generateThreeKeyTasks: generateThreeKeyTasks
};
