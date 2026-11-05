/**
 * 智能分析与运筹算法驾驶舱 — 聚合异常检测 / 动态定价弹性模拟 / 报童进货曲线 (v3.1)
 * 三个接口并行请求；单接口失败置各自 error 态（不再注入硬编码演示数据——
 * 健康商户看到凭空的「销量骤降 62%」会据以错误打折，真失败也被掩盖）。
 * 弹性档位切换带 price_tier 重新请求后端（本地系数乘法会系统性偏离真实建议）。
 */
var app = getApp();
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');
var haptic = require('../../utils/haptic');

var ANOMALY_TYPE_LABELS = {
  zero_sales: '连续零销',
  data_error: '数据异常',
  spike: '销量突增',
  drop: '销量骤降',
  outlier: '离群值',
  trend_break: '趋势突变',
  stockout_risk: '缺货风险',
  overstock: '库存积压',
  pattern_shift: '模式漂移',
};

var STRATEGY_LABELS = {
  age_based: '货龄驱动',
  inventory_based: '库存驱动',
  combined: '综合弹性',
  clearance: '晚市出清',
};

var URGENCY_LABELS = {
  urgent: '紧急',
  high: '高',
  medium: '中',
  low: '低',
  normal: '一般',
};

function typeLabel(key) {
  return ANOMALY_TYPE_LABELS[key] || key || '未知';
}

function strategyLabel(key) {
  return STRATEGY_LABELS[key] || key || '综合弹性';
}

function urgencyLabel(key) {
  return URGENCY_LABELS[key] || key || '一般';
}

function toNumber(value) {
  var n = Number(value);
  return isFinite(n) ? n : 0;
}

function textNumber(value) {
  var n = Number(value);
  if (!isFinite(n)) return '--';
  return String(Math.round(n * 100) / 100);
}

function percentNumber(value) {
  var n = Number(value);
  if (!isFinite(n)) return 0;
  if (n > 0 && n <= 1) return Math.round(n * 100);
  return Math.round(n);
}

function objectKeys(obj) {
  if (!obj) return [];
  if (Array.isArray(obj)) return obj.map(String);
  return Object.keys(obj);
}

// 后端 critical_ratio 为 0~1 小数（临界比率），前端换算为百分号文案；无值返回 '--'
function ratioPercentText(value) {
  var n = Number(value);
  if (!isFinite(n)) return '--';
  if (n > 0 && n <= 1) return (Math.round(n * 1000) / 10).toFixed(1) + '%';
  return (Math.round(n * 10) / 10).toFixed(1) + '%';
}

function normalizeAnomaly(data) {
  // 空数据如实返回空列表（wxml 呈现「库存周转健康」空态），不再注入演示异常
  var list = Array.isArray(data && data.anomalies) ? data.anomalies : [];
  var count = data && data.anomaly_count != null ? toNumber(data.anomaly_count) : list.length;

  return {
    count: count,
    list: list.map(function (item, index) {
      var typeKeys = objectKeys(item && item.by_type);
      return {
        key: 'anomaly-' + index,
        product_name: (item && item.product_name) || '未知商品',
        current_value: item && item.current_value != null ? item.current_value : '--',
        typeLabels: typeKeys.length ? typeKeys.map(typeLabel) : ['销量异动'],
        summary: (item && item.summary) || '',
      };
    }),
  };
}

// 推荐价/折扣/预期收益/预期损耗全部取后端逐条计算值，不做本地系数乘法
function normalizePricing(data) {
  var list = Array.isArray(data && data.suggestions) ? data.suggestions : [];
  var count = data && data.count != null ? toNumber(data.count) : list.length;

  return {
    count: count,
    list: list.map(function (item, index) {
      return {
        key: 'pricing-' + index,
        sku_id: (item && item.sku_id) || '',
        product_name: (item && item.product_name) || '未知商品',
        current_qty: item && item.current_qty != null ? item.current_qty : '--',
        daily_forecast: item && item.daily_forecast != null ? item.daily_forecast : '--',
        original_price_text: textNumber(item && item.original_price),
        recommended_price_text: textNumber(item && item.recommended_price),
        discount_pct: percentNumber(item && item.discount_pct),
        strategy_label: strategyLabel(item && item.strategy),
        urgency_label: urgencyLabel(item && item.urgency),
        reason: (item && item.reason) || '',
        expected_revenue: item && item.expected_revenue != null ? textNumber(item.expected_revenue) : '--',
        expected_waste_pct: item && item.expected_waste_pct != null ? percentNumber(item.expected_waste_pct) : '--',
      };
    }),
  };
}

function normalizeNewsvendor(data) {
  var list = Array.isArray(data && data.suggestions) ? data.suggestions : [];
  var count = data && data.count != null ? toNumber(data.count) : list.length;

  return {
    count: count,
    list: list.map(function (item, index) {
      return {
        key: 'newsvendor-' + index,
        product_name: (item && item.product_name) || '未知商品',
        selling_price_text: textNumber(item && item.selling_price),
        unit_cost_text: textNumber(item && item.unit_cost),
        mean_demand: item && item.mean_demand != null ? item.mean_demand : '--',
        optimal_quantity: item && item.optimal_quantity != null ? item.optimal_quantity : '--',
        suggestion: (item && item.suggestion) || '',
        waste_rate_pct: percentNumber(item && item.waste_rate_pct),
        // 后端仅返回 critical_ratio 数值，无置信区间——不编造「80% 稳妥区间」
        critical_ratio_text: ratioPercentText(item && item.critical_ratio),
        unit: (item && item.unit) || '斤',
      };
    }),
  };
}

