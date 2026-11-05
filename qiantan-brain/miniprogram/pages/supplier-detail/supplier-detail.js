/** 供应商详情 — 从 pages/supplier/supplier 下沉的二级页（逻辑原样搬迁，未改行为）
 *  职责：①基本信息 ②质量评分（重算） ③关联商品（关联/解除） ④往来账与对账单入口
 *        ⑤微信订货函 / 黑名单 / 停用等低频管理操作
 *  接口复用原页（只搬家不改调用）：
 *    GET  /catalog/suppliers/{id}           （原 _loadSupplierDetail，扩展为同时取基本信息）
 *    GET  /catalog/suppliers/{id}/products  （原 _loadSupplierProducts）
 *    POST /catalog/suppliers/{id}/products  （原 saveProd）
 *    DEL  /catalog/supplier-products/{id}   （原 removeProd）
 *    POST /catalog/suppliers/{id}/recalculate-score （原 recalculateScore）
 *    PUT  /catalog/suppliers/{id}           （原 confirmBlacklist）
 *    DEL  /catalog/suppliers/{id}           （原 deactivateSupplier）
 */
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
    skinClass: '', supplierId: '',
    loading: true, loadError: false,

    // 供应商详情（原 expandedDetail + 列表行字段并集，一次拉全）
    supplier: null,

    // 关联商品（原 expandedProducts）
    products: [],

    // 商品关联表单（原样搬迁）
    showProdForm: false, prodForm: { supplier_id: '', sku_id: '', last_price: '', min_order_qty: '' },
    prodSubmitting: false, blacklistSubmitting: false,
    allSkus: [], skuSearchKeyword: '', filteredSkus: [],

    // 评分中
    scoringId: '',

    // 黑名单确认（原样搬迁）
    showBlacklistConfirm: false, blacklistTarget: null,

    // 微信订货函（原样搬迁）
    showOrderSheetModal: false, currentOrderSheet: null,
  },

  onLoad: function (options) {
    var id = options && (options.supplier_id || options.id) || '';
    this.setData({ supplierId: id });
    this.applySkinClass(app.resolveSkin());
  },

  onShow: function () {
    // MOD-13②：查看门禁放宽——supplier_payment 语义是「付供应商款」，
    // 会把仅持 purchase_confirm 的采购员整体挡在门外；付款等写操作由后端权限兜底
    if (!PermissionGate.guard(['supplier_payment', 'purchase_confirm', 'change_price'])) return;
    this.applySkinClass(app.resolveSkin());
    if (!this.data.supplierId) {
      this.setData({ loading: false, loadError: true });
      return;
    }
    this.reload();
  },

  onUnload: function () {
    // 清掉 SKU 搜索防抖计时器，避免卸载后仍 setData
    if (this._skuSearchTimer) { clearTimeout(this._skuSearchTimer); this._skuSearchTimer = null; }
  },

  // ── 数据加载 ─────────────────────────────────────────

  retryDetail: function () {
    this.reload();
  },

  onPullDownRefresh: function () {
    this.reload().then(function () { wx.stopPullDownRefresh(); }, function () { wx.stopPullDownRefresh(); });
  },

  reload: function () {
    // 首次进入显示骨架屏；返回本页（如从对账单回来）时静默刷新，不闪骨架
    if (!this.data.supplier) this.setData({ loading: true, loadError: false });
    return Promise.all([
      this._loadDetail(),
      this._loadProducts(this.data.supplierId),
    ]);
  },

  /** 原 _loadSupplierDetail：除评分指标外一并取基本信息字段（后端本就全量返回） */
  _loadDetail: function () {
    var self = this;
    var supplierId = this.data.supplierId;
    return app.request({ url: '/catalog/suppliers/' + supplierId }).then(function (data) {
      var d = data || {};
      self.setData({
        loading: false, loadError: false,
        supplier: {
          supplier_id: d.supplier_id || supplierId,
          name: d.name || '',
          contact: d.contact || '',
          address: d.address || '',
          business_category: d.business_category || '',
          min_order_qty: d.min_order_qty,
          lead_time_hours: d.lead_time_hours,
          default_credit_days: d.default_credit_days,
          is_blacklisted: d.is_blacklisted,
          notes: d.notes || '',
          composite_score: d.composite_score,
          shortage_rate: d.shortage_rate,
          return_rate: d.return_rate,
          quality_issue_rate: d.quality_issue_rate,
          on_time_rate: d.on_time_rate,
          total_orders: d.total_orders || 0,
          current_balance: money(d.current_balance),
          _scoreColor: scoreColor(d.composite_score),
          _scoreLabel: scoreLabel(d.composite_score),
          _leadTimeDisplay: d.lead_time_hours ? (d.lead_time_hours >= 24 ? (d.lead_time_hours / 24).toFixed(1) + '天' : d.lead_time_hours + '小时') : '',
          _creditDisplay: d.default_credit_days ? d.default_credit_days + '天' : '现结',
        },
      });
    }).catch(function () {
      if (!self.data.supplier) self.setData({ loading: false, loadError: true });
    });
  },

  /** 原 _loadSupplierProducts */
  _loadProducts: function (supplierId) {
    var self = this;
    return app.request({ url: '/catalog/suppliers/' + supplierId + '/products' }).then(function (data) {
      self.setData({ products: data || [] });
    }).catch(function () {});
  },

  // ── 评分（原 recalculateScore，刷新改为重拉本页详情） ──

  recalculateScore: function (e) {
    var id = e.currentTarget.dataset.id;
    var self = this;
    this.setData({ scoringId: id });
    app.request({ url: '/catalog/suppliers/' + id + '/recalculate-score', method: 'POST', data: {} }).then(function (data) {
      self.setData({ scoringId: '' });
      var score = data && data.composite_score;
      wx.showToast({
        title: score != null ? '综合评分 ' + score.toFixed(1) : '暂无采购记录',
        icon: score != null ? 'success' : 'none'
      });
      self._loadDetail();
    }).catch(function (err) {
      self.setData({ scoringId: '' });
      wx.showToast({ title: (err.body && err.body.detail) || '评分失败', icon: 'none' });
    });
  },

  // ── 商品关联（原样搬迁，expandedId → supplierId） ──────

  openProdForm: function (e) {
    var supplierId = e && e.currentTarget.dataset.id ? e.currentTarget.dataset.id : this.data.supplierId;
    var self = this;
    this.setData({
      showProdForm: true,
      prodForm: { supplier_id: supplierId, sku_id: '', last_price: '', min_order_qty: '' },
      skuSearchKeyword: '', filteredSkus: [], allSkus: [],
    });
    // 初始加载全部 SKU（N8 分页生效后由 fetchAllSkus 按页拉全量），搜索走本地过滤
    this._fetchSkus('');
  },

  // SKU 检索，带 300ms 防抖。N8 适配：列表接口分页生效（旧 limit/keyword
  // 参数本就被后端忽略），按页拉全量 + 本地关键字过滤。
  // 修复（MOD-84）：全量清单只拉一次缓存（this._skuCache），键入仅本地过滤——
  // 原实现每次键入都全量重拉（最多 50 页×100 条），大目录弱网明显卡慢。
  _fetchSkus: function (keyword) {
    var self = this;
    var apply = function (skus) {
      var kw = (keyword || '').toLowerCase();
      var filtered = kw ? skus.filter(function (s) {
        return (s.name || '').toLowerCase().indexOf(kw) !== -1;
      }) : skus;
      self.setData({ filteredSkus: filtered });
    };
    if (this._skuCache) { apply(this._skuCache); return; }
    if (this._skuFetching) return; // 首拉在途：等回调统一 apply，防重复全量拉取
    this._skuFetching = true;
    app.fetchAllSkus().then(function (data) {
      var skus = (data || []).map(function (s) {
        return { sku_id: s.sku_id, name: s.name, _initial: (s.name || '商').slice(0, 1) };
      });
      self._skuCache = skus;
      self._skuFetching = false;
      self.setData({ allSkus: skus });
      apply(skus);
    }).catch(function () { self._skuFetching = false; });
  },

  closeProdForm: function () {
    this.setData({ showProdForm: false });
    // 缓存保留（_skuCache 不清），下次打开弹窗免再拉
  },

  onProdField: function (e) {
    var f = e.currentTarget.dataset.field;
    var form = this.data.prodForm;
    form[f] = e.detail.value;
    this.setData({ prodForm: form });
  },

  onSkuSearch: function (e) {
    var kw = (e.detail.value || '').trim();
    this.setData({ skuSearchKeyword: kw });
    // 服务端增量搜索，避免本地全量过滤造成的卡顿
    this._fetchSkus(kw);
  },

  pickSku: function (e) {
    var form = this.data.prodForm;
    form.sku_id = e.currentTarget.dataset.id;
    form._skuName = e.currentTarget.dataset.name;
    this.setData({ prodForm: form });
  },

  saveProd: function () {
    var self = this, f = this.data.prodForm;
    if (this.data.prodSubmitting) return;
    if (!f.supplier_id) { wx.showToast({ title: '供应商ID缺失', icon: 'none' }); return; }
    if (!f.sku_id) { wx.showToast({ title: '请选择商品', icon: 'none' }); return; }
    var lastPrice = f.last_price === '' ? null : Number(f.last_price);
    var minQty = f.min_order_qty === '' ? null : Number(f.min_order_qty);
    if ((lastPrice !== null && (!isFinite(lastPrice) || lastPrice < 0)) ||
        (minQty !== null && (!isFinite(minQty) || minQty <= 0))) {
      wx.showToast({ title: '价格不能为负，起订量必须大于0', icon: 'none' }); return;
    }
    var payload = {
      sku_id: f.sku_id,
      last_price: lastPrice,
      min_order_qty: minQty,
    };
    this.setData({ prodSubmitting: true });
    app.request({
      url: '/catalog/suppliers/' + f.supplier_id + '/products', method: 'POST', data: payload
    }).then(function () {
      self.setData({ showProdForm: false, prodSubmitting: false });
      wx.showToast({ title: '已关联', icon: 'success' });
      self._loadProducts(f.supplier_id);
    }).catch(function (err) {
      self.setData({ prodSubmitting: false });
      wx.showToast({ title: (err && err.body && (err.body.detail || err.body.message)) || '关联失败', icon: 'none' });
    });
  },

  removeProd: function (e) {
    var id = e.currentTarget.dataset.id;
    var supplierId = this.data.supplierId;
    var self = this;
    wx.showModal({
      title: '解除关联',
      content: '确认解除该商品与供应商的关联？',
      success: function (r) {
        if (!r.confirm) return;
        app.request({ url: '/catalog/supplier-products/' + id, method: 'DELETE' }).then(function () {
          self._loadProducts(supplierId);
        }).catch(function () {
          wx.showToast({ title: '解除失败', icon: 'none' });
        });
      }
    });
  },

  // ── 黑名单（原样搬迁，成功后刷新本页详情） ─────────────

  toggleBlacklist: function (e) {
    var id = e.currentTarget.dataset.id || this.data.supplierId;
    var s = this.data.supplier;
    if (!s) return;
    this.setData({
      showBlacklistConfirm: true,
      blacklistTarget: { id: id, name: s.name, is_blacklisted: s.is_blacklisted }
    });
  },

  confirmBlacklist: function () {
    var t = this.data.blacklistTarget;
    if (!t || this.data.blacklistSubmitting) return;
    var self = this;
    var newVal = !t.is_blacklisted;
    this.setData({ blacklistSubmitting: true });
    app.request({
      url: '/catalog/suppliers/' + t.id, method: 'PUT',
      data: { is_blacklisted: newVal }
    }).then(function () {
      self.setData({ showBlacklistConfirm: false, blacklistTarget: null, blacklistSubmitting: false });
      wx.showToast({ title: newVal ? '已加入黑名单' : '已移出黑名单', icon: 'success' });
      self._loadDetail();
    }).catch(function (err) {
      self.setData({ showBlacklistConfirm: false, blacklistTarget: null, blacklistSubmitting: false });
      wx.showToast({ title: (err && err.body && (err.body.detail || err.body.message)) || '操作失败', icon: 'none' });
    });
  },

  cancelBlacklist: function () {
    this.setData({ showBlacklistConfirm: false, blacklistTarget: null });
  },

  // ── 停用（原 deactivateSupplier，停用后返回上级列表） ──

  deactivateSupplier: function (e) {
    var id = e.currentTarget.dataset.id || this.data.supplierId;
    var name = e.currentTarget.dataset.name || (this.data.supplier && this.data.supplier.name);
    var self = this;
    wx.showModal({
      title: '停用供应商',
      content: '确认停用「' + name + '」？停用后不会出现在采购等选择列表中。',
      confirmText: '确认停用',
      confirmColor: '#d93a2b',
      success: function (r) {
        if (!r.confirm) return;
        app.request({ url: '/catalog/suppliers/' + id, method: 'DELETE' }).then(function () {
          wx.showToast({ title: '已停用', icon: 'success' });
          setTimeout(function () { wx.navigateBack(); }, 600);
        }).catch(function () {
          wx.showToast({ title: '停用失败', icon: 'none' });
        });
      }
    });
  },

  // ── 导航 ──────────────────────────────────────────────

  viewStatement: function (e) {
    var id = e.currentTarget.dataset.id || this.data.supplierId;
    wx.navigateTo({ url: '/pages/purchase/purchase?statement=' + id });
  },

  goPurchase: function () {
    wx.navigateTo({ url: '/pages/purchase/purchase' });
  },

  // ── 微信订货函（原样搬迁，品类改取本页详情） ───────────

  openOrderSheetModal: function (e) {
    var id = e.currentTarget.dataset.id || this.data.supplierId;
    var name = e.currentTarget.dataset.name || (this.data.supplier && this.data.supplier.name) || '核心供货商';
    var category = (this.data.supplier && this.data.supplier.business_category) || '精选优质生鲜';
    var content = [
      '【千摊智脑 · 蔬菜生鲜采购订货催发函】',
      '致供货商：' + name,
      '供货品类：' + category,
      '要求到货时限：明早 05:30 前准时送达摊位',
      '--------------------------------',
      '拟定采购意向批次：',
      '1. 当季主打品类（按今日批发定价配额）',
      '2. 叶菜类要求带根带水，脆嫩无黄叶',
      '3. 茄果类装箱毛重/皮重需现场按件核称',
      '--------------------------------',
      '请配送中心确认备货，祝合作共赢！'
    ].join('\n');

    this.setData({
      showOrderSheetModal: true,
      currentOrderSheet: {
        supplierId: id,
        supplierName: name,
        content: content
      }
    });
  },

  closeOrderSheetModal: function () {
    this.setData({ showOrderSheetModal: false, currentOrderSheet: null });
  },

  copyOrderSheet: function () {
    var sheet = this.data.currentOrderSheet;
    if (!sheet || !sheet.content) return;
    wx.setClipboardData({
      data: sheet.content,
      success: function () {
        wx.showToast({ title: '订货催发函已复制！', icon: 'success' });
      }
    });
  },
});
