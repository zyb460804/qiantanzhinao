/** 库存盘点页面 — 核对实际库存，校准库存账本 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');
var TimeFormat = require('../../utils/time-format');

/** 离线盘点提交队列的本地存储键。 */
var OFFLINE_QUEUE_KEY = 'qt_stocktake_queue';
/** 历史列表每页条数（与后端默认 limit 对齐）。 */
var HISTORY_PAGE_SIZE = 10;
// R2 G4：分区配置本机缓存键（由摊位设置页写入，本页零新增请求）。
var ZONE_CONFIG_KEY = 'qt_zone_config';

Page({
  behaviors: [skinBehavior],
  stopMaskTap: function () {},

  data: {
    activeTab: 'stocktake',
    skinClass: '',
    loading: false,
    restoring: false,
    sessionId: null,
    stocktakeItems: [],
    submittedMap: {},
    completed: false,
    result: null,
    historyList: [],
    // 历史分页与详情相关
    historyPage: 1,
    historyHasMore: true,
    historyLoadingMore: false,
    expandedHistoryId: null,
    historyDetailCache: {},
    historyDetailLoading: false,
    progressCount: 0,
    totalVariance: 0,
    lossAmount: 0,
    notes: '',
    reasons: [
      { key: 'natural_loss', label: '自然损耗' },
      { key: 'unrecorded_sale', label: '漏记销售' },
      { key: 'weighing_error', label: '称重误差' },
      { key: 'theft', label: '丢失' },
      { key: 'unknown', label: '未知' },
    ],
    submitting: false,
    completing: false,
    progressPercent: 0,
    blindMode: false,
    showAdjustReport: false,
    adjustTimeText: '',
    // R2 G4：按区盘点（纯前端过滤，不改提交结构 / 断点续盘）
    zones: [], zoneAssignments: {}, zoneChips: [], zoneFilter: '', zoneVisibleCount: 0,
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function () {
    // 页面加载，不自动开始盘点
  },

  onShow: function () {
    if (!PermissionGate.guard('inventory_adjust')) return;
    var self = this;
    this.applySkinClass(app.resolveSkin());
    this.loadZoneConfig();
    if (this.data.activeTab === 'history') {
      this.loadHistory(false);
    } else if (!this.data.sessionId && !this.data.completed) {
      this.loadCurrentStocktake().then(function () {
        // 恢复会话后，尝试把离线缓存的未同步项推到服务端。
        self._flushPendingSubmits();
      }).catch(function () {});
    } else if (this.data.sessionId) {
      // 已有会话，直接重试离线队列。
      this._flushPendingSubmits();
    }
  },

  onPullDownRefresh: function () {
    var self = this;
    if (this.data.activeTab === 'history') {
      this.loadHistory(false).then(function () {
        wx.stopPullDownRefresh();
      }).catch(function () {
        wx.stopPullDownRefresh();
      });
    } else {
      this.loadCurrentStocktake().then(function () {
        wx.stopPullDownRefresh();
      }).catch(function () {
        wx.stopPullDownRefresh();
      });
    }
  },

  // 触底加载更多历史
  onReachBottom: function () {
    if (this.data.activeTab !== 'history') return;
    this.loadHistory(true);
  },

  // WXML "加载更多" 链接的 tap handler（bindtap 只能传 event，需包装）
  loadMoreHistory: function () {
    this.loadHistory(true);
  },

  switchTab: function (event) {
    var self = this;
    var tab = event.currentTarget.dataset.tab;
    // P1 修复：盘点进行中切 Tab 时不再强制取消。后端 in_progress 会话长期保留，
    // 已提交项已持久化；下次切回时 onShow 自动恢复。仅提示用户先保存未提交数据。
    if (this.data.sessionId && !this.data.completed && tab !== 'stocktake') {
      ui.confirm({
        title: '暂停盘点？',
        content: '当前盘点进度会保留，可随时切回继续。未提交的数据建议先保存。',
        confirmText: '暂停并切换',
        cancelText: '留在这里'
      }).then(function (ok) {
        if (!ok) return;
        self.setData({ activeTab: tab });
        if (tab === 'history') self.loadHistory(false);
      });
      return;
    }
    this.setData({ activeTab: tab });
    if (tab === 'history') {
      this.loadHistory(false);
    }
  },


  // ── 开始盘点 ─────────────────────────────────────────

  // ── R2 G4 · 按区盘点（纯前端过滤，不改提交结构 / 断点续盘）──

  /** 从本机缓存读分区配置（零请求）；缺省 / 脏数据一律降级为空值。 */
  loadZoneConfig: function () {
    var self = this;
    var cfg = {};
    try { cfg = wx.getStorageSync(ZONE_CONFIG_KEY) || {}; } catch (e) { cfg = {}; }
    var zones = [];
    if (cfg && Array.isArray(cfg.zones)) {
      zones = cfg.zones.filter(function (z) {
        return z && typeof z.id === 'string' && z.id && typeof z.name === 'string' && z.name;
      }).map(function (z) { return { id: z.id, name: z.name }; });
    }
    var assignments = {};
    if (cfg && cfg.zone_assignments && typeof cfg.zone_assignments === 'object'
        && !Array.isArray(cfg.zone_assignments)) {
      assignments = cfg.zone_assignments;
    }
    // G4 补充：分区只由摊位设置页写缓存（权威源在后端 preferences），换设备 /
    // 员工设备缓存为空时按区盘点会静默消失。缓存无分区时惰性拉一次 preferences
    // 回填缓存后重刷（每次进页至多尝试一次，失败静默沿用空分区态）。
    if (!zones.length && !this._zoneSyncTried) {
      this._zoneSyncTried = true;
      app.request({ url: '/auth/me/preferences', silentError: true }).then(function (prefs) {
        if (!prefs) return;
        var z = Array.isArray(prefs.zones) ? prefs.zones : [];
        var a = (prefs.zone_assignments && typeof prefs.zone_assignments === 'object'
          && !Array.isArray(prefs.zone_assignments)) ? prefs.zone_assignments : {};
        try { wx.setStorageSync(ZONE_CONFIG_KEY, { zones: z, zone_assignments: a }); } catch (e) {}
        self.loadZoneConfig();
      }).catch(function () { /* 回填失败静默：沿用空分区态，可去摊位设置页配置 */ });
    }
    var chips = [{ id: '', name: '全部', _key: 'all' }].concat(zones.map(function (z) {
      return { id: z.id, name: z.name, _key: z.id };
    }));
    var filter = this.data.zoneFilter || '';
    var ids = zones.map(function (z) { return z.id; });
    if (filter && ids.indexOf(filter) < 0) filter = '';
    self.setData({
      zones: zones, zoneAssignments: assignments,
      zoneChips: chips, zoneFilter: filter,
    }, function () { self._applyZoneVisibility(); });
  },

  /**
   * 按区盘点 = 只给非选中分区的项打 _zoneHidden 显示标记。
   * 不改变 stocktakeItems 的长度 / 顺序 / index，所有提交 / 完成 /
   * 断点续盘逻辑（用全量 index）零改动；仅新增布尔字段用于渲染。
   */
  _applyZoneVisibility: function () {
    var zf = this.data.zoneFilter;
    var za = this.data.zoneAssignments || {};
    var visible = 0;
    var items = (this.data.stocktakeItems || []).map(function (it) {
      var hidden = !!zf && za[String(it.product_id)] !== zf;
      if (!hidden) visible += 1;
      return Object.assign({}, it, { _zoneHidden: hidden });
    });
    this.setData({ stocktakeItems: items, zoneVisibleCount: visible });
  },

  changeZoneFilter: function (e) {
    var self = this;
    self.setData({ zoneFilter: e.currentTarget.dataset.zone || '' }, function () { self._applyZoneVisibility(); });
  },

  _applySessionData: function (data) {
    var self = this;
    var submittedMap = {};
    var items = ((data && data.items) || []).map(function (item) {
      var submitted = item.submitted === true || item.actual_qty !== null && item.actual_qty !== undefined;
      var variance = item.variance === null || item.variance === undefined ? null : Number(item.variance);
      var reason = item.variance_reason || '';
      if (submitted) {
        submittedMap[item.product_id] = {
          actual_qty: Number(item.actual_qty),
          variance: variance,
          reason: reason,
          item_id: item.item_id,
        };
      }
      var bookQty = Number(item.book_qty != null ? item.book_qty : (item.system_qty != null ? item.system_qty : item.system_stock)) || 0;
      return {
        item_id: item.item_id,
        product_id: item.product_id,
        product_name: item.product_name,
        unit: item.unit || '斤',
        book_qty: bookQty,
        // P1 修复：后端已下发 avg_cost，离线时回退 unit_cost 字段。
        avg_cost: Number(item.avg_cost || item.unit_cost) || 0,
        actual_qty: submitted ? String(item.actual_qty) : '',
        variance: variance,
        reason: reason,
        submitted: submitted,
      };
    });
    this.setData({
      loading: false,
      restoring: false,
      sessionId: data ? data.session_id : null,
      stocktakeItems: items,
      completed: false,
      result: null,
      submittedMap: submittedMap,
      notes: data && data.notes ? data.notes : '',
      progressCount: 0,
      totalVariance: 0,
      lossAmount: 0,
      progressPercent: 0,
    }, function () {
      self._recalcSummary();
      // R2 G4：恢复会话后按分区重算可见性（不改全量 items / index）。
      self._applyZoneVisibility();
    });
  },

  loadCurrentStocktake: function () {
    var self = this;
    if (this.data.restoring) return Promise.resolve();
    this.setData({ restoring: true });
    return app.request({
      url: '/inventory/stocktake/current'
    }).then(function (data) {
      if (data && data.session_id) {
        self._applySessionData(data);
      } else {
        self.setData({ restoring: false });
      }
    }).catch(function (err) {
      console.error('Restore stocktake fail:', err);
      self.setData({ restoring: false });
      throw err;
    });
  },

  startStocktake: function () {
    var self = this;
    if (this.data.submitting) return;
    this.setData({ submitting: true });
    app.request({
      url: '/inventory/stocktake/start',
      method: 'POST'
    }).then(function (data) {
      self.setData({ submitting: false });
      self._applySessionData(data);
    }).catch(function (err) {
      console.error('Start stocktake fail:', err);
      self.setData({ submitting: false });
      wx.showToast({ title: self._errorText(err, '开始盘点失败'), icon: 'none' });
    });
  },

  // ── 输入实际数量与 t-stepper 联动 ───────────────────────

  onStepperChange: function (event) {
    var index = event.currentTarget.dataset.index;
    var value = event.detail.value;
    this.inputActualQty({
      currentTarget: { dataset: { index: index } },
      detail: { value: String(value) }
    });
  },

  inputActualQty: function (event) {
    var self = this;
    var index = event.currentTarget.dataset.index;
    var value = event.detail.value;
    var items = this.data.stocktakeItems.slice();
    var item = items[index];
    item.actual_qty = value;
    var actualNum = parseFloat(value);
    if (!isNaN(actualNum) && value !== '') {
      item.variance = Math.round((actualNum - item.book_qty) * 100) / 100;
    } else {
      item.variance = null;
    }
    item.submitted = false;
    var submittedMap = Object.assign({}, this.data.submittedMap);
    delete submittedMap[item.product_id];
    this.setData({ stocktakeItems: items, submittedMap: submittedMap });
    this._recalcSummary();
    // P0 修复：实盘=账面（variance=0）时差异原因按钮被 wx:if 隐藏，
    // 原代码没有任何触发 _submitItem 的路径，导致整次盘点无法完成。
    // 这里在 variance=0 时自动提交，与 quickAdjust 行为一致，打破死锁。
    if (item.variance === 0 && !isNaN(actualNum) && value !== '') {
      this._submitItem(index);
    }
  },

  // ── 快捷调整数量 ─────────────────────────────────────────

  quickAdjust: function (event) {
    var index = event.currentTarget.dataset.index;
    var offset = Number(event.currentTarget.dataset.offset);
    var items = this.data.stocktakeItems.slice();
    var item = items[index];
    // P1 修复：以当前实盘数量为基准累加；未输入则回退账面值。
    // 原代码 item.book_qty + offset 会覆盖用户键盘输入且多击不累加。
    var currentActual = parseFloat(item.actual_qty);
    var base = !isNaN(currentActual) && item.actual_qty !== '' ? currentActual : item.book_qty;
    var newVal = base + offset;
    if (newVal < 0) newVal = 0;
    item.actual_qty = String(newVal);
    item.variance = Math.round((newVal - item.book_qty) * 100) / 100;
    item.submitted = false;
    var submittedMap = Object.assign({}, this.data.submittedMap);
    delete submittedMap[item.product_id];
    this.setData({ stocktakeItems: items, submittedMap: submittedMap });
    this._recalcSummary();
    // 无差异时自动提交
    if (item.variance === 0) {
      this._submitItem(index);
    }
  },

  // ── 选择差异原因 ─────────────────────────────────────────

  selectReason: function (event) {
    var index = event.currentTarget.dataset.index;
    var reason = event.currentTarget.dataset.reason;
    var items = this.data.stocktakeItems.slice();
    items[index].reason = reason;
    this.setData({ stocktakeItems: items });
    this._submitItem(index);
  },

  // ── 提交单个盘点项 ─────────────────────────────────────────

  _submitItem: function (index) {
    var self = this;
    var item = this.data.stocktakeItems[index];
    if (!item) return;
    var pidKey = String(item.product_id);
    if (!this._submittingPids) this._submittingPids = {};
    if (this._submittingPids[pidKey]) return;
    var actualNum = parseFloat(item.actual_qty);
    if (isNaN(actualNum) || item.actual_qty === '' || actualNum < 0) {
      wx.showToast({ title: '实盘数量必须是非负数', icon: 'none' });
      return;
    }
    // 修复（MOD-38）：上限 ≤10 万，与后端 schema / 采购数量上限同口径
    //（防 1e9 级误输入按全额落库存校准流水）
    if (actualNum > 100000) {
      wx.showToast({ title: '实盘数量超出上限（≤10万）', icon: 'none' });
      return;
    }
    var reason = (item.variance === 0 || item.variance === null) ? 'unknown' : (item.reason || 'unknown');
    this._submittingPids[pidKey] = true;
    // 乐观更新：立即标记 UI 为提交中
    var items = self.data.stocktakeItems.slice();
    items[index] = Object.assign({}, items[index], { _submitting: true });
    self.setData({ stocktakeItems: items, submitting: true });

    app.request({
      url: '/inventory/stocktake/' + this.data.sessionId + '/submit',
      method: 'POST',
      data: {
        product_id: item.product_id,
        actual_qty: actualNum,
        variance_reason: reason,
      }
    }).then(function (data) {
      delete self._submittingPids[pidKey];
      var stillSubmitting = Object.keys(self._submittingPids).length > 0;
      var nextItems = self.data.stocktakeItems.slice();
      if (nextItems[index]) {
        nextItems[index] = Object.assign({}, nextItems[index], {
          submitted: true,
          _submitting: false,
          variance: data.variance,
        });
      }
      var submittedMap = Object.assign({}, self.data.submittedMap);
      submittedMap[item.product_id] = {
        actual_qty: data.actual_qty,
        variance: data.variance,
        reason: reason,
        item_id: data.item_id,
      };
      self.setData({ stocktakeItems: nextItems, submittedMap: submittedMap, submitting: stillSubmitting });
      // 提交成功后清除该商品对应的离线缓存（如有）。
      self._removePendingSubmit(self.data.sessionId, item.product_id);
      self._recalcSummary();
    }).catch(function (err) {
      delete self._submittingPids[pidKey];
      var stillSubmitting = Object.keys(self._submittingPids).length > 0;
      console.error('Submit item fail:', err);
      var failedItems = self.data.stocktakeItems.slice();
      if (failedItems[index]) {
        failedItems[index] = Object.assign({}, failedItems[index], { _submitting: false });
      }
      self.setData({ stocktakeItems: failedItems, submitting: stillSubmitting });
      // 只有网络/服务端暂时性失败才入离线队列；业务校验失败（400/409/422）
      // 再重试也只会一直失败，必须当场把后端原因告诉摊主。
      var transient = !err || err.type === 'network_error' || err.type === 'server_error';
      if (transient) {
        self._savePendingSubmit(self.data.sessionId, {
          product_id: item.product_id,
          actual_qty: actualNum,
          variance_reason: reason,
        });
        wx.showToast({ title: '已离线保存，联网后自动同步', icon: 'none' });
      } else {
        wx.showToast({ title: self._errorText(err, '提交失败，请重试'), icon: 'none' });
      }
    });
  },

  // ── 批量保存全部未提交项（P2 修复：弱网下减少请求数） ──────────────

  submitAllItems: function () {
    var self = this;
    if (this.data.completing) return;
    var items = (this.data.stocktakeItems || []).slice();
    var hasUnfilled = items.some(function (item) {
      return !item.submitted && (item.actual_qty === '' || isNaN(parseFloat(item.actual_qty)));
    });
    if (hasUnfilled) {
      items = items.map(function (item) {
        if (!item.submitted && (item.actual_qty === '' || isNaN(parseFloat(item.actual_qty)))) {
          var bookQty = Number(item.book_qty) || 0;
          return Object.assign({}, item, {
            actual_qty: String(bookQty),
            variance: 0,
            reason: item.reason || 'unknown',
          });
        }
        return item;
      });
      this.setData({ stocktakeItems: items });
    }
    var pending = items.filter(function (item) {
      return !item.submitted && item.actual_qty !== '' && !isNaN(parseFloat(item.actual_qty));
    });
    if (pending.length === 0) {
      wx.showToast({ title: '没有可保存的项', icon: 'none' });
      return Promise.resolve();
    }
    // 本地先校验，避免无效请求
    for (var i = 0; i < pending.length; i++) {
      var qtyNum = Number(pending[i].actual_qty);
      if (!isFinite(qtyNum) || qtyNum < 0) {
        wx.showToast({ title: '实盘数量必须是非负数', icon: 'none' });
        return Promise.resolve();
      }
      if (qtyNum > 100000) {
        wx.showToast({ title: '实盘数量超出上限（≤10万）', icon: 'none' });
        return Promise.resolve();
      }
    }
    this.setData({ submitting: true });
    var payload = {
      items: pending.map(function (item) {
        return {
          product_id: item.product_id,
          actual_qty: Number(item.actual_qty),
          variance_reason: (item.variance === 0 || item.variance === null)
            ? 'unknown'
            : (item.reason || 'unknown'),
        };
      }),
    };
    return app.request({
      url: '/inventory/stocktake/' + this.data.sessionId + '/submit-batch',
      method: 'POST',
      data: payload,
    }).then(function (data) {
      var results = (data && data.results) || [];
      var okByPid = {};
      var failCount = 0;
      results.forEach(function (r) {
        if (r.status === 'ok') okByPid[String(r.product_id)] = r;
        else failCount += 1;
      });
      var newItems = self.data.stocktakeItems.map(function (item) {
        var r = okByPid[String(item.product_id)];
        if (r) {
          var nextVar = r.variance !== undefined && r.variance !== null
            ? Number(r.variance)
            : (item.variance !== null && item.variance !== undefined
              ? Number(item.variance)
              : Math.round(((Number(item.actual_qty) || 0) - (Number(item.book_qty) || 0)) * 100) / 100);
          return Object.assign({}, item, {
            submitted: true,
            _submitting: false,
            variance: nextVar,
          });
        }
        return item;
      });
      var submittedMap = Object.assign({}, self.data.submittedMap);
      Object.keys(okByPid).forEach(function (pid) {
        var r = okByPid[pid];
        var matchedItem = self.data.stocktakeItems.find(function (x) { return String(x.product_id) === String(pid); });
        var actVal = r.actual_qty !== undefined ? r.actual_qty : (matchedItem ? Number(matchedItem.actual_qty) : 0);
        var varVal = r.variance !== undefined && r.variance !== null
          ? Number(r.variance)
          : (matchedItem && matchedItem.variance !== null ? Number(matchedItem.variance) : 0);
        submittedMap[r.product_id] = {
          actual_qty: actVal,
          variance: varVal,
          reason: '',
          item_id: r.item_id,
        };
      });
      var stillSubmitting = !!(self._submittingPids && Object.keys(self._submittingPids).length > 0);
      self.setData({
        stocktakeItems: newItems,
        submittedMap: submittedMap,
        submitting: stillSubmitting,
      });
      // 成功项从离线队列清除
      Object.keys(okByPid).forEach(function (pid) {
        self._removePendingSubmit(self.data.sessionId, okByPid[pid].product_id);
      });
      self._recalcSummary();
      var okCount = Object.keys(okByPid).length;
      if (failCount > 0) {
        wx.showToast({ title: '成功 ' + okCount + ' 项，失败 ' + failCount + ' 项', icon: 'none' });
      } else {
        wx.showToast({ title: '已保存 ' + okCount + ' 项', icon: 'success' });
      }
    }).catch(function (err) {
      console.error('Batch submit fail:', err);
      var stillSubmitting = !!(self._submittingPids && Object.keys(self._submittingPids).length > 0);
      self.setData({ submitting: stillSubmitting });
      var transient = !err || err.type === 'network_error' || err.type === 'server_error';
      if (transient) {
        payload.items.forEach(function (entry) {
          self._savePendingSubmit(self.data.sessionId, entry);
        });
        wx.showToast({ title: '网络异常，已暂存到本地，联网后自动重试', icon: 'none' });
      } else {
        wx.showToast({ title: self._errorText(err, '批量保存失败'), icon: 'none' });
      }
    });
  },

  // ── 离线盘点缓存：本地持久化失败的提交，下次有网重试 ─────────

  _savePendingSubmit: function (sessionId, payload) {
    if (!sessionId) return;
    try {
      var queue = wx.getStorageSync(OFFLINE_QUEUE_KEY) || [];
      // 按 session_id + product_id 去重，保留最新
      queue = queue.filter(function (it) {
        return !(it.session_id === sessionId && String(it.product_id) === String(payload.product_id));
      });
      var mid = (app && typeof app.getMerchantId === 'function' ? app.getMerchantId() : null) || '';
      queue.push(Object.assign({ session_id: sessionId, merchant_id: mid }, payload, {
        queued_at: Date.now(),
      }));
      // BUG-M06：容量上限 500 条修剪，防撑爆微信单键 1MB Storage
      if (queue.length > 500) {
        queue = queue.slice(-500);
      }
      wx.setStorageSync(OFFLINE_QUEUE_KEY, queue);
    } catch (e) {
      console.warn('Save pending submit fail:', e);
    }
  },

  _removePendingSubmit: function (sessionId, productId) {
    try {
      var queue = wx.getStorageSync(OFFLINE_QUEUE_KEY) || [];
      var next = queue.filter(function (it) {
        return !(it.session_id === sessionId && String(it.product_id) === String(productId));
      });
      if (next.length !== queue.length) wx.setStorageSync(OFFLINE_QUEUE_KEY, next);
    } catch (e) {
      console.warn('Remove pending submit fail:', e);
    }
  },

  _clearPendingSubmits: function (sessionId) {
    try {
      var queue = wx.getStorageSync(OFFLINE_QUEUE_KEY) || [];
      var next = queue.filter(function (it) { return it.session_id !== sessionId; });
      wx.setStorageSync(OFFLINE_QUEUE_KEY, next);
    } catch (e) {
      console.warn('Clear pending submits fail:', e);
    }
  },

  // 串行重试当前会话的所有离线缓存提交
  _flushPendingSubmits: function () {
    var self = this;
    var sessionId = this.data.sessionId;
    if (!sessionId || this.data.submitting) return Promise.resolve();
    var queue;
    try {
      queue = wx.getStorageSync(OFFLINE_QUEUE_KEY) || [];
    } catch (e) {
      return Promise.resolve();
    }
    var mid = (app && typeof app.getMerchantId === 'function' ? app.getMerchantId() : null) || '';
    var pending = queue.filter(function (it) {
      return it.session_id === sessionId && (!it.merchant_id || it.merchant_id === mid);
    });
    if (pending.length === 0) return Promise.resolve();
    // 串行重试，避免并发覆盖
    return pending.reduce(function (chain, item) {
      return chain.then(function () {
        if (!self.data.sessionId || self.data.sessionId !== item.session_id) return;
        return app.request({
          url: '/inventory/stocktake/' + item.session_id + '/submit',
          method: 'POST',
          data: {
            product_id: item.product_id,
            actual_qty: item.actual_qty,
            variance_reason: item.variance_reason,
          }
        }).then(function (data) {
          self._removePendingSubmit(item.session_id, item.product_id);
          // 同步本地状态：标记该项为已提交
          var items = self.data.stocktakeItems.slice();
          for (var i = 0; i < items.length; i++) {
            if (items[i].product_id === item.product_id) {
              items[i].submitted = true;
              items[i]._submitting = false;
              items[i].variance = data.variance;
              items[i].actual_qty = String(data.actual_qty);
              break;
            }
          }
          var submittedMap = Object.assign({}, self.data.submittedMap);
          submittedMap[item.product_id] = {
            actual_qty: data.actual_qty,
            variance: data.variance,
            reason: item.variance_reason,
            item_id: data.item_id,
          };
          self.setData({ stocktakeItems: items, submittedMap: submittedMap });
          self._recalcSummary();
        }).catch(function (err) {
          // 业务失败（商品被删/会话结束等）重试无意义，出队避免永久卡在队列
          if (err && err.type === 'business_error') {
            self._removePendingSubmit(item.session_id, item.product_id);
          }
          // 网络/服务端失败保留在队列里下次再试
        });
      });
    }, Promise.resolve());
  },

  // ── 重新计算汇总 ─────────────────────────────────────────

  _recalcSummary: function () {
    var items = this.data.stocktakeItems;
    var progressCount = 0;
    var totalVariance = 0;
    var lossAmount = 0;
    items.forEach(function (item) {
      if (item.submitted && item.variance !== null) {
        progressCount++;
        totalVariance += item.variance;
        // 预估损耗金额:盘亏部分 × 单位成本
        if (item.variance < 0 && item.avg_cost) {
          lossAmount += Math.abs(item.variance) * Number(item.avg_cost);
        }
      }
    });
    totalVariance = Math.round(totalVariance * 100) / 100;
    lossAmount = Math.round(lossAmount * 100) / 100;
    var total = items.length;
    var percent = total > 0 ? Math.round(progressCount / total * 100) : 0;
    this.setData({
      progressCount: progressCount,
      totalVariance: totalVariance,
      lossAmount: lossAmount,
      progressPercent: percent,
    });
  },

  // ── 完成盘点 ─────────────────────────────────────────

  completeStocktake: function () {
    var self = this;
    if (this.data.completing) return;
    if (this._submittingPids && Object.keys(this._submittingPids).length > 0) {
      wx.showToast({ title: '正在保存盘点数据，请稍候', icon: 'none' });
      return;
    }
    // 空盘点单（如恢复了一个没有商品的历史会话）不允许直接完成，避免提交空单
    if (!this.data.stocktakeItems.length) {
      wx.showToast({ title: '当前盘点单没有商品，请点「开始盘点」重新生成', icon: 'none' });
      return;
    }
    if (this.data.progressCount < this.data.stocktakeItems.length) {
      wx.showToast({ title: '还有商品未盘点', icon: 'none' });
      return;
    }
    this.setData({ completing: true });
    app.request({
      url: '/inventory/stocktake/' + this.data.sessionId + '/complete',
      method: 'POST',
      data: { notes: this.data.notes || '' }
    }).then(function (data) {
      // 修复（MOD-08）：损益归因不再硬编码（自然失水45%等为写死演示数据）——
      // 按后端真实 adjustments 生成逐品差异明细；无差异如实提示
      var adjustItems = ((data && data.adjustments) || [])
        .filter(function (a) { return a && Number(a.variance) !== 0; })
        .map(function (a, i) {
          var v = Number(a.variance) || 0;
          return {
            key: 'adj-' + i,
            product_name: a.product_name || '未知商品',
            book_qty: a.book_qty,
            actual_qty: a.actual_qty,
            variance: (v > 0 ? '+' : '') + v,
            unit: a.unit || '',
          };
        });
      var sid = (data && data.session_id) || '';
      data.adjustItems = adjustItems;
      data.adjustSessionNo = sid ? sid.slice(0, 8).toUpperCase() : '';
      data.hasAdjustments = adjustItems.length > 0;
      self.setData({
        completed: true,
        result: data,
        completing: false,
        lossAmount: data.total_loss_amount || 0,
      });
      // 完成后清空本会话的离线缓存
      self._clearPendingSubmits(self.data.sessionId);
      wx.showToast({ title: '盘点完成', icon: 'success' });
    }).catch(function (err) {
      console.error('Complete stocktake fail:', err);
      self.setData({ completing: false });
      wx.showToast({ title: self._errorText(err, '完成盘点失败'), icon: 'none' });
    });
  },

  // P3 修复：本方法此前无对应 WXML 绑定（死代码），已在盘点进行区添加备注 textarea。
  inputNotes: function (event) {
    this.setData({ notes: event.detail.value });
  },

  // ── 加载盘点历史 ─────────────────────────────────────────

  // P2 修复：支持分页加载。append=true 时加载下一页，否则重置到第一页。
  loadHistory: function (append) {
    var self = this;
    var page = append ? (this.data.historyPage || 1) + 1 : 1;
    if (append && (this.data.historyLoadingMore || !this.data.historyHasMore)) {
      return Promise.resolve();
    }
    if (append) this.setData({ historyLoadingMore: true });
    return app.request({
      url: '/inventory/stocktake/history?page=' + page + '&limit=' + HISTORY_PAGE_SIZE
    }).then(function (data) {
      var list = (data || []).map(function (item) {
        var copy = {};
        Object.keys(item).forEach(function (key) { copy[key] = item[key]; });
        copy.status_text = item.status === 'completed' ? '已完成' : (item.status === 'in_progress' ? '进行中' : item.status);
        copy.variance_text = self._formatVariance(item.total_variance);
        copy.date_text = self._formatDate(item.started_at);
        copy.loss_text = item.total_loss_amount ? ('¥' + item.total_loss_amount) : '¥0';
        copy.is_loss = (Number(item.total_variance) || 0) < 0;
        copy.is_gain = (Number(item.total_variance) || 0) > 0;
        return copy;
      });
      var merged = append ? self.data.historyList.concat(list) : list;
      var hasMore = list.length >= HISTORY_PAGE_SIZE;
      self.setData({
        historyList: merged,
        historyPage: page,
        historyHasMore: hasMore,
        historyLoadingMore: false,
      });
    }).catch(function (err) {
      console.error('Load history fail:', err);
      if (!append) self.setData({ historyList: [] });
      self.setData({ historyLoadingMore: false });
      wx.showToast({ title: self._errorText(err, '盘点记录加载失败'), icon: 'none' });
      return Promise.reject(err);
    });
  },

  // P2 修复：点击历史卡片展开/折叠明细
  toggleHistoryDetail: function (event) {
    var self = this;
    var sessionId = event.currentTarget.dataset.id;
    if (this.data.expandedHistoryId === sessionId) {
      this.setData({ expandedHistoryId: null });
      return;
    }
    this.setData({ expandedHistoryId: sessionId });
    // 已缓存则直接展示
    if (this.data.historyDetailCache[sessionId]) return;
    // 拉取明细
    this.setData({ historyDetailLoading: true });
    app.request({
      url: '/inventory/stocktake/history/' + sessionId
    }).then(function (data) {
      var items = (data && data.items) || [];
      var cache = Object.assign({}, self.data.historyDetailCache);
      cache[sessionId] = items.map(function (item) {
        return Object.assign({}, item, {
          variance_text: self._formatVariance(item.variance),
        });
      });
      self.setData({ historyDetailCache: cache, historyDetailLoading: false });
    }).catch(function (err) {
      console.error('Load history detail fail:', err);
      self.setData({ historyDetailLoading: false });
      wx.showToast({ title: self._errorText(err, '明细加载失败'), icon: 'none' });
    });
  },

  _errorText: function (err, fallback) {
    return (err && err.body && err.body.detail) || (err && err.message) || fallback;
  },

  _formatVariance: function (variance) {
    var v = Number(variance) || 0;
    v = Math.round(v * 100) / 100;
    if (v > 0) return '+' + v;
    return String(v);
  },

  _formatDate: function (dateStr) {
    if (!dateStr) return '';
    var ts = TimeFormat.parseUtc(dateStr);
    if (isNaN(ts)) return dateStr;
    var d = new Date(ts + 8 * 3600 * 1000);
    var month = d.getUTCMonth() + 1;
    var day = d.getUTCDate();
    var hour = d.getUTCHours();
    var minute = d.getUTCMinutes();
    var timeStr = (hour < 10 ? '0' : '') + hour + ':' + (minute < 10 ? '0' : '') + minute;
    return month + '月' + day + '日 ' + timeStr;
  },

  // ── 导航 ─────────────────────────────────────────

  viewInventory: function () {
    wx.switchTab({ url: '/pages/inventory/inventory' });
  },

  goHome: function () {
    wx.switchTab({ url: '/pages/index/index' });
  },

  startNewStocktake: function () {
    this.setData({
      sessionId: null,
      stocktakeItems: [],
      submittedMap: {},
      completed: false,
      result: null,
      progressCount: 0,
      totalVariance: 0,
      lossAmount: 0,
      notes: '',
      progressPercent: 0,
      zoneVisibleCount: 0,
    });
  },

  toggleBlindMode: function () {
    var next = !this.data.blindMode;
    this.setData({ blindMode: next });
    var haptic = require('../../utils/haptic');
    haptic.light();
    wx.showToast({
      title: next ? '盲盘模式已开启（账面已隐藏）' : '已关闭盲盘模式',
      icon: 'none'
    });
  },

  openAdjustReport: function () {
    var now = new Date();
    var timeStr = now.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' });
    this.setData({
      showAdjustReport: true,
      adjustTimeText: timeStr
    });
    var haptic = require('../../utils/haptic');
    haptic.medium();
  },

  closeAdjustReport: function () {
    this.setData({ showAdjustReport: false });
  },

  copyAdjustReportText: function () {
    var res = this.data.result || {};
    var stall = (app.globalData && app.globalData.merchantName) || '千摊智脑 · 智慧生鲜摊位';
    var lines = [
      '【' + stall + ' · 库存盘点损益报告】',
      '会话单号：STK-ADJ-' + (res.adjustSessionNo || (res.session_id ? res.session_id.slice(0, 8).toUpperCase() : '')),
      '审计时间：' + (new Date().toLocaleString('zh-CN')),
      '--------------------------------',
      '• 账面商品总量：' + (res.total_book_qty || 0),
      '• 现场实盘总量：' + (res.total_actual_qty || 0),
      '• 净盘差数量：' + ((res.total_variance > 0 ? '+' : '') + (res.total_variance || 0)),
      '• 预估损益金额：¥' + (res.total_loss_amount || '0.00'),
      '--------------------------------'
    ];
    // 修复（MOD-08）：移除硬编码归因百分比，改为列真实差异条目
    if (res.hasAdjustments && res.adjustItems && res.adjustItems.length) {
      lines.push('【差异明细】');
      res.adjustItems.forEach(function (a) {
        lines.push('• ' + a.product_name + '：账面 ' + a.book_qty + (a.unit || '') + ' / 实盘 ' + a.actual_qty + (a.unit || '') + ' / 差异 ' + a.variance + (a.unit || ''));
      });
      lines.push('--------------------------------');
      lines.push('【结论】差异条目已按实盘数量生成库存调整流水。');
    } else {
      lines.push('【结论】本次盘点无差异，库存账实一致。');
    }
    wx.setClipboardData({
      data: lines.join('\n'),
      success: function () {
        try { require('../../utils/haptic').medium(); } catch (e) {}
        wx.showToast({ title: '调平凭证已复制', icon: 'success' });
      }
    });
  },

  copyAdjustText: function () {
    return this.copyAdjustReportText();
  }
});
