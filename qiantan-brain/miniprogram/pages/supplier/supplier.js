/** 供应商管理 — 列表·新增/编辑·比价
 *  详情类内容（基本信息/质量评分/关联商品/往来账·对账单/微信订货函/黑名单/停用）
 *  已下沉至二级页 pages/supplier-detail/supplier-detail（方法逐字搬迁） */
var app = getApp();
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');

function money(v) { return Math.round(Number(v || 0) * 100) / 100; }

/** 评分颜色: 80+ 绿, 60-80 黄, <60 红 */
function scoreColor(score) {
  if (score == null) return 'muted';
  if (score >= 80) return 'green';
  if (score >= 60) return 'corn';
  return 'tomato';
}

/** 评分标签 */
function scoreLabel(score) {
  if (score == null) return '暂无';
  if (score >= 90) return '优秀';
  if (score >= 80) return '良好';
  if (score >= 60) return '一般';
  return '较差';
}

Page({
  behaviors: [skinBehavior],

  stopMaskTap: function () {},

  data: {
    skinClass: '', loading: true, loadingMore: false, submitting: false, loadError: false,

    // 供应商列表（分页）
    suppliers: [], searchKeyword: '',
    supplierOffset: 0, supplierLimit: 20, supplierTotal: 0,

    // 统计
    totalCount: 0, avgScore: 0, blacklistedCount: 0,
    // 履约看板（真实聚合：on_time_rate/quality_issue_rate/composite_score）
    perfOnTime: '—', perfQuality: '—', goldCount: 0,

    // 新增/编辑表单
    showForm: false, editId: '', form: {},
    formErrors: {},

    // 供应商比价
    showCompare: false,
    compareSkus: [], compareSkuKeyword: '', filteredCompareSkus: [],
    compareSkuId: '', compareSkuName: '',
    compareLoading: false, compareResult: null,
    compareRecommend: null, compareRecommendLoading: false,
    compareSort: 'value', compareError: '',
  },

  onLoad: function () {
    this.applySkinClass(app.resolveSkin());
  },

  onShow: function () {
    // MOD-13②：查看门禁放宽——supplier_payment 语义是「付供应商款」，
    // 会把仅持 purchase_confirm 的采购员整体挡在门外；付款等写操作由后端权限兜底
    if (!PermissionGate.guard(['supplier_payment', 'purchase_confirm', 'change_price'])) return;
    this.applySkinClass(app.resolveSkin());
    this.loadSuppliers(false);
  },

  onUnload: function () {
    // 清掉搜索防抖计时器，避免卸载后仍 setData
    if (this._searchTimer) { clearTimeout(this._searchTimer); this._searchTimer = null; }
  },

  onPullDownRefresh: function () {
    var self = this;
    this.loadSuppliers(false).then(function () { wx.stopPullDownRefresh(); })
      .catch(function () { wx.stopPullDownRefresh(); });
  },

  onReachBottom: function () {
    if (this.data.suppliers.length < this.data.supplierTotal) {
      this.loadMore();
    }
  },

  // ── 数据加载（分页）──────────────────────────────────

  retrySuppliers: function () {
    this.loadSuppliers(false);
  },

  loadSuppliers: function (append) {
    var self = this;
    var offset = append ? this.data.supplierOffset : 0;
    if (!append) {
      this.setData({ loading: true, suppliers: [], supplierOffset: 0, loadError: false });
    } else {
      this.setData({ loadingMore: true });
    }
    var params = { offset: offset, limit: this.data.supplierLimit };
    var kw = (this.data.searchKeyword || '').trim();
    if (kw) params.keyword = kw;
    return app.request({ url: '/catalog/suppliers', data: params }).then(function (data) {
      var d = data || {};
      var items = d.items || [];
      var list = items.map(function (s) {
        return {
          supplier_id: s.supplier_id,
          name: s.name,
          contact: s.contact || '',
          address: s.address || '',
          business_category: s.business_category || '',
          min_order_qty: s.min_order_qty,
          lead_time_hours: s.lead_time_hours,
          default_credit_days: s.default_credit_days,
          is_blacklisted: s.is_blacklisted,
          composite_score: s.composite_score,
          shortage_rate: s.shortage_rate,
          return_rate: s.return_rate,
          quality_issue_rate: s.quality_issue_rate,
          on_time_rate: s.on_time_rate,
          total_orders: s.total_orders || 0,
          current_balance: money(s.current_balance),
          _scoreColor: scoreColor(s.composite_score),
          _scoreLabel: scoreLabel(s.composite_score),
          _leadTimeDisplay: s.lead_time_hours ? (s.lead_time_hours >= 24 ? (s.lead_time_hours / 24).toFixed(1) + '天' : s.lead_time_hours + '小时') : '',
          _creditDisplay: s.default_credit_days ? s.default_credit_days + '天' : '现结',
        };
      });
      var merged = append ? self.data.suppliers.concat(list) : list;
      var totalCount = d.total || 0;
      // 黑名单数取后端全量统计，避免分页只数到部分
      var blacklistedCount = d.blacklisted_count || 0;
      var scoredList = merged.filter(function (s) { return s.composite_score != null; });
      var avgScore = scoredList.length > 0
        ? Math.round(scoredList.reduce(function (sum, s) { return sum + s.composite_score; }, 0) / scoredList.length)
        : 0;

      // 修复（MOD-16）：履约看板改为基于后端真实履约指标聚合
      // （on_time_rate/quality_issue_rate，catalog.py 逐供应商下发），不再写死
      // 98.6%/96.2%/¥18,500。聚合口径为「已加载供应商」。
      var rated = merged.filter(function (s) { return s.on_time_rate != null || s.quality_issue_rate != null; });
      var perfOnTime = '—';
      var perfQuality = '—';
      if (rated.length > 0) {
        var onTimeSum = 0, onTimeN = 0, qualSum = 0, qualN = 0;
        rated.forEach(function (s) {
          if (s.on_time_rate != null) { onTimeSum += Number(s.on_time_rate) || 0; onTimeN += 1; }
          if (s.quality_issue_rate != null) { qualSum += Number(s.quality_issue_rate) || 0; qualN += 1; }
        });
        if (onTimeN) perfOnTime = (onTimeSum / onTimeN).toFixed(1) + '%';
        if (qualN) perfQuality = Math.max(0, 100 - qualSum / qualN).toFixed(1) + '%';
      }
      var goldCount = scoredList.filter(function (s) { return s.composite_score >= 85; }).length;

      self.setData({
        suppliers: merged, supplierTotal: totalCount,
        supplierOffset: offset + items.length,
        totalCount: totalCount, avgScore: avgScore,
        blacklistedCount: blacklistedCount,
        perfOnTime: perfOnTime, perfQuality: perfQuality, goldCount: goldCount,
        loading: false, loadingMore: false, loadError: false
      });
    }).catch(function () {
      self.setData({ loading: false, loadingMore: false, loadError: true, suppliers: [], supplierTotal: 0 });
      if (!append) wx.showToast({ title: '供应商列表加载失败', icon: 'none' });
    });
  },

  loadMore: function () {
    if (this.data.loadingMore) return;
    this.loadSuppliers(true);
  },

  // ── 搜索（服务端搜索，重置分页）─────────────────────

  onSearchInput: function (e) {
    var kw = e.detail.value;
    this.setData({ searchKeyword: kw });
    // 300ms 防抖，避免每输入一个字符就发起请求（菜场弱网场景体验更好）
    if (this._searchTimer) clearTimeout(this._searchTimer);
    var self = this;
    this._searchTimer = setTimeout(function () {
      self.loadSuppliers(false);
    }, 300);
  },

  onSearchClear: function () {
    if (this._searchTimer) clearTimeout(this._searchTimer);
    this.setData({ searchKeyword: '' });
    this.loadSuppliers(false);
  },

  // ── 进入详情页 ────────────────────────────────────────

  goDetail: function (e) {
    var id = e.currentTarget.dataset.id;
    if (!id) return;
    wx.navigateTo({ url: '/pages/supplier-detail/supplier-detail?id=' + id });
  },

  // ── 新增/编辑表单 ────────────────────────────────────

  openForm: function (e) {
    var id = e ? e.currentTarget.dataset.id : '';
    var s = id ? this.data.suppliers.find(function (x) { return x.supplier_id === id; }) : null;
    this.setData({
      showForm: true, editId: s ? s.supplier_id : '',
      form: s ? {
        name: s.name, contact: s.contact || '',
        address: s.address || '',
        business_category: s.business_category || '',
        min_order_qty: s.min_order_qty ? String(s.min_order_qty) : '',
        lead_time_hours: s.lead_time_hours ? String(s.lead_time_hours) : '',
        default_credit_days: s.default_credit_days ? String(s.default_credit_days) : '',
      } : {
        name: '', contact: '', address: '',
        business_category: '', min_order_qty: '',
        lead_time_hours: '', default_credit_days: '',
      },
      formErrors: {},
    });
  },

  closeForm: function () {
    this.setData({ showForm: false, formErrors: {} });
  },

  onFormField: function (e) {
    var f = e.currentTarget.dataset.field;
    var form = this.data.form;
    form[f] = e.detail.value;
    this.setData({ form: form });
    // 清除对应字段的错误
    if (this.data.formErrors[f]) {
      var errors = this.data.formErrors;
      delete errors[f];
      this.setData({ formErrors: errors });
    }
  },

  saveSupplier: function () {
    var self = this, f = this.data.form;
    if (this.data.submitting) return;
    var errors = {};

    if (!f.name || !f.name.trim()) {
      errors.name = '供应商名称不能为空';
    }

    var leadTime = f.lead_time_hours === '' ? null : Number(f.lead_time_hours);
    if (leadTime !== null && (!isFinite(leadTime) || leadTime < 0)) {
      errors.lead_time_hours = '供货周期不能为负数';
    }

    var creditDays = f.default_credit_days === '' ? null : Number(f.default_credit_days);
    if (creditDays !== null && (!isFinite(creditDays) || creditDays < 0)) {
      errors.default_credit_days = '账期不能为负数';
    }

    var minQty = f.min_order_qty === '' ? null : Number(f.min_order_qty);
    if (minQty !== null && (!isFinite(minQty) || minQty < 0)) {
      errors.min_order_qty = '起订量不能为负数';
    }

    if (Object.keys(errors).length > 0) {
      this.setData({ formErrors: errors });
      return;
    }

    var payload = {
      name: f.name.trim(),
      contact: (f.contact || '').trim() || null,
      address: (f.address || '').trim() || null,
      business_category: (f.business_category || '').trim() || null,
      min_order_qty: minQty,
      lead_time_hours: leadTime,
      default_credit_days: creditDays,
    };

    this.setData({ submitting: true });

    var req = this.data.editId
      ? app.request({ url: '/catalog/suppliers/' + this.data.editId, method: 'PUT', data: payload })
      : app.request({ url: '/catalog/suppliers', method: 'POST', data: payload });

    req.then(function () {
      self.setData({ submitting: false, showForm: false });
      wx.showToast({ title: self.data.editId ? '供应商已更新' : '供应商已创建', icon: 'success' });
      self.loadSuppliers();
    }).catch(function (err) {
      self.setData({ submitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '保存失败', icon: 'none' });
    });
  },

  // ── 供应商比价 ────────────────────────────────────────

  openCompare: function () {
    var self = this;
    if (this._compareSkuTimer) clearTimeout(this._compareSkuTimer);
    this._compareSeq = (this._compareSeq || 0) + 1;
    this.setData({
      showCompare: true,
      compareSkus: [], compareSkuKeyword: '', filteredCompareSkus: [],
      compareSkuId: '', compareSkuName: '',
      compareLoading: true, compareResult: null,
      compareRecommend: null, compareRecommendLoading: false,
      compareSort: 'value', compareError: '',
    });
    // N8 适配：列表接口分页生效，改用 fetchAllSkus 按页拉全量（旧 limit 参数已被忽略）
    app.fetchAllSkus().then(function (data) {
      var skus = (data || []).map(function (s) {
        return { sku_id: s.sku_id, name: s.name, _initial: (s.name || '商').slice(0, 1) };
      });
      var kw = (self.data.compareSkuKeyword || '').toLowerCase();
      var filtered = kw ? skus.filter(function (s) {
        return (s.name || '').toLowerCase().indexOf(kw) !== -1;
      }) : skus;
      self.setData({ compareSkus: skus, filteredCompareSkus: filtered, compareLoading: false });
    }).catch(function () {
      self.setData({ compareError: '商品列表加载失败', compareLoading: false });
      wx.showToast({ title: '商品列表加载失败', icon: 'none' });
    });
  },

  closeCompare: function () {
    if (this._compareSkuTimer) clearTimeout(this._compareSkuTimer);
    this.setData({ showCompare: false });
  },

  resetCompareSku: function () {
    if (this._compareSkuTimer) clearTimeout(this._compareSkuTimer);
    this._compareSeq = (this._compareSeq || 0) + 1;
    this.setData({
      compareSkuId: '', compareSkuName: '',
      compareSkuKeyword: '', filteredCompareSkus: this.data.compareSkus,
      compareLoading: false, compareResult: null, compareRecommend: null,
      compareRecommendLoading: false,
      compareSort: 'value', compareError: '',
    });
  },

  onCompareSkuSearch: function (e) {
    var kw = (e.detail.value || '').trim();
    this.setData({ compareSkuKeyword: kw });
    if (this._compareSkuTimer) clearTimeout(this._compareSkuTimer);
    var self = this;
    this._compareSkuTimer = setTimeout(function () {
      var k = (self.data.compareSkuKeyword || '').toLowerCase();
      var filtered = self.data.compareSkus.filter(function (s) {
        return !k || (s.name || '').toLowerCase().indexOf(k) !== -1;
      });
      self.setData({ filteredCompareSkus: filtered });
    }, 300);
  },

  pickCompareSku: function (e) {
    var id = e.currentTarget.dataset.id;
    var name = e.currentTarget.dataset.name;
    this.setData({
      compareSkuId: id, compareSkuName: name,
      compareResult: null, compareRecommend: null,
      compareRecommendLoading: false,
      compareSort: 'value', compareError: '',
    });
    this.loadCompare(id);
  },

  loadCompare: function (skuId) {
    var self = this;
    var id = skuId || this.data.compareSkuId;
    if (!id) return;
    var seq = (this._compareSeq || 0) + 1;
    this._compareSeq = seq;
    this.setData({ compareLoading: true, compareError: '' });
    app.request({
      url: '/catalog/suppliers/compare',
      data: { sku_id: id, sort_by: this.data.compareSort },
    }).then(function (data) {
      if (self._compareSeq !== seq) return;
      var d = data || {};
      var suppliers = (d.suppliers || []).map(function (s) {
        return {
          supplier_id: s.supplier_id,
          supplier_name: s.supplier_name,
          last_price: s.last_price,
          min_order_qty: s.min_order_qty,
          composite_score: s.composite_score,
          value_score: s.value_score,
          is_best: !!s.is_best,
          lead_time_hours: s.lead_time_hours,
          shortage_rate: s.shortage_rate,
          return_rate: s.return_rate,
          quality_issue_rate: s.quality_issue_rate,
          on_time_rate: s.on_time_rate,
          default_credit_days: s.default_credit_days,
          total_orders: s.total_orders || 0,
          current_balance: money(s.current_balance),
          _scoreColor: scoreColor(s.composite_score),
          _leadTimeDisplay: s.lead_time_hours ? (s.lead_time_hours >= 24 ? (s.lead_time_hours / 24).toFixed(1) + '天' : s.lead_time_hours + '小时') : '',
        };
      });
      self.setData({
        compareSkuId: d.sku_id || id,
        compareSkuName: d.sku_name || self.data.compareSkuName,
        compareResult: {
          sku_id: d.sku_id,
          sku_name: d.sku_name,
          canonical_unit: d.canonical_unit || '',
          suppliers: suppliers,
          total: d.total || suppliers.length,
        },
        compareLoading: false,
      });
    }).catch(function (err) {
      if (self._compareSeq !== seq) return;
      var msg = (err.body && err.body.detail) || '比价加载失败';
      self.setData({ compareLoading: false, compareError: msg });
      wx.showToast({ title: msg, icon: 'none' });
    });
  },

  switchCompareSort: function (e) {
    var sort = e.currentTarget.dataset.sort;
    if (!sort || sort === this.data.compareSort) return;
    this.setData({ compareSort: sort, compareError: '' });
    this.loadCompare();
  },

  loadCompareRecommend: function () {
    var self = this;
    var id = this.data.compareSkuId;
    if (!id || this.data.compareRecommendLoading) return;
    this.setData({ compareRecommendLoading: true, compareError: '' });
    app.request({
      url: '/catalog/suppliers/recommend?sku_id=' + id + '&urgency=normal',
      method: 'POST',
      data: {},
    }).then(function (data) {
      if (self.data.compareSkuId !== id) return;
      var d = data || {};
      self.setData({
        compareRecommend: {
          recommendation: d.recommendation || null,
          alternatives: d.alternatives || [],
          total_candidates: d.total_candidates || 0,
        },
        compareRecommendLoading: false,
      });
    }).catch(function (err) {
      if (self.data.compareSkuId !== id) return;
      var msg = (err.body && err.body.detail) || '智能推荐加载失败';
      self.setData({ compareRecommendLoading: false, compareError: msg });
      wx.showToast({ title: msg, icon: 'none' });
    });
  },

  // ── 导航 ──────────────────────────────────────────────

  goHome: function () {
    wx.switchTab({ url: '/pages/index/index' });
  },
});