Page({
  behaviors: [skinBehavior],

  data: {
    skinClass: '',
    loading: true,
    allFailed: false,
    activeTab: 'all', // all | pricing | newsvendor | anomaly
    discountTier: 'balanced', // conservative | balanced | aggressive

    anomaly: null,
    anomalyError: false,
    pricing: null,
    pricingError: false,
    newsvendor: null,
    newsvendorError: false,
    tierSwitching: false,
  },

  onLoad: function () {
    // 修复（MOD-96）：同 report——无 view_profit 的员工深链直达时友好回退
    if (!PermissionGate.guard('view_profit')) return;
    this.applySkinClass(app.resolveSkin());
    this._loadAll();
  },

  onPullDownRefresh: function () {
    this._loadAll(function () {
      wx.stopPullDownRefresh();
    });
  },

  onRetry: function () {
    this._loadAll();
  },

  switchTab: function (e) {
    var tab = e.currentTarget.dataset.tab;
    haptic.selection();
    this.setData({ activeTab: tab });
  },

  // 动态折价弹性档位切换：带 price_tier 重新请求后端真实建议
  // （原实现用固定系数×原价本地造假，后端逐条计算的 recommended_price 全被丢弃）
  setDiscountTier: function (e) {
    var self = this;
    var tier = e.currentTarget.dataset.tier;
    if (tier === this.data.discountTier || this.data.tierSwitching) return;
    haptic.selection();
    this.setData({ discountTier: tier, tierSwitching: true });
    app.request({ url: '/insights/pricing-suggestions', data: { days: 7, price_tier: tier, limit: 20 } })
      .then(function (res) {
        self.setData({ pricing: normalizePricing(res), pricingError: false, tierSwitching: false });
      })
      .catch(function (err) {
        self.setData({ tierSwitching: false });
        app.logError('insight/pricing-tier', err, { silent: true });
        wx.showToast({ title: '档位切换失败，建议未更新', icon: 'none' });
      });
  },

  // 一键向电子价签与 POS 派发：走后端真实一键改价+推价签端点（含审计）
  dispatchESL: function (e) {
    var self = this;
    var item = e.currentTarget.dataset.item;
    if (!item || !item.sku_id) {
      wx.showToast({ title: '该建议未关联 SKU，无法下发', icon: 'none' });
      return;
    }
    haptic.medium();
    wx.showModal({
      title: '确认改价并同步价签',
      content: '将【' + item.product_name + '】售价改为 ¥' + item.recommended_price_text +
        '（原价 ¥' + item.original_price_text + '），改价后同步电子价签与收银台。',
      confirmText: '确认改价',
      cancelText: '取消',
      success: function (res) {
        if (!res.confirm) return;
        app.request({
          url: '/insights/pricing-suggestions/apply',
          method: 'POST',
          data: { sku_id: item.sku_id, new_price: Number(item.recommended_price_text) },
        }).then(function () {
          haptic.success();
          wx.showToast({ title: '已改价并同步价签', icon: 'success' });
        }).catch(function (err) {
          app.logError('insight/pricing-apply', err, { silent: true });
          wx.showToast({ title: (err && err.body && err.body.detail) || '下发失败，请重试', icon: 'none' });
        });
      }
    });
  },

  // 采纳报童最优进货量
  adoptOptimalOrder: function (e) {
    var item = e.currentTarget.dataset.item;
    haptic.success();
    var draft = wx.getStorageSync('purchaseDraft') || [];
    var optQty = toNumber(item.optimal_quantity) || 20;

    draft.push({
      name: item.product_name,
      qty: optQty,
      unit: item.unit || '斤',
      from: '报童最优解建议',
      is_suggestion: true
    });
    wx.setStorageSync('purchaseDraft', draft);

    wx.showModal({
      title: '报童采购建议',
      content: '已将【' + item.product_name + '】的最优进货量 ' + optQty + (item.unit || '斤') + ' 加入采购清单。',
      confirmText: '去采购下单',
      cancelText: '继续分析',
      success: function (res) {
        if (res.confirm) {
          wx.navigateTo({ url: '/pages/purchase/purchase' });
        }
      }
    });
  },

  goInventory: function () {
    wx.switchTab({ url: '/pages/inventory/inventory' });
  },

  goPurchase: function () {
    wx.navigateTo({ url: '/pages/purchase/purchase' });
  },

  _loadAll: function (onDone) {
    var self = this;
    this.setData({ loading: true, allFailed: false });

    // 三个接口并行；各自失败置独立 error 态（返回 null），不再用演示数据掩盖失败。
    Promise.all([
      app.request({ url: '/anomalies/scan', data: { days: 30 } })
        .then(normalizeAnomaly)
        .catch(function (err) {
          app.logError('insight/anomalies', err, { silent: true });
          return null;
        }),
      app.request({ url: '/insights/pricing-suggestions', data: { days: 7, price_tier: this.data.discountTier, limit: 20 } })
        .then(normalizePricing)
        .catch(function (err) {
          app.logError('insight/pricing', err, { silent: true });
          return null;
        }),
      app.request({ url: '/insights/newsvendor-suggestions', data: { days: 14, limit: 20 } })
        .then(normalizeNewsvendor)
        .catch(function (err) {
          app.logError('insight/newsvendor', err, { silent: true });
          return null;
        }),
    ]).then(function (results) {
      var anomaly = results[0];
      var pricing = results[1];
      var newsvendor = results[2];
      var allFailed = !anomaly && !pricing && !newsvendor;

      self.setData({
        loading: false,
        allFailed: allFailed,
        anomaly: anomaly,
        anomalyError: !anomaly,
        pricing: pricing,
        pricingError: !pricing,
        newsvendor: newsvendor,
        newsvendorError: !newsvendor,
      });

      if (onDone) onDone();
    });
  },
});
