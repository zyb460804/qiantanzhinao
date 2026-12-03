/** 商品管理 — 主从布局：SKU列表 → 详情面板（别名/规格/供应商/单位换算） */
var app = getApp();
var ui = require('../../utils/ui');

/** 保质期：后端存小时，前端按天/小时展示 */
function hoursToDisplay(h) {
  if (!h || h <= 0) return { value: '', unit: '小时' };
  if (h >= 24 && h % 24 === 0) return { value: String(h / 24), unit: '天' };
  // A1-02：>=24 且非 24 整数倍一律按「小时」回填，不再用 (h/24).toFixed(1) 转天。
  // 否则 25h→'1.0天'→反算 24h、30h→'1.3天'→31h，用户未编辑该字段却被静默改错。
  // 按小时回填配合 displayToHours 的 Math.round(同单位) 往返无损。
  return { value: String(h), unit: '小时' };
}

function displayToHours(value, unit) {
  var v = parseFloat(value) || 0;
  if (v <= 0) return 0;
  return unit === '天' ? Math.round(v * 24) : Math.round(v);
}

/** 保质期友好展示 */
function shelfLifeLabel(h) {
  if (!h || h <= 0) return '';
  if (h < 24) return h + '小时';
  var d = h / 24;
  if (d === Math.floor(d)) return d + '天';
  return d.toFixed(1) + '天';
}

