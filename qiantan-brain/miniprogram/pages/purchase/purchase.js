/** 采购清单 — AI建议→编辑→验收→入库→付款→对账 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');
var storage = require('../../utils/storage');
// 金额千分位格式化（WXML 不能直接调函数，JS 层算好 *Text 字段再 setData）
var fmtMoney = require('../../utils/format').money;
var TimeFormat = require('../../utils/time-format');

function money(v) { return Math.round(Number(v || 0) * 100) / 100; }
function hasValue(v) { return v !== undefined && v !== null && v !== ''; }
function parseNonNegInput(raw) {
  var s = String(raw == null ? '' : raw).trim();
  if (!s) return 0;
  var n = parseFloat(s);
  return isFinite(n) && n >= 0 ? n : 0;
}
function toInputStr(v) {
  return hasValue(v) && v !== '' ? String(v) : '';
}

Page({
  behaviors: [skinBehavior],

  // 阻止弹窗/卡片内部 tap 冒泡到外层关闭区域。
  stopMaskTap: function () {},
  data: {
    skinClass: '', loading: true, submitting: false,
    listData: null, editingItemId: '',
    confirmed: false, confirmResult: null,
    currentStep: 0,
    // 加载失败标志（区分"今日无采购"与"加载失败"）
    loadError: false, historyError: false,
    // 验收模式
    acceptanceMode: false, acceptanceItems: {},
    // QA-07：验收提交失败的行内错误（失败时弹层保持打开，允许改后重试）
    acceptanceError: '',
    // 付款弹窗
    showPayment: false, paymentSupplierId: '', paymentSupplierName: '',
    paymentAmount: 0, paymentAmountInput: '', paymentMethod: 'cash', paymentNote: '',
    paymentSubmitting: false,
    // 供应商列表
    suppliers: [], showSupplierPicker: false, supplierPickItemId: '',
    // 对账单
    showStatement: false, statementData: null, statementSupplierId: '',
    // 退货
    showReturn: false, returnItemId: '', returnReason: '', returnQty: 0, returnQtyInput: '',
    returnSubmitting: false,
    // 采购历史
    showHistory: false, historyList: [], historyLoaded: false, historyDays: 30,
    // 手动录入
    showManual: false, manualItems: [], manualName: '', manualQty: '', manualUnit: '斤', manualCost: '',
    manualSubmitting: false,
    // Phase 3 · Round 9：整箱去皮折算与进价异动预警计算器
    showBoxCalc: false, boxPrice: '', boxGross: '', boxTare: '', boxLossRate: '', boxCalcAlert: '', boxCalcSpikeLevel: 'normal',
    // 中国菜市场常用单位选项（覆盖少量配菜、青菜、鱼类等场景）
    manualUnits: ['斤','公斤','两','个','袋','把','条','份'],
    manualUnitIdx: 0,
    // 修复（MOD-16）：硬编码的「批发行情罗盘」「产地直供」假数据卡已移除
    // （无行情数据源，展示固定数字会误导采购决策）
  },

  onUnload: function () {
    if (this._itemSaveTimers) {
      var self = this;
      Object.keys(this._itemSaveTimers).forEach(function (k) {
        clearTimeout(self._itemSaveTimers[k]);
      });
      this._itemSaveTimers = {};
    }
    this._pendingItemSaves = {};
    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）
    require('../../utils/page-cleanup').cleanup(this);
  },


  onLoad: function (options) {
    this._pendingStatementSupplierId = options && options.statement ? options.statement : '';
    // 修复（MOD-31）：库存页「补货/立即补货」传的 ?focus=商品名 此前被完全忽略，
    // 快捷补货退化为普通页面跳转。现记录焦点商品，onShow 打开手动录入弹窗预填。
    if (options && options.focus) {
      this._pendingFocusName = decodeURIComponent(options.focus);
    }
  },

  onShow: function () {
    if (!PermissionGate.guard('purchase_confirm')) return;
    var self = this;
    this.applySkinClass(app.resolveSkin());
    this.loadSuppliers();
    this._importPurchaseDraft().then(function () {
      return self.loadList();
    }).then(function () {
      if (self._pendingStatementSupplierId) {
        var supplierId = self._pendingStatementSupplierId;
        self._pendingStatementSupplierId = '';
        self._loadStatement(supplierId);
      }
    });
    // 修复（MOD-31）：消费 ?focus=商品名——打开手动录入弹窗并预填商品名，
    // 让库存页「补货」按钮与跳转语义（针对该商品补货）一致
    if (this._pendingFocusName) {
      var focusName = this._pendingFocusName;
      this._pendingFocusName = '';
      this.setData({ showManual: true, manualItems: [], manualName: focusName, manualQty: '', manualUnit: '斤', manualUnitIdx: 0, manualCost: '' });
    }
  },

  onPullDownRefresh: function () {
    var self = this;
    this.loadList().then(function () { wx.stopPullDownRefresh(); })
      .catch(function () { wx.stopPullDownRefresh(); });
  },

  // ── 数据加载 ──────────────────────────────────────────

  _importPurchaseDraft: function () {
    var self = this;
    var draftKey = storage.purchaseDraftKey(app.getMerchantId());
    var draft = wx.getStorageSync(draftKey);
    if (!draft || !Array.isArray(draft) || draft.length === 0) {
      var legacy = wx.getStorageSync('purchaseDraft');
      if (Array.isArray(legacy) && legacy.length > 0) {
        draft = legacy;
        wx.removeStorageSync('purchaseDraft');
      }
    }
    if (!Array.isArray(draft) || draft.length === 0 || this._draftImporting) return Promise.resolve(false);
    this._draftImporting = true;
    this.setData({ submitting: true });
    var items = draft.map(function (item) {
      return {
        product_id: item.product_id || null,
        name: (item.name || '').trim(),
        qty: Number(item.qty || item.quantity || 0),
        unit: item.unit || '斤',
        from: item.from || '经营日历',
      };
    }).filter(function (item) { return item.name && item.qty > 0; });
    if (!items.length) {
      wx.removeStorageSync(draftKey);
      wx.removeStorageSync('purchaseDraft');
      this._draftImporting = false;
      this.setData({ submitting: false });
      return Promise.resolve(false);
    }
    return app.request({ url: '/purchase/from-advice', method: 'POST', data: { items: items } }).then(function (data) {
      wx.removeStorageSync(draftKey);
      wx.removeStorageSync('purchaseDraft');
      self._draftImporting = false;
      self.setData({ submitting: false });
      var unmatched = (data && data.unmatched_items) || [];
      if (unmatched.length) {
        ui.alert({ title: '已导入采购清单', content: '以下商品未在商品目录中找到：' + unmatched.join('、') });
      } else {
        wx.showToast({ title: '时令商品已加入清单', icon: 'success' });
      }
      return true;
    }).catch(function (err) {
      self._draftImporting = false;
      self.setData({ submitting: false });
      // 修复（MOD-85）：失败改为可操作提示——用户可选择清除毒草稿（商品名
      // 不在目录且当日无建议时每次重试必失败）或保留下次再试
      var detail = (err && err.body && err.body.detail) || '采购草稿导入失败';
      ui.confirm({
        title: '草稿导入失败',
        content: detail + '\n「清除草稿」将丢弃这批待导商品，不再自动重试。',
        confirmText: '清除草稿',
        cancelText: '保留重试'
      }).then(function (ok) {
        if (!ok) return;
        wx.removeStorageSync(draftKey);
        wx.removeStorageSync('purchaseDraft');
        wx.showToast({ title: '草稿已清除', icon: 'none' });
      });
      return false;
    });
  },

  loadSuppliers: function () {
    var self = this;
    // 修复（MOD-104②）：limit 对齐后端 sanitize_limit 上限 100（传 200 被静默截断）
    app.request({ url: '/catalog/suppliers', data: { limit: 100 } }).then(function (data) {
      var items = (data && data.items) || [];
      self.setData({ suppliers: items.map(function (s) {
        return { supplier_id: s.supplier_id, supplier_name: s.name, balance: s.current_balance || 0 };
      }) });
    }).catch(function () {
      // 供应商列表失败不弹 toast（次要数据），但在打开付款/选择弹窗时
      // 若列表为空会触发空态提示，用户感知到失败后可重试。
    });
  },

  _calcCurrentStep: function (list, acceptanceMode) {
    if (acceptanceMode) return 1;
    if (!list) return 0;
    if (list.status === 'confirmed' || list.status === 'partial_arrival' || list.status === 'accepted') return 1;
    if (list.purchased_count > 0 || list.status === 'stored' || list.status === 'completed') return 2;
    return 0;
  },

  loadList: function () {
    var self = this;
    this.setData({ loading: true, loadError: false });
    return app.request({ url: '/purchase/today' }).then(function (data) {
      var decorated = self._decorateList(data);
      self.setData({
        loading: false,
        loadError: false,
        listData: decorated,
        confirmed: false,
        confirmResult: null,
        editingItemId: '',
        acceptanceMode: false,
        acceptanceItems: {},
        currentStep: self._calcCurrentStep(decorated, false)
      });
    }).catch(function (err) {
      self.setData({ loading: false, loadError: true });
      wx.showToast({ title: (err && err.body && err.body.detail) || '采购清单加载失败，请下拉刷新重试', icon: 'none' });
    });
  },

  // ── 装饰 ──────────────────────────────────────────────

  _findItemIndex: function (items, itemId) {
    for (var i = 0; i < items.length; i++) { if (items[i].item_id === itemId) return i; }
    return -1;
  },

  _decorateItem: function (item) {
    var recQty = Number(item.recommended_qty) || 0;
    var actQty = Number(item.actual_qty);
    if (!hasValue(item.actual_qty) || isNaN(actQty)) actQty = recQty;
    var estCost = Number(item.estimated_unit_cost) || 0;
    var actCost = Number(item.actual_unit_cost);
    if (!hasValue(item.actual_unit_cost) || isNaN(actCost)) actCost = estCost;
    var actualSubtotal = money(actQty * actCost);

    var deviation = 0, deviationTone = 'flat';
    if (recQty > 0) { deviation = Math.round((actQty - recQty) / recQty * 100); deviationTone = deviation > 0 ? 'up' : (deviation < 0 ? 'down' : 'flat'); }

    var rawStatus = item.status || 'pending';
    var statusText = '待采购', statusClass = 'pending', statusTag = 'tag-amber';
    if (rawStatus === 'purchased') { statusText = '已入库'; statusClass = 'purchased'; statusTag = 'tag-green'; }
    else if (rawStatus === 'returned') { statusText = '已退货'; statusClass = 'returned'; statusTag = 'tag-red'; }
    else if (rawStatus === 'cancelled') { statusText = '已取消'; statusClass = 'cancelled'; statusTag = 'tag-muted'; }

    var arrivalQty = Number(item.arrival_qty);
    var acceptedQty = Number(item.accepted_qty);
    var hasAcceptance = !isNaN(arrivalQty) && arrivalQty > 0;

    return {
      item_id: item.item_id, product_id: item.product_id,
      product_name: item.product_name || ('商品' + item.product_id),
      recommended_qty: recQty, actual_qty: actQty, unit: item.unit || '斤',
      estimated_unit_cost: estCost, actual_unit_cost: actCost,
      actual_unit_cost_input: toInputStr(actCost),
      estimated_cost: Number(item.estimated_cost) || money(recQty * estCost),
      actual_subtotal: actualSubtotal,
      reason: item.reason || '', status: rawStatus,
      status_text: statusText, status_class: statusClass, status_tag: statusTag,
      deviation_percent: deviation, deviation_tone: deviationTone,
      editable: rawStatus !== 'purchased' && rawStatus !== 'cancelled' && rawStatus !== 'returned',
      // 验收
      has_acceptance: hasAcceptance,
      arrival_qty: arrivalQty, accepted_qty: acceptedQty,
      shortage_qty: Number(item.shortage_qty) || 0, damaged_qty: Number(item.damaged_qty) || 0,
      rejected_qty: Number(item.rejected_qty) || 0, returned_qty: Number(item.returned_qty) || 0,
      package_count: item.package_count, net_weight: Number(item.net_weight) || 0,
      quality_ok: item.quality_ok !== false,
      acceptance_notes: item.acceptance_notes || '',
      supplier_id: item.supplier_id || '',
      supplier_name: item.supplier_name || '',
    };
  },

  _decorateList: function (data) {
    if (!data) return null;
    var self = this;
    var items = (data.items || []).map(function (item) { return self._decorateItem(item); });
    var totalActual = 0, purchasedCount = 0;
    for (var i = 0; i < items.length; i++) {
      if (items[i].status !== 'cancelled') totalActual += items[i].actual_subtotal;
      if (items[i].status === 'purchased') purchasedCount++;
    }
    var rawStatus = data.status || 'draft';
    var statusTexts = { draft: '草稿', confirmed: '已下单', partial_arrival: '部分到货', accepted: '待入库', stored: '已入库', completed: '已完成' };
    var statusTags = { draft: 'tag-amber', confirmed: 'tag-amber', partial_arrival: 'tag-amber', accepted: 'tag-blue', stored: 'tag-green', completed: 'tag-green' };

    return {
      list_id: data.list_id, status: rawStatus,
      order_no: data.order_no || '',
      expected_arrival: data.expected_arrival_date || null,
      expected_arrival_text: data.expected_arrival_date ? TimeFormat.cstDate(data.expected_arrival_date) : '',
      list_status_text: statusTexts[rawStatus] || rawStatus,
      list_status_tag: statusTags[rawStatus] || 'tag-amber',
      payment_status: data.payment_status || 'unpaid',
      paid_amount: Number(data.paid_amount) || 0,
      total_estimated_cost: money(Number(data.total_estimated_cost) || 0),
      total_estimated_cost_text: fmtMoney(Number(data.total_estimated_cost) || 0),
      total_actual_cost: money(totalActual),
      total_actual_cost_text: fmtMoney(totalActual),
      item_count: data.item_count || items.length,
      purchased_count: purchasedCount,
      created_at: data.created_at, confirmed_at: data.confirmed_at, accepted_at: data.accepted_at,
      items: items,
      can_confirm_order: rawStatus === 'draft',
    };
  },

  // ── 生成采购单 ────────────────────────────────────────

  generateFromAdvice: function () {
    var self = this;
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    app.request({ url: '/purchase/from-advice', method: 'POST', data: { recommendation_ids: [] } })
      .then(function () { self.setData({ submitting: false }); wx.showToast({ title: '已生成采购清单', icon: 'success' }); self.loadList(); })
      .catch(function (err) {
        self.setData({ submitting: false });
        // H2：区分网络/业务错误，写操作失败不再静默
        var isNet = err && err.type === 'network_error';
        wx.showToast({ title: isNet ? '网络异常，请检查网络后重试' : ((err.body && err.body.detail) || '生成采购清单失败'), icon: 'none' });
      });
  },

  // ── 手动录入 ──────────────────────────────────────────

  showManualForm: function () {
    this.setData({
      showManual: true, manualItems: [], manualName: '', manualQty: '', manualUnit: '斤', manualUnitIdx: 0, manualCost: '',
      showBoxCalc: false, boxPrice: '', boxGross: '', boxTare: '', boxLossRate: '', boxCalcAlert: '', boxCalcSpikeLevel: 'normal'
    });
  },

  closeManualForm: function () {
    if (this.data.manualSubmitting) return;
    this.setData({ showManual: false });
  },

  onManualField: function (e) {
    var f = e.currentTarget.dataset.field;
    var v = e.detail.value !== undefined ? e.detail.value : e.currentTarget.dataset.val;
    var up = {};
    up['manual' + f.charAt(0).toUpperCase() + f.slice(1)] = v;
    this.setData(up);
  },

  toggleBoxCalc: function () {
    var haptic = require('../../utils/haptic');
    if (haptic && haptic.selection) haptic.selection();
    this.setData({ showBoxCalc: !this.data.showBoxCalc });
  },

  onBoxCalcField: function (e) {
    var f = e.currentTarget.dataset.field;
    var v = e.detail && e.detail.value !== undefined ? e.detail.value : e.currentTarget.dataset.val;
    var up = {};
    up[f] = v;
    this.setData(up);
  },

  applyBoxToNet: function (e) {
    var ds = (e && e.currentTarget && e.currentTarget.dataset) || {};
    var wholesaleCalc = require('../../utils/wholesale-calc');
    var res = wholesaleCalc.calcBoxToNet({
      boxPrice: ds.boxPrice != null ? ds.boxPrice : this.data.boxPrice,
      boxCount: ds.boxCount != null ? ds.boxCount : 1,
      grossWeight: ds.grossWeight != null ? ds.grossWeight : this.data.boxGross,
      tareWeight: ds.tareWeight != null ? ds.tareWeight : (this.data.boxTare || 0),
      lossRate: ds.lossRate != null ? ds.lossRate : (this.data.boxLossRate || 0),
      historyAvgCost: ds.historyAvgCost != null ? ds.historyAvgCost : 0
    });
    if (!res.ok) {
      wx.showToast({ title: res.message || '请填写有效的整箱价与毛重', icon: 'none' });
      return null;
    }
    var summary = '去皮净重 ' + res.netWeight + ' 斤 · 折合进价 ¥' + res.netUnitCost + '/斤';
    if (res.lossRatio > 0) {
      summary += '（含损保本 ¥' + res.effectiveBreakevenCost + '/斤）';
    }
    if (res.alertText) {
      summary += ' · ' + res.alertText;
    }
    this.setData({
      manualQty: String(res.netWeight),
      manualCost: String(res.netUnitCost),
      manualUnit: '斤',
      manualUnitIdx: 0,
      boxCalcAlert: summary,
      boxCalcSpikeLevel: res.priceSpikeLevel
    });
    wx.showToast({ title: '已折算去皮净重与单价', icon: 'success' });
    return res;
  },

  // 单位选择（原 mode="selector" 原生 picker，改走 ui.pickFrom）：
  // 保留 manualUnitIdx / manualUnit 两个字段的写入口径，addManualItem 仍按单位名取值
  pickManualUnit: function () {
    var self = this;
    var units = this.data.manualUnits || [];
    ui.pickFrom({
      title: '选择单位',
      options: units.map(function (u, i) { return { label: u, value: i }; }),
      value: this.data.manualUnitIdx,
      searchable: false
    }).then(function (r) {
      if (!r) return;
      var idx = Number(r.value) || 0;
      var unit = self.data.manualUnits[idx] || '斤';
      self.setData({ manualUnitIdx: idx, manualUnit: unit });
    });
  },

  addManualItem: function () {
    var name = (this.data.manualName || '').trim();
    var qtyStr = String(this.data.manualQty || '').trim();
    var qty = Number(qtyStr);
    var unit = this.data.manualUnit || this.data.manualUnits[this.data.manualUnitIdx] || '斤';
    var costStr = String(this.data.manualCost || '').trim();
    var cost = costStr === '' ? 0 : Number(costStr);
    if (!name) { wx.showToast({ title: '请输入商品名', icon: 'none' }); return; }
    if (!qtyStr || !isFinite(qty) || !/^\d+(\.\d+)?$/.test(qtyStr) || qty <= 0 || qty > 100000) {
      wx.showToast({ title: qty > 100000 ? '数量不能超过100000' : '请输入有效数量', icon: 'none' });
      return;
    }
    if (costStr !== '' && (!isFinite(cost) || !/^\d+(\.\d+)?$/.test(costStr) || cost < 0 || cost > 1000000)) {
      wx.showToast({ title: '单价需在 0~1000000 元之间', icon: 'none' });
      return;
    }
    var items = this.data.manualItems.concat([{ name: name, qty: qty, unit: unit, cost: cost }]);
    this.setData({ manualItems: items, manualName: '', manualQty: '', manualCost: '' });
  },

  removeManualItem: function (e) {
    var idx = e.currentTarget.dataset.index;
    var items = this.data.manualItems.slice();
    items.splice(idx, 1);
    this.setData({ manualItems: items });
  },

  submitManualList: function () {
    var self = this;
    if (this.data.manualSubmitting) return;
    var items = this.data.manualItems;
    if (items.length === 0) { wx.showToast({ title: '请至少添加一个商品', icon: 'none' }); return; }
    this.setData({ manualSubmitting: true });
    app.request({ url: '/purchase/from-advice', method: 'POST', data: { items: items } })
      .then(function (data) {
        self.setData({ manualSubmitting: false, showManual: false });
        // QA-06：后端会把与清单已有商品同名的项并入原条目（响应 data.merged_count，
        // 为合并入已有商品的项数），不再"静默丢弃"。toast 必须如实反映：
        //   新增>0 且并入>0 → 说明两件事；只并入未新增 → 明说"未新增"；
        //   新增>0 且无 merged_count 字段（后端未发版）→ 保持旧文案兜底。
        var added = (data && Number(data.added_count)) || 0;
        var hasMergedField = !!(data && data.merged_count !== undefined && data.merged_count !== null);
        var merged = hasMergedField ? (Number(data.merged_count) || 0) : 0;
        if (merged > 0) {
          wx.showToast({
            title: (added > 0 ? '已创建清单，' : '未新增商品，') + merged + ' 项并入已有商品',
            icon: 'none', duration: 3000,
          });
        } else if (added > 0) {
          wx.showToast({ title: '采购清单已创建', icon: 'success' });
        } else {
          // 一项都没进清单（后端未发版时同名项被丢弃 / 商品名不在目录），
          // 不再假报"已创建"。
          wx.showToast({ title: '未新增商品，请核对商品名是否在商品目录中', icon: 'none', duration: 3000 });
        }
        self.loadList();
      })
      .catch(function (err) {
        self.setData({ manualSubmitting: false });
        wx.showToast({ title: (err && err.body && err.body.detail) || '创建失败', icon: 'none' });
      });
  },

  // ── 确认采购单 (draft → confirmed) ─────────────────────

  confirmOrder: function () {
    var self = this;
    if (this.data.submitting || !this.data.listData) return;
    ui.confirm({
      title: '确认采购单', content: '确认后将正式生成采购订单，确定吗？',
      confirmText: '确认下单', cancelText: '再改改'
    }).then(function (ok) {
      if (!ok) return;
      self.setData({ submitting: true });
      self._flushPendingSaves().then(function () {
        return app.request({ url: '/purchase/' + self.data.listData.list_id + '/confirm-order', method: 'POST', data: {} });
      }).then(function (data) {
        self.setData({ submitting: false });
        wx.showToast({ title: '采购单已确认', icon: 'success' });
        self.loadList();
      }).catch(function (err) {
        self.setData({ submitting: false });
        // H2：区分网络/业务错误，下单失败不再静默
        var isNet = err && err.type === 'network_error';
        wx.showToast({ title: isNet ? '网络异常，请检查网络后重试' : ((err.body && err.body.detail) || '确认下单失败'), icon: 'none' });
      });
    });
  },

  // ── 采购历史 ──────────────────────────────────────────

  loadHistory: function () {
    var self = this;
    this.setData({ historyError: false });
    // 周期切换（近7/30/90天）后端 /purchase/history 原生支持 days 参数
    // 修复（MOD-104①）：读后端 pagination.total——近 90 天超 20 条时静默丢失
    // 改为显式提示「共 N 条，仅显示最近 20 条」
    app.request({ url: '/purchase/history', data: { days: this.data.historyDays, limit: 20 } }).then(function (data) {
      var envelope = data || {};
      var rows = Array.isArray(data) ? data : (envelope.items || []);
      var paginationTotal = envelope.pagination ? envelope.pagination.total : null;
      var items = rows.map(function (h) {
        var statusMap = { stored: '已入库', completed: '已完成', cancelled: '已取消', returned: '已退货' };
        return {
          list_id: h.list_id,
          order_no: h.order_no || '',
          status_text: statusMap[h.status] || h.status,
          item_count: h.item_count,
          total_cost: h.total_actual_cost || h.total_estimated_cost || 0,
          payment_status: h.payment_status,
          created_at: h.created_at,
          created_at_text: h.created_at ? TimeFormat.cstTime(h.created_at) : '',
        };
      });
      var histNote = paginationTotal != null && paginationTotal > items.length
        ? '近 ' + self.data.historyDays + ' 天共 ' + paginationTotal + ' 单，仅显示最近 ' + items.length + ' 单'
        : '';
      self.setData({ historyList: items, historyLoaded: true, historyError: false, historyNote: histNote });
    }).catch(function () {
      self.setData({ historyError: true });
      wx.showToast({ title: '历史加载失败，可点击重试', icon: 'none' });
    });
  },

  toggleHistory: function () {
    var show = !this.data.showHistory;
    this.setData({ showHistory: show });
    if (show && !this.data.historyLoaded) this.loadHistory();
  },

  changeHistoryPeriod: function (e) {
    var days = Number(e.currentTarget.dataset.days);
    if (!days || days === this.data.historyDays) return;
    this.setData({ historyDays: days, historyLoaded: false });
    this.loadHistory();
  },

  // ── 编辑数量与成本 ────────────────────────────────────

  startEdit: function (e) { this.setData({ editingItemId: e.currentTarget.dataset.id }); },

  _scheduleItemSave: function (itemId) {
    var self = this;
    if (!this._itemSaveTimers) this._itemSaveTimers = {};
    if (!this._pendingItemSaves) this._pendingItemSaves = {};
    if (this._itemSaveTimers[itemId]) clearTimeout(this._itemSaveTimers[itemId]);
    this._pendingItemSaves[itemId] = true;
    this._itemSaveTimers[itemId] = setTimeout(function () {
      delete self._itemSaveTimers[itemId];
      self._commitItemSave(itemId);
    }, 350);
  },

  _commitItemSave: function (itemId) {
    var list = this.data.listData;
    if (!list) {
      if (this._pendingItemSaves) delete this._pendingItemSaves[itemId];
      return Promise.resolve();
    }
    var idx = this._findItemIndex(list.items, itemId);
    if (idx < 0) {
      if (this._pendingItemSaves) delete this._pendingItemSaves[itemId];
      return Promise.resolve();
    }
    var item = list.items[idx];
    if (this._pendingItemSaves) delete this._pendingItemSaves[itemId];
    var self = this;
    return app.request({
      url: '/purchase/item/' + itemId,
      method: 'PUT',
      data: { actual_qty: item.actual_qty, actual_unit_cost: item.actual_unit_cost }
    }).catch(function (err) {
      wx.showToast({ title: (err && err.body && err.body.detail) || '数量保存失败，已恢复服务端数据', icon: 'none' });
      self.loadList();
    });
  },

  _flushPendingSaves: function () {
    var self = this;
    var timers = this._itemSaveTimers || {};
    var pending = this._pendingItemSaves || {};
    var ids = Object.keys(pending);
    ids.forEach(function (id) {
      if (timers[id]) { clearTimeout(timers[id]); delete timers[id]; }
    });
    if (!ids.length) return Promise.resolve();
    return Promise.all(ids.map(function (id) { return self._commitItemSave(id); }));
  },

  editQty: function (e) {
    var itemId = e.currentTarget.dataset.id;
    var num = parseFloat(e.detail.value);
    if (!isFinite(num) || num < 0) num = 0;
    var list = this.data.listData; if (!list) return;
    var idx = this._findItemIndex(list.items, itemId); if (idx < 0) return;
    var items = list.items.slice();
    var item = Object.assign({}, items[idx], { actual_qty: num });
    item.actual_subtotal = money(num * item.actual_unit_cost);
    item.deviation_percent = item.recommended_qty > 0 ? Math.round((num - item.recommended_qty) / item.recommended_qty * 100) : 0;
    item.deviation_tone = item.deviation_percent > 0 ? 'up' : (item.deviation_percent < 0 ? 'down' : 'flat');
    items[idx] = item;
    var total = this._recomputeTotal(items);
    this.setData({ 'listData.items': items, 'listData.total_actual_cost': total, 'listData.total_actual_cost_text': fmtMoney(total) });
    this._scheduleItemSave(itemId);
  },

  editCost: function (e) {
    var itemId = e.currentTarget.dataset.id;
    var raw = e.detail.value != null ? String(e.detail.value) : '';
    var num = parseNonNegInput(raw);
    var list = this.data.listData; if (!list) return;
    var idx = this._findItemIndex(list.items, itemId); if (idx < 0) return;
    var items = list.items.slice();
    var item = Object.assign({}, items[idx], { actual_unit_cost_input: raw, actual_unit_cost: num });
    item.actual_subtotal = money(item.actual_qty * num);
    items[idx] = item;
    var total = this._recomputeTotal(items);
    this.setData({ 'listData.items': items, 'listData.total_actual_cost': total, 'listData.total_actual_cost_text': fmtMoney(total) });
  },

  saveItem: function (e) {
    var itemId = e.currentTarget.dataset.id;
    var field = e.currentTarget.dataset.field;
    var raw = e.detail.value != null ? String(e.detail.value).trim() : '';
    var num = parseFloat(raw);
    if (!raw || !/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(raw) || !isFinite(num) || num < 0) {
      wx.showToast({ title: field === 'cost' ? '请输入有效单价' : '数量和单价不能为负数', icon: 'none' });
      this.loadList();
      return;
    }
    if (this.data.submitting) return;
    if (this._itemSaveTimers && this._itemSaveTimers[itemId]) {
      clearTimeout(this._itemSaveTimers[itemId]);
      delete this._itemSaveTimers[itemId];
    }
    if (this._pendingItemSaves) delete this._pendingItemSaves[itemId];
    var list = this.data.listData; if (!list) return;
    var idx = this._findItemIndex(list.items, itemId); if (idx < 0) return;
    var items = list.items.slice();
    var item = Object.assign({}, items[idx]);
    if (field === 'qty') item.actual_qty = num;
    else if (field === 'cost') {
      item.actual_unit_cost = num;
      item.actual_unit_cost_input = String(num);
    }
    item.actual_subtotal = money(item.actual_qty * item.actual_unit_cost);
    items[idx] = item;
    var apiData = { actual_qty: item.actual_qty, actual_unit_cost: item.actual_unit_cost };
    var total = this._recomputeTotal(items);
    this.setData({ 'listData.items': items, 'listData.total_actual_cost': total, 'listData.total_actual_cost_text': fmtMoney(total), editingItemId: '', submitting: true });
    var self = this;
    app.request({ url: '/purchase/item/' + itemId, method: 'PUT', data: apiData }).then(function () {
      self.setData({ submitting: false });
    }).catch(function (err) {
      self.setData({ submitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '保存失败，已恢复服务端数据', icon: 'none' });
      self.loadList();
    });
  },

  _recomputeTotal: function (items) {
    items = items || (this.data.listData && this.data.listData.items) || [];
    var total = 0;
    for (var i = 0; i < items.length; i++) { if (items[i].status !== 'cancelled') total += Number(items[i].actual_subtotal) || 0; }
    return money(total);
  },

  cancelItem: function (e) {
    var itemId = e.currentTarget.dataset.id, self = this;
    if (this.data.submitting) return;
    var list = this.data.listData;
    var item = (list && list.items || []).filter(function (it) { return it.item_id === itemId; })[0];
    ui.danger({
      title: '取消采购',
      content: '确认取消' + (item && item.product_name ? '「' + item.product_name + '」' : '该采购项') + '？',
      consequence: '取消后这一项不再计入本单采购额，今日清单里也不会再提醒进货。',
      confirmText: '取消这一项'
    }).then(function (ok) {
      if (!ok) return;
      self.setData({ submitting: true });
      app.request({ url: '/purchase/item/' + itemId, method: 'DELETE' }).then(function () { self.setData({ submitting: false }); wx.showToast({ title: '已取消', icon: 'none' }); self.loadList(); }).catch(function (err) { self.setData({ submitting: false }); wx.showToast({ title: (err.body && err.body.detail) || '取消失败', icon: 'none' }); self.loadList(); });
    });
  },

  // ── 供应商选择 ────────────────────────────────────────

  pickSupplier: function (e) {
    this.setData({ showSupplierPicker: true, supplierPickItemId: e.currentTarget.dataset.id });
  },

  selectSupplier: function (e) {
    if (this.data.submitting) return;
    var supplierId = e.currentTarget.dataset.id;
    var supplierName = e.currentTarget.dataset.name;
    var itemId = this.data.supplierPickItemId;
    var list = this.data.listData; if (!list) return;
    var idx = this._findItemIndex(list.items, itemId); if (idx < 0) return;
    this.setData({ ['listData.items[' + idx + '].supplier_id']: supplierId, ['listData.items[' + idx + '].supplier_name']: supplierName, showSupplierPicker: false, submitting: true });
    var self = this;
    app.request({ url: '/purchase/item/' + itemId, method: 'PUT', data: { supplier_id: supplierId } }).then(function () {
      self.setData({ submitting: false });
    }).catch(function (err) { self.setData({ submitting: false }); wx.showToast({ title: (err.body && err.body.detail) || '供应商保存失败', icon: 'none' }); self.loadList(); });
  },

  closeSupplierPicker: function () { this.setData({ showSupplierPicker: false }); },

  // ── 到货验收 ──────────────────────────────────────────

  enterAcceptance: function () {
    this._flushPendingSaves();
    var list = this.data.listData;
    if (!list) return;
    var acc = {};
    list.items.forEach(function (item) {
      if (item.status === 'cancelled') return;
      // QA-07：毛重预填=净重预填（同取到货数量）。此前毛重=0/空、净重=数量，
      // 后端校验「净重不能大于毛重」必 422，默认值本身就交不上去。
      var prefilledWeight = item.net_weight || item.actual_qty;
      acc[item.item_id] = {
        arrival_qty: item.actual_qty, accepted_qty: item.actual_qty,
        shortage_qty: 0, damaged_qty: 0, rejected_qty: 0, returned_qty: 0, replenish_qty: 0,
        package_count: item.package_count || 0,
        gross_weight: prefilledWeight, tare_weight: 0,
        net_weight: prefilledWeight, actual_unit_cost: item.actual_unit_cost,
        gross_weight_input: prefilledWeight ? String(prefilledWeight) : '',
        tare_weight_input: '',
        net_weight_input: prefilledWeight ? String(prefilledWeight) : '',
        shortage_qty_input: '',
        damaged_qty_input: '',
        rejected_qty_input: '',
        returned_qty_input: '',
        actual_unit_cost_input: item.actual_unit_cost ? String(item.actual_unit_cost) : '',
        quality_ok: true, acceptance_notes: ''
      };
    });
    this.setData({ acceptanceMode: true, acceptanceItems: acc, acceptanceError: '', currentStep: 1 });
  },

  exitAcceptance: function () {
    this.setData({
      acceptanceMode: false,
      acceptanceError: '',
      currentStep: this._calcCurrentStep(this.data.listData, false)
    });
  },

  editAcceptanceField: function (e) {
    var itemId = e.currentTarget.dataset.id;
    var field = e.currentTarget.dataset.field;
    var raw = e.detail.value != null ? String(e.detail.value) : '';
    var val = parseNonNegInput(raw);
    var acc = Object.assign({}, this.data.acceptanceItems || {});
    var row = Object.assign({}, acc[itemId] || {});
    row[field] = val;
    if (field !== 'arrival_qty' && field !== 'accepted_qty') {
      row[field + '_input'] = raw;
    }
    // 净重自动计算: 毛重 - 皮重
    if (field === 'gross_weight' || field === 'tare_weight') {
      var g = Number(row.gross_weight) || 0;
      var t = Number(row.tare_weight) || 0;
      row.net_weight = Math.max(0, Math.round((g - t) * 1000) / 1000);
      row.net_weight_input = row.net_weight > 0
        ? String(row.net_weight)
        : (String(row.gross_weight_input || '').trim() === '' && String(row.tare_weight_input || '').trim() === '' ? '' : '0');
      row.accepted_qty = row.net_weight;
    }
    acc[itemId] = row;
    this.setData({ acceptanceItems: acc });
  },

  blurAcceptanceField: function (e) {
    var itemId = e.currentTarget.dataset.id;
    var field = e.currentTarget.dataset.field;
    var acc = Object.assign({}, this.data.acceptanceItems || {});
    var row = Object.assign({}, acc[itemId] || {});
    var raw = e.detail && e.detail.value != null ? String(e.detail.value) : String(row[field + '_input'] || '');
    var trimmed = raw.trim();
    var val = parseNonNegInput(trimmed);
    row[field] = val;
    row[field + '_input'] = trimmed === '' ? '' : String(val);
    if (field === 'gross_weight' || field === 'tare_weight') {
      var g = Number(row.gross_weight) || 0;
      var t = Number(row.tare_weight) || 0;
      row.net_weight = Math.max(0, Math.round((g - t) * 1000) / 1000);
      row.net_weight_input = row.net_weight > 0
        ? String(row.net_weight)
        : (String(row.gross_weight_input || '').trim() === '' && String(row.tare_weight_input || '').trim() === '' ? '' : '0');
      row.accepted_qty = row.net_weight;
    }
    acc[itemId] = row;
    this.setData({ acceptanceItems: acc });
  },

  editAcceptanceStr: function (e) {
    var itemId = e.currentTarget.dataset.id;
    var field = e.currentTarget.dataset.field;
    var acc = Object.assign({}, this.data.acceptanceItems || {});
    var row = Object.assign({}, acc[itemId] || {});
    row[field] = e.detail.value || '';
    acc[itemId] = row;
    this.setData({ acceptanceItems: acc });
  },

  toggleQuality: function (e) {
    var itemId = e.currentTarget.dataset.id;
    var acc = Object.assign({}, this.data.acceptanceItems || {});
    var row = Object.assign({ quality_ok: true }, acc[itemId] || {});
    row.quality_ok = !row.quality_ok;
    acc[itemId] = row;
    this.setData({ acceptanceItems: acc });
  },

  submitAcceptance: function () {
    var self = this, list = this.data.listData;
    if (!list || this.data.submitting) return;
    var items = [];
    var acc = this.data.acceptanceItems;
    var invalidName = '';
    list.items.forEach(function (item) {
      if (item.status === 'cancelled') return;
      var a = acc[item.item_id] || {};
      var arrivalQty = hasValue(a.arrival_qty) ? Number(a.arrival_qty) : Number(item.actual_qty);
      var acceptedQty = hasValue(a.accepted_qty) ? Number(a.accepted_qty) : Number(item.actual_qty);
      if (!isFinite(arrivalQty) || !isFinite(acceptedQty) || arrivalQty < 0 || acceptedQty < 0 || acceptedQty > arrivalQty) invalidName = invalidName || item.product_name;
      items.push({
        item_id: item.item_id, arrival_qty: arrivalQty,
        accepted_qty: acceptedQty,
        shortage_qty: hasValue(a.shortage_qty) ? Number(a.shortage_qty) : 0,
        damaged_qty: hasValue(a.damaged_qty) ? Number(a.damaged_qty) : 0,
        rejected_qty: hasValue(a.rejected_qty) ? Number(a.rejected_qty) : 0,
        returned_qty: hasValue(a.returned_qty) ? Number(a.returned_qty) : 0,
        replenish_qty: hasValue(a.replenish_qty) ? Number(a.replenish_qty) : 0,
        package_count: hasValue(a.package_count) ? Number(a.package_count) : null,
        gross_weight: hasValue(a.gross_weight) ? Number(a.gross_weight) : null,
        tare_weight: hasValue(a.tare_weight) ? Number(a.tare_weight) : null,
        net_weight: hasValue(a.net_weight) ? Number(a.net_weight) : null,
        actual_unit_cost: hasValue(a.actual_unit_cost) ? Number(a.actual_unit_cost) : item.actual_unit_cost,
        quality_ok: a.quality_ok !== false,
        acceptance_notes: a.acceptance_notes || ''
      });
    });
    if (invalidName) { wx.showToast({ title: invalidName + '的合格数量不能大于到货数量', icon: 'none' }); return; }
    this.setData({ submitting: true });
    app.request({ url: '/purchase/' + list.list_id + '/acceptance', method: 'POST', data: { items: items, notes: '' } })
      .then(function () {
        return app.request({ url: '/purchase/' + list.list_id + '/acceptance/confirm', method: 'POST', data: {} });
      }).then(function (result) {
        var decorated = Object.assign({}, result || {}, { total_actual_cost_text: fmtMoney(result && result.total_actual_cost) });
        self.setData({ submitting: false, confirmed: true, confirmResult: decorated, acceptanceMode: false, acceptanceError: '' });
        wx.showToast({ title: '验收并入库完成', icon: 'success' });
        self.loadList();
      }).catch(function (err) {
        // QA-07：失败必须留在验收表单。此前 catch 里调 loadList 会重置
        // acceptanceMode 把弹层关掉，与成功态几乎无差别，摊主误以为已入库。
        // 现改为：弹层保持打开、表单内容保留、行内+toast 展示后端错误文案，改后可直接重试。
        self.setData({ submitting: false });
        var detail = err && err.body && (err.body.detail || err.body.message);
        if (typeof detail !== 'string') detail = '';
        // 后端 pydantic 校验错误带「Value error, 」前缀，展示给摊主前剥掉
        detail = detail.replace(/^Value error,\s*/, '');
        var msg = detail || '验收未完成，请核对毛重/净重后再试';
        self.setData({ acceptanceError: msg });
        wx.showToast({ title: msg, icon: 'none', duration: 3000 });
      });
  },

  // ── 确认入库（跳过验收的快速通道）─────────────────────

  confirmPurchase: function () {
    var self = this;
    if (this.data.submitting || !this.data.listData) return;
    // If in acceptance mode, use the acceptance flow
    if (this.data.acceptanceMode) { this.submitAcceptance(); return; }
    // P2：已入库/已完成清单不允许再次确认入库（底部按钮已隐藏，此处兜底拦掉接口调用）。
    // 静默返回，不弹 toast（按钮隐藏后正常路径到不了这里）。
    var listStatus = this.data.listData.status;
    if (listStatus === 'stored' || listStatus === 'completed') return;
    var self = this;
    this.setData({ submitting: true });
    this._flushPendingSaves().then(function () {
      return app.request({ url: '/purchase/' + self.data.listData.list_id + '/confirm', method: 'POST', data: {} });
    }).then(function (data) {
        var result = Object.assign({}, data || {}, { total_actual_cost_text: fmtMoney(data && data.total_actual_cost) });
        self.setData({ submitting: false, confirmed: true, confirmResult: result });
        self.loadList();
      })
      .catch(function (err) {
        self.setData({ submitting: false });
        // H2：区分网络/业务错误，确认入库失败不再静默
        var isNet = err && err.type === 'network_error';
        wx.showToast({ title: isNet ? '网络异常，请检查网络后重试' : ((err.body && err.body.detail) || '确认入库失败'), icon: 'none' });
      });
  },

  // ── 供应商付款 ────────────────────────────────────────

  openPayment: function () {
    var list = this.data.listData; if (!list) return;
    // 多供应商清单不能把整单金额默认付给某一个供应商。
    // 每次打开付款弹窗生成新的幂等键；本次会话内重试复用同一键，
    // 后端命中的话会返回原付款记录，避免弱网下用户重复点击造成重复付款。
    this.setData({
      showPayment: true, paymentSupplierId: '', paymentSupplierName: '',
      paymentAmount: 0, paymentAmountInput: '', paymentNote: '', paymentPayableIds: [],
      paymentIdempotencyKey: 'pay-' + Date.now() + '-' + Math.floor(Math.random() * 1000000),
    });
    this.loadSuppliers();
  },

  closePayment: function () { this.setData({ showPayment: false }); },

  pickPaymentSupplier: function (e) {
    var supplierId = e.currentTarget.dataset.id;
    var amount = 0;
    var list = this.data.listData;
    if (list) {
      list.items.forEach(function (item) {
        if (item.supplier_id === supplierId && item.status !== 'cancelled') amount += Number(item.actual_subtotal) || 0;
      });
    }
    var initAmt = money(amount);
    var self = this;
    this.setData({
      paymentSupplierId: supplierId,
      paymentSupplierName: e.currentTarget.dataset.name,
      paymentAmount: initAmt,
      paymentAmountInput: initAmt > 0 ? String(initAmt) : '',
      paymentPayableIds: []
    });
    app.request({ url: '/accounts/supplier/' + supplierId + '/statement' }).then(function (data) {
      if (self.data.paymentSupplierId !== supplierId) return;
      var openRows = (data.items || []).filter(function (row) {
        return row.direction === 'purchase' && Number(row.remaining_amount) > 0;
      });
      var ids = openRows.map(function (row) { return row.id; });
      var remaining = openRows.reduce(function (sum, row) { return sum + Number(row.remaining_amount || 0); }, 0);
      var remAmt = money(remaining);
      self.setData({
        paymentPayableIds: ids,
        paymentAmount: remAmt,
        paymentAmountInput: remAmt > 0 ? String(remAmt) : ''
      });
    }).catch(function () {
      if (self.data.paymentSupplierId !== supplierId) return;
      // 修复（MOD-36①）：对账单拉取失败曾静默吞掉——payable_ids 保持 []，
      // 用户按建议金额提交必 422。失败时提示改手动输入。
      wx.showToast({ title: '应付账款明细获取失败，请手动输入金额', icon: 'none', duration: 2500 });
    });
  },

  editPaymentAmount: function (e) {
    var raw = e.detail.value != null ? String(e.detail.value) : '';
    this.setData({ paymentAmountInput: raw, paymentAmount: parseNonNegInput(raw) });
  },
  blurPaymentAmount: function (e) {
    var raw = e && e.detail && e.detail.value != null ? String(e.detail.value) : String(this.data.paymentAmountInput || '');
    var trimmed = raw.trim();
    var val = parseNonNegInput(trimmed);
    this.setData({
      paymentAmount: val,
      paymentAmountInput: trimmed === '' ? '' : String(val)
    });
  },
  editPaymentNote: function (e) { this.setData({ paymentNote: e.detail.value || '' }); },
  selectPaymentMethod: function (e) { this.setData({ paymentMethod: e.currentTarget.dataset.method }); },

  submitPayment: function () {
    var self = this;
    if (this.data.paymentSubmitting) return;
    if (!this.data.paymentSupplierId) { wx.showToast({ title: '请选择供应商', icon: 'none' }); return; }
    var amtRaw = String(this.data.paymentAmountInput || '').trim();
    if (amtRaw && !/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(amtRaw)) { wx.showToast({ title: '请输入有效金额', icon: 'none' }); return; }
    if (!this.data.paymentAmount || this.data.paymentAmount <= 0) { wx.showToast({ title: '请输入金额', icon: 'none' }); return; }
    // 修复（MOD-36②）：schema 对 payable_ids 有 min_length=1，空数组提交必 422
    // 且 accounts 层更友好的 400 兜底不可达——前置拦截给可操作提示
    if (!this.data.paymentPayableIds || !this.data.paymentPayableIds.length) {
      wx.showToast({ title: '该供应商暂无未清应付账款，无需付款', icon: 'none' });
      return;
    }
    this.setData({ paymentSubmitting: true });
    // silentError：422/400 由本页 catch 呈现，避免 app 层双重提示
    app.request({ url: '/accounts/supplier-payment', method: 'POST', silentError: true, data: {
      supplier_id: this.data.paymentSupplierId, payable_ids: this.data.paymentPayableIds, amount: this.data.paymentAmount,
      method: this.data.paymentMethod, note: this.data.paymentNote,
      // 幂等键：弱网下用户主动二次点击不会产生重复付款流水
      idempotency_key: this.data.paymentIdempotencyKey
    }}).then(function () {
      self.setData({ paymentSubmitting: false, showPayment: false });
      wx.showToast({ title: '付款成功', icon: 'success' });
      self.loadSuppliers();
      self.loadList();
    }).catch(function (err) {
      self.setData({ paymentSubmitting: false });
      // 修复（MOD-36③）：422 的 detail 是数组，直接塞 title 呈现乱码——
      // 取首条或拼接成可读字符串
      var detail = err && err.body && err.body.detail;
      var msg;
      if (Array.isArray(detail)) {
        msg = detail.map(function (d) { return (d && d.msg) || String(d); }).join('；');
      } else {
        msg = detail || err && err.message || '';
      }
      wx.showToast({ title: msg || '付款失败', icon: 'none', duration: 3000 });
    });
  },

  // ── 对账单 ────────────────────────────────────────────

  _loadStatement: function (supplierId) {
    var self = this;
    if (!supplierId) return Promise.resolve(false);
    wx.showLoading({ title: '加载对账单...' });
    return app.request({ url: '/accounts/supplier/' + supplierId + '/statement' }).then(function (data) {
      wx.hideLoading();
      self.setData({ showStatement: true, statementData: data, statementSupplierId: supplierId });
      return true;
    }).catch(function (err) {
      wx.hideLoading();
      wx.showToast({ title: (err.body && err.body.detail) || '对账单加载失败', icon: 'none' });
      return false;
    });
  },

  openStatement: function (e) {
    return this._loadStatement(e.currentTarget.dataset.id);
  },

  closeStatement: function () { this.setData({ showStatement: false, statementData: null }); },

  // ── 退货 ──────────────────────────────────────────────

  openReturn: function (e) {
    var itemId = e.currentTarget.dataset.id;
    var list = this.data.listData; if (!list) return;
    var idx = this._findItemIndex(list.items, itemId); if (idx < 0) return;
    var item = list.items[idx];
    // 修复（MOD-27）：默认可退量 = 已验收量 - 已退量（后端允许多次部分退货，
    // 可退量=accepted_qty-returned_qty）——原默认 accepted_qty 对部分退过货的
    // 项必超可退量，提交必得 400「退货量X超过可退量Y」
    var accepted = Number(item.accepted_qty) || 0;
    var returned = Number(item.returned_qty) || 0;
    var returnable = Math.max(0, accepted - returned);
    this.setData({
      showReturn: true,
      returnItemId: itemId,
      returnReason: '',
      returnQty: returnable,
      returnQtyInput: returnable > 0 ? String(returnable) : ''
    });
  },

  closeReturn: function () { this.setData({ showReturn: false }); },
  editReturnReason: function (e) { this.setData({ returnReason: e.detail.value || '' }); },
  editReturnQty: function (e) {
    var raw = e.detail.value != null ? String(e.detail.value) : '';
    this.setData({ returnQtyInput: raw, returnQty: parseNonNegInput(raw) });
  },
  blurReturnQty: function (e) {
    var raw = e && e.detail && e.detail.value != null ? String(e.detail.value) : String(this.data.returnQtyInput || '');
    var trimmed = raw.trim();
    var val = parseNonNegInput(trimmed);
    this.setData({
      returnQty: val,
      returnQtyInput: trimmed === '' ? '' : String(val)
    });
  },

  submitReturn: function () {
    var self = this;
    if (this.data.returnSubmitting) return;
    if (!this.data.returnReason.trim()) { wx.showToast({ title: '请填写退货原因', icon: 'none' }); return; }
    var qtyRaw = String(this.data.returnQtyInput || '').trim();
    if (qtyRaw && !/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(qtyRaw)) { wx.showToast({ title: '请输入有效退货数量', icon: 'none' }); return; }
    if (!this.data.returnQty || this.data.returnQty <= 0) { wx.showToast({ title: '请输入退货数量', icon: 'none' }); return; }
    this.setData({ returnSubmitting: true });
    app.request({ url: '/purchase/items/' + this.data.returnItemId + '/return', method: 'POST', data: {
      item_id: this.data.returnItemId, return_qty: this.data.returnQty,
      reason: this.data.returnReason, offset_payable: true
    }}).then(function () {
      self.setData({ returnSubmitting: false, showReturn: false });
      wx.showToast({ title: '退货完成', icon: 'success' }); self.loadList();
    }).catch(function (err) {
      self.setData({ returnSubmitting: false });
      wx.showToast({ title: (err && err.body && err.body.detail) || '退货失败', icon: 'none' });
    });
  },

  // ── 导航 ──────────────────────────────────────────────

  // 流程分段导航（①要进什么/②货到验收/③钱货两清）：点击平滑滚动到对应段锚点
  onStepChange: function (e) {
    var step = typeof e.detail.current === 'number' ? e.detail.current : Number(e.currentTarget.dataset.step || 0);
    this.setData({ currentStep: step });
    var stages = ['a', 'b', 'c'];
    this.scrollToStage({ currentTarget: { dataset: { stage: stages[step] || 'a' } } });
  },

  scrollToStage: function (e) {
    var stage = e.currentTarget.dataset.stage;
    if (!stage) return;
    var stepMap = { a: 0, b: 1, c: 2 };
    if (stepMap[stage] !== undefined) {
      this.setData({ currentStep: stepMap[stage] });
    }
    var q = wx.createSelectorQuery();
    q.select('#stage-' + stage).boundingClientRect();
    q.selectViewport().scrollOffset();
    q.exec(function (res) {
      var rect = res && res[0], vp = res && res[1];
      if (!rect || !vp) {
        // 无清单时 B/C 段尚不存在，引导回阶段A
        if (stage !== 'a') wx.showToast({ title: '先在「要进什么」生成今日采购单', icon: 'none' });
        return;
      }
      wx.pageScrollTo({ scrollTop: Math.max(0, vp.scrollTop + rect.top - 96), duration: 300 });
    });
  },

  // ── 供货商微信订单导出与分享 ──────────────────────────
  copySupplierOrder: function () {
    var list = this.data.listData;
    if (!list || !list.items || !list.items.length) {
      wx.showToast({ title: '采购清单为空', icon: 'none' });
      return;
    }
    var haptic = require('../../utils/haptic');
    haptic.light();
    var stallName = (app.globalData.merchant && app.globalData.merchant.name) || app.globalData.merchantName || '千摊智脑商户';
    var d = new Date();
    var dateStr = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
    var lines = [];
    lines.push('【采购订货单】 ' + dateStr);
    lines.push('摊位：' + stallName);
    lines.push('------------------------');

    var validItems = list.items.filter(function (it) { return it.status !== 'cancelled'; });
    if (!validItems.length) {
      wx.showToast({ title: '清单内无有效采购项', icon: 'none' });
      return;
    }

    var grouped = {};
    validItems.forEach(function (it) {
      var sName = it.supplier_name || '统一供货商';
      if (!grouped[sName]) grouped[sName] = [];
      grouped[sName].push(it);
    });

    var count = 0;
    var keys = Object.keys(grouped);
    keys.forEach(function (sup) {
      if (keys.length > 1) {
        lines.push('【供货商: ' + sup + '】');
      }
      grouped[sup].forEach(function (it) {
        count++;
        var qty = it.actual_qty !== undefined && it.actual_qty !== null ? it.actual_qty : it.recommended_qty;
        var unit = it.unit || '斤';
        var priceStr = it.actual_unit_cost ? (' (预估 ¥' + it.actual_unit_cost + '/' + unit + ')') : '';
        lines.push(count + '. ' + it.product_name + ' ' + qty + unit + priceStr);
      });
    });

    lines.push('------------------------');
    lines.push('共计 ' + count + ' 项 · 预估总额: ¥' + (list.total_actual_cost_text || '0.00'));
    lines.push('（由千摊智脑自动生成，请供应商核对备货发货）');

    var text = lines.join('\n');
    wx.setClipboardData({
      data: text,
      success: function () {
        ui.alert({
          title: '订货单已复制到剪贴板',
          content: '已为您整理好格式，可直接切换到微信粘贴发给供货商。\n\n预览：\n' + text.substring(0, 120) + (text.length > 120 ? '...' : ''),
          confirmText: '好，去微信发'
        });
      }
    });
  },

  onShareAppMessage: function () {
    var stallName = (app.globalData.merchant && app.globalData.merchant.name) || app.globalData.merchantName || '千摊智脑';
    var count = (this.data.listData && this.data.listData.items) ? this.data.listData.items.length : 0;
    return {
      title: '【采购订货单】' + stallName + ' 共 ' + count + ' 项待备货',
      path: '/pages/purchase/purchase'
    };
  },

  viewInventory: function () { wx.switchTab({ url: '/pages/inventory/inventory' }); },
  goHome: function () { wx.switchTab({ url: '/pages/index/index' }); },
  goSupplier: function () { wx.navigateTo({ url: '/pages/supplier/supplier' }); },
});
