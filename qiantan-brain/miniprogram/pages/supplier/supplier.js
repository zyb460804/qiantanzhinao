/** 供应商管理 — 列表·新增/编辑·比价
 *  详情类内容（基本信息/质量评分/关联商品/往来账·对账单/微信订货函/黑名单/停用）
 *  已下沉至二级页 pages/supplier-detail/supplier-detail（方法逐字搬迁） */
var app = getApp();
var ui = require('../../utils/ui');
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

// ── N9 G1 · 供应商证照台账（复用 GET/PUT /catalog/suppliers/{id} 的 certificates）──
// 字段口径与后端 schemas/certificates.py 一致：[{type, no, issued_at, expires_at, note}]
var CERT_TYPE_OPTIONS = [
  { value: 'business_license', label: '营业执照' },
  { value: 'production_license', label: '生产许可证' },
  { value: 'pesticide_report', label: '农残检测报告' },
  { value: 'animal_quarantine', label: '动物防疫/检疫证' },
  { value: 'health_cert', label: '健康证' },
  { value: 'other', label: '其它' },
];
var CERT_TYPE_VALUES = CERT_TYPE_OPTIONS.map(function (o) { return o.value; });
var CERT_TYPE_LABELS = CERT_TYPE_OPTIONS.reduce(function (m, o) { m[o.value] = o.label; return m; }, {});

/** 严格解析 YYYY-MM-DD（拒绝 2026-13-45 这类滚动日期），返回 UTC 毫秒或 null。 */
function parseDateStr(s) {
  if (!s) return null;
  var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(s).slice(0, 10));
  if (!m) return null;
  var y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
  if (mo < 1 || mo > 12 || d < 1 || d > 31) return null;
  var t = Date.UTC(y, mo - 1, d);
  var dt = new Date(t);
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== mo - 1 || dt.getUTCDate() !== d) return null;
  return t;
}

/** 30 / 7 / 0 天分档：≤30 天 banner-warn；≤7 天 / 已过期 banner-danger。 */
function certLevelOf(expiresAt) {
  var exp = parseDateStr(expiresAt);
  if (exp === null) return { level: 'none', banner: '', text: '未登记到期日' };
  var now = new Date();
  var today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  var daysLeft = Math.round((exp - today) / 86400000);
  if (daysLeft < 0) return { level: 'expired', banner: 'banner-danger', text: '已过期 ' + (-daysLeft) + ' 天' };
  if (daysLeft <= 7) return { level: 'danger', banner: 'banner-danger', text: daysLeft + ' 天内到期（≤7 天）' };
  if (daysLeft <= 30) return { level: 'warn', banner: 'banner-warn', text: daysLeft + ' 天内到期（≤30 天）' };
  return { level: 'ok', banner: '', text: '剩余 ' + daysLeft + ' 天' };
}

function decorateCert(c, index) {
  var lv = certLevelOf(c.expires_at);
  return {
    _key: 'cert-' + index,
    type: c.type, no: c.no || '', issued_at: c.issued_at || '',
    expires_at: c.expires_at || '', note: c.note || '',
    _typeLabel: CERT_TYPE_LABELS[c.type] || '其它',
    _level: lv.level, _banner: lv.banner, _levelText: lv.text,
  };
}

function redecorate(list) {
  return list.map(function (c, i) { return decorateCert(c, i); });
}

/** 读时兼容：数组 / JSON 字符串 / 历史自由文本一律降级为 []，跳过非法 type。 */
function normalizeCertList(raw) {
  var list = raw;
  if (typeof list === 'string') {
    try { list = JSON.parse(list); } catch (e) { return []; }
  }
  if (!Array.isArray(list)) return [];
  return redecorate(list.filter(function (c) {
    return c && typeof c === 'object' && CERT_TYPE_VALUES.indexOf(c.type) >= 0;
  }));
}

