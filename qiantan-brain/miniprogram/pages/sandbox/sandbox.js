/**
 * 决策沙盘页 — What-if 模拟 + 三种方案对比（纯 CSS 横条）
 */
var app = getApp();
var skinBehavior = require('../../utils/skin-behavior');

Page({
  behaviors: [skinBehavior],

  data: {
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

    // 大赛路演：突发外部情景冲击预设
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

  onLoad: function () {
    this.applySkinClass(app.resolveSkin());
    this.loadProducts();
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

  onProductChange: function (e) {
    var idx = parseInt(e.detail.value);
    this.setData({ productIndex: idx });
    // 换商品后价格跟随该商品的历史进价/售价，避免沿用上一个商品的价格误导试算
    this._prefillPrices(this.data.products[idx]);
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
    if (!isFinite(qty) || qty <= 0) { wx.showToast({ title: '进货量必须大于0', icon: 'none' }); return; }
    if (!isFinite(unitCost) || unitCost <= 0) { wx.showToast({ title: '请输入有效进货单价', icon: 'none' }); return; }
    if (!isFinite(unitPrice) || unitPrice <= 0) { wx.showToast({ title: '请输入有效计划售价', icon: 'none' }); return; }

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
