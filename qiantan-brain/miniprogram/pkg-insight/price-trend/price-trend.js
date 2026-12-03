/**
 * 历史进价行情（N9 G2 · P1）— 纯读 / 纯展示，零新增表、零迁移。
 *
 * 端点：GET /reports/purchase-price-trend
 *   参数：sku_id / supplier_id / from / to / page / limit
 *   返回 data:{items:[{period, sku_id, sku_name, supplier_id, supplier_name,
 *            avg_unit_cost, min_unit_cost, max_unit_cost, purchase_qty, record_count}],
 *            total, page, limit}
 *
 * 口径：金额一律取后端 SQL 聚合值，本页只做展示与归一化，**绝不重算成本 /
 * 毛利 / 日结**，也不把进价趋势接入任何计算链。
 * 图表：纯 CSS .mini-bars（不引第三方图表库、不用 canvas）。
 * 状态：加载 / 错误 / 空数据 / 全零 / 正常 五种分别呈现。
 */
var app = getApp();
var PermissionGate = require('../../utils/permission-gate');
var skinBehavior = require('../../utils/skin-behavior');
var ui = require('../../utils/ui');

function todayStr() {
  var d = new Date();
  var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
}

/** 保留两位小数（仅用于展示文本，数值字段仍用原值）。 */
function fixed2(v) {
  var n = Number(v);
  if (!isFinite(n)) n = 0;
  return n.toFixed(2);
}

/** 'YYYY-MM-DD' → 'MM-DD'（柱图/表格的短标签）。 */
function shortDate(s) {
  var v = String(s || '');
  return v.length >= 10 ? v.slice(5, 10) : (v || '—');
}

