/** 经营台 v3.2 */
var app = getApp();
var Theme = require('../../utils/theme');
var invStatus = require('../../utils/inventory-status');
var PushRules = require('../../utils/push-rules');
var fmt = require('../../utils/format'); // P1 优化：hero 金额千分位展示字段（*Text），原数值字段保持不动
var CACHE_KEY = 'homeCache';
var CACHE_TTL = 300000; // 缓存有效期 5 分钟

Page({
  data: {
    merchantName: '', skin: 'noon', greeting: '你好',
    showSkeleton: false, loadError: false, staleData: false,
    todayRevenue: 0, todayCost: 0, todayProfit: 0, todayPurchaseCost: 0, riskScore: 0,
    // 金额千分位展示字段（WXML 只绑 *Text；JS 层用 fmt.money 生成）
    todayRevenueText: '0.00', todayCostText: '0.00', todayProfitText: '0.00', todayPurchaseCostText: '0.00',
    riskLevel: '低风险', riskColor: '#1b7a44',
    expiringCount: 0, inventoryCategoryCount: 0, inStockCount: 0, lowStockCount: 0,
    weather: null, recentRecords: [],
    weekBars: [], weekSum: '', weekAvg: '',
    todayTasks: [{ id: 'steady', tone: 'good', glyph: '稳',
      title: '当前没有紧急待办', desc: '经营状态平稳，可以查看今日建议安排下一轮进货。',
      action: '看建议', route: 'advisor' }],
  },

  _loadTimer: null,

  onLoad: function () {
    // 首次加载,数据获取在 onShow 中处理
  },

  onShow: function () {
    try {
      // Theme.apply 只设置 skin/skinClass, 不设置 greeting;
      // 这里一并补上时段问候语, 让"早上好/下午好/晚上好"在页面进入时即生效
      this.setData({
        merchantName: app.globalData.merchantName || '老板',
        greeting: Theme.getGreeting(),
      });
      Theme.apply(this);
    } catch (e) {
      app.logError('index/onShow', e, { silent: true });
    }

    // 策略1: 有新鲜缓存? 直接渲染, 后台静默刷新
    var cached = wx.getStorageSync(CACHE_KEY);
    if (cached && cached.ts && (Date.now() - cached.ts < CACHE_TTL)) {
      this._applyCache(cached);
      this._fetchRemote(false);
    } else {
      // 策略2: 无缓存或过期 → 先用默认内容渲染, 后台静默拉取
      this._fetchRemote(false);
    }

    this.loadWeather();
    this._loadYdayTrend();
    this._loadWeekTrend();
  },

  onReady: function () {
    // 绝对保险: 最多 4 秒后强制隐藏骨架屏, 保证内容一定出现
    var self = this;
    setTimeout(function () {
      if (self.data.showSkeleton) {
        self.setData({ showSkeleton: false });
      }
    }, 4000);
  },

  onHide: function () {
    // 页面隐藏时清除定时器, 防止内存泄漏
    if (this._loadTimer) { clearTimeout(this._loadTimer); this._loadTimer = null; }
  },

  onUnload: function () {
    if (this._loadTimer) { clearTimeout(this._loadTimer); this._loadTimer = null; }
  },

  onPullDownRefresh: function () {
    // 下拉刷新: 强制重新请求
    this.setData({ showSkeleton: true, staleData: false });
    this._fetchRemote(true, function () { wx.stopPullDownRefresh(); });
    this.loadWeather();
    this._loadYdayTrend();
    this._loadWeekTrend();
  },

  /* ── 较昨日趋势（昨日营收来自 /reports/daily，与"我的"页同源）── */

  _loadYdayTrend: function () {
    var self = this;
    app.request({ url: '/reports/daily' }).then(function (d) {
      self._ydayRevenue = Number(d && d.yesterday_revenue) || 0;
      self._renderYdayTrend();
    }).catch(function () { /* 趋势缺失不影响首屏其余内容 */ });
  },

  /** 今日数字每次刷新后重算趋势；昨日无数据时不展示 */
  _renderYdayTrend: function () {
    var yday = this._ydayRevenue || 0;
    var today = Number(this.data.todayRevenue) || 0;
    var patch;
    if (yday > 0) {
      var pct = Math.round((today - yday) / yday * 100);
      patch = {
        ydayDir: pct > 0 ? 'up' : (pct < 0 ? 'down' : 'flat'),
        ydayText: (pct > 0 ? '+' : '') + pct + '%',
      };
    } else if (today > 0) {
      patch = { ydayDir: 'flat', ydayText: '昨日无账' };
    } else {
      patch = { ydayDir: '', ydayText: '' };
    }
    this.setData(patch);
  },

  /* ── 近 7 日营业额趋势（/reports/trends，与报告页同源；缺失时整卡隐藏）── */

  _loadWeekTrend: function () {
    var self = this;
    app.request({ url: '/reports/trends', data: { days: 7 } }).then(function (list) {
      var rows = Array.isArray(list) ? list : [];
      var revs = rows.map(function (r) { return Math.max(0, Number(r.revenue) || 0); });
      if (!revs.length) { self.setData({ weekBars: [] }); return; }
      var max = Math.max.apply(null, revs.concat([1]));
      var sum = revs.reduce(function (a, b) { return a + b; }, 0);
      self.setData({
        weekBars: revs.map(function (v) { return Math.max(8, Math.round(v / max * 100)); }),
        weekSum: self._fmtMoney(sum),
        weekAvg: self._fmtMoney(sum / revs.length),
      });
    }).catch(function () { /* 趋势缺失不影响首屏其余内容 */ });
  },

  _fmtMoney: function (n) {
    var v = Math.round(Number(n) || 0).toString();
    return v.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  },

  navigateToReport: function () { wx.navigateTo({ url: '/pkg-insight/report/report' }); },

  applySkin: function (skin) {
    if (skin !== 'morning' && skin !== 'evening') skin = 'noon';
    var greet = Theme.getGreeting();
    this.setData({ skin: skin, greeting: greet });
  },

  onSkinChange: function (e) {
    var skin = e.currentTarget.dataset.skin;
    app.globalData.skinManual = skin;
    this.applySkin(skin);
  },

  /* ── 远程数据获取 ── */

  /**
   * @param {boolean} showSkel - 是否在开始时显示骨架屏
   * @param {function} onDone  - 完成后的回调 (用于停止下拉刷新)
   */
  _fetchRemote: function (showSkel, onDone) {
    var self = this;
    var results = { dashboard: null, inventory: null, logs: null };
    var pending = 3;

    // 清除之前的定时器
    if (this._loadTimer) { clearTimeout(this._loadTimer); }

    // 超时保护 2.5 秒 (从 8s 大幅缩短)
    if (showSkel) {
      this._loadTimer = setTimeout(function () {
        self._loadTimer = null;
        if (pending > 0) {
          pending = 0;
          self._renderHomeData(results, true);
        }
        if (onDone) onDone();
      }, 2500);
    }

    function checkDone() {
      pending--;
      if (pending > 0) return;
      if (self._loadTimer) { clearTimeout(self._loadTimer); self._loadTimer = null; }
      self._renderHomeData(results, false);
      if (onDone) onDone();
    }

    function onFail(type, err) {
      app.logError('index/' + type, err, { silent: true });
      results[type] = null;
      checkDone();
    }

    // 3 个 API 并行请求
    app.request({ url: '/twin/dashboard' }).then(function (d) {
      results.dashboard = d; checkDone();
    }).catch(function (e) { onFail('dashboard', e); });

    app.request({ url: '/inventory/current' }).then(function (items) {
      results.inventory = Array.isArray(items) ? items : []; checkDone();
    }).catch(function (e) { onFail('inventory', e); });

    app.request({ url: '/voice/logs', data: { page: 1, limit: 3 } }).then(function (data) {
      results.logs = data; checkDone();
    }).catch(function (e) { onFail('logs', e); });
  },

  /* ── 渲染逻辑 ── */

  _renderHomeData: function (results, timedOut) {
    var self = this;
    var db = results.dashboard;
    var items = results.inventory || [];
    var logs = results.logs;

    // 全部失败 → 尝试缓存降级, 或显示错误状态
    var allFailed = !db && !items.length && !logs;
    if (allFailed || timedOut) {
      var cached = wx.getStorageSync(CACHE_KEY);
      if (cached && cached.ts) {
        this._applyCache(cached); // 用缓存填充, 标记可能过期
        return;
      }
      // 彻底没数据 → 显式标记加载失败，不再用零值伪装"一切正常"
      // (菜市场弱网环境下三接口全挂并不罕见，零值伪装会让摊主误判经营状态)
      this.setData({
        showSkeleton: false, loadError: true, staleData: false,
      });
      return;
    }

    // 至少有一项数据成功 → 正常渲染 (清掉之前的错误标记)
    if (this.data.loadError) {
      this.setData({ loadError: false });
    }

    // 正常渲染
    var inStock = 0, low = 0;
    items.forEach(function (item) {
      var qty = invStatus.resolveQty(item);
      if (invStatus.isInStock(qty)) inStock += 1;
      if (invStatus.isLowStock(qty, invStatus.resolveThreshold(item))) low += 1;
    });

    var recent = [];
    if (logs) {
      var list = Array.isArray(logs) ? logs : ((logs && logs.items) || []);
      recent = list.slice(0, 3).map(function (item) {
        var parsed = item.parsed_event || {};
        var fallback = [parsed.event_type, parsed.product, parsed.quantity && (parsed.quantity + (parsed.unit || ''))].filter(Boolean).join(' · ');
        var copy = {};
        Object.keys(item).forEach(function (key) { copy[key] = item[key]; });
        copy.display_text = item.asr_text || fallback || '一笔经营记录';
        return copy;
      });
    }

    // 保存最近一次成功渲染的原始数据，供天气异步返回后重建待办（降雨规则需要 weather）
    this._lastData = { db: db, items: items, recent: recent };

    var tasks = this._rebuildTasks(db, items, recent);

    var patch = {
      showSkeleton: false, loadError: false, staleData: false,
      // 经营台口径：收入=净销售额（扣退款）、成本=已售成本（COGS）、毛利=收入-成本；
      // 采购支出（进货全额）单列展示，不与成本混用。
      todayRevenue: db ? (Number(db.today_revenue) || 0) : 0,
      todayCost: db ? (Number(db.today_cost) || 0) : 0,
      todayProfit: db ? (Number(db.today_profit) || 0) : 0,
      todayPurchaseCost: db ? (Number(db.today_purchase_cost) || 0) : 0,
      riskScore: db ? (Number(db.risk_score) || 0) : 0,
      expiringCount: db ? (Number(db.expiring_count) || 0) : 0,
      inventoryCategoryCount: items.length,
      inStockCount: inStock, lowStockCount: low,
      recentRecords: recent, todayTasks: tasks,
    };

    // P1 优化：hero 金额千分位展示字段（WXML 不能直接调函数，JS 层算好再 setData）
    patch.todayRevenueText = fmt.money(patch.todayRevenue);
    patch.todayCostText = fmt.money(patch.todayCost);
    patch.todayProfitText = fmt.money(patch.todayProfit);
    patch.todayPurchaseCostText = fmt.money(patch.todayPurchaseCost);

    // 写缓存
    wx.setStorageSync(CACHE_KEY, { ts: Date.now(),
      todayRevenue: patch.todayRevenue, todayCost: patch.todayCost,
      todayProfit: patch.todayProfit, todayPurchaseCost: patch.todayPurchaseCost,
      riskScore: patch.riskScore,
      expiringCount: patch.expiringCount,
      inventoryCategoryCount: patch.inventoryCategoryCount,
      inStockCount: patch.inStockCount, lowStockCount: patch.lowStockCount,
      recentRecords: recent, todayTasks: tasks,
    });

    this.setData(patch, function () {
      self._updateRiskLevel();
      self._renderYdayTrend();
    });
  },

  /** 从缓存快速恢复页面内容 */
  _applyCache: function (cached) {
    var self = this;
    this.setData({
      showSkeleton: false, loadError: false, staleData: true,
      todayRevenue: cached.todayRevenue || 0,
      todayCost: cached.todayCost || 0,
      todayProfit: cached.todayProfit || 0,
      todayPurchaseCost: cached.todayPurchaseCost || 0,
      riskScore: cached.riskScore || 0,
      expiringCount: cached.expiringCount || 0,
      inventoryCategoryCount: cached.inventoryCategoryCount || 0,
      inStockCount: cached.inStockCount || 0,
      lowStockCount: cached.lowStockCount || 0,
      recentRecords: cached.recentRecords || [],
      todayTasks: cached.todayTasks || [],
      // P1 优化：缓存只存原始数值，展示字段在此按同一口径重算（旧缓存无新字段也兼容）
      todayRevenueText: fmt.money(cached.todayRevenue || 0),
      todayCostText: fmt.money(cached.todayCost || 0),
      todayProfitText: fmt.money(cached.todayProfit || 0),
      todayPurchaseCostText: fmt.money(cached.todayPurchaseCost || 0),
    }, function () {
      self._updateRiskLevel();
      self._renderYdayTrend();
    });
  },

  _updateRiskLevel: function () {
    var s = this.data.riskScore;
    var level = '', color = '';
    if (s <= 30) { level = '低风险'; color = '#1b7a44'; }
    else if (s <= 60) { level = '中等风险'; color = '#d99a26'; }
    else { level = '高风险'; color = '#d93a2b'; }
    this.setData({ riskLevel: level, riskColor: color });
  },

  /** 待办卡片：消费统一规则引擎 utils/push-rules（与参谋页同源），仅做 index 版样式映射 */
  _rebuildTasks: function (db, items, recent, weather) {
    if (!db) {
      if (!recent) return [];
      return [{ id: 'partial', tone: 'normal', glyph: '记', title: '部分数据加载失败', desc: '请下拉刷新获取最新经营数据。', action: '下拉刷新', route: '' }];
    }
    var cards = PushRules.buildPushCards({
      dashboard: db,
      inventory: items,
      weather: weather || this.data.weather || null,
      recentCount: recent.length,
    });
    var tasks = cards.map(function (c) {
      return {
        id: c.id,
        tone: c.severity === 'info' ? 'normal' : c.severity,
        glyph: c.glyph,
        title: c.title,
        desc: c.desc,
        action: c.action,
        route: c.route,
      };
    });
    if (tasks.length === 0) {
      tasks.push({ id: 'steady', tone: 'good', glyph: '稳', title: '当前没有紧急待办', desc: '经营状态平稳，可以查看今日建议安排下一轮进货。', action: '看建议', route: 'advisor' });
    }
    return tasks.slice(0, PushRules.MAX_CARDS);
  },

  handleTask: function (e) {
    var route = e.currentTarget.dataset.route;
    if (!route) { wx.startPullDownRefresh(); return; }
    if (route === 'voice' || route === 'inventory' || route === 'advisor') return wx.switchTab({ url: '/pages/' + route + '/' + route });
    if (route) wx.navigateTo({ url: '/pages/' + route + '/' + route });
  },

  loadWeather: function () {
    var self = this;
    var city = app.getCity();
    app.request({ url: '/env/today', data: { city: city } }).then(function (d) {
      self.setData({ weather: d });
      // 天气晚于经营数据返回时，用最新天气重建待办（降雨预警规则依赖 weather）
      var last = self._lastData;
      if (last && last.db) {
        self.setData({ todayTasks: self._rebuildTasks(last.db, last.items, last.recent, d) });
      }
    }).catch(function () {});
  },

  // ── 页面导航（v3.3 收敛：删除 8+ 项工具跳转，只保留两大高频动作与页面内既有入口）──
  navigateToVoice: function () { wx.switchTab({ url: '/pages/voice/voice' }); },
  navigateToWaste: function () { wx.navigateTo({ url: '/pages/ops/ops?tab=waste' }); },
  navigateToInventory: function () { wx.switchTab({ url: '/pages/inventory/inventory' }); },
  navigateToAdvisor: function () { wx.switchTab({ url: '/pages/advisor/advisor' }); },
});
