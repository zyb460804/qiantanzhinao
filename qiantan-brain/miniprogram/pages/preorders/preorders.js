/** 预订留货 — 微信群「给我留两斤」结构化登记（2026-10-30 新增模块）
 *
 * 职责：预订登记（摊主代录群消息）+ 今日/明日待取看板 + 一键核销/取消。
 * 数据源：/ops/preorders 系列；核销后到收银台正常开单（本页不碰资金/库存）。
 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var fmt = require('../../utils/format');

var STATUS_LABEL = { pending: '待取货', fulfilled: '已取货', cancelled: '已取消', expired: '已过期' };
var STATUS_TONE = { pending: 'warn', fulfilled: 'good', cancelled: 'muted', expired: 'muted' };

Page({
  behaviors: [skinBehavior],

  data: {
    skin: '', loading: true, loadError: false,
    items: [], filteredItems: [],
    statusFilter: 'pending',
    today: '', tomorrow: '',
    heroStats: { todayPending: 0, tomorrowPending: 0, weekCount: 0, overdueCount: 0 },
    filters: [
      { k: 'pending', l: '待取货' },
      { k: 'fulfilled', l: '已取货' },
      { k: 'cancelled', l: '已取消' },
      { k: 'all', l: '全部' },
    ],
    units: ['斤', '个', '把', '盒', '块', '份', '瓶', '袋'],
    showForm: false, submitting: false,
    form: { customer_name: '', item_name: '', quantity: '', unit: '斤', pickup_date: '', note: '' },
    dateStart: '',
    // 关联库存商品（可选）：挂了 sku_id 的预订，客到时才能「去结算」带入 POS。
    // 用「输入即匹配」的候选 chip，而不是几百项的 picker。
    skuMatches: [], skuLoading: false, matchedSku: null,
    customerChips: [],   // 近期预订过的客户称呼，登记时一键复用
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function () {
    this.applySkinClass && this.applySkinClass(app.resolveSkin());
  },

  onShow: function () {
    this.applySkinClass && this.applySkinClass(app.resolveSkin());
    this.loadPreorders();
  },

  // 错误态文案引导「下拉重试」，必须有对应处理器才不会点了没反应
  onPullDownRefresh: function () {
    this.loadPreorders().then(function () { wx.stopPullDownRefresh(); });
  },

  stopMaskTap: function () {},

  loadPreorders: function () {
    var self = this;
    this.setData({ loadError: false, loading: true });
    // days=90：后端窗口上限（原 14 天把逾期最久的待取单静默隐藏，恰是最该催客来取的单子）
    return app.request({ url: '/ops/preorders?days=90' }).then(function (data) {
      var today = data.today || '';
      var tomorrow = data.tomorrow || '';
      var items = (data.items || []).map(function (p) {
        var r = self._decorate(p, today, tomorrow);
        return r;
      });
      var seen = {};
      var chips = [];
      items.forEach(function (x) {
        var n = (x.customer_name || '').trim();
        if (n && !seen[n]) { seen[n] = true; chips.push(n); }
      });
      self.setData({
        items: items, today: today, tomorrow: tomorrow,
        dateStart: today, loading: false,
        customerChips: chips.slice(0, 6),
      });
      self._recompute();
    }).catch(function () {
      self.setData({ loadError: true, loading: false, items: [] });
      self._recompute();
    });
  },

  /** 附加展示字段：状态文案/色调、取货日人话标签、逾期徽标、金额预估 */
  _decorate: function (p, today, tomorrow) {
    var out = {};
    for (var k in p) out[k] = p[k];
    out.statusLabel = STATUS_LABEL[p.status] || p.status;
    out.statusTone = STATUS_TONE[p.status] || 'muted';
    out.pickupLabel = p.pickup_date === today ? '今日' : (p.pickup_date === tomorrow ? '明日' : p.pickup_date);
    out.pickupTone = p.pickup_date === today ? 'hot' : 'normal';
    out.amountText = p.price ? '¥' + fmt.money(p.price * p.quantity) : '';
    // 逾期：过了取货日仍 pending。不自动改状态（摊主可能还要留货），
    // 打「逾期」徽标+置顶，由摊主决定核销还是取消。
    out.isOverdue = p.status === 'pending' && p.pickup_date < today;
    if (out.isOverdue) {
      out.pickupLabel = '逾期 ' + out.pickupLabel;
      out.pickupTone = 'overdue';
    }
    return out;
  },

  _recompute: function () {
    var f = this.data.statusFilter;
    var items = this.data.items;
    var shown = f === 'all' ? items : items.filter(function (x) { return x.status === f; });
    // 逾期待取置顶（组内保持原序，稳定拼接——与赊账页逾期置顶同款手法）
    var overdue = shown.filter(function (x) { return x.isOverdue; });
    var rest = shown.filter(function (x) { return !x.isOverdue; });
    shown = overdue.concat(rest);
    var todayPending = 0, tomorrowPending = 0, weekCount = 0, overdueCount = 0;
    items.forEach(function (x) {
      if (x.status === 'pending') {
        if (x.isOverdue) { overdueCount += 1; }
        else if (x.pickup_date === this.data.today) todayPending += 1;
        else if (x.pickup_date === this.data.tomorrow) tomorrowPending += 1;
      }
      if (x.status !== 'cancelled') weekCount += 1;
    }, this);
    this.setData({
      filteredItems: shown,
      heroStats: { todayPending: todayPending, tomorrowPending: tomorrowPending, weekCount: weekCount, overdueCount: overdueCount },
    });
  },

  switchFilter: function (e) {
    this.setData({ statusFilter: e.currentTarget.dataset.k });
    this._recompute();
  },

  // ── 登记表单 ──
  openForm: function () {
    this.setData({
      showForm: true,
      skuMatches: [], matchedSku: null,
      form: { customer_name: '', item_name: '', quantity: '', unit: '斤', pickup_date: this.data.tomorrow || '', note: '' },
    });
    if (!this._skuLoaded) this.loadSkuOptions();
  },
  closeForm: function () { if (!this.data.submitting) this.setData({ showForm: false }); },

  /** 拉一次可售库存做品名匹配；失败不阻塞手工登记 */
  loadSkuOptions: function () {
    var self = this;
    if (this.data.skuLoading) return;
    this.setData({ skuLoading: true });
    app.request({ url: '/inventory/current' }).then(function (data) {
      var list = (data || []).map(function (x) {
        var skuId = x.own_sku_id || x.sku_id || null;
        if (!skuId) return null;
        var name = x.own_sku_name || x.sku_name || '';
        var price = Number(x.own_sku_price != null ? x.own_sku_price : (x.sale_price != null ? x.sale_price : x.default_sale_price)) || 0;
        return { sku_id: skuId, name: name, price: price, priceText: fmt.money(price), unit: x.unit || '斤', stock: Number(x.current_qty) || 0 };
      }).filter(function (x) { return x && x.name; });
      self._skuList = list;
      self._skuLoaded = true;
      self.setData({ skuLoading: false });
      self._updateSkuMatches();
    }).catch(function () {
      self.setData({ skuLoading: false });
    });
  },

  /** 按当前输入的品名筛出最多 3 个库存候选 */
  _updateSkuMatches: function () {
    var name = (this.data.form.item_name || '').trim().toLowerCase();
    if (!name || !this._skuLoaded || this.data.matchedSku) {
      if (this.data.skuMatches.length) this.setData({ skuMatches: [] });
      return;
    }
    var matches = [];
    (this._skuList || []).forEach(function (x) {
      if (matches.length >= 3) return;
      if (String(x.name).toLowerCase().indexOf(name) >= 0) matches.push(x);
    });
    this.setData({ skuMatches: matches });
  },

  pickCustomer: function (e) {
    var name = e.currentTarget.dataset.name || '';
    if (name) this.setData({ 'form.customer_name': name });
  },

  pickSkuChip: function (e) {
    var id = e.currentTarget.dataset.id;
    var sku = null;
    (this._skuList || []).forEach(function (x) { if (x.sku_id === id) sku = x; });
    if (!sku) return;
    this.setData({
      matchedSku: sku,
      skuMatches: [],
      'form.item_name': sku.name,
      'form.unit': sku.unit,
    });
    wx.showToast({ title: '已关联，客到可直接结算', icon: 'none' });
  },

  clearSku: function () {
    this.setData({ matchedSku: null, skuMatches: [] }, this._updateSkuMatches.bind(this));
  },

  onFieldInput: function (e) {
    var field = e.currentTarget.dataset.field;
    var patch = {};
    patch['form.' + field] = e.detail.value;
    // 手动改品名 = 放弃已关联的库存商品，避免「名字对不上却带错货」
    if (field === 'item_name') {
      if (this.data.matchedSku) patch.matchedSku = null;
      this.setData(patch, this._updateSkuMatches.bind(this));
      return;
    }
    this.setData(patch);
  },
  // 单位（原 range 原生 picker，改走 ui.pickFrom）：仍写回 form.unit
  pickUnit: function () {
    var self = this;
    var units = this.data.units || [];
    ui.pickFrom({
      title: '选择单位',
      options: units.map(function (u) { return { label: u, value: u }; }),
      value: this.data.form.unit,
      searchable: false
    }).then(function (r) {
      if (!r) return;
      self.setData({ 'form.unit': r.value || '斤' });
    });
  },
  // 取货日期（原 mode="date" start="{{dateStart}}" 原生 picker）：
  // 原 start 限制「不早于今天」，换成弹层后保留同一约束（早于 dateStart 给 toast 拦回）
  pickPickupDate: function () {
    var self = this;
    ui.pickDate({
      value: this.data.form.pickup_date || this.data.dateStart || '',
      title: '哪天来取',
      quick: false
    }).then(function (v) {
      if (!v) return;
      if (self.data.dateStart && v < self.data.dateStart) {
        wx.showToast({ title: '取货日不能早于今天', icon: 'none' });
        return;
      }
      self.setData({ 'form.pickup_date': v });
    });
  },

  submitPreorder: function () {
    var self = this;
    var f = this.data.form;
    var name = (f.customer_name || '').trim();
    var item = (f.item_name || '').trim();
    var qtyStr = String(f.quantity == null ? '' : f.quantity).trim();
    var qty = Number(qtyStr);
    if (!name) { wx.showToast({ title: '写个客户称呼', icon: 'none' }); return; }
    if (!item) { wx.showToast({ title: '留什么货？', icon: 'none' }); return; }
    if (!qtyStr || !isFinite(qty) || !/^\d+(\.\d+)?$/.test(qtyStr) || !(qty > 0)) { wx.showToast({ title: '数量要大于0', icon: 'none' }); return; }
    // 修复（MOD-87）：无上限的极端输入（1e9）落 Numeric(12,2) 直接 DB 溢出 → 500；
    // 上限与采购/语音记账 10 万口径对齐
    if (qty > 100000) { wx.showToast({ title: '数量超出上限（≤10万）', icon: 'none' }); return; }
    if (f.pickup_date && this.data.dateStart && f.pickup_date < this.data.dateStart) {
      wx.showToast({ title: '取货日不能早于今天', icon: 'none' });
      return;
    }
    this.setData({ submitting: true });
    var payload = {
      customer_name: name, item_name: item, quantity: qty,
      unit: f.unit || '斤', pickup_date: f.pickup_date || undefined,
      note: (f.note || '').trim() || undefined,
    };
    var sku = this.data.matchedSku;
    if (sku && sku.sku_id) {
      payload.sku_id = sku.sku_id;
      if (Number(sku.price) > 0) payload.price = Number(sku.price);
    }
    app.request({
      url: '/ops/preorders', method: 'POST',
      data: payload,
    }).then(function () {
      wx.showToast({ title: '已登记，等客来取', icon: 'success' });
      try { var h = require('../../utils/haptic'); h.medium(); } catch (e) {}
      self.setData({ showForm: false, submitting: false });
      self.loadPreorders();
    }).catch(function (err) {
      self.setData({ submitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '登记失败', icon: 'none' });
    });
  },

  // ── 核销 / 取消 / 转收银 ──
  fulfillPreorder: function (e) {
    var self = this;
    var id = e.currentTarget.dataset.id;
    // 防双击重复核销：核销按钮无 loading/disabled 态（WXML 行内小按钮），
    // 后端仅 settle 路径有 409 兜底，纯核销重复提交会刷两条流水
    if (this._fulfillBusy) return;
    this._fulfillBusy = true;
    app.request({ url: '/ops/preorders/' + id + '/fulfill', method: 'POST' }).then(function () {
      self._fulfillBusy = false;
      wx.showToast({ title: '已核销，去收银台开单', icon: 'none' });
      self.loadPreorders();
    }).catch(function (err) {
      self._fulfillBusy = false;
      // BUG-037：409 表示跨端/跨页已核销，给准确引导并刷新列表，而非笼统「核销失败」
      if (err && err.statusCode === 409) {
        wx.showToast({ title: '该预订已核销，无需重复操作', icon: 'none' });
        self.loadPreorders();
        return;
      }
      wx.showToast({ title: (err.body && err.body.detail) || '核销失败', icon: 'none' });
    });
  },

  /** 二期闭环：核销 + 购物车带入，一步到收银台（仅限挂了 SKU 的预订）。
   * POS 页走 app.globalData.posPreset 一次性交接（与 purchaseDraft 同款手法），
   * pos.js 商品加载成功后消费。 */
  settlePreorder: function (e) {
    var self = this;
    var id = e.currentTarget.dataset.id;
    var item = null;
    this.data.items.forEach(function (x) { if (x.id === id) item = x; });
    if (!item || !item.sku_id) return;
    // 修复（MOD-26）：不再「先 fulfill 后开单」——fulfill 成功即置 fulfilled，
    // 用户在 POS 放弃开单/切走时预订单已显示已取货但实际一单未开（留货记录
    // 凭空闭环）。现只带参跳收银台，POS 开单成功后由 pos.js 调 fulfill 真核销，
    // 放弃开单则预订单保持待取。
    app.globalData.posPreset = {
      sku_id: item.sku_id,
      quantity: Number(item.quantity) || 1,
      price: item.price,          // 预定价可空 = 收银台按当日牌价
      item_name: item.item_name,
      unit: item.unit,
      customer_name: item.customer_name,
      preorder_id: id,
    };
    // pos 不在 tabBar，switchTab 对非 tab 页必然 fail（购物车带入永远到不了收银台）
    wx.navigateTo({ url: '/pages/pos/pos' });
  },

  cancelPreorder: function (e) {
    var self = this;
    var id = e.currentTarget.dataset.id;
    // 防重复提交：取消预订是写操作，连点/确认回调重入会重复 POST（与 fulfillPreorder 的 _fulfillBusy 同款实例锁）
    if (this._cancelBusy) return;
    ui.danger({
      title: '取消这笔预订？',
      content: '取消后客户来取时请当面说明。',
      consequence: '这笔预留会从待取看板移除，不再提醒你留货。',
      confirmText: '取消预订',
      cancelText: '再想想'
    }).then(function (ok) {
      if (!ok || self._cancelBusy) return;
      self._cancelBusy = true;
      app.request({ url: '/ops/preorders/' + id + '/cancel', method: 'POST' }).then(function () {
        self._cancelBusy = false;
        wx.showToast({ title: '已取消', icon: 'none' });
        self.loadPreorders();
      }).catch(function (err) {
        self._cancelBusy = false;
        wx.showToast({ title: (err.body && err.body.detail) || '取消失败', icon: 'none' });
      });
    });
  },
});
