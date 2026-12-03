/** 单位与换算 — 从 pages/catalog/catalog 下沉的二级编辑页（逻辑原样搬迁，未改行为）
 *  职责：①单位字典（增/列表） ②换算关系（增/删/列表，支持商品特例）
 */
var app = getApp();
var ui = require('../../utils/ui');
var haptic = require('../../utils/haptic');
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
      reduce: !!(app.globalData && app.globalData.reduceMotion),
    });
    this.loadAll();
  },

  loadAll: function () {
    return Promise.all([
      this._loadSkus(),
      this._loadUnits(),
      this._loadConversions(),
    ]);
  },

  onPullDownRefresh: function () {
    if (!PermissionGate.guard('inventory_adjust')) {
      wx.stopPullDownRefresh();
      return;
    }
    this.loadAll().then(
      function () { wx.stopPullDownRefresh(); },
      function () { wx.stopPullDownRefresh(); }
    );
  },

  /** 轻量拉取商品清单：换算表单选择器与 _skuName 装饰只用到 sku_id/name。
   * 修复（MOD-70）：skus 就绪后重装饰换算列表——此前与 _loadConversions 并发，
   * conversions 先返回时 skus 为空，find 不到会把原始 UUID 当名称显示。 */
  _loadSkus: function () {
    var self = this;
    return app.fetchAllSkus().then(function (data) {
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
    return app.request({ url: '/catalog/units' }).then(function (data) {
      self.setData({ units: data || [], unitsLoaded: true });
    }).catch(function () {
      self.setData({ unitsLoaded: true });
      wx.showToast({ title: '单位列表加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  openUnitForm: function () {
    this.setData({ showUnitForm: true, unitForm: { code: '', name: '', kind: 'weight' } });
  },
  closeUnitForm: function () { this.setData({ showUnitForm: false }); },
  onUnitField: function (e) {
    var f = e.currentTarget.dataset.field;
    var form = Object.assign({}, this.data.unitForm); form[f] = e.detail.value; this.setData({ unitForm: form });
  },
  pickUnitKind: function (e) {
    var form = Object.assign({}, this.data.unitForm, { kind: e.currentTarget.dataset.kind });
    this.setData({ unitForm: form });
  },
  saveUnit: function () {
    var self = this, f = this.data.unitForm;
    var code = String(f.code || '').trim();
    var name = String(f.name || '').trim();
    if (!code) { wx.showToast({ title: '代码不能为空', icon: 'none' }); return; }
    if (!name) { wx.showToast({ title: '名称不能为空', icon: 'none' }); return; }
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    app.request({ url: '/catalog/units', method: 'POST', data: { code: code, name: name, kind: f.kind || 'weight' } }).then(function () {
      self.setData({ showUnitForm: false, submitting: false });
      haptic.success();
        wx.showToast({ title: '已添加', icon: 'success' });
      self._loadUnits();
    }).catch(function (err) { self.setData({ submitting: false }); if (err && err.type === 'business_error') return; wx.showToast({ title: '单位添加失败，请检查网络后重试', icon: 'none' }); });
  },

  // ═══════════════════════════════════════════════════════════
  // 换算关系
  // ═══════════════════════════════════════════════════════════

  _loadConversions: function () {
    var self = this;
    return app.request({ url: '/catalog/unit-conversions' }).then(function (data) {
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
      wx.showToast({ title: '单位换算加载失败，请检查网络后下拉刷新重试', icon: 'none' });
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
    var form = Object.assign({}, this.data.convForm); form[f] = e.detail.value; this.setData({ convForm: form });
  },
  pickConvSku: function (e) {
    var form = Object.assign({}, this.data.convForm);
    form.sku_id = e.currentTarget.dataset.id;
    // 同时存储名称用于显示，避免在表单中显示UUID
    var sku = (this.data.skus || []).find(function (s) { return s.sku_id === form.sku_id; });
    form._skuName = sku ? sku.name : form.sku_id;
    this.setData({ convForm: form });
  },
  clearConvSku: function () {
    var form = Object.assign({}, this.data.convForm, { sku_id: '', _skuName: '' });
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
    if (!isFinite(factor) || factor <= 0 || factor > 1000000) { wx.showToast({ title: '换算系数须大于 0 且不超过 1000000', icon: 'none' }); return; }
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    var payload = { from_unit: fromUnit, to_unit: toUnit, factor: factor };
    if (f.sku_id) payload.sku_id = f.sku_id;
    app.request({ url: '/catalog/unit-conversions', method: 'POST', data: payload }).then(function () {
      self.setData({ showConvForm: false, submitting: false });
      haptic.success();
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
    // N5：与同页 addUnit/addConv 一致复用 submitting 锁，确认回调连点不会重复 DELETE
    if (this.data.submitting) return;
    ui.danger({
      title: '删除换算',
      content: '删除后相关商品将按斤直称、不再自动换算，确定删除吗？',
      consequence: '这些商品不再按筐/件折算，收银时容易记错量。',
      confirmText: '删除换算'
    }).then(function (ok) {
      if (!ok || self.data.submitting) return;
      self.setData({ submitting: true });
      app.request({ url: '/catalog/unit-conversions/' + id, method: 'DELETE' }).then(function () {
        self.setData({ submitting: false });
        haptic.medium();
        wx.showToast({ title: '已删除', icon: 'success' });
        self._loadConversions();
      }).catch(function (err) {
        self.setData({ submitting: false });
        // N5：区分网络错误/无权限，给明确下一步；后端原因请求层已弹，不重复
        var t = err && err.type;
        if (t === 'auth_expired' || t === 'staff_auth_expired' || t === 'need_login') return;
        var detail = err && err.body && (err.body.detail || err.body.message);
        if (t === 'business_error' || t === 'server_error' || t === 'not_found' || detail) return;
        wx.showToast({
          title: t === 'network_error' ? '网络异常，删除未生效，请检查网络后重试'
            : (err && err.statusCode === 403 ? '当前身份无此权限' : '删除失败，请重试'),
          icon: 'none'
        });
      });
    });
  }
});
