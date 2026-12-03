/** 经营台 v3.2 */
var app = getApp();
var ui = require('../../utils/ui');
var Theme = require('../../utils/theme');
var invStatus = require('../../utils/inventory-status');
var PushRules = require('../../utils/push-rules');
var fmt = require('../../utils/format'); // P1 优化：hero 金额千分位展示字段（*Text），原数值字段保持不动
var TimeFormat = require('../../utils/time-format'); // 后端 naive-UTC ISO 串统一按 UTC 解析（QA2-15 同类）
var skinBehavior = require('../../utils/skin-behavior');
var storage = require('../../utils/storage');
var TargetProgress = require('../../utils/target-progress');
// 首页缓存按商户隔离：换账号/员工登录时不能看到上一位摊主的经营数据
function homeCacheKey() { return storage.homeCacheKey(app.getMerchantId()); }
var CACHE_TTL = 300000; // 缓存有效期 5 分钟
// 时段皮肤 → 摊主口语（hero chip 文案 / ActionSheet 选项共用一份，避免两处漂移）
var SKIN_LABELS = { morning: '早市', noon: '午市', evening: '晚市' };

function resolveInitSkin() {
  try {
    if (app && typeof app.resolveSkin === 'function') return app.resolveSkin();
  } catch (e) {}
  try {
    return Theme.resolveSkin();
  } catch (e) {
    return 'noon';
  }
}

var initSkin = resolveInitSkin();