Page({
  stopMaskTap: function () {},

  data: {
    skin: '', loading: false, submitting: false, loadError: false, noPermission: false,

    // ── SKU 列表 ──
    skus: [], categories: [], selectedCategory: '', searchKeyword: '', filteredSkus: [], pricedCount: 0, unpricedCount: 0,

    // ── 详情面板 ──
    detailSku: null,
    detailAliases: [],
    detailSpecs: [],
    detailSupProds: [],

    // ── SKU 表单 ──
    showSkuForm: false, editSkuId: '',
    skuForm: { name: '', category_group: '', canonical_unit: '斤', shelf_life_value: '', shelf_life_unit: '天', default_sale_price: '', barcode: '' },

    // ── 别名表单 ──
    showAliasForm: false, aliasForm: { alias: '' },

    // ── 规格表单 ──
    showSpecForm: false, specForm: { name: '', price_delta: '0' },

    // ── 供应商关联表单 ──
    showSupProdForm: false, supProdForm: { supplier_id: '', last_price: '', min_order_qty: '' },

    // ── 全局：供应商管理 ──
    allSuppliers: [], allSuppliersLoading: false,

    // ── 供应商比价面板 ──
    showComparePanel: false,
    compareLoading: false,
    compareError: '',
    compareSort: 'value',
    compareData: { suppliers: [] },
    recommendData: null,
  },

  onShow: function () {
    // 员工无 inventory_adjust：直接展示权限说明，不发请求、不弹 403 toast
    if (app.isStaffMode() && !app.hasPermission('inventory_adjust')) {
      this.setData({ loading: false, loadError: false, noPermission: true, skus: [], filteredSkus: [] });
      return;
    }
    // 重置详情快照：用户可能在他页（如供应商管理）修改过关联/报价，
    // 旧 detailSupProds/detailSpecs 不再可信，避免回页面后显示过时数据。
    this.setData({
      noPermission: false,
      skin: 'skin-' + app.resolveSkin(),
      uiDark: app.globalData.theme === 'dark',
      elderMode: !!app.globalData.elderMode,
      reduce: !!(app.globalData && app.globalData.reduceMotion),
      detailSku: null,
      detailAliases: [],
      detailSpecs: [],
      detailSupProds: [],
    });
    this._loadSkus();
  },

  // ═══════════════════════════════════════════════════════════
  // SKU 列表
  // ═══════════════════════════════════════════════════════════

  retrySkus: function () {
    this._loadSkus();
  },

  onPullDownRefresh: function () {
    this._loadSkus().then(function () { wx.stopPullDownRefresh(); }, function () { wx.stopPullDownRefresh(); });
  },

  _loadSkus: function () {
    var self = this;
    this.setData({ loading: true });
    // N8 适配：列表接口分页生效，用 fetchAllSkus 按页拉全量，保持本页全量管理体验
    return app.fetchAllSkus().then(function (data) {
      var decorated = (data || []).map(function (s) {
        s._shelfLabel = shelfLifeLabel(s.shelf_life_hours);
        s._initial = (s.name || '商').slice(0, 1);
        return s;
      });
      var pricedCount = decorated.filter(function (s) { return Number(s.default_sale_price) > 0; }).length;
      var categories = [];
      decorated.forEach(function (s) {
        if (s.category_group && categories.indexOf(s.category_group) === -1) {
          categories.push(s.category_group);
        }
      });
      self.setData({
        skus: decorated,
        categories: categories,
        pricedCount: pricedCount,
        unpricedCount: decorated.length - pricedCount,
        loading: false,
        loadError: false
      });
      self._filterSkus();
    }).catch(function (err) {
      var noPerm = !!(err && err.statusCode === 403);
      self.setData({ loading: false, loadError: !noPerm, noPermission: noPerm, skus: [], filteredSkus: [] });
      if (!noPerm) wx.showToast({ title: (err && err.body && err.body.detail) || '商品列表加载失败', icon: 'none' });
    });
  },

  _filterSkus: function () {
    var kw = (this.data.searchKeyword || '').trim().toLowerCase();
    var cat = this.data.selectedCategory || '';
    if (!kw && !cat) { this.setData({ filteredSkus: this.data.skus }); return; }
    var filtered = (this.data.skus || []).filter(function (s) {
      var matchKw = !kw || (s.name || '').toLowerCase().indexOf(kw) >= 0 ||
        (s.category_group || '').toLowerCase().indexOf(kw) >= 0;
      var matchCat = !cat || s.category_group === cat;
      return matchKw && matchCat;
    });
    this.setData({ filteredSkus: filtered });
  },

  onSelectCategory: function (e) {
    var cat = e.currentTarget.dataset.cat || '';
    if (this.data.selectedCategory === cat) {
      cat = '';
    }
    this.setData({ selectedCategory: cat });
    this._filterSkus();
  },

  onSearchInput: function (e) {
    var val = (e.detail && e.detail.value !== undefined) ? e.detail.value : (e.detail || '');
    this.setData({ searchKeyword: val });
    this._filterSkus();
  },
  onSearchClear: function () {
    this.setData({ searchKeyword: '' });
    this._filterSkus();
  },

  // ═══════════════════════════════════════════════════════════
  // 打开 SKU 详情面板
  // ═══════════════════════════════════════════════════════════

  openDetail: function (e) {
    var skuId = e.currentTarget.dataset.id;
    var sku = this.data.skus.find(function (s) { return s.sku_id === skuId; });
    if (!sku) return;
    this.setData({ detailSku: sku, detailAliases: [], detailSpecs: [], detailSupProds: [] });
    this._loadDetailAliases(skuId);
    this._loadDetailSpecs(skuId);
    this._loadDetailSuppliers(skuId);
  },

  closeDetail: function () {
    this.setData({ detailSku: null });
  },

  // ── 详情：别名 ──

  _loadDetailAliases: function (skuId) {
    var self = this;
    app.request({ url: '/catalog/skus/' + skuId + '/aliases' }).then(function (data) {
      if (!self.data.detailSku || self.data.detailSku.sku_id !== skuId) return;
      self.setData({ detailAliases: data || [] });
    }).catch(function () { wx.showToast({ title: '别名没加载出来，请检查网络后重试', icon: 'none' }); });
  },

  openAliasForm: function () {
    this.setData({ showAliasForm: true, aliasForm: { alias: '' } });
  },
  closeAliasForm: function () { this.setData({ showAliasForm: false }); },
  onAliasField: function (e) {
    var f = Object.assign({}, this.data.aliasForm, { alias: e.detail.value });
    this.setData({ aliasForm: f });
  },
  saveAlias: function () {
    var self = this, alias = this.data.aliasForm.alias.trim(), skuId = this.data.detailSku.sku_id;
    if (!alias) { wx.showToast({ title: '别名不能为空', icon: 'none' }); return; }
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    app.request({ url: '/catalog/skus/' + skuId + '/aliases', method: 'POST', data: { alias: alias } }).then(function () {
      self.setData({ showAliasForm: false, submitting: false });
      wx.showToast({ title: '已添加', icon: 'success' });
      self._loadDetailAliases(skuId);
    }).catch(function (err) { self.setData({ submitting: false }); if (err && err.type === 'business_error') return; wx.showToast({ title: '别名添加失败，请检查网络后重试', icon: 'none' }); }); // MOD-69：业务失败由请求层 toast 后端 detail，不重复弹
  },
  removeAlias: function (e) {
    var id = e.currentTarget.dataset.id, self = this, skuId = this.data.detailSku.sku_id;
    // 破坏性操作补二次确认：语音记账靠别名识别（如「洋芋」→土豆），误删后这个叫法就认不出了
    ui.danger({
      title: '删除别名',
      content: '删除后语音将不再认识这个叫法，确定删除吗？',
      consequence: '之后用这个叫法记账会识别不到该商品，需要重新添加别名。',
      confirmText: '删除别名'
    }).then(function (ok) {
      if (!ok) return;
      app.request({ url: '/catalog/aliases/' + id, method: 'DELETE' }).then(function () {
        wx.showToast({ title: '已删除', icon: 'success' });
        self._loadDetailAliases(skuId);
      }).catch(function (err) { if (err && err.type === 'business_error') return; wx.showToast({ title: '删除没成功，请检查网络后重新点删除', icon: 'none' }); });
    });
  },

  // ── 详情：规格 ──

  _loadDetailSpecs: function (skuId) {
    var self = this;
    app.request({ url: '/catalog/skus/' + skuId + '/specs' }).then(function (data) {
      if (!self.data.detailSku || self.data.detailSku.sku_id !== skuId) return;
      self.setData({ detailSpecs: data || [] });
    }).catch(function () { wx.showToast({ title: '规格加载失败，请检查网络后下拉刷新重试', icon: 'none' }); });
  },

  openSpecForm: function () {
    this.setData({ showSpecForm: true, specForm: { name: '', price_delta: '0' } });
  },
  closeSpecForm: function () { this.setData({ showSpecForm: false }); },
  onSpecField: function (e) {
    var f = e.currentTarget.dataset.field;
    var v = e.detail.value;
    var form = Object.assign({}, this.data.specForm); form[f] = v; this.setData({ specForm: form });
  },
  saveSpec: function () {
    var self = this, f = this.data.specForm, skuId = this.data.detailSku.sku_id;
    if (!f.name.trim()) { wx.showToast({ title: '规格名不能为空', icon: 'none' }); return; }
    var delta = Number(f.price_delta);
    if (!isFinite(delta) || Math.abs(delta) > 1000000) { wx.showToast({ title: '价格增量须在合理数字范围内', icon: 'none' }); return; }
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    app.request({ url: '/catalog/skus/' + skuId + '/specs', method: 'POST', data: { name: f.name.trim(), price_delta: delta } }).then(function () {
      self.setData({ showSpecForm: false, submitting: false });
      wx.showToast({ title: '已添加', icon: 'success' });
      self._loadDetailSpecs(skuId);
    }).catch(function (err) { self.setData({ submitting: false }); if (err && err.type === 'business_error') return; wx.showToast({ title: '规格添加失败，请检查网络后重试', icon: 'none' }); });
  },
  removeSpec: function (e) {
    var id = e.currentTarget.dataset.id, self = this, skuId = this.data.detailSku.sku_id;
    // 破坏性操作补二次确认：规格带价格增量，误删会让收银台少一个加价规格
    ui.danger({
      title: '删除规格',
      content: '删除后收银台将不再提供这个规格，确定删除吗？',
      consequence: '该规格对应的加价不再可选，收银时只能按标准价卖。',
      confirmText: '删除规格'
    }).then(function (ok) {
      if (!ok) return;
      app.request({ url: '/catalog/specs/' + id, method: 'DELETE' }).then(function () {
        wx.showToast({ title: '已删除', icon: 'success' });
        self._loadDetailSpecs(skuId);
      }).catch(function () { wx.showToast({ title: '删除没成功，请检查网络后重新点删除', icon: 'none' }); });
    });
  },

  // ── 详情：供应商关联 ──

  _loadDetailSuppliers: function (skuId) {
    var self = this;
    app.request({ url: '/catalog/skus/' + skuId + '/suppliers' }).then(function (data) {
      if (!self.data.detailSku || self.data.detailSku.sku_id !== skuId) return;
      self.setData({ detailSupProds: data || [] });
    }).catch(function () { wx.showToast({ title: '供应商关联加载失败，请检查网络后下拉刷新重试', icon: 'none' }); });
  },

  openSupProdForm: function () {
    var self = this;
    // 先置 loading，避免空数组触发表单显示「暂无供应商」误判。
    this.setData({
      showSupProdForm: true,
      allSuppliersLoading: true,
      allSuppliers: [],
      supProdForm: { supplier_id: '', last_price: '', min_order_qty: '' }
    });
    // BUG-034：后端 safe_limit 上限为 100，传 200 会被静默截断；改为 100 并读 total 提示。
    app.request({ url: '/catalog/suppliers', data: { limit: 100 } }).then(function (data) {
      var items = (data && data.items) || [];
      self.setData({ allSuppliers: items, allSuppliersLoading: false });
      if (data && data.total > items.length) {
        wx.showToast({ title: '供应商较多，仅显示前 ' + items.length + ' 家', icon: 'none' });
      }
    }).catch(function () {
      self.setData({ allSuppliersLoading: false });
      wx.showToast({ title: '供应商列表加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },
  closeSupProdForm: function () { this.setData({ showSupProdForm: false }); },
  onSupProdField: function (e) {
    var f = e.currentTarget.dataset.field;
    var v = e.detail.value;
    var form = Object.assign({}, this.data.supProdForm); form[f] = v; this.setData({ supProdForm: form });
  },
  pickSupProdSupplier: function (e) {
    var form = Object.assign({}, this.data.supProdForm, { supplier_id: e.currentTarget.dataset.id });
    this.setData({ supProdForm: form });
  },
  saveSupProd: function () {
    var self = this, f = this.data.supProdForm, skuId = this.data.detailSku.sku_id;
    if (!f.supplier_id) { wx.showToast({ title: '请选择供应商', icon: 'none' }); return; }
    // 客户端查重：后端 (supplier_id, sku_id) 无唯一约束（models 边界外），
    // 先用最新 detailSupProds 防止摊主误点重复关联污染比价面板。
    var existed = (this.data.detailSupProds || []).some(function (p) { return p.supplier_id === f.supplier_id; });
    if (existed) { wx.showToast({ title: '该供应商已关联此商品，请先解除再重新关联', icon: 'none' }); return; }
    var lastPrice = f.last_price === '' ? null : Number(f.last_price);
    var minQty = f.min_order_qty === '' ? null : Number(f.min_order_qty);
    if ((lastPrice !== null && (!isFinite(lastPrice) || lastPrice < 0 || lastPrice > 1000000)) || (minQty !== null && (!isFinite(minQty) || minQty <= 0 || minQty > 100000))) { wx.showToast({ title: '价格需在0~1000000之间，起订量需大于0且不超过100000', icon: 'none' }); return; }
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    var payload = {
      sku_id: skuId,
      last_price: lastPrice,
      min_order_qty: minQty,
    };
    app.request({ url: '/catalog/suppliers/' + f.supplier_id + '/products', method: 'POST', data: payload }).then(function () {
      self.setData({ showSupProdForm: false, submitting: false });
      wx.showToast({ title: '已关联', icon: 'success' });
      self._loadDetailSuppliers(skuId);
    }).catch(function (err) { self.setData({ submitting: false }); if (err && err.type === 'business_error') return; wx.showToast({ title: '关联失败，请检查网络后重试', icon: 'none' }); });
  },
  removeSupProd: function (e) {
    var id = e.currentTarget.dataset.id, self = this, skuId = this.data.detailSku.sku_id;
    ui.danger({
      title: '解除关联',
      content: '确认解除该供应商与此商品的关联？',
      consequence: '解除后比价面板与采购建议不再包含这家供应商的报价。',
      confirmText: '解除关联'
    }).then(function (ok) {
      if (!ok) return;
      app.request({ url: '/catalog/supplier-products/' + id, method: 'DELETE' }).then(function () {
        self._loadDetailSuppliers(skuId);
      }).catch(function (err) { if (err && err.type === 'business_error') return; wx.showToast({ title: '解除失败，请检查网络后重试', icon: 'none' }); });
    });
  },

  // ═══════════════════════════════════════════════════════════
  // SKU 增/改/停用
  // ═══════════════════════════════════════════════════════════

  openSkuForm: function (e) {
    var id = e ? e.currentTarget.dataset.id : '';
    var s = id ? this.data.skus.find(function (x) { return x.sku_id === id; }) : null;
    var lifeDisplay = s ? hoursToDisplay(s.shelf_life_hours) : { value: '3', unit: '天' };
    this.setData({
      showSkuForm: true, editSkuId: s ? s.sku_id : '',
      skuForm: s ? {
        name: s.name, category_group: s.category_group || '',
        canonical_unit: s.canonical_unit || '斤',
        shelf_life_value: lifeDisplay.value,
        shelf_life_unit: lifeDisplay.unit,
        default_sale_price: (s.default_sale_price !== null && s.default_sale_price !== undefined) ? String(s.default_sale_price) : '',
        barcode: s.barcode || '',
      } : {
        name: '', category_group: '', canonical_unit: '斤',
        shelf_life_value: '3', shelf_life_unit: '天', default_sale_price: '',
        barcode: '',
      }
    });
  },
  closeSkuForm: function () { this.setData({ showSkuForm: false }); },
  onSkuField: function (e) {
    var f = e.currentTarget.dataset.field;
    var form = Object.assign({}, this.data.skuForm); form[f] = e.detail.value; this.setData({ skuForm: form });
  },
  /** 切换保质期单位 */
  switchLifeUnit: function (e) {
    var unit = e.currentTarget.dataset.unit;
    var form = Object.assign({}, this.data.skuForm, { shelf_life_unit: unit }); this.setData({ skuForm: form });
  },
  saveSku: function () {
    var self = this, f = this.data.skuForm;
    if (!f.name.trim()) { wx.showToast({ title: '名称不能为空', icon: 'none' }); return; }
    var salePrice = f.default_sale_price === '' ? null : Number(f.default_sale_price);
    var shelfValue = f.shelf_life_value === '' ? null : Number(f.shelf_life_value);
    if (shelfValue !== null && (!isFinite(shelfValue) || shelfValue <= 0 || shelfValue > 87600)) { wx.showToast({ title: '保质期须大于 0 且在合理范围内', icon: 'none' }); return; }
    if (salePrice !== null && (!isFinite(salePrice) || salePrice < 0 || salePrice > 1000000)) { wx.showToast({ title: '售价须在 0~1000000 元之间', icon: 'none' }); return; }
    var barcode = (f.barcode || '').trim();
    // 修复（MOD-30）：条码落库——与后端 _parse_barcode 同口径前置校验（须在置 submitting=true 前拦截）
    if (barcode && (barcode.length > 32 || !/^[0-9A-Za-z_-]+$/.test(barcode))) {
      wx.showToast({ title: '条码仅支持字母/数字/-/_，最长 32 位', icon: 'none' });
      return;
    }
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    var payload = {
      name: f.name.trim(), category_group: f.category_group,
      canonical_unit: f.canonical_unit,
      shelf_life_hours: shelfValue === null ? 0 : displayToHours(shelfValue, f.shelf_life_unit),
      default_sale_price: salePrice,
      barcode: barcode || null,
    };
    var req = this.data.editSkuId
      ? app.request({ url: '/catalog/skus/' + this.data.editSkuId, method: 'PUT', data: payload })
      : app.request({ url: '/catalog/skus', method: 'POST', data: payload });
    req.then(function () {
      self.setData({ showSkuForm: false, submitting: false });
      wx.showToast({ title: '已保存', icon: 'success' });
      self._loadSkus();
      if (self.data.detailSku && self.data.editSkuId === self.data.detailSku.sku_id) {
        var updated = Object.assign({}, self.data.detailSku, payload, { name: f.name.trim(), _shelfLabel: shelfLifeLabel(payload.shelf_life_hours) });
        self.setData({ detailSku: updated });
      }
    }).catch(function (err) {
      self.setData({ submitting: false });
      wx.showToast({ title: (err && err.body && err.body.detail) || '保存失败', icon: 'none' });
    });
  },
  deleteSku: function (e) {
    var id = e.currentTarget.dataset.id, self = this;
    ui.danger({
      title: '停用商品',
      content: '确认停用该SKU？停用后不会出现在销售和采购列表中。',
      consequence: '收银台再也搜不到这个商品，历史单据不受影响。',
      confirmText: '停用'
    }).then(function (ok) {
      if (!ok) return;
      app.request({ url: '/catalog/skus/' + id, method: 'DELETE' }).then(function () {
        wx.showToast({ title: '已停用', icon: 'none' });
        if (self.data.detailSku && self.data.detailSku.sku_id === id) {
          self.setData({ detailSku: null });
        }
        self._loadSkus();
      }).catch(function () { wx.showToast({ title: '停用失败，请检查网络后重试', icon: 'none' }); });
    });
  },

  // ═══════════════════════════════════════════════════════════
  // 供应商比价分析
  // ═══════════════════════════════════════════════════════════

  openComparePanel: function () {
    var self = this, skuId = this.data.detailSku.sku_id;
    this.setData({ showComparePanel: true, compareLoading: true, compareError: '' });

    // Load comparison data and recommendation in parallel
    var comparePromise = app.request({
      url: '/catalog/suppliers/compare?sku_id=' + skuId + '&sort_by=' + self.data.compareSort,
    });
    var recommendPromise = app.request({
      url: '/catalog/suppliers/recommend?sku_id=' + skuId,
      method: 'POST',
    });

    Promise.all([comparePromise, recommendPromise]).then(function (results) {
      self.setData({
        compareData: results[0] || { suppliers: [] },
        recommendData: results[1] || null,
        compareLoading: false,
      });
    }).catch(function (err) {
      self.setData({
        compareError: (err && err.body && err.body.detail) || '比价数据加载失败',
        compareLoading: false,
      });
    });
  },

  closeComparePanel: function () {
    this.setData({ showComparePanel: false });
  },

  switchCompareSort: function (e) {
    var sort = e.currentTarget.dataset.sort;
    var self = this;
    this.setData({ compareSort: sort, compareLoading: true });
    var skuId = this.data.detailSku.sku_id;
    app.request({
      url: '/catalog/suppliers/compare?sku_id=' + skuId + '&sort_by=' + sort,
    }).then(function (data) {
      self.setData({ compareData: data || { suppliers: [] }, compareLoading: false });
    }).catch(function (err) {
      self.setData({
        compareError: (err && err.body && err.body.detail) || '排序切换失败',
        compareLoading: false,
      });
    });
  },

  // ═══════════════════════════════════════════════════════════
  // 全局：供应商管理（已迁移至 pages/supplier/ 专用页面）
  // 单位字典 / 换算关系（已迁移至 pages/catalog-units/ 专用页面）
  // ═══════════════════════════════════════════════════════════

  goUnits: function () {
    wx.navigateTo({ url: '/pages/catalog-units/catalog-units' });
  },

  goSupplier: function () {
    wx.navigateTo({ url: '/pages/supplier/supplier' });
  },

  scanBarcode: function () {
    var self = this;
    var haptic = require('../../utils/haptic');
    haptic.light();
    wx.scanCode({
      scanType: ['barCode', 'qrCode'],
      success: function (res) {
        var code = (res.result || '').trim();
        if (!code) {
          wx.showToast({ title: '未识别到有效条码', icon: 'none' });
          return;
        }
        // 查找是否已有匹配该条码的 SKU
        var matched = (self.data.skus || []).find(function (s) {
          return s.barcode === code || (s.name && s.name.indexOf(code) >= 0);
        });
        if (matched) {
          haptic.medium();
          wx.showToast({ title: '已匹配商品：' + matched.name, icon: 'success' });
          self.openDetail({ currentTarget: { dataset: { id: matched.sku_id } } });
        } else {
          // 未录入过，快速打开新建表单并预填条码
          haptic.medium();
          self.setData({
            showSkuForm: true,
            editSkuId: '',
            skuForm: {
              name: '预包装生鲜 ' + code.slice(-4),
              category_group: '包装食品',
              canonical_unit: '盒',
              shelf_life_value: '7',
              shelf_life_unit: '天',
              default_sale_price: '9.90',
              // 修复（MOD-30）：扫码预填的条码随表单落库，同一码下次再扫可识别
              barcode: /^[0-9A-Za-z_-]{1,32}$/.test(code) ? code : '',
            }
          });
          wx.showToast({ title: '条码 ' + code + ' 已识别，请补充商品名', icon: 'none' });
        }
      },
      fail: function () {
        // 用户取消或相机无权限
      }
    });
  },

  importStandardLibrary: function () {
    var self = this;
    var haptic = require('../../utils/haptic');
    haptic.medium();
    ui.confirm({
      title: '一键导入生鲜标准库',
      content: '将自动导入 6 大生鲜常用大类（叶菜类、茄果类、根茎菌菇、葱姜蒜调味、优质水果、禽蛋副食）共 12 种标准商品档案与保质期规范。确认导入吗？',
      confirmText: '立即导入',
      cancelText: '取消'
    }).then(function (ok) {
      if (!ok) return;
      wx.showLoading({ title: '正在建立标准库…' });
        var standardSkus = [
          { name: '上海青', category_group: '叶菜类', canonical_unit: '斤', shelf_life_hours: 48, default_sale_price: 2.5 },
          { name: '本地菠菜', category_group: '叶菜类', canonical_unit: '斤', shelf_life_hours: 36, default_sale_price: 3.5 },
          { name: '沙瓤番茄', category_group: '茄果类', canonical_unit: '斤', shelf_life_hours: 96, default_sale_price: 3.8 },
          { name: '螺丝椒', category_group: '茄果类', canonical_unit: '斤', shelf_life_hours: 72, default_sale_price: 4.5 },
          { name: '高山黄心土豆', category_group: '根茎类', canonical_unit: '斤', shelf_life_hours: 240, default_sale_price: 2.0 },
          { name: '水果胡萝卜', category_group: '根茎类', canonical_unit: '斤', shelf_life_hours: 168, default_sale_price: 2.8 },
          { name: '大蒜头', category_group: '葱姜蒜', canonical_unit: '斤', shelf_life_hours: 720, default_sale_price: 6.5 },
          { name: '老生姜', category_group: '葱姜蒜', canonical_unit: '斤', shelf_life_hours: 720, default_sale_price: 7.0 },
          { name: '红富士苹果', category_group: '时令水果', canonical_unit: '斤', shelf_life_hours: 360, default_sale_price: 5.5 },
          { name: '巨峰葡萄', category_group: '时令水果', canonical_unit: '斤', shelf_life_hours: 72, default_sale_price: 8.8 },
          { name: '鲜鸡蛋 (盒装)', category_group: '肉禽蛋品', canonical_unit: '盒', shelf_life_hours: 480, default_sale_price: 15.0 },
          { name: '嫩豆腐', category_group: '豆制品', canonical_unit: '块', shelf_life_hours: 24, default_sale_price: 2.0 }
        ];

        // 修复（MOD-64）：逐条结果计数，失败不再被静默吞掉后谎报「导入成功」——
        // 重复导入（同名 409）/ 无权限（cashier 无 change_price → 403）时如实提示
        var okCount = 0, failCount = 0, failReason = '';
        var chain = Promise.resolve();
        standardSkus.forEach(function (item) {
          chain = chain.then(function () {
            return app.request({ url: '/catalog/skus', method: 'POST', data: item })
              .then(function () { okCount += 1; })
              .catch(function (err) {
                failCount += 1;
                if (!failReason && err && err.body && err.body.detail) failReason = String(err.body.detail);
              });
          });
        });

        chain.then(function () {
          wx.hideLoading();
          self._loadSkus();
          if (failCount === 0) {
            wx.showToast({ title: '标准库已导入成功', icon: 'success' });
          } else if (okCount === 0) {
            wx.showToast({ title: '导入没成功：请检查文件后重试 ' + (failReason || ('全部 ' + failCount + ' 条均未成功')), icon: 'none', duration: 3000 });
          } else {
            wx.showToast({ title: '导入 ' + okCount + ' 条，' + failCount + ' 条失败' + (failReason ? '（' + failReason + '）' : ''), icon: 'none', duration: 3000 });
          }
        });
    });
  }
});
