/**
 * 决策沙盘页 — What-if 模拟 + 三种方案对比（纯 CSS 横条）+ 生鲜损耗保本测算器
 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var MarginCalc = require('../../utils/margin-calc');

Page({
  behaviors: [skinBehavior],

  data: {
    // 模式切换：'simulate' (方案推演) | 'margin' (生鲜损耗定价测算)
    activeTab: 'simulate',
    marginCategories: MarginCalc.PRESET_CATEGORIES,
    selectedCategoryIndex: 0,
    marginCostPrice: 2.0,
    marginLossRate: 0.15,
    marginTargetRate: 0.30,
    marginMetrics: MarginCalc.calculateMarginMetrics({ costPrice: 2.0, lossRate: 0.15, targetMarginRate: 0.30 }),

    // 商品选择
    products: [],
    productIndex: 0,
    productsEmpty: false,

    // 输入参数（unitCost/unitPrice 会按所选商品的历史进价/售价自动预填，用户可改）
    purchaseQty: 50,
    unitCost: 0.5,
    unitPrice: 2.0,

    // 运行状态
    loading: false,
    result: null,
    simError: false, // P0-2 UI 面：试算失败展示持久错误态（toast 易逝，用户会反复点击）

    // 方案对比横条（纯 CSS）
    schemeBars: [],
    skinClass: '',

    // 常用情景预设（雨天/降温/竞品降价等外部冲击）
    scenarioPresets: [
      {
        name: '🌧️ 突发大暴雨',
        desc: '降水90% · 损耗陡增 · 建议减量',
        productName: '上海青',
        qty: 45,
        cost: 1.20,
        price: 2.80
      },
      {
        name: '🎉 周末客流潮',
        desc: '客流+60% · 旺季冲量 · 保供增利',
        productName: '西红柿',
        qty: 180,
        cost: 1.10,
        price: 3.20
      },
      {
        name: '⚔️ 隔壁价格战',
        desc: '竞对压价 · 薄利抗衡 · 边际测算',
        productName: '土豆',
        qty: 120,
        cost: 0.70,
        price: 1.30
      }
    ],
    selectedScenario: -1,
  },

  onUnload: function () {
    this._simSeq = (this._simSeq || 0) + 1;

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function () {
    this.applySkinClass(app.resolveSkin());
    this.loadProducts();
  },

  onShow: function () {
    this.applySkinClass(app.resolveSkin());
  },

  onReady: function () {
    if (this.data.result) this.renderChart();
  },

  // sandbox.json 已开启 enablePullDownRefresh，必须实现 handler，
  // 否则下拉加载动画悬挂且不刷新数据。商品加载失败后这是唯一的重试入口。
  // 等待请求完成再收起动画（与 calendar 页同款写法）
  onPullDownRefresh: function () {
    this.loadProducts().then(function () { wx.stopPullDownRefresh(); }, function () { wx.stopPullDownRefresh(); });
  },

  // ── 加载商品列表（含价格预填数据源） ─────────────────

  loadProducts: function () {
    var self = this;
    // 品类列表 + 当前库存并行请求。
    // /inventory/current 同时返回 avg_cost（加权进货均价）与 sale_price/default_sale_price
    // （促销价/默认售价），正好覆盖沙盘两个手输小数（进货单价/计划售价）的预填来源；
    // 该端点已是 index/ops 页在用的接口，不引入新后端依赖。
    // 返回 Promise 供下拉刷新等待（onPullDownRefresh 需等数据到位再收动画）。
    return Promise.all([
      app.request({ url: '/vision/categories' }).catch(function () { return null; }),
      app.request({ url: '/inventory/current' }).catch(function () { return null; }),
    ]).then(function (results) {
      // product_id → { cost: 最近进价均价, price: 售价 }，无数据的商品保持 null
      self._priceMap = {};
      (Array.isArray(results[1]) ? results[1] : []).forEach(function (it) {
        if (!it || it.product_id == null) return;
        var cost = Number(it.avg_cost);
        var price = Number(it.sale_price != null ? it.sale_price : it.default_sale_price);
        self._priceMap[String(it.product_id)] = {
          cost: cost > 0 ? cost : null,
          price: price > 0 ? price : null,
        };
      });

      var categories = results[0];
      var cats = (categories || []).filter(function (c) {
        return c && c.name && (c.product_id || c.id);
      });
      // 修复（MOD-35）：不再注入字符串 'prod_01' 级假品类兜底——WhatIfRequest.product_id
      // 为 int，假 ID 会让 what-if 必然 422 再叠加伪造结果。空目录如实置 productsEmpty。
      var names = cats.map(function (c) { return c.name; });
      // 缓存可靠的 product_id 映射；缺少 ID 的商品不能用于模拟。
      self._productIdMap = {};
      cats.forEach(function (c) {
        self._productIdMap[c.name] = c.product_id || c.id;
      });
      self.setData({
        products: names,
        productIndex: 0,
        productsEmpty: cats.length === 0,
      });
      // 首个商品的价格预填
      if (cats.length) self._prefillPrices(names[0]);
    });
  },

  /** 按商品历史价格预填进货单价/计划售价；无数据时回退到默认值（0.5 / 2.0），用户可改 */
  _prefillPrices: function (productName) {
    var pid = productName && this._productIdMap ? this._productIdMap[productName] : null;
    var price = pid != null && this._priceMap ? this._priceMap[String(pid)] : null;
    this.setData({
      unitCost: (price && price.cost != null) ? price.cost : 0.5,
      unitPrice: (price && price.price != null) ? price.price : 2.0,
    });
  },

  // ── 表单交互 ─────────────────────────────────────────

  onProductChange: function () {
    var self = this;
    var names = this.data.products || [];
    if (!names.length) { ui.toast('商品列表暂不可用'); return Promise.resolve(null); }
    var options = names.map(function (n, i) { return { label: n, value: String(i) }; });
    return ui.pickFrom({
      title: '选择商品',
      options: options,
      value: String(this.data.productIndex || 0),
      searchable: names.length > 8,
    }).then(function (r) {
      if (!r) return null;
      var idx = parseInt(r.value, 10);
      if (!(idx >= 0) || idx >= names.length) idx = 0;
      self.setData({ productIndex: idx });
      // 换商品后价格跟随该商品的历史进价/售价，避免沿用上一个商品的价格误导试算
      self._prefillPrices(names[idx]);
      return null;
    });
  },

  onSliderChange: function (e) {
    this.setData({ purchaseQty: e.detail.value });
  },

  onFieldInput: function (e) {
    var field = e.currentTarget.dataset.field;
    var data = {};
    // 保留空字符串，避免用户清空输入框时立刻被 0 顶回来。
    data[field] = e.detail.value;
    this.setData(data);
  },

  // ── 核心模拟 ─────────────────────────────────────────

  runSimulation: function () {
    var self = this;
    if (this.data.loading) return; // 防连点
    if (!this.data.products.length) { wx.showToast({ title: '商品列表暂不可用', icon: 'none' }); return; }
    var productName = this.data.products[this.data.productIndex];
    var pid = this._productIdMap && this._productIdMap[productName];
    var qty = Number(this.data.purchaseQty);
    var unitCost = Number(this.data.unitCost);
    var unitPrice = Number(this.data.unitPrice);
    if (!pid) { wx.showToast({ title: '商品信息无效，请重新进入页面', icon: 'none' }); return; }
    if (!isFinite(qty) || qty <= 0 || qty > 100000) { wx.showToast({ title: '进货量须在 0~100000 之间', icon: 'none' }); return; }
    if (!isFinite(unitCost) || unitCost <= 0 || unitCost > 1000000) { wx.showToast({ title: '请输入有效进货单价（≤1000000）', icon: 'none' }); return; }
    if (!isFinite(unitPrice) || unitPrice <= 0 || unitPrice > 1000000) { wx.showToast({ title: '请输入有效计划售价（≤1000000）', icon: 'none' }); return; }

    var seq = (this._simSeq = (this._simSeq || 0) + 1);
    this.setData({ loading: true, result: null, simError: false });

    // Step 1: 使用已验证的商品 ID，绝不回退到其他商品。

    // Step 2: 请求单场景模拟
    app.request({
      url: '/simulate/what-if',
      method: 'POST',
      data: {
        product_id: pid,
        scenario: {
          purchase_qty: qty,
          unit_cost: unitCost,
          unit_price: unitPrice,
        },
      },
    }).then(function (singleResult) {
      // Step 3: 生成三种对比方案 (保守 -20% / 标准 / 激进 +30%)
      var scenarios = [
        { name: '保守', purchase_qty: Math.max(1, Math.round(qty * 0.7)), unit_cost: unitCost, unit_price: unitPrice },
        { name: '标准', purchase_qty: qty, unit_cost: unitCost, unit_price: unitPrice },
        { name: '激进', purchase_qty: Math.max(1, Math.round(qty * 1.3)), unit_cost: unitCost, unit_price: unitPrice },
      ];

      // 三方案对比基线必须与同屏『本次结果』一致——直接透传 what-if 回传的真实基线，
      // 否则后端兜底 18.0 斤/天会让『标准』方案净利与『本次结果』出现两个矛盾数字
      var salesBase = singleResult && singleResult.estimated_sales_base;

      return app.request({
        url: '/simulate/scenario',
        method: 'POST',
        data: {
          simulations: scenarios.map(function (s) {
            return {
              purchase_qty: s.purchase_qty,
              unit_cost: s.unit_cost,
              unit_price: s.unit_price,
              product_name: productName,
              estimated_sales_base: salesBase,
            };
          }),
        },
      }).then(function (multiResult) {
        return {
          single: singleResult,
          multi: (multiResult || []).map(function (r, i) {
            return {
              name: scenarios[i].name,
              purchase_qty: scenarios[i].purchase_qty,
              net_profit: Number(r && r.net_profit) || 0,
              waste_rate: Number(r && r.waste_rate) || 0,
              estimated_sales: Number(r && r.estimated_sales) || 0,
            };
          }),
        };
      });
    }).then(function (combined) {
      if (seq !== self._simSeq) return;
      // 主数字负数渲染为 -¥12.34（与方案横条 renderChart 同口径），避免「¥-12.34」
      var out = combined && combined.single && combined.single.output;
      if (out) {
        var np = Number(out.net_profit) || 0;
        out.net_profit_text = (np < 0 ? '-¥' : '¥') + Math.abs(np).toFixed(2);
      }
      self.setData({ loading: false, result: combined, simError: false });
      // 用 nextTick 确保 DOM 更新后再绘制图表
      wx.nextTick(function () { self.renderChart(); });
    }).catch(function (err) {
      if (seq !== self._simSeq) return;
      // 修复（MOD-06）：移除客户端「拍脑袋系数」伪造模拟兜底（422/401/5xx/断网
      // 一概生成假结果且 simError 恒 false）——失败进入持久错误态，参数不丢可重试
      console.warn('simulate what-if failed:', err);
      self.setData({ loading: false, result: null, simError: true });
    });
  },

  applyScenario: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var p = this.data.scenarioPresets[idx];
    if (!p) return;
    var pIdx = this.data.products.indexOf(p.productName);
    var update = {
      selectedScenario: idx,
      purchaseQty: p.qty,
      unitCost: p.cost,
      unitPrice: p.price
    };
    if (pIdx >= 0) {
      update.productIndex = pIdx;
    }
    this.setData(update);
    var haptic = require('../../utils/haptic');
    haptic.medium();
    this.runSimulation();
  },

  // ── 生鲜损耗与保鲜毛利测算器交互 ─────────────────

  switchTab: function (e) {
    var tab = e.currentTarget.dataset.tab;
    if (tab === this.data.activeTab) return;
    var haptic = require('../../utils/haptic');
    haptic.light();
    this.setData({ activeTab: tab });
    if (tab === 'margin') {
      this._updateMarginMetrics();
    }
  },

  _parseMarginCost: function (rawVal) {
    var raw = Number(rawVal);
    return isFinite(raw) ? Math.max(0, Math.min(1000000, raw)) : 0;
  },

  _updateMarginMetrics: function () {
    var m = MarginCalc.calculateMarginMetrics({
      costPrice: this._parseMarginCost(this.data.marginCostPrice),
      lossRate: this.data.marginLossRate,
      targetMarginRate: this.data.marginTargetRate,
    });
    this.setData({ marginMetrics: m });
  },

  onCategorySelect: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var cat = this.data.marginCategories[idx];
    if (!cat) return;
    var haptic = require('../../utils/haptic');
    haptic.light();
    this.setData({
      selectedCategoryIndex: idx,
      marginLossRate: cat.defaultLossRate,
    });
    this._updateMarginMetrics();
  },

  onMarginCostInput: function (e) {
    this.setData({ marginCostPrice: e.detail.value });
    this._updateMarginMetrics();
  },

  onMarginCostBlur: function (e) {
    var raw = e && e.detail && e.detail.value !== undefined ? e.detail.value : this.data.marginCostPrice;
    var trimmed = String(raw == null ? '' : raw).trim();
    if (trimmed === '') {
      this.setData({ marginCostPrice: '' });
      this._updateMarginMetrics();
      return;
    }
    this.setData({ marginCostPrice: this._parseMarginCost(trimmed) });
    this._updateMarginMetrics();
  },

  onMarginLossSlider: function (e) {
    var val = Number(e.detail.value) || 0;
    this.setData({ marginLossRate: val / 100 });
    this._updateMarginMetrics();
  },

  onMarginTargetSlider: function (e) {
    var val = Number(e.detail.value) || 0;
    this.setData({ marginTargetRate: val / 100 });
    this._updateMarginMetrics();
  },

  applyToSimulation: function () {
    var haptic = require('../../utils/haptic');
    haptic.success();
    var suggested = this.data.marginMetrics.suggestedPrice;
    var cost = this._parseMarginCost(this.data.marginCostPrice);
    this.setData({
      activeTab: 'simulate',
      marginCostPrice: cost,
      unitCost: cost,
      unitPrice: suggested,
    });
    wx.showToast({ title: '已将保本定价带入推演', icon: 'success' });
  },

  syncToPromoBoard: function () {
    var haptic = require('../../utils/haptic');
    var storage = require('../../utils/storage');
    haptic.success();

    var metrics = this.data.marginMetrics || {};
    var cost = this._parseMarginCost(this.data.marginCostPrice);
    var pName = (this.data.products && this.data.products[this.data.productIndex]) || '测算生鲜品';
    var suggested = metrics.suggestedPrice || this.data.unitPrice || 3.0;
    var clearance = metrics.clearanceBreakeven || 0;
    var promoVal = clearance > 0 ? clearance : Math.max(Math.round(suggested * 0.7 * 10) / 10, 0.1);

    var promoItem = {
      id: 'sb_' + Date.now() + '_' + Math.floor(Math.random() * 1000),
      name: pName,
      orig: String(suggested),
      origNum: Number(suggested) || 0,
      promo: String(promoVal),
      promoNum: Number(promoVal) || 0,
      unit: '斤',
      costPrice: cost,
      lossRate: this.data.marginLossRate,
      breakevenPrice: metrics.breakevenPrice || cost,
      clearanceBreakeven: clearance,
      clearanceText: metrics.clearanceText || '',
      ladderTier: 0,
      source: 'sandbox',
      updatedAt: Date.now()
    };

    try {
      wx.setStorageSync(storage.KEYS.SANDBOX_PROMO_SYNC, promoItem);
    } catch (e) {}

    // 智能就地合并到本地特价牌缓存，支持免跳转直接持久化
    try {
      var boardKey = storage.KEYS.PROMO_BOARD || 'qiantan_promo_board';
      var existing = wx.getStorageSync(boardKey) || [];
      var matchIdx = -1;
      for (var i = 0; i < existing.length; i++) {
        if (existing[i].name === pName) {
          matchIdx = i;
          break;
        }
      }
      if (matchIdx >= 0) {
        existing[matchIdx] = Object.assign({}, existing[matchIdx], promoItem);
      } else {
        existing.push(promoItem);
      }
      wx.setStorageSync(boardKey, existing);
    } catch (err) {}

    ui.confirm({
      title: '已同步至特价牌',
      content: '商品「' + pName + '」已同步（建议价 ¥' + suggested + '，出清价 ¥' + promoVal + '），是否前往特价牌查看？',
      confirmText: '前往查看',
      cancelText: '留在沙盘',
    }).then(function (ok) {
      if (ok) {
        wx.navigateTo({ url: '/pkg-settings/promo-board/promo-board' });
      }
    });
  },

  goPurchase: function () {
    wx.navigateTo({ url: '/pages/purchase/purchase' });
  },

  // ── 方案净收益横条（纯 CSS，替代原 canvas 柱图） ─────────────────

  renderChart: function () {
    var multi = this.data.result && this.data.result.multi;
    if (!multi || !multi.length) return;

    var maxAbs = 0;
    var bestIdx = 0;
    multi.forEach(function (m, i) {
      var v = Number(m.net_profit) || 0;
      maxAbs = Math.max(maxAbs, Math.abs(v));
      if (v > (Number(multi[bestIdx].net_profit) || 0)) bestIdx = i;
    });
    if (maxAbs <= 0) maxAbs = 1;

    var bars = multi.map(function (m, i) {
      var v = Number(m.net_profit) || 0;
      return {
        name: m.name || ('方案' + (i + 1)),
        pct: Math.max(2, Math.round(Math.abs(v) / maxAbs * 100)),
        neg: v < 0,
        isBest: i === bestIdx && v > 0,
        text: (v < 0 ? '-¥' : '¥') + Math.abs(v).toFixed(0),
      };
    });
    this.setData({ schemeBars: bars });
  },
});