Page({
  behaviors: [skinBehavior],
  data: {
    merchantName: '', skin: initSkin, skinLabel: SKIN_LABELS[initSkin] || '午市', greeting: Theme.getGreeting(),
    showSkeleton: false, loadError: false, staleData: false,
    todayRevenue: 0, todayCost: 0, todayProfit: 0, todayPurchaseCost: 0, riskScore: 0,
    // 金额千分位展示字段（WXML 只绑 *Text；JS 层用 fmt.money 生成）
    todayRevenueText: '0.00', todayCostText: '0.00', todayProfitText: '0.00', todayPurchaseCostText: '0.00',
    riskLevel: '低风险', riskColor: 'var(--brand-ink)',
    expiringCount: 0, inventoryCategoryCount: 0, inStockCount: 0, lowStockCount: 0,
    tomorrowProcureDesc: '进货重点：结合今日动销，提前向供货商下达明日采购单',
    weather: null, recentRecords: [],
    // 实时经营线索时间轴与过滤
    liveLogFilter: 'all', hideZeroLogNoise: true,
    filteredRecentRecords: [], rawRecentCount: 0, recentNoiseCount: 0,
    networkOnline: true, showBackToTop: false,
    // 布局 v9：首屏降噪 —— 次要区块默认收起、打烊长卡默认折叠成标题+摘要（仅新增布尔，不改动任何业务字段）
    moreOpen: false, closingOpen: false,
    // 员工身份且无 view_profit：经营数据（毛利/营收/趋势）整块隐藏，避免 ¥0.00 误导
    noProfitPermission: false,
    // 每日营收目标（存后端 preferences，本地按商户缓存一份用于离线展示）
    dailyTarget: 0, dailyTargetText: '0', dailyTargetPct: 0, dailyTargetBarPct: 0,
    dailyTargetRemainText: '0.00', dailyTargetAchieved: false,
    weekBars: [], weekSum: '', weekAvg: '',
    // N9 G1：首页「今日待办」证照到期红条（纯读 /insights/expiring-certificates，失败静默降级）
    expiringCertCount: 0, expiringCertExpired: 0,
    todayTasks: [{ id: 'steady', tone: 'good', glyph: '稳',
      title: '当前没有紧急待办', desc: '经营状态平稳，可以查看今日建议安排下一轮进货。',
      action: '看建议', route: 'advisor' }],

    // 晨间快报：文案由 _buildMorningBriefing 按真实 expiringCount 动态生成
    // （修复 MOD-21：原「已排查2个临期批次」为写死虚构数字，且从不随数据更新）
    morningBriefingText: '正在加载今日经营快报…',
  },

  // 修复（MOD-53）：原「点击朗读」为纯视觉伪装（全工程无 InnerAudioContext/TTS
  // 调用，仅翻转布尔+setTimeout 复位）。改为真实可用的复制晨报。
  copyMorningBriefing: function () {
    try { require('../../utils/haptic').selection(); } catch (e) {}
    wx.setClipboardData({
      data: this.data.morningBriefingText,
      success: function () {
        wx.showToast({ title: '晨报已复制', icon: 'success' });
      }
    });
  },

  // 按真实数据构建晨报文案（不含虚构数字）；无数据时用中性文案
  _buildMorningBriefing: function (db) {
    var hour = new Date().getHours();
    var expiring = db ? (Number(db.expiring_count) || 0) : null;
    if (expiring == null) return '今日经营快报生成中，数据加载完成后自动更新。';
    if (expiring > 0) {
      return '今日有 ' + expiring + ' 个临期批次，建议早市优先安排折价清货，减少腐损。';
    }
    return '当前无临期预警批次，库存鲜度状况平稳，按计划出摊即可。';
  },

  // 布局 v9：更多经营数据 / 打烊复盘折叠开关（只翻转布尔，不触碰业务数据/API）
  toggleMore: function () { this.setData({ moreOpen: !this.data.moreOpen }); },
  toggleClosing: function () { this.setData({ closingOpen: !this.data.closingOpen }); },

  _loadTimer: null,

  onLoad: function () {
    // 网络状态指示灯：globalData 只记录状态，首屏 pill 需要页面级 setData 才会变色
    var self = this;
    this._netListener = function (res) {
      self.setData({ networkOnline: res.isConnected });
    };
    wx.onNetworkStatusChange(this._netListener);
    wx.getNetworkType({
      success: function (res) {
        self.setData({ networkOnline: res.networkType && res.networkType !== 'none' });
      }
    });
  },

  onShow: function () {
    try {
      // Theme.apply 只设置 skin/skinClass, 不设置 greeting/skinLabel;
      // 这里一并补上时段问候语与皮肤文案, 让"早上好/下午好/晚上好"与"早市/午市/晚市"在进入时即同步
      var skin = Theme.apply(this);
      this.setData({
        merchantName: app.globalData.merchantName || '老板',
        greeting: Theme.getGreeting(),
        skinLabel: SKIN_LABELS[skin] || '午市',
      });
    } catch (e) {
      app.logError('index/onShow', e, { silent: true });
    }

    // 员工身份且无 view_profit：先按权限隐藏经营数字，再读缓存/远程
    var noPerm = !!(app.isStaffMode && app.isStaffMode() && !app.hasPermission('view_profit'));
    if (noPerm !== this.data.noProfitPermission) this.setData({ noProfitPermission: noPerm });

    // BUG-024：30s 节流，反复切换底部 tab 时不再每次全量重发约 7 个并发请求。
    // 下拉刷新走独立入口（onPullDownRefresh），不受此节流影响。
    // 若其他页面已写入经营数据（reportDataVersion 递增）或切换了商户/员工身份，立即失效节流。
    var mid = typeof app.getMerchantId === 'function' ? app.getMerchantId() : (app.globalData && app.globalData.merchantId) || '';
    var isStaff = !!(app.isStaffMode && app.isStaffMode());
    var staffId = (app.globalData && app.globalData.staffInfo && (app.globalData.staffInfo.id || app.globalData.staffInfo.staff_id)) || '';
    var scopeKey = (mid || '') + ':' + (isStaff ? (staffId || 'staff') : 'owner');
    var scopeChanged = this._lastRefreshScope !== scopeKey;
    var now = Date.now();
    var dataVer = typeof app.getReportDataVersion === 'function' ? app.getReportDataVersion() : 0;
    if (!scopeChanged && this._lastRemoteRefresh && now - this._lastRemoteRefresh < 30000 && this._lastDataVer === dataVer) return;
    this._lastRemoteRefresh = now;
    this._lastDataVer = dataVer;
    this._lastRefreshScope = scopeKey;

    // 策略1: 有新鲜缓存? 直接渲染, 后台静默刷新
    // 无 view_profit 的员工不读老板缓存，避免任务卡/流水金额泄露经营数据
    var cached = noPerm ? null : wx.getStorageSync(homeCacheKey());
    if (cached && cached.ts && (Date.now() - cached.ts < CACHE_TTL)) {
      this._applyCache(cached, false); // 新鲜缓存 ≠ 过期，不闪「可能过期」横幅（MOD-59）
      this._fetchRemote(false);
    } else {
      // 策略2: 无缓存或过期 → 先用默认内容渲染, 后台静默拉取
      this._fetchRemote(false);
    }

    this.loadWeather();
    this._loadYdayTrend();
    this._loadWeekTrend();
    this._loadDailyTarget(scopeChanged);
    this._loadExpiringCerts();
  },

  onReady: function () {
    // 绝对保险: 最多 4 秒后强制隐藏骨架屏, 保证内容一定出现
    var self = this;
    // BUG-024：保存句柄并在 onHide/onUnload 清理，避免页面销毁后仍 setData
    if (this._skeletonTimer) { clearTimeout(this._skeletonTimer); this._skeletonTimer = null; }
    this._skeletonTimer = setTimeout(function () {
      self._skeletonTimer = null;
      if (self.data.showSkeleton) {
        self.setData({ showSkeleton: false });
      }
    }, 4000);
  },

  onHide: function () {
    // 页面隐藏时清除定时器, 防止内存泄漏
    if (this._loadTimer) { clearTimeout(this._loadTimer); this._loadTimer = null; }
    if (this._skeletonTimer) { clearTimeout(this._skeletonTimer); this._skeletonTimer = null; }
  },

  onUnload: function () {
    if (this._loadTimer) { clearTimeout(this._loadTimer); this._loadTimer = null; }
    if (this._skeletonTimer) { clearTimeout(this._skeletonTimer); this._skeletonTimer = null; }
    if (this._netListener) wx.offNetworkStatusChange(this._netListener);
    this._netListener = null;
    require('../../utils/page-cleanup').cleanup(this);
  },

  onPullDownRefresh: function () {
    // 下拉刷新: 强制重新请求
    var mid = typeof app.getMerchantId === 'function' ? app.getMerchantId() : (app.globalData && app.globalData.merchantId) || '';
    var isStaff = !!(app.isStaffMode && app.isStaffMode());
    var staffId = (app.globalData && app.globalData.staffInfo && (app.globalData.staffInfo.id || app.globalData.staffInfo.staff_id)) || '';
    this._lastRefreshScope = (mid || '') + ':' + (isStaff ? (staffId || 'staff') : 'owner');
    this._lastRemoteRefresh = Date.now();
    this._lastDataVer = typeof app.getReportDataVersion === 'function' ? app.getReportDataVersion() : 0;
    this.setData({ showSkeleton: true, staleData: false });
    this._fetchRemote(true, function () { wx.stopPullDownRefresh(); });
    this.loadWeather();
    this._loadYdayTrend();
    this._loadWeekTrend();
    this._loadExpiringCerts();
    // 每日目标同样强制重拉：他端改完目标后下拉即可生效（force 绕过 60s 节流，
    // 否则 onShow 刚拉过、下拉落在节流窗口内拿到的仍是旧值）
    this._loadDailyTarget(true);
    // 修复（MOD-58）：日报组件 refresh() 此前从未被接线（组件也无 id 不可
    // selectComponent），下拉刷新后其余数据更新而日报卡停留在 60s 缓存内容
    var report = this.selectComponent('#dailyReport');
    if (report && report.refresh) report.refresh();
  },

  /* ── N9 G1：证照到期红条（纯读聚合，失败静默降级，绝不阻塞首屏）── */
  _loadExpiringCerts: function () {
    var self = this;
    app.request({ url: '/insights/expiring-certificates', data: { days: 30 }, silentError: true })
      .then(function (d) {
        var data = d || {};
        var items = Array.isArray(data.items) ? data.items : [];
        var total = Number(data.total);
        if (!isFinite(total)) total = items.length;
        var expired = items.filter(function (it) { return it && it.level === 'expired'; }).length;
        self.setData({ expiringCertCount: total, expiringCertExpired: expired });
      })
      .catch(function () {
        // 端点尚未就绪 / 网络异常 / 无 view_profit 权限：全部静默，
        // 保留上一次成功结果，不弹 toast、不改首屏其它状态。
      });
  },

  /** 红条可操作分流 → 供应商证照台账 */
  goSupplierCerts: function () {
    wx.navigateTo({ url: '/pages/supplier/supplier' });
  },

  /* ── 较昨日趋势（昨日营收来自 /reports/daily，与"我的"页同源）── */

  _loadYdayTrend: function () {
    var self = this;
    app.request({ url: '/reports/daily', silentError: true }).then(function (d) {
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
    app.request({ url: '/reports/trends', data: { days: 7 }, silentError: true }).then(function (list) {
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

  navigateToReport: function () {
    if (this.data.noProfitPermission) {
      wx.showToast({ title: '当前身份无查看权限', icon: 'none' });
      return;
    }
    wx.navigateTo({ url: '/pkg-insight/report/report' });
  },

  // ── 长列表悬浮回顶 ──
  onPageScroll: function (e) {
    var show = e.scrollTop > 350;
    if (show !== this.data.showBackToTop) {
      this.setData({ showBackToTop: show });
    }
  },

  scrollToTop: function () {
    wx.pageScrollTo({ scrollTop: 0, duration: 250 });
    try { var haptic = require('../../utils/haptic'); haptic.selection(); } catch (e) {}
  },

  applySkin: function (skin) {
    if (skin !== 'morning' && skin !== 'evening') skin = 'noon';
    var greet = Theme.getGreeting();
    this.setData({ skin: skin, skinLabel: SKIN_LABELS[skin] || '午市', greeting: greet });
  },

  onSkinChange: function (e) {
    var skin = e.currentTarget.dataset.skin;
    // 走 app.setSkinManual：校验 + 写 globalData + 持久化（只写 globalData 重启即丢）
    app.setSkinManual(skin);
    this.applySkin(skin);
  },

  /** 时段皮肤选择：hero 只保留当前时段的紧凑 chip，点开用原生 ActionSheet 切换。
   *  三段时间分段器在 375px 宽下会把问候语挤成两字 + 淹没商户名，故收敛为单 chip。 */
  openSkinPicker: function () {
    var self = this;
    var keys = ['morning', 'noon', 'evening'];
    var labels = keys.map(function (k) { return SKIN_LABELS[k]; });
    try { require('../../utils/haptic').light(); } catch (e) {}
    ui.choose({
      title: '选择时段皮肤',
      items: labels.map(function (label) { return { label: label }; }),
    }).then(function (r) {
      if (!r) return;
      var skin = keys[r.index];
      if (!skin || skin === self.data.skin) return;
      app.setSkinManual(skin);
      self.applySkin(skin);
      wx.showToast({ title: '已切换到' + SKIN_LABELS[skin], icon: 'none' });
    });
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
    // 修复（MOD-55）：超时兜底渲染后，迟到的响应不再重复触发渲染/写缓存
    this._renderDone = false;

    // 清除之前的定时器
    if (this._loadTimer) { clearTimeout(this._loadTimer); }

    // 超时保护 2.5 秒 (从 8s 大幅缩短)
    if (showSkel) {
      this._loadTimer = setTimeout(function () {
        self._loadTimer = null;
        if (pending > 0) {
          pending = 0;
          self._renderDone = true;
          self._renderHomeData(results, true);
        }
        if (onDone) onDone();
      }, 2500);
    }

    function checkDone() {
      pending--;
      if (pending > 0) return;
      // 超时兜底已渲染过：迟到响应使 pending 变负也不再重复渲染
      if (self._renderDone) return;
      self._renderDone = true;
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
    app.request({ url: '/twin/dashboard', silentError: true }).then(function (d) {
      results.dashboard = d;
      if (self.data.noProfitPermission) self.setData({ noProfitPermission: false });
      checkDone();
    }).catch(function (e) {
      // 403 = 员工无 view_profit：这不是故障，是权限设计。整块隐藏经营数字，不弹错误。
      if (e && e.statusCode === 403 && app.isStaffMode && app.isStaffMode()) {
        self.setData({ noProfitPermission: true });
      }
      onFail('dashboard', e);
    });

    app.request({ url: '/inventory/current' }).then(function (items) {
      results.inventory = Array.isArray(items) ? items : []; checkDone();
    }).catch(function (e) { onFail('inventory', e); });

    app.request({ url: '/voice/logs', data: { page: 1, limit: 10 } }).then(function (data) {
      results.logs = data; checkDone();
    }).catch(function (e) { onFail('logs', e); });

    // N4/R9：高风险事项进首页待办 —— 待确认顾客自助单 + 逾期预订。
    // 静默独立请求（不计入 pending），晚于主数据到达时按 _lastData 重建待办；
    // 失败置 null，规则引擎对 null 不判定（同 voiceCount 缺省口径）。
    app.request({ url: '/pos/orders/customer-pending', silentError: true }).then(function (list) {
      self._pendingCustomerOrders = Array.isArray(list) ? list.length : 0;
      self._rebuildTasksFromLast();
    }).catch(function () { self._pendingCustomerOrders = null; });

    app.request({ url: '/ops/preorders?days=90', silentError: true }).then(function (d) {
      var today = (d && d.today) || '';
      var count = 0;
      ((d && d.items) || []).forEach(function (p) {
        if (p && p.status === 'pending' && p.pickup_date && p.pickup_date < today) count += 1;
      });
      self._overduePreorders = count;
      self._rebuildTasksFromLast();
    }).catch(function () { self._overduePreorders = null; });
  },

  /** 自助单/逾期预订计数晚到时，用最近一次成功数据重建待办（同 loadWeather 模式） */
  _rebuildTasksFromLast: function () {
    var last = this._lastData;
    if (last && last.db) {
      this.setData({ todayTasks: this._rebuildTasks(last.db, last.items, last.recent) });
    }
  },

  _formatHomeLogTime: function (ts) {
    if (!ts) return '刚刚';
    // 后端 naive-UTC ISO 串：统一走 time-format 按 UTC 解析（斜杠+T 混合格式为 Invalid Date，兜底恒显「刚刚」）
    var epoch = TimeFormat.toTimestamp(ts);
    if (isNaN(epoch)) return '刚刚';
    var d = new Date(epoch);
    var diffMs = Date.now() - d.getTime();
    if (diffMs < 0) diffMs = 0;
    var mins = Math.floor(diffMs / 60000);
    if (mins < 3) return '刚刚';
    if (mins < 60) return mins + '分钟前';
    var today = new Date();
    var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
    var timeStr = pad(d.getHours()) + ':' + pad(d.getMinutes());
    if (d.toDateString() === today.toDateString()) return timeStr;
    var yday = new Date(today.getTime() - 86400000);
    if (d.toDateString() === yday.toDateString()) return '昨日 ' + timeStr;
    return pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + timeStr;
  },

  _filterRecentRecords: function () {
    var raw = this._rawRecentLogs || [];
    var filter = this.data.liveLogFilter;
    var hideZero = this.data.hideZeroLogNoise;

    var filtered = raw.filter(function (r) {
      if (filter !== 'all' && r.category !== filter) return false;
      if (hideZero && !r.amountText && r.display_text === '一笔经营事件') return false;
      return true;
    });

    this.setData({
      filteredRecentRecords: filtered,
      rawRecentCount: raw.length,
      recentNoiseCount: raw.length - filtered.length,
    });
  },

  changeLiveLogFilter: function (e) {
    var f = e.currentTarget.dataset.filter;
    this.setData({ liveLogFilter: f });
    this._filterRecentRecords();
  },

  toggleLogNoise: function () {
    this.setData({ hideZeroLogNoise: !this.data.hideZeroLogNoise });
    this._filterRecentRecords();
  },

  resetLogFilters: function () {
    this.setData({ liveLogFilter: 'all', hideZeroLogNoise: true });
    this._filterRecentRecords();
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
      var cached = this.data.noProfitPermission ? null : wx.getStorageSync(homeCacheKey());
      if (cached && cached.ts) {
        this._applyCache(cached, true); // 用缓存填充, 标记可能过期
        return;
      }
      // 彻底没数据 → 显式标记加载失败，不再用零值伪装"一切正常"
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
    var allRecent = [];
    if (logs) {
      var list = Array.isArray(logs) ? logs : ((logs && logs.items) || []);
      // 倒序排列：最新的记录排在最前
      list.sort(function (a, b) {
        var tA = a.created_at || a.time || '';
        var tB = b.created_at || b.time || '';
        var diff = tB.localeCompare(tA);
        if (diff !== 0) return diff;
        return (Number(b.id) || 0) - (Number(a.id) || 0);
      });

      allRecent = list.map(function (item, idx) {
        var parsed = item.parsed_event || {};
        var evtType = (parsed.event_type || '').toLowerCase();
        var text = item.asr_text || '';
        var rawAmt = item.total_amount != null ? item.total_amount
          : (parsed.total_amount != null ? parsed.total_amount : parsed.amount);
        var hasAmt = rawAmt != null && rawAmt !== '' && isFinite(Number(rawAmt)) && Number(rawAmt) > 0;
        var amtStr = hasAmt ? Number(rawAmt).toFixed(2) : '';

        var category = 'other';
        var tag = '记录';
        var tone = 'muted';
        var glyph = 'edit';
        var amountText = '';

        if (evtType.indexOf('sale') >= 0 || text.indexOf('卖') >= 0 || text.indexOf('收银') >= 0) {
          category = 'sale';
          tag = '收银';
          tone = 'green';
          glyph = 'coin';
          if (amtStr) amountText = '+¥' + amtStr;
        } else if (evtType.indexOf('purchase') >= 0 || text.indexOf('进') >= 0 || text.indexOf('采') >= 0) {
          category = 'purchase';
          tag = '进货';
          tone = 'blue';
          glyph = 'truck';
          if (amtStr) amountText = '-¥' + amtStr;
        } else if (evtType.indexOf('expense') >= 0) {
          category = 'other';
          tag = '支出';
          tone = 'amber';
          glyph = 'coin';
          if (amtStr) amountText = '-¥' + amtStr;
        } else if (evtType.indexOf('waste') >= 0 || text.indexOf('损') >= 0 || text.indexOf('烂') >= 0) {
          category = 'waste';
          tag = '报损';
          tone = 'tomato';
          glyph = 'leaf';
          if (parsed.quantity) amountText = '-' + parsed.quantity + (parsed.unit || '斤');
        } else if (evtType.indexOf('credit') >= 0 || text.indexOf('欠') >= 0 || text.indexOf('赊') >= 0) {
          category = 'debt';
          tag = '记欠';
          tone = 'amber';
          glyph = 'clipboard';
          if (amtStr) amountText = '欠¥' + amtStr;
        } else if (amtStr) {
          amountText = '¥' + amtStr;
        }

        var fallback = [parsed.event_type, parsed.product, parsed.quantity && (parsed.quantity + (parsed.unit || ''))].filter(Boolean).join(' · ');

        return {
          id: item.id || ('rec_' + idx),
          category: category,
          tag: tag,
          tone: tone,
          glyph: glyph,
          amountText: amountText,
          display_text: text || fallback || '一笔经营事件',
          timeClue: self._formatHomeLogTime(item.created_at || item.time),
          isLiveLatest: idx === 0,
        };
      });

      recent = allRecent.slice(0, 3);
    }

    this._rawRecentLogs = allRecent;

    // 保存最近一次成功渲染的原始数据，供天气异步返回后重建待办（降雨规则需要 weather）
    this._lastData = { db: db, items: items, recent: recent };

    var tasks = this._rebuildTasks(db, items, recent);

    // 修复（MOD-22/23）：/twin/dashboard 单独失败时不算 allFailed，但也不能用
    // ¥0.00 冒充真实数据——置 dashboardFailed，hero/打烊卡隐藏金额（wxml 门控），
    // 金额字段保留上次值，且缓存跳过金额字段（避免零值污染 5 分钟首页缓存）。
    var dbFailed = !db;
    var patch = {
      showSkeleton: false, loadError: false, staleData: false,
      dashboardFailed: dbFailed,
      inventoryCategoryCount: items.length,
      inStockCount: inStock, lowStockCount: low,
      recentRecords: recent, todayTasks: tasks,
    };
    if (!dbFailed) {
      // 经营台口径：收入=净销售额（扣退款）、成本=已售成本（COGS）、毛利=收入-成本；
      // 采购支出（进货全额）单列展示，不与成本混用。
      patch.todayRevenue = Number(db.today_revenue) || 0;
      patch.todayCost = Number(db.today_cost) || 0;
      patch.todayProfit = Number(db.today_profit) || 0;
      patch.todayPurchaseCost = Number(db.today_purchase_cost) || 0;
      patch.riskScore = Number(db.risk_score) || 0;
      patch.expiringCount = Number(db.expiring_count) || 0;
      patch.morningBriefingText = this._buildMorningBriefing(db);
    } else {
      patch.morningBriefingText = '今日经营数据暂时没有取到，下拉刷新或稍后再试。';
    }

    // P1 优化：hero 金额千分位展示字段（WXML 不能直接调函数，JS 层算好再 setData）
    if (!dbFailed) {
      patch.todayRevenueText = fmt.money(patch.todayRevenue);
      patch.todayCostText = fmt.money(patch.todayCost);
      patch.todayProfitText = fmt.money(patch.todayProfit);
      patch.todayPurchaseCostText = fmt.money(patch.todayPurchaseCost);
      Object.assign(patch, this._targetPatch(patch.todayRevenue));
    }
    patch.tomorrowProcureDesc = low > 0
      ? ('检测到 ' + low + ' 种商品库存见底，建议尽快确认明日补货清单并发送供货商')
      : '进货重点：结合今日动销，提前向供货商下达明日采购单';

    // 写缓存（修复 MOD-23：dashboard 失败时跳过金额/风险/临期字段，防止零值
    // 污染缓存——下次 onShow 命中缓存会秒显 0.00 并标 staleData）
    var cachePayload = { ts: Date.now(),
      dashboardFailed: dbFailed,
      inventoryCategoryCount: patch.inventoryCategoryCount,
      inStockCount: patch.inStockCount, lowStockCount: patch.lowStockCount,
      recentRecords: recent, todayTasks: tasks,
    };
    if (!dbFailed) {
      cachePayload.todayRevenue = patch.todayRevenue;
      cachePayload.todayCost = patch.todayCost;
      cachePayload.todayProfit = patch.todayProfit;
      cachePayload.todayPurchaseCost = patch.todayPurchaseCost;
      cachePayload.riskScore = patch.riskScore;
      cachePayload.expiringCount = patch.expiringCount;
      cachePayload.morningBriefingText = patch.morningBriefingText;
    }
    wx.setStorageSync(homeCacheKey(), cachePayload);

    var wasAchieved = this.data.dailyTargetAchieved;
    this.setData(patch, function () {
      self._updateRiskLevel();
      self._renderYdayTrend();
      self._filterRecentRecords();
      // 今日首次达标：一次轻提示，不打断操作（每天最多一次）
      if (!wasAchieved && self.data.dailyTargetAchieved && self.data.dailyTarget > 0) {
        self._celebrateTarget();
      }
    });
  },

  _celebrateTarget: function () {
    var d = new Date();
    var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
    var day = d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
    var key = storage.KEYS.TARGET_CELEBRATED + '_' + (app.getMerchantId() || 'anon') + '_' + day;
    try {
      if (wx.getStorageSync(key)) return;
      wx.setStorageSync(key, true);
    } catch (e) { return; }
    try { require('../../utils/haptic').medium(); } catch (e) {}
    try {
      var broadcast = require('../../utils/broadcast');
      broadcast.announceTarget(this.data.dailyTarget);
    } catch (e) {}
    wx.showToast({ title: '今日目标达成，辛苦了！', icon: 'none', duration: 2600 });
  },

  /** 从缓存快速恢复页面内容；stale 标记数据可能过期
   * （修复 MOD-59：onShow 命中新鲜缓存时传 stale=false，不再常驻「可能过期」横幅） */
  _applyCache: function (cached, stale) {
    var self = this;
    var dbFailed = !!cached.dashboardFailed;
    var patch = {
      showSkeleton: false, loadError: false, staleData: !!stale,
      dashboardFailed: dbFailed,
      inventoryCategoryCount: cached.inventoryCategoryCount || 0,
      inStockCount: cached.inStockCount || 0,
      lowStockCount: cached.lowStockCount || 0,
      recentRecords: cached.recentRecords || [],
      todayTasks: cached.todayTasks || [],
      morningBriefingText: cached.morningBriefingText || this.data.morningBriefingText,
    };
    if (!dbFailed) {
      patch.todayRevenue = cached.todayRevenue || 0;
      patch.todayCost = cached.todayCost || 0;
      patch.todayProfit = cached.todayProfit || 0;
      patch.todayPurchaseCost = cached.todayPurchaseCost || 0;
      patch.riskScore = cached.riskScore || 0;
      patch.expiringCount = cached.expiringCount || 0;
      // P1 优化：缓存只存原始数值，展示字段在此按同一口径重算（旧缓存无新字段也兼容）
      patch.todayRevenueText = fmt.money(cached.todayRevenue || 0);
      patch.todayCostText = fmt.money(cached.todayCost || 0);
      patch.todayProfitText = fmt.money(cached.todayProfit || 0);
      patch.todayPurchaseCostText = fmt.money(cached.todayPurchaseCost || 0);
      Object.assign(patch, this._targetPatch(cached.todayRevenue || 0));
    }
    this.setData(patch, function () {
      self._updateRiskLevel();
      self._renderYdayTrend();
    });
  },

  // ── 每日营收目标 ──────────────────────────────
  _targetCacheKey: function () {
    return storage.KEYS.DAILY_TARGET_CACHE + '_' + (app.getMerchantId() || 'anon');
  },

  /** 目标进度展示字段（纯计算在 utils/target-progress，页面只负责取目标值） */
  _targetPatch: function (revenue) {
    return TargetProgress.build(this.data.dailyTarget, revenue);
  },

  _refreshTargetFields: function () {
    this.setData(this._targetPatch(this.data.todayRevenue));
  },

  /** 先读本地缓存秒显，再拉后端偏好校正（60 秒内不重复拉；force=true 强制绕过节流） */
  _loadDailyTarget: function (force) {
    var self = this;
    var cached = Number(wx.getStorageSync(this._targetCacheKey())) || 0;
    if (cached > 0) {
      this.setData({ dailyTarget: cached }, function () { self._refreshTargetFields(); });
    }
    var now = Date.now();
    if (!force && now - (this._targetLoadedAt || 0) < 60000) return;
    app.request({ url: '/auth/me/preferences', antiDuplicate: true }).then(function (prefs) {
      self._targetLoadedAt = Date.now();
      var t = Number(prefs && prefs.daily_revenue_target) || 0;
      wx.setStorageSync(self._targetCacheKey(), t);
      self.setData({ dailyTarget: t }, function () { self._refreshTargetFields(); });
    }).catch(function () {});
  },

  editDailyTarget: function () {
    if (app.isStaffMode()) {
      wx.showToast({ title: '员工身份不能修改经营目标', icon: 'none' });
      return;
    }
    var self = this;
    var current = Number(this.data.dailyTarget) || 0;
    ui.prompt({
      title: '今日营收目标',
      placeholder: '如 800；留空或 0 = 不设目标',
      value: current > 0 ? String(current) : '',
      inputType: 'number',
    }).then(function (raw) {
      if (raw === null) return;
      raw = String(raw || '').trim();
      var val = raw === '' ? 0 : Number(raw);
      if (!isFinite(val) || val < 0 || val > 1e7) {
        wx.showToast({ title: '请输入 0~1000 万之间的金额', icon: 'none' });
        return;
      }
      app.request({
        url: '/auth/me/preferences', method: 'PUT', data: { daily_revenue_target: val },
      }).then(function (saved) {
        // 旧后端不识别该字段时会原样返回旧偏好：不能假装保存成功
        if (!saved || saved.daily_revenue_target === undefined) {
          wx.showToast({ title: '后端版本较旧，请重启服务后再试', icon: 'none', duration: 2600 });
          return;
        }
        wx.setStorageSync(self._targetCacheKey(), val);
        self.setData({ dailyTarget: val }, function () { self._refreshTargetFields(); });
        wx.showToast({ title: val > 0 ? '目标已设为 ¥' + fmt.money(val) : '已取消每日目标', icon: 'none' });
      }).catch(function () {
        wx.showToast({ title: '保存失败，请重试', icon: 'none' });
      });
    });
  },

  _updateRiskLevel: function () {
    var s = this.data.riskScore;
    var level = '', color = '';
    if (s <= 30) { level = '低风险'; color = 'var(--brand-ink)'; }
    else if (s <= 60) { level = '中等风险'; color = 'var(--warning-ink)'; }
    else { level = '高风险'; color = 'var(--danger-ink)'; }
    this.setData({ riskLevel: level, riskColor: color });
  },

  /** 待办卡片：消费统一规则引擎 utils/push-rules（与参谋页同源），仅做 index 版样式映射 */
  _rebuildTasks: function (db, items, recent, weather) {
    if (!db) {
      // 员工无 view_profit 时 dashboard 必然 403——这是权限设计，不是加载失败。
      // 用库存事实给一张可行动的卡，而不是制造「部分数据加载失败」的焦虑。
      if (this.data.noProfitPermission) {
        var lowCount = 0;
        (items || []).forEach(function (item) {
          var qty = invStatus.resolveQty(item);
          if (invStatus.isLowStock(qty, invStatus.resolveThreshold(item))) lowCount += 1;
        });
        if (lowCount > 0) {
          return [{
            id: 'staff_low_stock', tone: 'warn', glyph: '购',
            title: lowCount + ' 种商品库存见底',
            desc: '可以提醒老板补货，或先去库存页看看还剩多少。',
            action: '看库存', route: 'inventory',
          }];
        }
        return [{
          id: 'staff_ok', tone: 'good', glyph: '稳',
          title: '今天正常出摊就好',
          desc: '当前身份可记账、收银、查库存；经营数据由老板查看。',
          action: '看库存', route: 'inventory',
        }];
      }
      if (!recent) return [];
      return [{ id: 'partial', tone: 'normal', glyph: '记', title: '部分数据加载失败', desc: '请下拉刷新获取最新经营数据。', action: '下拉刷新', route: '' }];
    }
    var cards = PushRules.buildPushCards({
      dashboard: db,
      inventory: items,
      weather: weather || this.data.weather || null,
      recentCount: recent.length,
      // 待确认自助单 / 逾期预订计数（实例字段，_fetchRemote 静默请求回填；null 不判定）
      pendingCustomerOrders: this._pendingCustomerOrders == null ? null : this._pendingCustomerOrders,
      overduePreorders: this._overduePreorders == null ? null : this._overduePreorders,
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
    var clean = String(route).replace(/^\/?pages\//, '').split('/')[0];
    var url = String(route).indexOf('/') === 0 ? route : '/pages/' + route + '/' + route;
    if (clean === 'index' || clean === 'voice' || clean === 'inventory' || clean === 'advisor' || clean === 'profile') {
      return wx.switchTab({ url: '/pages/' + clean + '/' + clean });
    }
    wx.navigateTo({ url: url });
  },

  loadWeather: function () {
    var self = this;
    var city = app.getCity();
    // MOD-57：可选卡失败静默，不弹全局 toast
    app.request({ url: '/env/today', data: { city: city }, silentError: true }).then(function (d) {
      self.setData({ weather: d });
      // 天气晚于经营数据返回时，用最新天气重建待办（降雨预警规则依赖 weather）
      var last = self._lastData;
      if (last && last.db) {
        self.setData({ todayTasks: self._rebuildTasks(last.db, last.items, last.recent, d) });
      }
    }).catch(function () {});
  },

  // ── 页面导航（高频经营工作台入口）──
  navigateToVoice: function () {
    try { require('../../utils/haptic').light(); } catch (e) {}
    wx.switchTab({ url: '/pages/voice/voice' });
  },
  navigateToPos: function () {
    try { require('../../utils/haptic').light(); } catch (e) {}
    // pos 不在 tabBar（app.json tabBar 仅 index/voice/inventory/advisor/profile），switchTab 对非 tab 页必然 fail，改用 navigateTo
    wx.navigateTo({ url: '/pages/pos/pos' });
  },
  navigateToWaste: function () {
    try { require('../../utils/haptic').light(); } catch (e) {}
    wx.navigateTo({ url: '/pages/ops/ops?tab=waste' });
  },
  navigateToInventory: function () { wx.switchTab({ url: '/pages/inventory/inventory' }); },
  navigateToAdvisor: function () { wx.switchTab({ url: '/pages/advisor/advisor' }); },
  navigateToPurchase: function () {
    try { require('../../utils/haptic').light(); } catch (e) {}
    wx.navigateTo({ url: '/pages/purchase/purchase' });
  },
  navigateToOps: function () { wx.navigateTo({ url: '/pages/ops/ops?tab=customers' }); },
});
