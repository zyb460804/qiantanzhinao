/** 库存页 v3.0 — 下拉刷新 / 搜索 / 预警视觉 / 空状态引导 */
var app = getApp();
var haptic = require('../../utils/haptic');
var invStatus = require('../../utils/inventory-status');
var skinBehavior = require('../../utils/skin-behavior');

// R2 G4：分区配置本机缓存键（由摊位设置页写入，本页零新增请求）。
var ZONE_CONFIG_KEY = 'qt_zone_config';

Page({
  behaviors: [skinBehavior],
  stopMaskTap: function () {},

  data: {
    inventoryItems: [], displayItems: [],
    expiryAlerts: [], expiringCount: 0,
    // 鲜度时钟分段（MOD-20：按 alerts 真实 hours_remaining 计算）
    freshness: { urgentPct: 0, normalPct: 0, freshPct: 100, urgent: 0, normal: 0, fresh: 0, total: 0 },
    totalCategories: 0, inStockCount: 0, healthyCount: 0, attentionCount: 0, emptyCount: 0,
    insightTitle: '库存记录平稳', insightText: '当前没有需要优先处理的库存问题。', insightTone: 'good',
    sortMode: 'low', filterMode: 'all', searchKeyword: '', filteredCount: 0,
    updatedAt: '--:--', loading: true, isEmpty: false, loadError: false,
    showRestockModal: false, restockItems: [], totalEstRestockCost: '0.00',
    // R2 G4：分区筛选（全部 / 各分区），纯本地过滤已加载列表
    zones: [], zoneAssignments: {}, zoneChips: [], zoneFilter: '',

    // ── 经营看板视图（自 pages/dashboard/dashboard 合并，2026-10-24 拆页并仓）──
    view: 'shelf',              // shelf 货架列表 | board 经营看板
    boardLoaded: false,         // 看板数据懒加载（首次切入才拉）
    mirrorTab: 'inventory',     // 看板内镜像 tab: inventory | risk
    mirrorTabs: [
      { key: 'inventory', label: '库存', icon: '存' },
      { key: 'risk', label: '风险', icon: '险' },
    ],
    dashboard: null, inventoryMirror: null, inventoryChartItems: [],
    heatmapRows: [], heatmapBuckets: ['今日', '1天内', '2天内', '3天以上'],
    heatmapVisibleRows: [], heatmapMode: 'urgent', heatmapUrgentCount: 0, heatmapSafeCount: 0,
    riskMirror: null,
    riskRingColor: '#1b7a44', riskRingLabel: '',
    boardLoading: true, boardError: false, maxCategoryQty: 1,
    // P2-2：t-dropdown-menu 收敛库存状态 / 排序 / 分区（分区选项由 loadZoneConfig 动态刷新）
    statusOptions: [
      { label: '全部', value: 'all' },
      { label: '需关注', value: 'attention' },
      { label: '偏低', value: 'low' },
      { label: '售罄', value: 'empty' }
    ],
    sortOptions: [
      { label: '数量从少到多', value: 'low' },
      { label: '库存量', value: 'qty' },
      { label: '按名称', value: 'name' }
    ],
    zoneOptions: [{ label: '全部', value: '' }],
  },

  onShow: function () {
    this.applySkinClass(app.resolveSkin());
    // 外部入口（经营镜像卡片/推送）经 storage 标记直达看板视图，消费即清
    var pendingView = 'shelf';
    try {
      pendingView = wx.getStorageSync('qt_inventory_view') || 'shelf';
      if (pendingView) wx.removeStorageSync('qt_inventory_view');
    } catch (e) {}
    var dataVer = typeof app.getReportDataVersion === 'function' ? app.getReportDataVersion() : 0;
    if (pendingView === 'board') {
      this.setData({ view: 'board' });
      if (!this.data.boardLoaded || this._boardDataVer !== dataVer) this.loadBoard();
    } else if (this.data.view === 'board' && this._boardDataVer !== dataVer) {
      this.loadBoard();
    }
    this.loadZoneConfig();
    this.loadInventory();
  },

  // ── 视图切换：货架 / 经营看板 ──
  switchView: function (e) {
    var v = e.currentTarget.dataset.view;
    if (v === this.data.view) return;
    this.setData({ view: v });
    var dataVer = typeof app.getReportDataVersion === 'function' ? app.getReportDataVersion() : 0;
    if (v === 'board' && (!this.data.boardLoaded || this._boardDataVer !== dataVer)) this.loadBoard();
  },

  mirrorTabChange: function (e) {
    haptic.selection();
    this.setData({ mirrorTab: e.currentTarget.dataset.key });
  },

  /** 看板数据（原 dashboard.loadAllData 原样搬迁，loading→boardLoading 防与本页货架态互踩） */
  loadBoard: function (onDone) {
    var self = this;
    var dataVer = typeof app.getReportDataVersion === 'function' ? app.getReportDataVersion() : 0;
    this.setData({ boardLoading: true, boardError: false });
    var req = function (options) { return app.request(options); };
    Promise.all([
      req({ url: '/twin/dashboard' }).catch(function(){return null}),
      req({ url: '/twin/inventory-mirror' }).catch(function(){return null}),
      req({ url: '/twin/risk-mirror' }).catch(function(){return null}),
    ]).then(function (results) {
      var invData = results[1];
      var riskData = results[2];
      var allFailed = !results[0] && !invData && !riskData;
      if (allFailed) {
        self.setData({ boardLoading: false, boardError: true, boardLoaded: true });
        if (onDone) onDone();
        return;
      }
      var chartItems = [];
      var maxQty = 1;
      if (invData && invData.by_category) {
        invData.by_category.forEach(function (c) {
          var q = Number(c.total_qty) || 0;
          if (q > maxQty) maxQty = q;
        });
        chartItems = invData.by_category.slice(0, 7).map(function (c) {
          return { name: c.category || '', qty: Math.round(c.total_qty || 0), unit: c.unit || '' };
        });
      }
      var rawDb = results[0];
      var db = rawDb ? Object.assign({}, rawDb, {
        today_revenue: (Number(rawDb.today_revenue) || 0).toFixed(2),
        today_profit: (Number(rawDb.today_profit) || 0).toFixed(2),
        risk_score: rawDb.risk_score != null ? Math.round(Number(rawDb.risk_score) || 0) : 0,
      }) : null;
      var healthScore = db ? Math.max(0, Math.min(100, 100 - (Number(db.risk_score) || 0))) : 0;
      var riskScore = db ? (Number(db.risk_score) || 0) : 0;
      var heatRows = self._buildHeatmap(invData);
      self._boardDataVer = dataVer;
      self.setData({
        dashboard: db,
        inventoryMirror: invData,
        inventoryChartItems: chartItems,
        maxCategoryQty: maxQty,
        heatmapRows: heatRows,
        riskMirror: riskData,
        healthScore: healthScore,
        healthLevel: self._healthLevel(healthScore),
        riskRingColor: riskScore <= 30 ? '#1b7a44' : (riskScore <= 60 ? '#d99a26' : '#d93a2b'),
        riskRingLabel: riskScore <= 30 ? '经营平稳，放心卖' : (riskScore <= 60 ? '有要紧事的苗头，看看下面哪项分高' : '风险偏高，建议今天就处理'),
        boardLoading: false, boardError: false, boardLoaded: true,
      }, function () {
        self._applyHeatmapMode(heatRows, self.data.heatmapMode);
        if (onDone) onDone();
      });
    }).catch(function () {
      self.setData({ boardLoading: false, boardError: true, boardLoaded: true });
      if (onDone) onDone();
    });
  },

  onRetryBoard: function () { this.loadBoard(); },

  _buildHeatmap: function (invData) {
    if (!invData || !invData.lifecycle_heatmap) return [];
    var buckets = ['today', '1day', '2days', '3days+'];
    var severity = { red: 3, yellow: 2, green: 1, gray: 0 };
    var colorHex = { red: '#d93a2b', yellow: '#d99a26', green: '#1b7a44', gray: '#e2e6df' };
    var textColor = { red: '#FFFFFF', yellow: '#5A4500', green: '#FFFFFF', gray: '#8A938D' };
    var byProduct = {};
    invData.lifecycle_heatmap.forEach(function (b) {
      if (!byProduct[b.product_name]) byProduct[b.product_name] = [];
      byProduct[b.product_name].push(b);
    });
    return Object.keys(byProduct).map(function (name) {
      var batches = byProduct[name];
      var cells = buckets.map(function (bk) {
        var inBucket = batches.filter(function (b) { return b.time_bucket === bk; });
        if (!inBucket.length) {
          return { bucket: bk, color: 'gray', style: 'background:' + colorHex.gray + ';', remaining_qty: null };
        }
        var worst = inBucket.reduce(function (acc, b) {
          return severity[b.color] > severity[acc.color] ? b : acc;
        });
        var minQty = Math.min.apply(null, inBucket.map(function (b) {
          return Number(b.remaining_qty) || 0;
        }));
        var c = worst.color;
        return { bucket: bk, color: c, style: 'background:' + colorHex[c] + ';color:' + textColor[c] + ';', remaining_qty: minQty };
      });
      return { product_name: name, cells: cells };
    });
  },

  /** v6.1 存货剩余天数分层：默认只显示临期(红/黄)行，安全行折叠为汇总条可展开；
   *  展开全部时限高内部滚动，商品再多也不把页面拉长。 */
  _applyHeatmapMode: function (rows, mode) {
    var urgent = [];
    var safe = 0;
    (rows || []).forEach(function (r) {
      var worst = 'green';
      r.cells.forEach(function (c) {
        if (c.color === 'red') worst = 'red';
        else if (c.color === 'yellow' && worst !== 'red') worst = 'yellow';
      });
      if (worst === 'red' || worst === 'yellow') urgent.push(r);
      else safe += 1;
    });
    this.setData({
      heatmapVisibleRows: mode === 'all' ? rows : urgent,
      heatmapUrgentCount: urgent.length,
      heatmapSafeCount: safe,
      heatmapMode: mode
    });
  },

  toggleHeatmapMode: function () {
    this._applyHeatmapMode(this.data.heatmapRows, this.data.heatmapMode === 'urgent' ? 'all' : 'urgent');
  },

  _healthLevel: function (score) {
    var s = Number(score) || 0;
    if (s >= 85) return '经营状况优秀,继续保持';
    if (s >= 70) return '经营状况良好,小幅优化';
    if (s >= 60) return '经营状况一般,需关注异常';
    if (s > 0) return '经营状况偏弱,建议改进';
    return '暂未评分';
  },

  onPullDownRefresh: function () {
    var self = this;
    // 修复（MOD-67）：加载在途时 loadInventory 会 _loading 早退、不执行回调，
    // 把 stopPullDownRefresh 放回调里会让刷新动画永远不收起
    if (this._loading) { wx.stopPullDownRefresh(); return; }
    var tasks = [
      new Promise(function (resolve) {
        self.loadInventory(resolve, resolve);
      }),
    ];
    if (this.data.view === 'board' || this.data.boardLoaded) {
      tasks.push(new Promise(function (resolve) {
        self.loadBoard(resolve);
      }));
    }
    Promise.all(tasks).then(function () { wx.stopPullDownRefresh(); });
  },

  _decorateItems: function (items) {
    return (items || []).map(function (item) {
      var qty = invStatus.resolveQty(item);
      // P2 修复：使用后端按单位下发的 low_stock_threshold，不再全局写死=10。
      var threshold = invStatus.resolveThreshold(item);
      var name = item.product_name || ('商品' + item.product_id);
      var status = invStatus.inventoryStatus(qty, threshold);
      var copy = {};
      Object.keys(item).forEach(function (key) { copy[key] = item[key]; });
      copy.display_name = name;
      copy.avatar_text = name.slice(0, 1);
      copy.qty_value = Math.round(qty * 10) / 10;
      copy.status = status;
      copy.status_text = invStatus.statusText(status);
      copy.status_hint = invStatus.statusHint(status);
      return copy;
    });
  },

  _sortItems: function (items, mode) {
    var list = (items || []).slice();
    if (mode === 'low') return list.sort(function (a, b) { return a.qty_value - b.qty_value; });
    if (mode === 'name') return list.sort(function (a, b) { return a.display_name.localeCompare(b.display_name, 'zh-CN'); });
    return list.sort(function (a, b) { return b.qty_value - a.qty_value; });
  },

  /** R2 G4：从本机缓存读分区配置（零请求）；缺省 / 脏数据一律降级为空值。 */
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
    // 员工设备缓存为空时分区筛选会静默消失。缓存无分区时惰性拉一次 preferences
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
    // 选中的分区若已被删除，回退到「全部」，避免筛选后永远空列表。
    var filter = this.data.zoneFilter || '';
    var ids = zones.map(function (z) { return z.id; });
    if (filter && ids.indexOf(filter) < 0) filter = '';
    self.setData({
      zones: zones, zoneAssignments: assignments,
      zoneChips: chips, zoneFilter: filter,
      zoneOptions: [{ label: '全部', value: '' }].concat(zones.map(function (z) {
        return { label: z.name, value: z.id };
      })),
    }, function () { self._applyView(); });
  },

  changeZoneFilter: function (e) {
    haptic.selection();
    var self = this;
    self.setData({ zoneFilter: e.currentTarget.dataset.zone || '' }, function () { self._applyView(); });
  },

  _applyView: function () {
    var keyword = (this.data.searchKeyword || '').trim().toLowerCase();
    var mode = this.data.filterMode;
    var zoneFilter = this.data.zoneFilter;
    var zoneAssignments = this.data.zoneAssignments || {};
    var filtered = (this.data.inventoryItems || []).filter(function (item) {
      var matchesKeyword = !keyword || item.display_name.toLowerCase().indexOf(keyword) >= 0;
      var matchesStatus = mode === 'all' || (mode === 'attention' && item.status !== 'healthy') || item.status === mode;
      // R2 G4：按分区纯本地过滤，key 用商品 product_id 字符串（与盘点页同源）。
      var matchesZone = !zoneFilter || zoneAssignments[String(item.product_id)] === zoneFilter;
      return matchesKeyword && matchesStatus && matchesZone;
    });
    this.setData({ displayItems: this._sortItems(filtered, this.data.sortMode), filteredCount: filtered.length });
  },

  _buildInsight: function (attention, empty) {
    if (empty > 0) return { tone: 'danger', title: empty + ' 个商品已售罄', text: '先确认是否仍在售；需要继续销售的商品再进入采购或补货。' };
    if (attention > 0) return { tone: 'warn', title: attention + ' 个商品余量较少', text: '这是数量提示，不代表一定缺货；请结合近期销量和明日客流判断。' };
    return { tone: 'good', title: '当前没有明显库存异常', text: '继续记录进货、销售和损耗，库存判断会更准确。' };
  },

  _decorateAlerts: function (alerts) {
    return (alerts || []).map(function (alert) {
      var hours = Number(alert.hours_remaining);
      var copy = {};
      Object.keys(alert).forEach(function (key) { copy[key] = alert[key]; });
      copy.time_text = isNaN(hours) ? '请尽快处理' : (hours <= 0 ? '即将到期' : (hours < 24 ? '剩余 ' + Math.max(1, Math.round(hours)) + ' 小时' : '剩余 ' + Math.ceil(hours / 24) + ' 天'));
      copy.tone = alert.status === 'expiring' ? 'danger' : 'warn';
      copy.status_text = alert.status === 'expiring' ? '临期' : '关注';
      copy.display_unit = alert.unit || '原单位';
      return copy;
    });
  },

  _loadAlerts: function () {
    var self = this;
    return app.request({ url: '/inventory/alerts' }).then(function (data) {
      var alerts = self._decorateAlerts((data && data.expiry_alerts) || []);
      // 修复（MOD-20）：鲜度时钟此前为写死的 88 分/65%/22%/13%，与任何后端数据
      // 无关。现按 /inventory/alerts 真实 hours_remaining 分段（≤24h 必清 /
      // 24-72h 周转 / >72h 新鲜）；无临期批次时如实显示 100% 安全窗口。
      var urgent = 0, normal = 0, fresh = 0;
      alerts.forEach(function (a) {
        var h = Number(a.hours_remaining);
        if (isNaN(h) || h <= 24) urgent += 1;
        else if (h <= 72) normal += 1;
        else fresh += 1;
      });
      var total = alerts.length;
      var urgentPct = total ? Math.round(urgent / total * 100) : 0;
      var normalPct = total ? Math.round(normal / total * 100) : 0;
      var freshPct = Math.max(0, 100 - urgentPct - normalPct);
      self.setData({
        expiryAlerts: alerts,
        expiringCount: Number(data && data.expiring_count) || 0,
        freshness: { urgentPct: urgentPct, normalPct: normalPct, freshPct: freshPct, urgent: urgent, normal: normal, fresh: fresh, total: total },
      });
    }).catch(function () {
      self.setData({ expiryAlerts: [], expiringCount: 0, freshness: { urgentPct: 0, normalPct: 0, freshPct: 100, urgent: 0, normal: 0, fresh: 0, total: 0 } });
    });
  },

  loadInventory: function (onSuccess, onError) {
    if (this._loading) return;
    this._loading = true;
    this.setData({ loading: true });
    var self = this;
    this._loadAlerts();
    app.request({ url: '/inventory/current' }).then(function (items) {
      var decorated = self._decorateItems(Array.isArray(items) ? items : []);
      var inStock = decorated.filter(function (item) { return item.qty_value > 0; }).length;
      var healthy = decorated.filter(function (item) { return item.status === 'healthy'; }).length;
      var attention = decorated.filter(function (item) { return item.status === 'low'; }).length;
      var empty = decorated.filter(function (item) { return item.status === 'empty'; }).length;
      var insight = self._buildInsight(attention, empty);
      var now = new Date();
      var updatedAt = (now.getHours() < 10 ? '0' : '') + now.getHours() + ':' + (now.getMinutes() < 10 ? '0' : '') + now.getMinutes();
      self._loading = false;
      self.setData({
        inventoryItems: decorated, totalCategories: decorated.length, inStockCount: inStock,
        healthyCount: healthy, attentionCount: attention, emptyCount: empty,
        insightTitle: insight.title, insightText: insight.text, insightTone: insight.tone,
        updatedAt: updatedAt, loading: false, isEmpty: decorated.length === 0, loadError: false,
      }, function () { self._applyView(); });
      if (onSuccess) onSuccess();
    }).catch(function (err) {
      self._loading = false;
      self.setData({ loading: false, loadError: true, inventoryItems: [], displayItems: [] });
      app.logError('inventory/load', err, { silent: true });
      if (onError) onError();
      else wx.showToast({ title: '库存加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  manualRefresh: function () { if (!this._loading) this.loadInventory(); },
  changeSort: function (e) { this.setData({ sortMode: e.currentTarget.dataset.mode }, this._applyView); },
  changeFilter: function (e) {
    haptic.selection(); this.setData({ filterMode: e.currentTarget.dataset.mode }, this._applyView); },
  onSearchInput: function (e) { this.setData({ searchKeyword: e.detail.value }, this._applyView); },
  clearSearch: function () { this.setData({ searchKeyword: '' }, this._applyView); },
  resetFilters: function () {
    var self = this;
    self.setData({ searchKeyword: '', filterMode: 'all', sortMode: 'low', zoneFilter: '' }, function () { self._applyView(); });
  },

  // P2-2：t-swipe-cell 左滑就地操作——复用既有导航/补货方法，不新增任何 API 写操作。
  // 改价/清货走经营管理页，售罄商品走补货引导（与卡片内「补货」同一方法）。
  onSwipeEditPrice: function () {
    this.navigateToClearance();
  },
  onSwipeSoldOut: function (e) {
    this.onRestockTap(e);
  },
  // P2-2：t-dropdown-menu 三项筛选——仅做事件适配，复用既有状态机与 _applyView，口径不变。
  onStatusDropdownChange: function (e) {
    this.changeFilter({ currentTarget: { dataset: { mode: e.detail.value } } });
  },
  onSortDropdownChange: function (e) {
    this.changeSort({ currentTarget: { dataset: { mode: e.detail.value } } });
  },
  onZoneDropdownChange: function (e) {
    this.changeZoneFilter({ currentTarget: { dataset: { zone: e.detail.value } } });
  },
  navigateToVoice: function () { wx.switchTab({ url: '/pages/voice/voice' }); },
  navigateToAdvisor: function () { wx.switchTab({ url: '/pages/advisor/advisor' }); },
  // 临期商品统一到经营管理页处理（改价/清货），避免两处重复展示与操作
  navigateToClearance: function () { wx.navigateTo({ url: '/pages/ops/ops?tab=clearance' }); },
  // 余量较少商品快捷补货
  navigateToPurchase: function () { wx.navigateTo({ url: '/pages/purchase/purchase' }); },
  // 商品卡上的"补货"动作：直接跳采购页
  onRestockTap: function (e) {
    var name = e.currentTarget.dataset.name || '';
    wx.navigateTo({ url: '/pages/purchase/purchase' + (name ? '?focus=' + encodeURIComponent(name) : '') });
  },

  // 商品卡 / 临期卡一键转特价牌（联动 pkg-settings/promo-board）
  sendToPromoBoard: function (e) {
    haptic.selection();
    var ds = (e && e.currentTarget && e.currentTarget.dataset) || {};
    var target = ds.item || null;
    var nameHint = ds.name || (target && (target.display_name || target.product_name || target.name)) || '';
    var list = this.data.inventoryItems || [];
    if (!target && nameHint) {
      for (var i = 0; i < list.length; i++) {
        if (list[i].display_name === nameHint || list[i].product_name === nameHint) {
          target = list[i];
          break;
        }
      }
    }
    if (!target) {
      var alerts = this.data.expiryAlerts || [];
      target = alerts[0] || list[0] || { display_name: nameHint || '今日鲜菜', avg_cost: 3.0, unit: '斤' };
    }
    var name = String(target.display_name || target.product_name || target.name || '今日鲜菜').trim().slice(0, 12);
    var cost = Math.max(0, Number(target.avg_cost != null ? target.avg_cost : target.cost_price) || 0);
    var rawOrig = Number(target.selling_price || target.retail_price || target.price) || 0;
    if (rawOrig <= 0) {
      rawOrig = cost > 0 ? Math.round(cost * 1.4 * 10) / 10 : 5.0;
    }
    var discountRatio = target.discount ? Math.max(0.3, Math.min(0.95, (100 - Number(target.discount)) / 100)) : 0.8;
    var floorPrice = cost > 0 ? cost : 0.1;
    var promoVal = Math.max(Math.round(rawOrig * discountRatio * 10) / 10, floorPrice, 0.1);
    if (promoVal >= rawOrig) {
      promoVal = Math.max(Math.round((rawOrig - 0.5) * 10) / 10, 0.1);
    }
    var storage = require('../../utils/storage');
    var syncKey = (storage.KEYS && storage.KEYS.SANDBOX_PROMO_SYNC) || 'qiantan_sandbox_promo_sync';
    var payload = {
      name: name,
      orig: rawOrig.toFixed(1),
      origNum: rawOrig,
      promo: promoVal.toFixed(1),
      promoNum: promoVal,
      unit: target.unit || target.display_unit || '斤',
      costPrice: cost,
      breakevenPrice: cost,
      clearanceBreakeven: Math.round(cost * 0.85 * 10) / 10,
      source: 'inventory',
      updatedAt: Date.now()
    };
    try {
      wx.setStorageSync(syncKey, payload);
    } catch (err) {}
    wx.navigateTo({ url: '/pkg-settings/promo-board/promo-board' });
    return payload;
  },

  /** 打开智能补货清单弹窗 */
  openRestockModal: function () {
    haptic.light();
    var list = this.data.inventoryItems || [];
    var needed = list.filter(function (it) { return it.status === 'empty' || it.status === 'low'; });
    // 修复（MOD-65）：无 low/empty 商品时不再回退拿前 3 个 healthy 商品冒充
    // 「紧缺清单」——空清单如实呈现；估算量（售罄+40/偏低+25）与默认成本
    // 3.0 元为写死估算，副标题明示口径防误导下单
    if (!needed.length) {
      this.setData({ showRestockModal: true, restockItems: [], totalEstRestockCost: '0.00', restockSubtitle: '当前没有库存紧缺或售罄的商品' });
      return;
    }
    var totalCost = 0;
    var enriched = needed.map(function (it) {
      var diff = it.status === 'empty' ? 40 : 25;
      var unitCost = Number(it.avg_cost) || 3.0;
      var estCost = diff * unitCost;
      totalCost += estCost;
      return Object.assign({}, it, {
        suggestedRestockQty: diff,
        estRestockCost: estCost.toFixed(2),
      });
    });
    this.setData({
      showRestockModal: true,
      restockItems: enriched,
      restockSubtitle: '已筛查 ' + needed.length + ' 种库存紧缺与售罄商品 · 建议量与成本为估算值',
      totalEstRestockCost: totalCost.toFixed(2)
    });
  },

  closeRestockModal: function () {
    this.setData({ showRestockModal: false });
  },

  copyRestockList: function () {
    var items = this.data.restockItems || [];
    if (!items.length) return;
    haptic.success();
    var lines = ['【千摊智脑 · 今日生鲜智能补货清单】'];
    items.forEach(function (it, idx) {
      lines.push((idx + 1) + '. ' + it.display_name + ' +' + it.suggestedRestockQty + (it.unit || '斤') + ' (估¥' + it.estRestockCost + ')');
    });
    lines.push('预计总进货支出：¥' + this.data.totalEstRestockCost);
    lines.push('请配送中心于明晨 05:30 前准时送达。');
    var text = lines.join('\n');
    wx.setClipboardData({
      data: text,
      success: function () {
        wx.showToast({ title: '订货单已复制到剪贴板', icon: 'success' });
      }
    });
  },

  goToPurchaseOrder: function () {
    this.setData({ showRestockModal: false });
    wx.navigateTo({ url: '/pages/purchase/purchase' });
  },
});