/** 提交前只保留后端 schema 的 5 个字段；空日期必须转 null（空串会被 Pydantic 拒）。 */
function cleanCertForSave(c) {
  return {
    type: c.type,
    no: String(c.no || '').trim(),
    issued_at: c.issued_at || null,
    expires_at: c.expires_at || null,
    note: String(c.note || '').trim() || null,
  };
}

function certSummaryOf(list) {
  var warn = 0, danger = 0, expired = 0;
  list.forEach(function (c) {
    if (c._level === 'expired') expired += 1;
    else if (c._level === 'danger') danger += 1;
    else if (c._level === 'warn') warn += 1;
  });
  return {
    total: warn + danger + expired, warn: warn, danger: danger, expired: expired,
    hasDanger: (danger + expired) > 0,
  };
}

Page({
  behaviors: [skinBehavior],

  stopMaskTap: function () {},

  data: {
    skinClass: '', loading: true, loadingMore: false, submitting: false, loadError: false, loadMoreError: false,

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

    // N9 G1：证照台账（证书卡 + 30/7/0 天分档横幅 + 增删改）
    showCertSheet: false, showCertForm: false,
    certSupplierId: '', certSupplierName: '',
    certList: [], certLoading: false, certError: '', certSaving: false, certDirty: false,
    certEditIndex: -1, certTypeIndex: 0,
    certForm: { type: 'business_license', no: '', issued_at: '', expires_at: '', note: '' },
    certFormError: '',
    certTypeLabels: CERT_TYPE_OPTIONS.map(function (o) { return o.label; }),
    certSummary: { total: 0, warn: 0, danger: 0, expired: 0, hasDanger: false },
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
      this.setData({ loading: true, suppliers: [], supplierOffset: 0, loadError: false, loadMoreError: false });
    } else {
      this.setData({ loadingMore: true, loadMoreError: false });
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
        loading: false, loadingMore: false, loadError: false, loadMoreError: false
      });
    }).catch(function () {
      if (append) {
        // N7 F-05：增量加载失败只收起 loadingMore + 行内「加载失败，点击重试」，
        // 保留已加载 suppliers / supplierOffset / supplierTotal（游标不归零，可续览）。
        self.setData({ loadingMore: false, loadMoreError: true });
        wx.showToast({ title: '加载更多失败，点底部提示可重试', icon: 'none' });
      } else {
        self.setData({ loading: false, loadingMore: false, loadError: true, suppliers: [], supplierTotal: 0, loadMoreError: false });
        wx.showToast({ title: '供应商列表加载失败，请检查网络后下拉刷新重试', icon: 'none' });
      }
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
    var form = Object.assign({}, this.data.form);
    form[f] = e.detail.value;
    var patch = { form: form };
    // 清除对应字段的错误
    if (this.data.formErrors && this.data.formErrors[f]) {
      var errors = Object.assign({}, this.data.formErrors);
      delete errors[f];
      patch.formErrors = errors;
    }
    this.setData(patch);
  },

  saveSupplier: function () {
    var self = this, f = this.data.form;
    if (this.data.submitting) return;
    var errors = {};

    if (!f.name || !f.name.trim()) {
      errors.name = '供应商名称不能为空';
    }

    var leadTime = f.lead_time_hours === '' ? null : Number(f.lead_time_hours);
    if (leadTime !== null && (!isFinite(leadTime) || leadTime < 0 || leadTime > 8760)) {
      errors.lead_time_hours = '供货周期须在 0~8760 小时内';
    }

    var creditDays = f.default_credit_days === '' ? null : Number(f.default_credit_days);
    if (creditDays !== null && (!isFinite(creditDays) || creditDays < 0 || Math.floor(creditDays) !== creditDays || creditDays > 3650)) {
      errors.default_credit_days = '账期须为 0~3650 整数天';
    }

    var minQty = f.min_order_qty === '' ? null : Number(f.min_order_qty);
    if (minQty !== null && (!isFinite(minQty) || minQty < 0 || minQty > 100000)) {
      errors.min_order_qty = '起订量须在 0~100000 内';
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
      wx.showToast({ title: '商品列表加载失败，请检查网络后下拉刷新重试', icon: 'none' });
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

  // ── N9 G1 · 证照台账 ────────────────────────────────────────

  openCertSheet: function (e) {
    var id = e.currentTarget.dataset.id;
    if (!id) return;
    this.setData({
      showCertSheet: true, showCertForm: false,
      certSupplierId: id, certSupplierName: e.currentTarget.dataset.name || '',
      certList: [], certLoading: true, certError: '', certSaving: false, certDirty: false,
      certSummary: { total: 0, warn: 0, danger: 0, expired: 0, hasDanger: false },
    });
    this.loadCertificates();
  },

  closeCertSheet: function () {
    this.setData({ showCertSheet: false, showCertForm: false });
  },

  loadCertificates: function () {
    var self = this;
    var id = this.data.certSupplierId;
    if (!id) return;
    this.setData({ certLoading: true, certError: '' });
    // 复用已有供应商详情端点读 certificates（后端已把 Text 解析为数组）
    app.request({ url: '/catalog/suppliers/' + id }).then(function (d) {
      if (self.data.certSupplierId !== id || !self.data.showCertSheet) return;
      var list = normalizeCertList(d && d.certificates);
      self.setData({
        certList: list, certSummary: certSummaryOf(list),
        certLoading: false, certDirty: false, certError: '',
      });
    }).catch(function (err) {
      if (self.data.certSupplierId !== id || !self.data.showCertSheet) return;
      var detail = err && err.body && (err.body.detail || err.body.message);
      self.setData({
        certLoading: false,
        certError: detail ? String(detail) : '网络异常，请检查网络后重试',
      });
    });
  },

  retryCertificates: function () { this.loadCertificates(); },

  openAddCert: function () {
    this.setData({
      showCertForm: true, certEditIndex: -1, certTypeIndex: 0, certFormError: '',
      certForm: { type: 'business_license', no: '', issued_at: '', expires_at: '', note: '' },
    });
  },

  openEditCert: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var c = this.data.certList[idx];
    if (!c) return;
    var ti = CERT_TYPE_VALUES.indexOf(c.type);
    this.setData({
      showCertForm: true, certEditIndex: idx, certTypeIndex: ti >= 0 ? ti : 0, certFormError: '',
      certForm: {
        type: c.type, no: c.no || '', issued_at: c.issued_at || '',
        expires_at: c.expires_at || '', note: c.note || '',
      },
    });
  },

  closeCertForm: function () { this.setData({ showCertForm: false, certFormError: '' }); },

  onCertFormField: function (e) {
    var f = e.currentTarget.dataset.field;
    var form = Object.assign({}, this.data.certForm);
    form[f] = e.detail.value;
    this.setData({ certForm: form, certFormError: '' });
  },

  // 证照类型（原 range 原生 picker，改走 ui.pickFrom；仍以 certTypeIndex 为权威下标）
  pickCertType: function () {
    var self = this;
    ui.pickFrom({
      title: '选择证照类型',
      options: CERT_TYPE_OPTIONS.map(function (o) { return { label: o.label, value: o.value }; }),
      value: CERT_TYPE_VALUES[this.data.certTypeIndex] || 'other',
      searchable: false
    }).then(function (r) {
      if (!r) return;
      var idx = CERT_TYPE_VALUES.indexOf(r.value);
      if (idx < 0) idx = 0;
      var form = Object.assign({}, self.data.certForm, { type: CERT_TYPE_VALUES[idx] || 'other' });
      self.setData({ certTypeIndex: idx, certForm: form, certFormError: '' });
    });
  },

  pickCertIssued: function () {
    var self = this;
    ui.pickDate({
      value: this.data.certForm.issued_at || '2026-01-01',
      title: '选择签发日',
      quick: false
    }).then(function (v) {
      if (!v) return;
      var form = Object.assign({}, self.data.certForm, { issued_at: v });
      self.setData({ certForm: form, certFormError: '' });
    });
  },

  pickCertExpires: function () {
    var self = this;
    ui.pickDate({
      value: this.data.certForm.expires_at || '2026-01-01',
      title: '选择到期日',
      quick: false
    }).then(function (v) {
      if (!v) return;
      var form = Object.assign({}, self.data.certForm, { expires_at: v });
      self.setData({ certForm: form, certFormError: '' });
    });
  },

  saveCertForm: function () {
    var f = this.data.certForm;
    if (!f.no || !String(f.no).trim()) { this.setData({ certFormError: '请填写证照号' }); return; }
    if (f.issued_at && parseDateStr(f.issued_at) === null) { this.setData({ certFormError: '签发日格式不正确（YYYY-MM-DD）' }); return; }
    if (f.expires_at && parseDateStr(f.expires_at) === null) { this.setData({ certFormError: '到期日格式不正确（YYYY-MM-DD）' }); return; }
    if (f.issued_at && f.expires_at && f.expires_at < f.issued_at) {
      this.setData({ certFormError: '到期日不能早于签发日' });
      return;
    }
    var raw = {
      type: CERT_TYPE_VALUES[this.data.certTypeIndex] || 'other',
      no: String(f.no).trim(),
      issued_at: f.issued_at || '', expires_at: f.expires_at || '',
      note: String(f.note || '').trim(),
    };
    var list = this.data.certList.slice();
    if (this.data.certEditIndex >= 0) list.splice(this.data.certEditIndex, 1, raw);
    else list.push(raw);
    var decorated = redecorate(list);
    this.setData({
      certList: decorated, certSummary: certSummaryOf(decorated),
      certDirty: true, showCertForm: false, certFormError: '',
    });
  },

  removeCert: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var self = this;
    var cert = (this.data.certList || [])[idx];
    ui.danger({
      title: '删除证照',
      content: '确定删除' + (cert && cert._typeLabel ? '「' + cert._typeLabel + '」这张证照' : '这张证照') + '？点「保存证照台账」后生效。',
      consequence: '到期提醒会随这张证照一起消失，合规台账上就查不到它了。',
      confirmText: '删除'
    }).then(function (ok) {
      if (!ok) return;
      var list = self.data.certList.slice();
      list.splice(idx, 1);
      var decorated = redecorate(list);
      self.setData({ certList: decorated, certSummary: certSummaryOf(decorated), certDirty: true });
    });
  },

  saveCertificates: function () {
    var self = this;
    var id = this.data.certSupplierId;
    if (!id || this.data.certSaving) return;
    var payload = this.data.certList.map(cleanCertForSave);
    this.setData({ certSaving: true, certError: '' });
    // 复用已有 PUT：只提交 certificates 数组；空日期转 null，绝不提交任何金额字段
    app.request({ url: '/catalog/suppliers/' + id, method: 'PUT', data: { certificates: payload } })
      .then(function () {
        self.setData({ certSaving: false, certDirty: false });
        wx.showToast({ title: '证照台账已保存', icon: 'success' });
      })
      .catch(function (err) {
        var detail = err && err.body && (err.body.detail || err.body.message);
        self.setData({
          certSaving: false,
          certError: '保存失败：' + (detail ? String(detail) : '网络异常，请检查网络') + '。本地修改仍保留，请重试保存。',
        });
        wx.showToast({ title: '证照保存失败，见页内提示', icon: 'none' });
      });
  },

  // ── 导航 ──────────────────────────────────────────────

  goHome: function () {
    wx.switchTab({ url: '/pages/index/index' });
  },

  onUnload: function () {
    require('../../utils/page-cleanup').cleanup(this);
  },
});