Page({
  behaviors: [skinBehavior],

  data: {
    skinClass: '',
    // 筛选
    skuNames: ['全部商品'], skuIds: [''], skuIndex: 0, skuId: '',
    supplierNames: ['全部供应商'], supplierIds: [''], supplierIndex: 0, supplierId: '',
    fromDate: '', toDate: '', maxDate: todayStr(),
    filterLoading: true, filterError: '',
    // 结果
    items: [], bars: [], total: 0, page: 1, limit: 20, pageCount: 1,
    loading: true, loadError: false, errorText: '', allZero: false,
    permissionDenied: false,
  },

  onLoad: function () {
    // 深链直达时与报表页同口径做 view_profit 门禁（后端端点亦挂该权限）
    if (!PermissionGate.guard('view_profit')) {
      this.setData({ permissionDenied: true, loading: false });
      return;
    }
    this.applySkinClass(app.resolveSkin());
    this.setData({ maxDate: todayStr() });
    this.loadTrend(1);
    this._loadFilterOptions();
  },

  onShow: function () {
    if (!PermissionGate.guard('view_profit')) {
      this.setData({ permissionDenied: true, loading: false });
      return;
    }
    this.applySkinClass(app.resolveSkin());
  },

  onUnload: function () {
    require('../../utils/page-cleanup').cleanup(this);
  },

  onPullDownRefresh: function () {
    var self = this;
    this._loadFilterOptions();
    this.loadTrend(1).then(function () { wx.stopPullDownRefresh(); });
  },

  /** 筛选项：SKU 走 app.fetchAllSkus（分页拉全量），供应商走已有列表端点。
   *  任一失败只降级为「留空查全部」提示，不阻塞行情查询。 */
  _loadFilterOptions: function () {
    var self = this;
    this.setData({ filterLoading: true, filterError: '' });
    var skuP = app.fetchAllSkus().then(function (list) {
      return (list || []).map(function (s) {
        return { id: String(s.sku_id), name: s.name || '未命名商品' };
      });
    }).catch(function () { return null; });
    var supP = app.request({ url: '/catalog/suppliers', data: { limit: 100 }, silentError: true })
      .then(function (d) {
        return ((d && d.items) || []).map(function (s) {
          return { id: String(s.supplier_id), name: s.name || '未命名供应商' };
        });
      }).catch(function () { return null; });

    Promise.all([skuP, supP]).then(function (res) {
      var skus = res[0] || [];
      var sups = res[1] || [];
      var patch = { filterLoading: false };
      if (res[0]) {
        patch.skuNames = ['全部商品'].concat(skus.map(function (x) { return x.name; }));
        patch.skuIds = [''].concat(skus.map(function (x) { return x.id; }));
      }
      if (res[1]) {
        patch.supplierNames = ['全部供应商'].concat(sups.map(function (x) { return x.name; }));
        patch.supplierIds = [''].concat(sups.map(function (x) { return x.id; }));
      }
      patch.filterError = (!res[0] || !res[1]) ? '部分筛选项加载失败，可直接留空查询全部' : '';
      self.setData(patch);
    });
  },

  loadTrend: function (page) {
    var self = this;
    var seq = (this._trendSeq || 0) + 1;
    this._trendSeq = seq;
    var p = Number(page) || 1;
    if (p < 1) p = 1;
    if (this.data.fromDate && this.data.toDate && this.data.fromDate > this.data.toDate) {
      this.setData({
        loading: false, loadError: true,
        errorText: '开始日期不能晚于结束日期，请调整筛选条件',
        items: [], bars: [], allZero: false,
      });
      return Promise.resolve();
    }
    var params = { page: p, limit: this.data.limit };
    if (this.data.skuId) params.sku_id = this.data.skuId;
    if (this.data.supplierId) params.supplier_id = this.data.supplierId;
    if (this.data.fromDate) params.from = this.data.fromDate;
    if (this.data.toDate) params.to = this.data.toDate;

    this.setData({ loading: true, loadError: false, errorText: '' });
    return app.request({ url: '/reports/purchase-price-trend', data: params }).then(function (d) {
      if (self._trendSeq !== seq) return;
      var data = d || {};
      var rawItems = Array.isArray(data.items) ? data.items : [];
      var total = Number(data.total);
      if (!isFinite(total)) total = rawItems.length;
      var limit = Number(data.limit) || self.data.limit;
      var curPage = Number(data.page) || p;

      var items = rawItems.map(function (it, i) {
        var avg = Number(it.avg_unit_cost) || 0;
        var min = Number(it.min_unit_cost) || 0;
        var max = Number(it.max_unit_cost) || 0;
        return {
          _key: 'row-' + i + '-' + (it.period || ''),
          periodShort: shortDate(it.period),
          sku_name: it.sku_name || '—',
          supplier_name: it.supplier_name || '—',
          avgText: fixed2(avg), minText: fixed2(min), maxText: fixed2(max),
          qtyText: fixed2(it.purchase_qty), recordCount: Number(it.record_count) || 0,
          avg: avg, minCost: min, maxCost: max,
        };
      });
      // 全零：有数据但所有均价/最低/最高进价均为 0（采购明细尚未录入实际进价）
      var allZero = items.length > 0 && items.every(function (it) {
        return it.avg === 0 && it.minCost === 0 && it.maxCost === 0;
      });
      var maxAvg = 0;
      items.forEach(function (it) { if (it.avg > maxAvg) maxAvg = it.avg; });
      var bars = items.map(function (it, i) {
        var pct = maxAvg > 0 ? Math.max(6, Math.round(it.avg / maxAvg * 100)) : 6;
        return { _key: 'bar-' + i, pct: pct, isHi: i === items.length - 1, label: it.periodShort };
      });

      self.setData({
        items: items, bars: bars, total: total, page: curPage, limit: limit,
        pageCount: Math.max(1, Math.ceil(total / (limit || 1))),
        allZero: allZero, loading: false, loadError: false, errorText: '',
      });
    }).catch(function (err) {
      if (self._trendSeq !== seq) return;
      var detail = err && err.body && (err.body.detail || err.body.message);
      self.setData({
        loading: false, loadError: true, items: [], bars: [], allZero: false,
        errorText: detail ? String(detail) : '网络异常，请检查网络后重试',
      });
    });
  },

  retryLoad: function () { this.loadTrend(1); },

  onSkuChange: function () {
    var self = this;
    var names = this.data.skuNames || [];
    var ids = this.data.skuIds || [];
    var options = names.map(function (n, i) { return { label: n, value: String(i) }; });
    return ui.pickFrom({
      title: '选择商品 SKU',
      options: options,
      value: String(this.data.skuIndex || 0),
      searchable: names.length > 8,
    }).then(function (r) {
      if (!r) return null;
      var idx = Number(r.value) || 0;
      self.setData({ skuIndex: idx, skuId: ids[idx] || '' });
      self.loadTrend(1);
      return null;
    });
  },

  onSupplierChange: function () {
    var self = this;
    var names = this.data.supplierNames || [];
    var ids = this.data.supplierIds || [];
    var options = names.map(function (n, i) { return { label: n, value: String(i) }; });
    return ui.pickFrom({
      title: '选择供应商',
      options: options,
      value: String(this.data.supplierIndex || 0),
      searchable: names.length > 8,
    }).then(function (r) {
      if (!r) return null;
      var idx = Number(r.value) || 0;
      self.setData({ supplierIndex: idx, supplierId: ids[idx] || '' });
      self.loadTrend(1);
      return null;
    });
  },

  onFromChange: function () {
    var self = this;
    return ui.pickDate({
      title: '起始日期',
      value: this.data.fromDate || this.data.maxDate,
      quick: false,
    }).then(function (v) {
      if (!v) return null;
      var max = self.data.maxDate;
      if (max && v > max) v = max; // 原 picker end 约束：不回看未来
      self.setData({ fromDate: v });
      self.loadTrend(1);
      return null;
    });
  },

  onToChange: function () {
    var self = this;
    return ui.pickDate({
      title: '结束日期',
      value: this.data.toDate || this.data.maxDate,
      quick: false,
    }).then(function (v) {
      if (!v) return null;
      var max = self.data.maxDate;
      if (max && v > max) v = max; // 原 picker end 约束：不回看未来
      self.setData({ toDate: v });
      self.loadTrend(1);
      return null;
    });
  },

  resetFilters: function () {
    try { require('../../utils/haptic').light(); } catch (e) {}
    this.setData({
      skuIndex: 0, skuId: '', supplierIndex: 0, supplierId: '',
      fromDate: '', toDate: '', filterError: '', loadError: false, errorText: '',
    });
    this.loadTrend(1);
  },

  prevPage: function () {
    if (this.data.page <= 1) return;
    try { require('../../utils/haptic').selection(); } catch (e) {}
    this.loadTrend(this.data.page - 1);
  },

  nextPage: function () {
    if (this.data.page >= this.data.pageCount) return;
    try { require('../../utils/haptic').selection(); } catch (e) {}
    this.loadTrend(this.data.page + 1);
  },
});
