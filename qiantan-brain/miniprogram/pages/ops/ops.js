/** 经营管理 — 报损/临期清货/客户赊账/数据导出 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');
var TimeFormat = require('../../utils/time-format'); // event_time 为 naive-UTC ISO 串（QA2-15 同类）

var FALLBACK_WASTE_REASONS = ['腐烂', '碰伤', '脱水', '过熟', '顾客挑拣损坏', '试吃', '赠送', '称重误差', '盘点差异', '供应商质量问题', '冷柜故障', '临期未售完', '其他'];

Page({
  behaviors: [skinBehavior],

  data: {
    skin: '', tab: 'waste', loading: false, submitting: false,
    loadError: false, wasteError: false, clearanceError: false,
    // 报损（升级：时间选择器、过滤无用微额、倒序时间轴线索）
    wasteReasons: [], wasteForm: { product_id: '', product_name: '', quantity: '', reason: '腐烂', notes: '' },
    products: [], showWasteForm: false, wasteRecords: [], wasteSubmitting: false,
    wasteFilterPeriod: 'all', wasteFilterReason: 'all',
    hideMinorWaste: false, onlyMajorWaste: false,
    wasteNoiseCount: 0, totalWasteQty: '0.0', rawWasteCount: 0,
    // 临期
    clearanceItems: [], clearanceHours: 24,
    fefoTempText: '--', fefoEligibleCount: 0, fefoHighRiskCount: 0,
    showPromoModal: false, currentPromoItem: null,
    // 社区群接龙自提
    // 客户
    customers: [],
    customerCountLoaded: false, // 修复（MOD-98）：hero 赊账客户计数真实取数
    showBackToTop: false,
        // FEFO 运筹折价
    fefoExecuting: false, showFefoResultModal: false, fefoResult: null,
    // 导出
    exportStart: '', exportEnd: '', exporting: false,
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function (options) {
    // 赊账客户深链重定向到独立页（拆分重构 2026-10-24）
    if (options && options.tab === 'customers') {
      this._redirecting = true;
      wx.redirectTo({ url: '/pages/credit/credit' });
      return;
    }
    // 允许外部页面带 ?tab=clearance 直接跳到指定模块
    var valid = { waste: 1, clearance: 1, customers: 1, export: 1 };
    if (options && options.tab && valid[options.tab]) {
      this.setData({ tab: options.tab });
      // 显式带 ?tab=waste 深链进来（如首页「报损」大按钮）说明用户此刻就要记一笔，
      // 商品列表加载完成后自动弹出表单，省掉再点一次「+ 记录」。默认进入不弹。
      if (options.tab === 'waste') this._autoOpenWaste = true;
    }
  },

  onShow: function () {
    if (this._redirecting) return;
    if (!PermissionGate.guard(['record_waste', 'export_data', 'daily_settle', 'change_price'])) return;
    this.applySkinPrefixed(app.resolveSkin());
    // onShow 在页面间来回切换时会被频繁触发；若距上次加载不足 30s，跳过重复请求，
    // 避免弱网下切 tab 反复拉数据。下拉刷新/主动操作不受此限制。
    var now = Date.now();
    if (!this._lastFullLoadAt || now - this._lastFullLoadAt > 30000) {
      this._lastFullLoadAt = now;
      this.loadAll();
    }
  },

  goCredit: function () {
    wx.navigateTo({ url: '/pages/credit/credit' });
  },

  switchTab: function (e) {
    var t = e.currentTarget.dataset.tab;
    this.setData({ tab: t });
    // 切 tab 时只在距上次加载该模块超过 30s 才重新拉，避免每次切换都全量并发。
    var now = Date.now();
    this._tabLoadAt = this._tabLoadAt || {};
    if (now - (this._tabLoadAt[t] || 0) > 30000) {
      this._tabLoadAt[t] = now;
      if (t === 'waste') { this.setData({ loadError: false, wasteError: false }); this.loadWasteReasons(); this.loadWasteRecords(); this.loadProducts(); }
      else if (t === 'clearance') { this.setData({ loadError: false, clearanceError: false }); this.loadClearance(); this.loadEnvFactor(); }
      else if (t === 'customers') { /* 赊账已拆独立页（2026-10-24），tab 仅作引导入口 */ }
    }
  },

  loadAll: function () {
    // 返回 Promise，供 onPullDownRefresh 等待全部模块加载完成后再收起刷新动画
    var self = this;
    var now = Date.now();
    this._tabLoadAt = this._tabLoadAt || {};
    this._tabLoadAt.waste = now;
    this._tabLoadAt.clearance = now;
    this.setData({ loading: true, loadError: false, wasteError: false, clearanceError: false });
    return Promise.all([
      this.loadWasteReasons(),
      this.loadWasteRecords(),
      this.loadProducts(),
      this.loadClearance(),
      this.loadEnvFactor(),
      this.loadCustomerCount(), // MOD-98：hero 赊账客户计数真实取数
    ]).finally(function () {
      self.setData({ loading: false });
    });
  },

  loadEnvFactor: function () {
    var self = this;
    var city = typeof app.getCity === 'function' ? app.getCity() : '';
    return app.request({ url: '/env/today', data: { city: city }, silentError: true })
      .then(function (d) {
        if (d && d.temp_high != null && isFinite(Number(d.temp_high))) {
          var temp = Number(d.temp_high);
          var q10 = Math.pow(2, (temp - 20) / 10);
          self.setData({ fefoTempText: Math.round(temp) + '°C / ' + q10.toFixed(2) + 'x' });
        } else {
          self.setData({ fefoTempText: '--' });
        }
      })
      .catch(function () {
        self.setData({ fefoTempText: '--' });
      });
  },

  /** 修复（MOD-98）：经营管理页 hero「赊账客户」自 2026-10-24 赊账拆分后恒 0——
   * customers 数据不再加载。计数改从真实 /ops/customers 拉取；无 credit_sale
   * 权限的员工 403 静默显示 —（silentError 防误弹）。 */
  loadCustomerCount: function () {
    var self = this;
    return app.request({ url: '/ops/customers', silentError: true })
      .then(function (data) {
        var list = Array.isArray(data) ? data : [];
        var withDebt = list.filter(function (c) { return Number(c.balance || 0) > 0; });
        self.setData({ customers: withDebt, customerCountLoaded: true });
      })
      .catch(function () { self.setData({ customerCountLoaded: true }); });
  },

  onPullDownRefresh: function () {
    // 下拉刷新强制清空时间戳并重新加载全部模块；等待全部完成后再收起动画。
    this._lastFullLoadAt = 0;
    this._tabLoadAt = {};
    this.loadAll().then(function () { wx.stopPullDownRefresh(); })
      .catch(function () { wx.stopPullDownRefresh(); });
  },

  // ── 报损 ──
  loadWasteReasons: function () {
    var self = this;
    return app.request({ url: '/ops/waste-reasons' }).then(function (data) {
      self.setData({ wasteReasons: data || [] });
    }).catch(function () {
      // fallback 必须与后端 WASTE_REASONS 字典保持一致，否则用户选了
      // 不在白名单的原因（如"过期"/"破损"），后端会以 400 拒绝。
      self.setData({ wasteReasons: ['腐烂', '碰伤', '脱水', '过熟', '顾客挑拣损坏', '试吃', '赠送', '称重误差', '盘点差异', '供应商质量问题', '冷柜故障', '临期未售完', '其他'] });
    });
  },
  loadProducts: function () {
    var self = this;
    this.setData({ wasteError: false, loadError: false });
    return app.request({ url: '/inventory/current' }).then(function (data) {
      var products = (data || []).map(function (x) {
        var qty = Number(x.current_qty != null ? x.current_qty : x.total_qty) || 0;
        var normalized = {};
        Object.keys(x).forEach(function (key) { normalized[key] = x[key]; });
        normalized.current_qty = qty;
        return normalized;
      }).filter(function (x) { return x.current_qty > 0; });
      self.setData({ products: products });
      // 深链 ?tab=waste 首次进入：商品就绪即弹表单（表单内选商品依赖该列表）
      if (self._autoOpenWaste) {
        self._autoOpenWaste = false;
        self.openWasteForm();
      }
    }).catch(function () {
      self._autoOpenWaste = false; // 加载失败不自动弹，避免空表单；用户可手动「+ 记录」重试
      self.setData({ products: [], wasteError: true, loadError: true });
      wx.showToast({ title: '库存数据加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },
  _formatRelativeClue: function (ts) {
    // 修复（MOD-10）：后端 /ops/waste 返回 event_time（naive-UTC ISO 串），
    // 原实现读不存在的 created_at/date 字段 → 解析恒失败 → 恒显「今日 · 巡检」。
    // 统一走 time-format 按 UTC 解析真实时刻（斜杠+T 混合格式为 Invalid Date）。
    if (!ts) return '—';
    var epoch = TimeFormat.toTimestamp(ts);
    if (isNaN(epoch)) return '—';
    var d = new Date(epoch);
    var now = Date.now();
    var diffMs = now - d.getTime();
    if (diffMs < 0) diffMs = 0;
    var mins = Math.floor(diffMs / 60000);
    if (mins < 3) return '刚刚';
    if (mins < 60) return mins + '分钟前';
    var today = new Date();
    var isToday = d.toDateString() === today.toDateString();
    var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
    var timeStr = pad(d.getHours()) + ':' + pad(d.getMinutes());
    if (isToday) return timeStr;
    var yday = new Date(today.getTime() - 86400000);
    if (d.toDateString() === yday.toDateString()) return '昨日 ' + timeStr;
    return pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + timeStr;
  },

  // 后端把报损原因以 "{reason}: {notes}" 前缀写入 InventoryRecord.notes
  // （operations.py record_waste:259），/ops/waste 响应无独立 reason 字段
  // ——从 notes 前缀还原，与 WASTE_REASONS 字典词表匹配
  _reasonFromNotes: function (notes) {
    var s = String(notes || '');
    var idx = s.indexOf(':');
    return (idx > 0 ? s.slice(0, idx) : s).trim();
  },

  loadWasteRecords: function () {
    var self = this;
    this.setData({ wasteError: false, loadError: false });
    return app.request({ url: '/ops/waste?limit=30' }).then(function (data) {
      var raw = data || [];
      // 修复（MOD-10）：后端仅返回 record_id/product_*/quantity/unit/unit_cost/
      // total_amount/notes/event_time——原因从 notes 前缀还原，时间统一用 event_time
      raw.forEach(function (r) {
        r.reason = r.reason ? String(r.reason).trim() : self._reasonFromNotes(r.notes);
        r._epoch = TimeFormat.toTimestamp(r.event_time);
        if (isNaN(r._epoch)) r._epoch = 0;
      });

      // 倒序排列：最新的报损记录排在最前面
      raw.sort(function (a, b) {
        var diff = b._epoch - a._epoch;
        if (diff !== 0) return diff;
        return (Number(b.record_id || b.id) || 0) - (Number(a.record_id || a.id) || 0);
      });

      var todayStr = TimeFormat.cstDate(Date.now());
      var ydayStr = TimeFormat.cstDate(Date.now() - 86400000);
      var period = self.data.wasteFilterPeriod;
      var reasonFilter = self.data.wasteFilterReason;
      var hideMinor = self.data.hideMinorWaste;
      var onlyMajor = self.data.onlyMajorWaste;

      var filtered = raw.filter(function (r) {
        var qty = Math.abs(Number(r.quantity) || 0);
        // 过滤轻微损耗 (<0.5)
        if (hideMinor && qty < 0.5) return false;
        // 仅看超标/重大损耗 (>=3)
        if (onlyMajor && qty < 3.0) return false;
        // 报损原因过滤
        if (reasonFilter !== 'all' && r.reason !== reasonFilter) return false;
        // 时间预设过滤（基于 event_time 真实时刻，按东八区日历边界对齐）
        if (period !== 'all' && r._epoch) {
          var itemDateStr = TimeFormat.cstDate(r._epoch);
          if (period === 'today' && itemDateStr !== todayStr) return false;
          if (period === 'yesterday' && itemDateStr !== ydayStr) return false;
          if (period === 'week' && (Date.now() - r._epoch > 7 * 86400000)) return false;
        }
        return true;
      });

      var knownReasons = (self.data.wasteReasons && self.data.wasteReasons.length) ? self.data.wasteReasons : FALLBACK_WASTE_REASONS;
      var totalQty = 0;
      var records = filtered.map(function (r) {
        var qty = Math.abs(Number(r.quantity) || 0);
        totalQty += qty;
        var copy = {};
        Object.keys(r).forEach(function (k) { if (k !== '_epoch') copy[k] = r[k]; });
        copy.quantity_display = qty.toFixed(1).replace(/\.0$/, '');
        copy.timeClue = self._formatRelativeClue(r.event_time);
        // 原因已提为独立标签，备注展示去掉「原因: 」前缀避免重复；无冒号时保留普通备注，仅过滤已知原因词
        var noteStr = String(r.notes || '');
        var sep = noteStr.indexOf(':');
        if (sep > 0) {
          copy.notes = noteStr.slice(sep + 1).trim();
        } else if (sep === 0) {
          copy.notes = noteStr.slice(1).trim();
        } else {
          var trimmedNote = noteStr.trim();
          copy.notes = knownReasons.indexOf(trimmedNote) !== -1 ? '' : trimmedNote;
        }

        var reasonTone = 'muted';
        if (r.reason === '腐烂') reasonTone = 'danger';
        else if (r.reason === '碰伤' || r.reason === '顾客挑拣损坏') reasonTone = 'warn';
        else if (r.reason === '脱水' || r.reason === '过熟') reasonTone = 'corn';
        copy.reasonTone = reasonTone;
        return copy;
      });

      self.setData({
        wasteRecords: records,
        rawWasteCount: raw.length,
        wasteNoiseCount: raw.length - filtered.length,
        totalWasteQty: totalQty.toFixed(1).replace(/\.0$/, ''),
      });
    }).catch(function () {
      self.setData({ wasteRecords: [], wasteError: true, loadError: true });
      wx.showToast({ title: '报损记录加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  changeWastePeriod: function (e) {
    this.setData({ wasteFilterPeriod: e.currentTarget.dataset.period });
    this.loadWasteRecords();
  },
  changeWasteReason: function (e) {
    this.setData({ wasteFilterReason: e.currentTarget.dataset.reason });
    this.loadWasteRecords();
  },
  toggleHideMinorWaste: function () {
    this.setData({ hideMinorWaste: !this.data.hideMinorWaste });
    this.loadWasteRecords();
  },
  toggleOnlyMajorWaste: function () {
    this.setData({ onlyMajorWaste: !this.data.onlyMajorWaste });
    this.loadWasteRecords();
  },
  resetWasteFilters: function () {
    this.setData({
      wasteFilterPeriod: 'all',
      wasteFilterReason: 'all',
      hideMinorWaste: false,
      onlyMajorWaste: false,
    });
    this.loadWasteRecords();
  },

  openWasteForm: function () {
    // 客户端幂等键在打开表单时生成一次，本次表单内失败重试复用同一键——
    // 后端 /ops/waste 对 body.idempotency_key 做预检重放（operations.py，
    // 服务端自动生成键每次不同、无法去重），响应超时丢失后重发不再二次
    // FIFO 扣库存（同 credit.js 回款 / purchase.js 付款惯例）
    this.setData({
      showWasteForm: true,
      wasteForm: { product_id: '', product_name: '', quantity: '', reason: '腐烂', notes: '' },
      wasteIdempotencyKey: 'waste-' + Date.now() + '-' + Math.floor(Math.random() * 1000000),
    });
  },
  closeWasteForm: function () { if (!this.data.wasteSubmitting) this.setData({ showWasteForm: false }); },
  // 弹窗内容区域阻止 tap 冒泡，避免点击输入框时触发遮罩关闭。
  stopMaskTap: function () {},
  pickWasteProduct: function (e) {
    var idx = e.currentTarget.dataset.index;
    var p = this.data.products[idx];
    this.setData({ 'wasteForm.product_id': p.product_id, 'wasteForm.product_name': p.sku_name || p.product_name });
  },
  onWasteField: function (e) { var f = e.currentTarget.dataset.field; var d = {}; d['wasteForm.' + f] = e.detail.value; this.setData(d); },
  pickWasteReason: function (e) { this.setData({ 'wasteForm.reason': e.currentTarget.dataset.reason }); },

  submitWaste: function () {
    var self = this, wf = this.data.wasteForm;
    if (this.data.wasteSubmitting) return;
    var qtyStr = String(wf.quantity || '').trim();
    var quantity = Number(qtyStr);
    if (!wf.product_id || !qtyStr || !/^\d+(\.\d+)?$/.test(qtyStr) || !isFinite(quantity) || quantity <= 0 || quantity > 100000) {
      wx.showToast({ title: '请选择商品并输入合理数量（0~100000）', icon: 'none' });
      return;
    }
    var product = this.data.products.find(function (p) { return String(p.product_id) === String(wf.product_id); });
    if (!product) { wx.showToast({ title: '商品库存已变化，请重新选择', icon: 'none' }); this.loadProducts(); return; }
    if (quantity > Number(product.current_qty || 0)) { wx.showToast({ title: '报损数量不能超过当前库存', icon: 'none' }); return; }
    this.setData({ wasteSubmitting: true });
    // MOD-86 同款惯例：报损带客户端幂等键（openWasteForm 生成、重试复用）——
    // 服务端键含微秒时间戳每次不同，不带键时响应超时丢失后重发会二次扣库存
    app.request({ url: '/ops/waste', method: 'POST', data: { product_id: wf.product_id, sku_id: product.sku_id || null, quantity: quantity, unit: product.unit || '斤', reason: wf.reason, notes: wf.notes, idempotency_key: this.data.wasteIdempotencyKey } })
      .then(function () {
        self.setData({ showWasteForm: false, wasteSubmitting: false });
        wx.showToast({ title: '已记录报损', icon: 'success' });
        self.loadWasteRecords(); self.loadProducts();
      })
      .catch(function (err) {
        self.setData({ wasteSubmitting: false });
        wx.showToast({ title: (err && err.body && err.body.detail) || '记录失败', icon: 'none' });
      });
  },

  // ── 临期 ──
  loadClearance: function () {
    var self = this;
    this.setData({ clearanceError: false, loadError: false });
    return app.request({ url: '/ops/expiry/clearance?within_hours=' + this.data.clearanceHours }).then(function (data) {
      var items = (data && data.items) || [];
      var eligibleCount = items.filter(function (it) {
        if (!it || !it.batch_id) return false;
        var orig = Number(it.current_price);
        var hrs = it.hours_left != null && it.hours_left !== '' ? Number(it.hours_left) : 6;
        return isFinite(orig) && orig > 0 && isFinite(hrs) && hrs > 0;
      }).length;
      var highRiskCount = items.filter(function (it) {
        if (!it) return false;
        if (it.risk === 'high') return true;
        var hrs = it.hours_left != null && it.hours_left !== '' ? Number(it.hours_left) : null;
        return hrs !== null && isFinite(hrs) && hrs > 0 && hrs <= 8;
      }).length;
      self.setData({
        clearanceItems: items,
        fefoEligibleCount: eligibleCount,
        fefoHighRiskCount: highRiskCount,
      });
    }).catch(function () {
      self.setData({ clearanceItems: [], fefoEligibleCount: 0, fefoHighRiskCount: 0, clearanceError: true, loadError: true });
      wx.showToast({ title: '临期商品加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },
  changeClearanceHours: function (e) { this.setData({ clearanceHours: Number(e.currentTarget.dataset.h) }); this.loadClearance(); },

  quickDiscount: function (e) {
    var item = this.data.clearanceItems[e.currentTarget.dataset.index];
    if (!item || this.data.submitting) return;
    // 修复（MOD-52）：批次已过期（end_at=过期时间 < 现在）必得后端 400
    // 「促销结束时间必须晚于开始时间」——前置拦截在弹框之前，避免用户白输价格
    if (item.hours_left != null && item.hours_left !== '' && Number(item.hours_left) <= 0) {
      wx.showToast({ title: '该批次已过期，无法设置促销，请直接报损处理', icon: 'none', duration: 3000 });
      return;
    }
    var self = this;
    ui.prompt({
      title: '修改售价',
      placeholder: '输入新售价',
      value: item.suggested_price ? Number(item.suggested_price).toFixed(2) : '',
      inputType: 'digit'
    }).then(function (content) {
      if (content === null) return; // 取消
      var raw = String(content).trim();
      if (!raw) return; // 与原逻辑一致：未填内容视为放弃
      if (!/^\d+(\.\d+)?$/.test(raw)) { wx.showToast({ title: '请输入有效价格', icon: 'none' }); return; }
      var newPrice = parseFloat(raw);
      if (!isFinite(newPrice) || newPrice <= 0) { wx.showToast({ title: '请输入有效价格', icon: 'none' }); return; }
      self.setData({ submitting: true });
      app.request({
        url: '/ops/expiry/clearance/' + item.batch_id + '/promotion',
        method: 'POST',
        silentError: true,
        data: {
          promotion_price: newPrice,
          start_at: new Date().toISOString(),
          end_at: item.expiry_date,
        },
      }).then(function () {
        self.setData({ submitting: false });
        wx.showToast({ title: '已设置该批次促销 ¥' + newPrice.toFixed(2), icon: 'success' });
        self.loadClearance();
      }).catch(function (err) {
        self.setData({ submitting: false });
        // 后端 detail（如「促销结束时间必须晚于开始时间」）透出而非吞掉
        wx.showToast({ title: (err && err.body && err.body.detail) || '改价失败，请重试', icon: 'none', duration: 3000 });
      });
    });
  },

  openClearancePoster: function (e) {
    var idx = e.currentTarget.dataset.index;
    var item = this.data.clearanceItems[idx];
    if (!item) return;

    var cur = Number(item.current_price) || 0;
    var sug = Number(item.suggested_price) || cur;
    var discountRate = cur > 0 && sug < cur ? Math.round((1 - sug / cur) * 100) : 35;
    var slogan = '【' + (item.product_name || '精选生鲜') + '】晚市特惠限时清仓！原价 ¥' + cur.toFixed(2) + '，现仅需 ¥' + (sug || cur).toFixed(2) + '！新鲜到店，口感脆嫩，仅剩 ' + (item.remaining_qty || 0) + ' 份，手慢无，支持摊位自提！';

    this.setData({
      showPromoModal: true,
      currentPromoItem: Object.assign({}, item, {
        discountRate: discountRate,
        slogan: slogan
      })
    });
  },

  closeClearancePoster: function () {
    this.setData({ showPromoModal: false, currentPromoItem: null });
  },

  copyPromoText: function () {
    var item = this.data.currentPromoItem;
    if (!item || !item.slogan) return;
    wx.setClipboardData({
      data: item.slogan,
      success: function () {
        wx.showToast({ title: '文案已复制，快发微信群', icon: 'success' });
      }
    });
  },



  // T1 催款转发卡：右上角菜单转发走默认文案；行内「催一催」按钮（open-type=share）
  // 触发时从 res.target.dataset 取该行客户名与欠款额构造人工催款卡。
  // 实际分享卡在 pages/credit/credit.js onShareAppMessage 构造（本页无该按钮），
  // path 落免登录轻页 pages/debt-remind（纯人工催款，不进小程序内闭环）。





  onPageScroll: function (e) {
    var show = e.scrollTop > 350;
    if (show !== this.data.showBackToTop) {
      this.setData({ showBackToTop: show });
    }
  },

  scrollToTop: function () {
    wx.pageScrollTo({ scrollTop: 0, duration: 250 });
    try { var haptic = require('../../utils/haptic'); haptic.selection(); } catch (err) {}
  },


  // ── 导出 ──
  onExportDate: function (e) { var f = e.currentTarget.dataset.field; var v = e.detail.value; var d = {}; d[f] = v; this.setData(d); },

  // 把 CSV 字符串写到用户目录并拉起分享。后端导出端点统一返回
  // {code:0, data:{rows:[...], csv:'...', filename:'...'}}，前端不再二次拼 CSV，
  // 避免"前端拼一次 + 后端拼一次"的双重生成问题。
  _shareCsv: function (type, csv, filename, rowCount) {
    if (!csv) { wx.showToast({ title: '暂无数据可导出', icon: 'none' }); return; }
    var fs = wx.getFileSystemManager();
    var filePath = wx.env.USER_DATA_PATH + '/export_' + type + '_' + Date.now() + '.csv';
    fs.writeFile({
      filePath: filePath, data: csv, encoding: 'utf8',
      success: function () {
        wx.shareFileMessage({
          filePath: filePath, fileName: filename || (type + '.csv'),
          success: function () { wx.showToast({ title: '已导出 ' + (rowCount != null ? rowCount : '') + ' 行', icon: 'success' }); },
          fail: function (err) { if (!(err && err.errMsg && err.errMsg.indexOf('cancel') >= 0)) wx.showToast({ title: '文件分享失败，请检查存储权限或稍后重试', icon: 'none' }); },
        });
      },
      fail: function () { wx.showToast({ title: '文件写入失败，请检查存储权限或稍后重试', icon: 'none' }); },
    });
  },

  // 本地兜底：当后端导出端点异常、或需要用页面内已加载的数据导出时使用。
  _exportCSV: function (type, rows) {
    if (!rows || rows.length === 0) { wx.showToast({ title: '暂无数据可导出', icon: 'none' }); return; }
    var headers = Object.keys(rows[0]);
    var csv = '\uFEFF' + headers.join(',') + '\n';
    rows.forEach(function (row) {
      csv += headers.map(function (h) {
        var v = row[h];
        return v != null ? '"' + String(v).replace(/"/g, '""') + '"' : '';
      }).join(',') + '\n';
    });
    this._shareCsv(type, csv, type + '.csv', rows.length);
  },

  doExport: function (e) {
    var type = e.currentTarget.dataset.type;
    var self = this;
    if (this.data.exporting) return;
    var now = new Date();
    var pad = function (n) { return n < 10 ? '0' + n : String(n); };
    var today = now.getFullYear() + '-' + pad(now.getMonth() + 1) + '-' + pad(now.getDate());
    // 修复（MOD-48）：后端 /ops/export/sales、/export/waste 的 start_date/end_date
    // 为必填且不存在「导出全部」路径——空值默认今天会静默只导当天，与提示
    // 「都不填则导出全部」相反。改为空值时明确要求填写日期。
    var start = (this.data.exportStart || '').trim();
    var end = (this.data.exportEnd || '').trim();
    if (type === 'sales' || type === 'waste') {
      if (!start || !end) {
        wx.showToast({ title: '请填写开始与结束日期（必填，后端不提供导全部）', icon: 'none', duration: 3000 });
        return;
      }
    }
    if (!start) start = today;
    if (!end) end = today;
    var datePattern = /^\d{4}-\d{2}-\d{2}$/;
    if (!datePattern.test(start) || !datePattern.test(end)) { wx.showToast({ title: '日期格式应为 YYYY-MM-DD', icon: 'none' }); return; }
    if (start > end) { wx.showToast({ title: '开始日期不能晚于结束日期', icon: 'none' }); return; }
    var url;

    // 往来账：后端 /ops/export/accounts 同时返回供应商应付 + 客户应收，比只导出
    // 页面本地 customers 数据更完整（修正此前"后端无独立端点"的错误注释）。
    if (type === 'sales') {
      url = '/ops/export/sales?start_date=' + start + '&end_date=' + end;
    } else if (type === 'waste') {
      url = '/ops/export/waste?start_date=' + start + '&end_date=' + end;
    } else if (type === 'inventory') {
      url = '/ops/export/inventory';
    } else if (type === 'accounts') {
      url = '/ops/export/accounts';
    } else {
      wx.showToast({ title: '不支持的导出类型', icon: 'none' }); return;
    }

    this.setData({ exporting: true });
    wx.showLoading({ title: '生成中...' });
    app.request({ url: url }).then(function (data) {
      wx.hideLoading();
      self.setData({ exporting: false });
      // 后端返回 {rows, csv, filename}，优先用后端生成的 csv 直接落盘分享。
      if (data && data.csv) {
        var rowCount = Array.isArray(data.rows) ? data.rows.length : 0;
        if (rowCount === 0) { wx.showToast({ title: '暂无数据可导出', icon: 'none' }); return; }
        self._shareCsv(type, data.csv, data.filename || (type + '.csv'), rowCount);
      } else {
        // 兜底：后端若只给了 rows，前端再拼 CSV。
        var rows = Array.isArray(data) ? data : (data && data.rows ? data.rows : []);
        self._exportCSV(type, rows);
      }
    }).catch(function (err) {
      wx.hideLoading();
      self.setData({ exporting: false });
      wx.showToast({ title: (err && err.body && (err.body.detail || err.body.message)) || '导出失败，请稍后重试', icon: 'none' });
    });
  },

  /** FEFO 动态折价算法批量执行：逐批次写入真实促销价 + 价签联动 */
  executeFefoBatchMarkdown: function () {
    var self = this;
    if (this.data.fefoExecuting) return;
    // 只对真实临期批次执行；无批次时直接提示，不再用硬编码演示商品伪造结果。
    var allItems = (this.data.clearanceItems || []).filter(function (it) {
      return it && it.batch_id;
    });
    if (!allItems.length) {
      wx.showToast({ title: '暂无可折价的临期商品', icon: 'none' });
      return;
    }
    var items = allItems.filter(function (it) {
      var orig = Number(it.current_price);
      var hrs = it.hours_left != null && it.hours_left !== '' ? Number(it.hours_left) : 6;
      return isFinite(orig) && orig > 0 && isFinite(hrs) && hrs > 0;
    });
    if (!items.length) {
      var allExpired = allItems.every(function (it) {
        return it.hours_left != null && it.hours_left !== '' && Number(it.hours_left) <= 0;
      });
      wx.showToast({
        title: allExpired ? '当前临期批次均已过期，请报损处理' : '当前批次无有效原价或已过期，暂无法批量折价',
        icon: 'none',
        duration: 3000,
      });
      return;
    }
    this.setData({ fefoExecuting: true });
    try { require('../../utils/haptic').medium(); } catch (e) {}
    wx.showLoading({ title: 'FEFO 运筹求解中…' });

    // 逐条把折扣价写入批次促销（与单条 quickDiscount 同一接口），失败不中断其余条目。
    var resultList = [];
    var lastErrDetail = '';
    var chain = Promise.resolve();
    items.forEach(function (it) {
      chain = chain.then(function () {
        var orig = Number(it.current_price);
        var hrs = it.hours_left != null && it.hours_left !== '' ? Number(it.hours_left) : 6;
        var discountRate = hrs <= 4 ? 0.45 : (hrs <= 12 ? 0.65 : 0.85);
        var promoPrice = Math.max(orig * discountRate, orig * 0.4).toFixed(2);
        var entry = {
          name: it.product_name || '生鲜品',
          qty: it.remaining_qty || '—',
          hoursLeft: hrs,
          origPrice: orig.toFixed(2),
          promoPrice: promoPrice,
          discountRate: Math.round(discountRate * 10) + '折',
          applied: false,
        };
        resultList.push(entry);
        return app.request({
          url: '/ops/expiry/clearance/' + it.batch_id + '/promotion',
          method: 'POST',
          data: {
            promotion_price: Number(promoPrice),
            start_at: new Date().toISOString(),
            end_at: it.expiry_date,
          },
        }).then(function () {
          entry.applied = true;
        }).catch(function (err) {
          var d = err && err.body && (err.body.detail || err.body.message);
          if (d) lastErrDetail = String(d);
          // BUG-033：单笔折价失败已由聚合 toast 兜底，这里补诊断日志（不额外弹窗）。
          console.warn('[批量折价] 单笔写入失败', err);
        });
      });
    });

    chain.then(function () {
      // 写价完成后触发电子价签同步（与设备页同款调用），失败不阻塞结果展示。
      return app.request({ url: '/devices/price-display/sync', method: 'POST', data: {} }).catch(function (err) {
        // BUG-033：价签同步失败不阻塞折价结果展示，仅留诊断日志。
        console.warn('[电子价签] 同步失败', err);
      });
    }).then(function () {
      wx.hideLoading();
      var appliedItems = resultList.filter(function (r) { return r.applied; });
      self.setData({ fefoExecuting: false });
      if (!appliedItems.length) {
        wx.showToast({ title: lastErrDetail || '批量折价失败，请稍后重试', icon: 'none' });
        return;
      }
      var totalSaved = 0;
      appliedItems.forEach(function (r) {
        // qty 形如 "18斤"，parseFloat 取数值部分；无数量按 0 计，不虚构残值
        totalSaved += (Number(r.origPrice) - Number(r.promoPrice)) * (parseFloat(r.qty) || 0);
      });
      self.setData({
        showFefoResultModal: true,
        fefoResult: {
          count: resultList.length,
          appliedCount: appliedItems.length,
          saved: Math.round(totalSaved).toFixed(2),
          items: resultList
        }
      });
      try { require('../../utils/haptic').heavy(); } catch (e) {}
      self.loadClearance();
    }).catch(function () {
      wx.hideLoading();
      self.setData({ fefoExecuting: false });
      wx.showToast({ title: '批量折价失败，请稍后重试', icon: 'none' });
    });
  },

  closeFefoResultModal: function () {
    this.setData({ showFefoResultModal: false });
  },

  copyFefoResultText: function () {
    var res = this.data.fefoResult;
    if (!res || !res.items) return;
    var lines = ['【千摊智脑 · FEFO 动态出清执行清单】'];
    lines.push('执行时间：' + new Date().toLocaleTimeString('zh-CN', { hour12: false }));
    lines.push('促销价写入：' + res.appliedCount + '/' + res.count + ' 个批次（已触发价签同步）');
    lines.push('------------------------');
    res.items.forEach(function (x) {
      lines.push('• ' + x.name + ' (' + x.discountRate + (x.applied ? '' : ' · 未写入') + ')');
      lines.push('  现出清价: ¥' + x.promoPrice + ' (原价 ¥' + x.origPrice + ')');
      lines.push('  剩余库存: ' + x.qty + ' | 保鲜仅剩: ' + x.hoursLeft + 'h');
    });
    lines.push('------------------------');
    lines.push('预计挽回毛利 ¥' + res.saved);
    wx.setClipboardData({
      data: lines.join('\n'),
      success: function () {
        wx.showToast({ title: '执行清单已复制', icon: 'success' });
      }
    });
  },
});
