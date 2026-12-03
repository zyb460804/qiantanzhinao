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
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');

function money(v) { return Math.round(Number(v || 0) * 100) / 100; }

function isAuthErr(err) {
  var t = err && err.type;
  return t === 'auth_expired' || t === 'staff_auth_expired' || t === 'need_login';
}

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
    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）
    require('../../utils/page-cleanup').cleanup(this);
    this._supplierBusy = false; // N5：请求在途时卸载，释放写操作锁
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
      if (self.data.supplierId !== supplierId) return;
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
    }).catch(function (err) {
      if (!self.data.supplier) {
        self.setData({ loading: false, loadError: true });
      } else if (!isAuthErr(err)) {
        wx.showToast({ title: (err && err.body && (err.body.detail || err.body.message)) || '供应商详情刷新失败，请重试', icon: 'none' });
      }
    });
  },

  /** 原 _loadSupplierProducts */
  _loadProducts: function (supplierId) {
    var self = this;
    return app.request({ url: '/catalog/suppliers/' + supplierId + '/products' }).then(function (data) {
      if (self.data.supplierId !== supplierId) return;
      self.setData({ products: data || [] });
    }).catch(function (err) {
      if (!isAuthErr(err)) {
        wx.showToast({ title: (err && err.body && (err.body.detail || err.body.message)) || '关联商品加载失败，请下拉刷新重试', icon: 'none' });
      }
    });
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
    var apply = function (skus, kwRaw) {
      var kw = String(kwRaw !== undefined ? kwRaw : self.data.skuSearchKeyword || '').trim().toLowerCase();
      var filtered = kw ? skus.filter(function (s) {
        return (s.name || '').toLowerCase().indexOf(kw) !== -1;
      }) : skus;
      var patch = { filteredSkus: filtered };
      if (!self.data.allSkus || self.data.allSkus.length !== skus.length) {
        patch.allSkus = skus;
      }
      self.setData(patch);
    };
    if (this._skuCache) {
      apply(this._skuCache, keyword !== undefined ? keyword : this.data.skuSearchKeyword);
      return;
    }
    if (this._skuFetching) return; // 首拉在途：等回调统一 apply，防重复全量拉取
    this._skuFetching = true;
    app.fetchAllSkus().then(function (data) {
      var skus = (data || []).map(function (s) {
        return { sku_id: s.sku_id, name: s.name, _initial: (s.name || '商').slice(0, 1) };
      });
      self._skuCache = skus;
      self._skuFetching = false;
      apply(skus, self.data.skuSearchKeyword);
    }).catch(function (err) {
      self._skuFetching = false;
      if (err && err.type === 'network_error' && !self._skuCache) {
        wx.showToast({ title: '商品列表加载失败，请重试', icon: 'none' });
      }
    });
  },

  closeProdForm: function () {
    this.setData({ showProdForm: false });
    // 缓存保留（_skuCache 不清），下次打开弹窗免再拉
  },

  onProdField: function (e) {
    var f = e.currentTarget.dataset.field;
    var form = Object.assign({}, this.data.prodForm);
    form[f] = e.detail.value;
    this.setData({ prodForm: form });
  },

  onSkuSearch: function (e) {
    var kw = (e.detail.value || '').trim();
    this.setData({ skuSearchKeyword: kw });
    // 服务端增量搜索，避免本地全量过滤造成的卡顿
    this._fetchSkus(kw);
  },

  onSkuSearchClear: function () {
    this.setData({ skuSearchKeyword: '' });
    this._fetchSkus('');
  },

  pickSku: function (e) {
    var form = Object.assign({}, this.data.prodForm, {
      sku_id: e.currentTarget.dataset.id,
      _skuName: e.currentTarget.dataset.name,
    });
    this.setData({ prodForm: form });
  },

  saveProd: function () {
    var self = this, f = this.data.prodForm;
    if (this.data.prodSubmitting) return;
    if (!f.supplier_id) { wx.showToast({ title: '供应商ID缺失', icon: 'none' }); return; }
    if (!f.sku_id) { wx.showToast({ title: '请选择商品', icon: 'none' }); return; }
    var lastPrice = f.last_price === '' ? null : Number(f.last_price);
    var minQty = f.min_order_qty === '' ? null : Number(f.min_order_qty);
    if ((lastPrice !== null && (!isFinite(lastPrice) || lastPrice < 0 || lastPrice > 1000000)) ||
        (minQty !== null && (!isFinite(minQty) || minQty <= 0 || minQty > 100000))) {
      wx.showToast({ title: '价格需在0~1000000之间，起订量需大于0且不超过100000', icon: 'none' }); return;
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
    // N5：解除关联是写操作，确认回调连点会重复 DELETE
    if (this._supplierBusy) return;
    ui.danger({
      title: '解除关联',
      content: '确认解除该商品与供应商的关联？',
      consequence: '解除后这家供应商的报价不再参与该商品的比价与采购建议。',
      confirmText: '解除关联'
    }).then(function (ok) {
      if (!ok || self._supplierBusy) return;
      self._supplierBusy = true;
      app.request({ url: '/catalog/supplier-products/' + id, method: 'DELETE' }).then(function () {
        self._supplierBusy = false;
        wx.showToast({ title: '已解除关联', icon: 'success' }); // N5：与同页其它写操作反馈一致
        self._loadProducts(supplierId);
      }).catch(function (err) {
        self._supplierBusy = false;
        // N5：区分网络错误/无权限，给明确下一步；后端原因请求层已弹，不重复
        var t = err && err.type;
        if (t === 'auth_expired' || t === 'staff_auth_expired' || t === 'need_login') return;
        var detail = err && err.body && (err.body.detail || err.body.message);
        if (t === 'business_error' || t === 'server_error' || t === 'not_found' || detail) return;
        wx.showToast({
          title: t === 'network_error' ? '网络异常，未解除关联，请检查网络后重试'
            : (err && err.statusCode === 403 ? '当前身份无此权限' : '解除失败，请下拉刷新后重试'),
          icon: 'none'
        });
      });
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
      wx.showToast({ title: (err && err.body && (err.body.detail || err.body.message)) || '黑名单操作未生效：请检查网络后重试，或下拉刷新供应商详情', icon: 'none' });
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
    // N5：停用是破坏性写操作，确认回调连点会重复 DELETE
    if (this._supplierBusy) return;
    ui.danger({
      title: '停用供应商',
      content: '确认停用「' + name + '」？停用后不会出现在采购等选择列表中。',
      consequence: '采购下单、付款时都选不到这家，已产生的往来账款仍保留。',
      confirmText: '确认停用'
    }).then(function (ok) {
      if (!ok || self._supplierBusy) return;
      self._supplierBusy = true;
      app.request({ url: '/catalog/suppliers/' + id, method: 'DELETE' }).then(function () {
          self._supplierBusy = false;
          wx.showToast({ title: '已停用', icon: 'success' });
          // A1-06：句柄挂实例 + 卸载清理 + 回退前栈顶 route 校验，避免用户提前离开被多退一级
          var pages = getCurrentPages();
          var selfRoute = pages.length ? pages[pages.length - 1].route : '';
          if (self._deactivateBackTimer) clearTimeout(self._deactivateBackTimer);
          self._deactivateBackTimer = setTimeout(function () {
            self._deactivateBackTimer = null;
            var cur = getCurrentPages();
            var top = cur.length ? cur[cur.length - 1] : null;
            if (!top || top.route !== selfRoute) return;
            wx.navigateBack();
          }, 600);
        }).catch(function (err) {
          self._supplierBusy = false;
          // N5：区分网络错误/无权限，给明确下一步；后端原因请求层已弹，不重复
          var t = err && err.type;
          if (t === 'auth_expired' || t === 'staff_auth_expired' || t === 'need_login') return;
          var detail = err && err.body && (err.body.detail || err.body.message);
          if (t === 'business_error' || t === 'server_error' || t === 'not_found' || detail) return;
          wx.showToast({
            title: t === 'network_error' ? '网络异常，未停用，请检查网络后重试'
              : (err && err.statusCode === 403 ? '当前身份无此权限' : '停用失败，请重试'),
            icon: 'none'
          });
        });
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
    var name = e.currentTarget.dataset.name || (this.data.supplier && this.data.supplier.name) || '供货商';
    var category = (this.data.supplier && this.data.supplier.business_category) || '';
    // N7 F-06：原模板写死「明早 05:30 到货」「1. 当季主打品类」等虚构内容，
    // 与 purchase.js copySupplierOrder 的真实采购清单口径不一致。这里只用本页
    // 已加载的关联商品生成订货意向，数量/价格/到货时间明确引导到采购页填写。
    var products = this.data.products || [];
    var stallName = (app.globalData && app.globalData.merchantName) || '本摊位';
    var lines = [
      '【' + stallName + ' · 订货意向】',
      '致供货商：' + name,
      '供货品类：' + (category || '—'),
      '--------------------------------',
      '本供应商已关联商品（' + products.length + ' 项）：'
    ];
    products.forEach(function (p, i) {
      var pname = p.product_name || p.name || p.sku_name || ('商品' + (i + 1));
      lines.push((i + 1) + '. ' + pname);
    });
    if (!products.length) lines.push('（暂无关联商品，请先在「关联商品」补充）');
    lines.push('--------------------------------');
    lines.push('数量、单价与到货时间请在「采购清单」按实际需求填写后生成正式订货单；本函仅为意向，不含虚构数量或到货时限。');

    this.setData({
      showOrderSheetModal: true,
      currentOrderSheet: {
        supplierId: id,
        supplierName: name,
        content: lines.join('\n')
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
