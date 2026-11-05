/** 单位与换算 — 从 pages/catalog/catalog 下沉的二级编辑页（逻辑原样搬迁，未改行为）
 *  职责：①单位字典（增/列表） ②换算关系（增/删/列表，支持商品特例）
 */
var app = getApp();
var PermissionGate = require('../../utils/permission-gate');

Page({
  stopMaskTap: function () {},

  data: {
    skin: '', submitting: false,

    // ── 单位字典 ──
    units: [], unitsLoaded: false,
    showUnitForm: false, unitForm: { code: '', name: '', kind: 'weight' },

    // ── 换算关系 ──
    conversions: [], convsLoaded: false,
    showConvForm: false, convForm: { from_unit: '', to_unit: '斤', factor: '', sku_id: '', _skuName: '' },

    // ── 商品清单（换算表单的「适用商品」选择器 + 换算列表的 SKU 名装饰） ──
    skus: [],
  },

  onShow: function () {
    if (!PermissionGate.guard('inventory_adjust')) return;
    this.setData({
      skin: 'skin-' + app.resolveSkin(),
      uiDark: app.globalData.theme === 'dark',
      elderMode: !!app.globalData.elderMode,
    });
    this._loadSkus();
    this._loadUnits();
    this._loadConversions();
  },

  /** 轻量拉取商品清单：换算表单选择器与 _skuName 装饰只用到 sku_id/name。
   * 修复（MOD-70）：skus 就绪后重装饰换算列表——此前与 _loadConversions 并发，
   * conversions 先返回时 skus 为空，find 不到会把原始 UUID 当名称显示。 */
  _loadSkus: function () {
    var self = this;
    app.fetchAllSkus().then(function (data) {
      var skus = data || [];
      self.setData({ skus: skus });
      // skus 后到：用真实名称重装饰已渲染的换算列表（仅替换仍显示 UUID 的行）
      var convs = self.data.conversions || [];
      var needFix = convs.some(function (c) { return c.sku_id && c._skuName === c.sku_id; });
      if (needFix) {
        self.setData({ conversions: convs.map(function (c) {
          if (!c.sku_id || c._skuName !== c.sku_id) return c;
          var sku = skus.find(function (x) { return x.sku_id === c.sku_id; });
          return sku ? Object.assign({}, c, { _skuName: sku.name }) : c;
        }) });
      }
    }).catch(function () { /* 选择器拉不到时仍可维护通用换算，不打断页面 */ });
  },

  // ═══════════════════════════════════════════════════════════
  // 单位字典
  // ═══════════════════════════════════════════════════════════

  _loadUnits: function () {
    var self = this;
    app.request({ url: '/catalog/units' }).then(function (data) {
      self.setData({ units: data || [], unitsLoaded: true });
    }).catch(function () {
      self.setData({ unitsLoaded: true });
      wx.showToast({ title: '单位列表加载失败', icon: 'none' });
    });
  },

  openUnitForm: function () {
    this.setData({ showUnitForm: true, unitForm: { code: '', name: '', kind: 'weight' } });
  },
  closeUnitForm: function () { this.setData({ showUnitForm: false }); },
  onUnitField: function (e) {
    var f = e.currentTarget.dataset.field;
    var form = this.data.unitForm; form[f] = e.detail.value; this.setData({ unitForm: form });
  },
  pickUnitKind: function (e) {
    var form = this.data.unitForm;
    form.kind = e.currentTarget.dataset.kind;
    this.setData({ unitForm: form });
  },
  saveUnit: function () {
    var self = this, f = this.data.unitForm;
    if (!f.code.trim()) { wx.showToast({ title: '代码不能为空', icon: 'none' }); return; }
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    app.request({ url: '/catalog/units', method: 'POST', data: f }).then(function () {
      self.setData({ showUnitForm: false, submitting: false });
      wx.showToast({ title: '已添加', icon: 'success' });
      self._loadUnits();
    }).catch(function (err) { self.setData({ submitting: false }); if (err && err.type === 'business_error') return; wx.showToast({ title: '单位添加失败', icon: 'none' }); });
  },

  // ═══════════════════════════════════════════════════════════
  // 换算关系
  // ═══════════════════════════════════════════════════════════

  _loadConversions: function () {
    var self = this;
    app.request({ url: '/catalog/unit-conversions' }).then(function (data) {
      // Decorate conversions with SKU names
      var convs = (data || []).map(function (c) {
        if (c.sku_id) {
          var sku = (self.data.skus || []).find(function (s) { return s.sku_id === c.sku_id; });
          c._skuName = sku ? sku.name : c.sku_id;
        }
        return c;
      });
      self.setData({ conversions: convs, convsLoaded: true });
    }).catch(function () {
      self.setData({ convsLoaded: true });
      wx.showToast({ title: '单位换算加载失败', icon: 'none' });
    });
  },

  openConvForm: function () {
    this.setData({
      showConvForm: true,
      convForm: { from_unit: '', to_unit: '斤', factor: '', sku_id: '', _skuName: '' }
    });
  },
  closeConvForm: function () { this.setData({ showConvForm: false }); },
  onConvField: function (e) {
    var f = e.currentTarget.dataset.field;
    var form = this.data.convForm; form[f] = e.detail.value; this.setData({ convForm: form });
  },
  pickConvSku: function (e) {
    var form = this.data.convForm;
    form.sku_id = e.currentTarget.dataset.id;
    // 同时存储名称用于显示，避免在表单中显示UUID
    var sku = (this.data.skus || []).find(function (s) { return s.sku_id === form.sku_id; });
    form._skuName = sku ? sku.name : form.sku_id;
    this.setData({ convForm: form });
  },
  clearConvSku: function () {
    var form = this.data.convForm;
    form.sku_id = '';
    form._skuName = '';
    this.setData({ convForm: form });
  },
  saveConv: function () {
    var self = this, f = this.data.convForm;
    // 后端会 strip 后判定相同/重复/冲突，前端先 trim 并预检，把错误信息留在用户视野内。
    var fromUnit = (f.from_unit || '').trim();
    var toUnit = (f.to_unit || '').trim();
    var factor = Number(f.factor);
    if (!fromUnit || !toUnit) { wx.showToast({ title: '请填写来源和目标单位', icon: 'none' }); return; }
    if (fromUnit === toUnit) { wx.showToast({ title: '来源单位与目标单位不能相同', icon: 'none' }); return; }
    if (!isFinite(factor) || factor <= 0) { wx.showToast({ title: '换算系数必须大于0', icon: 'none' }); return; }
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    var payload = { from_unit: fromUnit, to_unit: toUnit, factor: factor };
    if (f.sku_id) payload.sku_id = f.sku_id;
    app.request({ url: '/catalog/unit-conversions', method: 'POST', data: payload }).then(function () {
      self.setData({ showConvForm: false, submitting: false });
      wx.showToast({ title: '已添加', icon: 'success' });
      self._loadConversions();
    }).catch(function (err) {
      // 透传后端具体原因：409 冲突 / 400 相同单位 / 409 BFS 一致性冲突。
      self.setData({ submitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '换算添加失败', icon: 'none' });
    });
  },
  deleteConv: function (e) {
    var id = e.currentTarget.dataset.id, self = this;
    // 破坏性操作补二次确认：删掉换算后相关商品不再按筐/件自动折算，收银容易记错量
    wx.showModal({ title: '删除换算', content: '删除后相关商品将按斤直称、不再自动换算，确定删除吗？', success: function (r) {
      if (!r.confirm) return;
      app.request({ url: '/catalog/unit-conversions/' + id, method: 'DELETE' }).then(function () {
        wx.showToast({ title: '已删除', icon: 'success' });
        self._loadConversions();
      }).catch(function () { wx.showToast({ title: '删除失败', icon: 'none' }); });
    }});
  }
});
