/**
 * 「我的」页面 v3.2 — 经营快照 + 快捷操作 + 设备同步 + 工具直达/折叠 + 设置入口 + 帮助
 * 摊位设置已拆为独立页面 /pkg-settings/stall-settings/stall-settings（低频页分包 pkg-settings）
 * v3.2 工具区收敛：17 职能宫格 → 常用 6 直达 + 更多工具折叠；租户入口移除；
 * v3.2.1 员工管理保留在「更多工具」折叠组（顶栏切换只管切身份，增删员工/配权限仍需入口）
 */
var app = getApp();
var ui = require('../../utils/ui');
var Theme = require('../../utils/theme');
var Permissions = require('../../utils/permissions');
var TimeFormat = require('../../utils/time-format'); // QA2-15 同类：UTC ISO 时间解析/格式化
var push = require('../../utils/push'); // 经营提醒开关（PRD R5）→ /push/settings、/push/status
var posOffline = require('../../utils/pos-offline'); // 收银台离线单队列（与 POS 页同一份数据）
var storage = require('../../utils/storage');

Page({
  data: {
    skinClass: '',
    // ① 经营快照
    snapshotLoading: true,
    snapshotError: false,
    snapshotLocked: false,
    todayRevenue: 0, todayRevenueDisplay: '0.00',
    todayOrders: 0, todayAov: '0.00', trendLabel: '—',
    weekTotal: 0, dayChangePct: null, dayChangeDir: '',

    // ② 快捷操作
    purchasePending: 0,

    // 员工身份切换（权限体系）
    staffMode: false,
    currentStaff: null,
    // 身份切换条显隐：默认按上次检查的缓存渲染（''!==false → 首次视为有），再由 /staff 校正
    hasStaff: wx.getStorageSync('qt_has_staff') !== false,
    // 快捷操作可见性（老板全开，员工按权限过滤）
    canDashboard: true, staffPermissionSummary: '', canManageSettings: true,
    canPos: true,
    canPurchase: true,

    // ③ 设备与同步
    devices: [], offlineQueueCount: 0, deviceError: false,

    // ④ 经营工具（v3.2 收敛）— 常用 6 直达 + 更多工具折叠
    //    原 17 宫格按开发者职能域分组，摊主视角改为「高频直达 + 低频折叠」。
    //    员工管理入口删除（顶栏身份切换已覆盖员工场景）；租户中心整页已下线。
    // v3.3 入口去重：采购/收银已在上方快捷操作，不再在此重复
    quickTools: [
      { page: 'stocktake', name: '盘点', glyph: '盘', tone: 'blue' },
      { page: 'ops', url: '/pages/ops/ops?tab=waste', name: '报损', glyph: '损', tone: 'corn' },
      { page: 'credit', name: '赊账客户', glyph: '欠', tone: 'corn' },
      { page: 'finance', name: '财务', glyph: '财', tone: 'green' },
      { page: 'catalog', name: '商品目录', glyph: '录', tone: 'blue' },
    ],
    // v3.3 入口去重：经营镜像(快捷操作)/数据导出(财务tab)/临期清货(库存页场景入口)/设备管理(设备与同步区) 均已有更顺的入口
    // v3.4 调研重组（2026-10-23）：常用=高频经营动作直达；进阶=低频工具折叠。
    //    熟客雷达/今日特价牌为市场调研新增（会员熟客 + 促销叫卖是摊贩两大刚需）。
    moreTools: [
      // report 已移入 pkg-insight 分包，goDeep 优先取 url 跳转；page 名保留供 Permissions.can 过滤
      { page: 'report', url: '/pkg-insight/report/report', name: '经营报告', glyph: '报', tone: 'blue' },
      { page: 'insight', url: '/pkg-insight/insight/insight', name: '智能分析', glyph: '析', tone: 'green' },
      { page: 'regulars', url: '/pkg-insight/regulars/regulars', name: '熟客雷达', glyph: '客', tone: 'corn' },
      { page: 'preorders', name: '预订留货', glyph: '订', tone: 'green' },
      { page: 'promo', url: '/pkg-settings/promo-board/promo-board', name: '特价牌', glyph: '牌', tone: 'corn' },
      { page: 'calendar', name: '经营日历', glyph: '历', tone: 'blue' },
      { page: 'supplier', name: '供应商', glyph: '供', tone: 'corn' },
    ],
    // 进阶工具（低频下沉，默认折叠）：沙盘/识货/追溯/员工
    advTools: [
      { page: 'sandbox', name: '决策沙盘', glyph: '算', tone: 'blue' },
      { page: 'vision', name: '拍照识货', glyph: '识', tone: 'blue' },
      { page: 'trace', name: '安全追溯', glyph: '溯', tone: 'green' },
      { page: 'staff', name: '员工管理', glyph: '员', tone: 'green' },
    ],
    moreOpen: false,

    // ⑤ 摊位设置入口（详情页：/pkg-settings/stall-settings/stall-settings）
    merchantName: '',
    planName: '', planIsAi: false,   // 订阅方案（tenant/subscription 只读，2026-10-24 机会 C）
    stallSummary: '',

    // ⑦ 关于
    appVersion: '1.0.0',
    // 大赛答辩演示入口仅开发版可见（体验版/正式版隐藏）
    demoBuild: false,

    // 经营提醒开关（PRD R5）：默认开启，进页后从 GET /push/status 校正（失败保持默认开）
    pushEnabled: true,
  },

  onShow: function () {
    this.applySkin();
    this.setData({ demoBuild: !!(app.isDevBuild && app.isDevBuild()) });
    this._syncStaffMode();
    this._refreshStaffPresence();
    this._loadMerchantName();
    this._loadStallSummary();
    this.loadSnapshot();
    this.loadDevices();
    this.refreshPurchasePending();
    this._loadPushSetting();
    this._loadPlanStatus();
  },

  // ── 员工身份切换（权限体系）──────────────────────────────
  _ROLE_LABELS: {
    owner: '老板', manager: '店长', cashier: '收银员',
    purchaser: '采购员', stocker: '理货员', market_admin: '市场管理',
  },

  _syncStaffMode: function () {
    var rawStaff = app.globalData.currentStaff;
    var staff = rawStaff ? Object.assign({}, rawStaff) : null;
    var summary = '';
    if (staff) {
      staff.roleLabel = this._ROLE_LABELS[staff.role] || staff.role;
      // 把权限键翻译成摊主/员工都能看懂的「能做什么」
      var labels = {
        view_profit: '看经营数据', change_price: '改价', purchase_confirm: '采购验收',
        supplier_payment: '供应商付款', credit_sale: '收银/赊账', order_refund: '退款',
        inventory_adjust: '库存调整', record_waste: '报损', daily_settle: '日结',
        void_record: '撤销记录', export_data: '导出', manage_staff: '员工管理',
        batch_lock: '批次锁定', batch_destroy: '批次销毁',
      };
      var perms = staff.permissions || [];
      var names = perms.map(function (p) { return labels[p]; }).filter(Boolean);
      summary = names.slice(0, 4).join('、');
      if (names.length > 4) summary += ' 等';
    }
    this.setData({
      staffMode: app.isStaffMode(), currentStaff: staff,
      staffPermissionSummary: summary,
      canManageSettings: app.canManageSettings(),
    });
    this._applyToolGroups();
    this._applyQuickActions();
  },

  /** 身份切换条只对有员工的摊位有意义；单人摊主常驻展示反成噪音，故按 /staff 实况显隐 */
  _refreshStaffPresence: function () {
    var self = this;
    if (app.isStaffMode()) {
      // 员工身份下条子承担“退出”入口，必须显示；且员工 token 拉员工列表会 403，跳过
      this.setData({ hasStaff: true });
      return;
    }
    app.request({ url: '/staff' }).then(function (list) {
      var has = (list || []).some(function (s) { return s.is_active; });
      try { wx.setStorageSync('qt_has_staff', has); } catch (e) {}
      self.setData({ hasStaff: has });
    }).catch(function () { /* 拉取失败沿用缓存值，避免闪隐 */ });
  },

  /** 按当前身份过滤工具入口：老板全量，员工只保留有权限页面（常用+进阶同规则） */
  _applyToolGroups: function () {
    if (!this._allQuickTools) {
      this._allQuickTools = this.data.quickTools;
      this._allMoreTools = this.data.moreTools;
      this._allAdvTools = this.data.advTools;
    }
    if (!app.isStaffMode()) {
      this.setData({ quickTools: this._allQuickTools, moreTools: this._allMoreTools, advTools: this._allAdvTools });
      return;
    }
    var permissions = (app.globalData.currentStaff && app.globalData.currentStaff.permissions) || [];
    var filterByPerm = function (list) {
      return (list || []).filter(function (item) {
        return Permissions.can(item.page, permissions);
      });
    };
    this.setData({
      quickTools: filterByPerm(this._allQuickTools),
      moreTools: filterByPerm(this._allMoreTools),
      advTools: filterByPerm(this._allAdvTools),
    });
  },

  /** 更多工具折叠/展开 */
  toggleMoreTools: function () {
    this.setData({ moreOpen: !this.data.moreOpen });
  },

  /** 快捷操作同样按权限收敛，避免员工看到无权限入口 */
  _applyQuickActions: function () {
    if (!app.isStaffMode()) {
      this.setData({ canDashboard: true, canPos: true, canPurchase: true });
      return;
    }
    var permissions = (app.globalData.currentStaff && app.globalData.currentStaff.permissions) || [];
    this.setData({
      canDashboard: Permissions.can('dashboard', permissions),
      canPos: Permissions.can('pos', permissions),
      canPurchase: Permissions.can('purchase', permissions),
    });
  },

  onIdentityTap: function () {
    var self = this;
    if (app.isStaffMode()) {
      // 当前是员工身份 → 确认退出
      ui.confirm({
        title: '退出员工身份',
        content: '退出后恢复为老板（全部权限），确定？',
        confirmText: '退出',
      }).then(function (ok) {
        if (ok) {
          app.exitStaff();
          // QA2-06：退出后立即重拉本页身份态（身份条/工具格/快捷操作），
          // 不再依赖切页 onShow 自愈；同时用 owner token 重拉经营快照，
          // 清掉员工 token 在飞请求 401 竞态留下的「数据加载失败」横幅。
          self._syncStaffMode();
          self._refreshStaffPresence();
          self.loadSnapshot();
          // 设备区在员工身份下可能因权限 403 留下错误态，同样用 owner token 立即重拉
          self.loadDevices();
          wx.showToast({ title: '已恢复老板身份', icon: 'success' });
        }
      });
    } else {
      // 老板身份 → 选员工 + 输 PIN 切换
      this._switchStaff();
    }
  },

  _switchStaff: function () {
    var self = this;
    app.request({ url: '/staff' }).then(function (list) {
      list = list || [];
      var active = list.filter(function (s) { return s.is_active; });
      if (!active.length) {
        wx.showToast({ title: '暂无员工，请先在员工管理添加', icon: 'none' });
        return;
      }
      // 1. 选员工
      ui.choose({
        title: '选择员工',
        items: active.map(function (s) {
          return { label: s.name + '（' + (self._ROLE_LABELS[s.role] || s.role) + '）', value: s.staff_id };
        }),
      }).then(function (r) {
        if (!r) return;
        var chosen = active[r.index];
        // 2. 输 PIN
        ui.prompt({
          title: '验证 ' + chosen.name + ' 的 PIN',
          placeholder: '请输入 4-6 位 PIN 码',
          inputType: 'number',
          confirmText: '切换',
        }).then(function (pin) {
          if (pin === null) return;
          pin = (pin || '').trim();
          if (!pin) {
            wx.showToast({ title: 'PIN 不能为空', icon: 'none' });
            return;
          }
          // 3. 调登录
          app.switchToStaff(chosen.staff_id, pin).then(function () {
            self._syncStaffMode();
            // 立即按员工权限重算快照/设备，避免老板的经营数字残留到员工身份
            self.loadSnapshot();
            self.loadDevices();
            wx.showToast({ title: '已切换为 ' + chosen.name, icon: 'success' });
          }).catch(function (err) {
            var msg = (err && err.body && (err.body.detail || err.body.message)) || 'PIN 错误或网络异常';
            wx.showToast({ title: String(msg), icon: 'none' });
          });
        });
      });
    }).catch(function () {
      wx.showToast({ title: '员工列表加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  onPullDownRefresh: function () {
    var self = this;
    this.loadSnapshot(function () { wx.stopPullDownRefresh(); },
                      function () { wx.stopPullDownRefresh(); });
    this.loadDevices();
    this._refreshStaffPresence();
    this.refreshPurchasePending();
    this._loadPushSetting();
    this._loadPlanStatus();
  },

  applySkin: function () {
    // 用 Theme.apply 尊重手动皮肤设置(skinManual),而非强制按小时
    // 皮肤切换 UI 已迁至摊位设置页，此处仅负责让本页跟随当前皮肤
    Theme.apply(this);
  },

  // ── ① 经营快照 ──────────────────────────────
  loadSnapshot: function (onSuccess, onError) {
    var self = this;
    // 员工无 view_profit：不请求经营接口，直接显示「仅老板可见」，避免报错误导
    if (!this.data.canDashboard) {
      this.setData({ snapshotLoading: false, snapshotError: false, snapshotLocked: true });
      if (onSuccess) onSuccess();
      return;
    }
    // 代际守卫（QA2-06）：身份切换/退出后旧 token 的在飞请求若 401/后到，
    // 不允许回写页面（避免刚清掉的错误横幅/旧身份态被旧响应翻回来）。
    var gen = (this._snapshotGen = (this._snapshotGen || 0) + 1);
    this.setData({ snapshotLoading: true, snapshotLocked: false });

    Promise.all([
      app.request({ url: '/twin/dashboard', silentError: true }).catch(function () { return null; }),
      app.request({ url: '/reports/daily', silentError: true }).catch(function () { return null; }),
      // /reports/daily 不返回 week_total_revenue，改从 /reports/weekly 取 week_revenue
      app.request({ url: '/reports/weekly', silentError: true }).catch(function () { return null; }),
    ]).then(function (results) {
      if (gen !== self._snapshotGen) return;
      var dash = results[0];
      var daily = results[1];
      var weekly = results[2];

      if (!dash && !daily) {
        self.setData({ snapshotLoading: false, snapshotError: true });
        if (onError) onError();
        return;
      }

      var rev = dash ? (Number(dash.today_revenue) || 0) : 0;
      // 后端 /reports/daily 不返回 order_count（详见 app/routers/reports.py:268-292），
      // 只能用 sale_qty（销售件数）兜底，导致客单价被低估；TODO 后端补充 order_count 字段。
      var saleQty = daily ? (Number(daily.sale_qty) || 0) : 0;
      var orderCount = daily ? (Number(daily.order_count) || 0) : 0;
      var txnCount = orderCount > 0 ? orderCount : saleQty;
      var txnIsQty = orderCount === 0 && saleQty > 0;
      var aov = txnCount > 0 ? (rev / txnCount) : 0;
      var yesterdayRev = daily ? (Number(daily.yesterday_revenue) || 0) : 0;
      var changePct = yesterdayRev > 0 ? ((rev - yesterdayRev) / yesterdayRev * 100) : null;
      var trendLabel = '— 待观察';
      if (daily && daily.revenue_change_pct !== undefined && daily.revenue_change_pct !== null) {
        var pct = Number(daily.revenue_change_pct);
        trendLabel = pct > 0 ? '↗ 向好' : (pct < 0 ? '↘ 走弱' : '▸ 持平');
      }
      // 本周累计：/reports/daily 不返回该字段，改从 /reports/weekly.week_revenue 读取。
      var weekRev = weekly ? (Number(weekly.week_revenue) || 0) : 0;

      self.setData({
        snapshotLoading: false, snapshotError: false,
        todayRevenue: rev, todayRevenueDisplay: rev.toFixed(2),
        todayOrders: txnCount, todayAov: aov.toFixed(2),
        txnIsQty: txnIsQty,
        trendLabel: trendLabel,
        dayChangePct: changePct,
        dayChangeDir: changePct === null ? '' : (changePct > 0 ? 'up' : (changePct < 0 ? 'down' : 'flat')),
        weekTotal: weekRev,
      });
      if (onSuccess) onSuccess();
    }).catch(function () {
      if (gen !== self._snapshotGen) return;
      self.setData({ snapshotLoading: false, snapshotError: true });
      if (onError) onError();
    });
  },

  // ── ② 快捷操作 ──────────────────────────────
  refreshPurchasePending: function () {
    var mid = typeof app.getMerchantId === 'function' ? app.getMerchantId() : '';
    var draftKey = storage.purchaseDraftKey(mid);
    var draft = wx.getStorageSync(draftKey);
    this.setData({ purchasePending: Array.isArray(draft) ? draft.length : 0 });
  },

  // ── ③ 设备与同步 ────────────────────────────
  /** BUG-021：合并统计旧队列 + POS 离线单剩余条数。
   *  角标与「同步」结果提示共用同一口径，避免只看 POS stats 时误报「同步完成」。
   */
  _offlineQueueTotal: function () {
    try {
      // offline-sync 经 storage.set 直存原生数组（utils/offline-sync.js _write），
      // getStorageSync 返回的就是数组，不能 JSON.parse；历史 JSON 字符串形态兼容。
      var raw = wx.getStorageSync('qt_offline_queue');
      var queue = Array.isArray(raw) ? raw : [];
      if (typeof raw === 'string' && raw) {
        try { queue = JSON.parse(raw) || []; } catch (err) { queue = []; }
      }
      var mid = app.getMerchantId();
      var pending = 0, failed = 0;
      queue.forEach(function (item) {
        if (!item) return;
        var st = item.status || 'pending'; // 历史无 status 条目按 pending
        // A1-08：失败单单独计数，不计入待同步（不静默删除条目）。
        if (st === 'failed') { failed++; return; }
        if (st !== 'pending') return;
        // 只把「本商户 + pending」标为待同步；无归属 / 跨商户条目同步引擎拒发，
        // 归入失败单计数（提示用户到收银台处理），避免永久阻塞「同步完成」。
        if (item.merchant_id && item.merchant_id === mid) pending++;
        else failed++;
      });
      var posStats = posOffline.counts(mid);
      // 盘点离线队列纳入统计 (BUG-M06)
      var stkRaw = wx.getStorageSync('qt_stocktake_queue');
      var stkQueue = Array.isArray(stkRaw) ? stkRaw : [];
      stkQueue.forEach(function (item) {
        if (!item) return;
        if (!item.merchant_id || item.merchant_id === mid) pending++;
        else failed++;
      });
      return { pending: pending + posStats.pending, failed: failed + posStats.failed };
    } catch (e) { return { pending: 0, failed: 0 }; }
  },

  loadDevices: function () {
    var self = this;
    // 离线队列角标：待同步数用于角标，失败单单独文案（口径与 triggerSync 一致，A1-08）
    var t = this._offlineQueueTotal();
    this.setData({
      offlineQueueCount: t.pending,
      offlineFailedCount: t.failed,
      offlineBadgeText: t.pending > 0
        ? (t.pending + ' 条待上传')
        : (t.failed > 0 ? (t.failed + ' 笔失败单待处理') : '已同步')
    });

    // 设备状态
    app.request({ url: '/devices' }).catch(function () { return null; }).then(function (data) {
      if (!data || !Array.isArray(data)) { self.setData({ deviceError: true }); return; }
      var devices = data.slice(0, 2).map(function (d) {
        // QA2-15 同类：last_heartbeat 为 UTC ISO 串，new Date() 直析会按本地时区误读 8 小时，
        // 统一走 utils/time-format 按 UTC 解析真实时刻再算相对时间。
        var lastBeatTs = TimeFormat.toTimestamp(d.last_heartbeat);
        var minsAgo = isNaN(lastBeatTs) ? null : Math.floor((Date.now() - lastBeatTs) / 60000);
        var status = lastBeatTs === null || isNaN(lastBeatTs) ? 'offline' : (minsAgo < 5 ? 'online' : (minsAgo < 30 ? 'unstable' : 'offline'));
        // 后端 /devices 返回字段为 device_name / device_type (app/routers/device.py:42-43)，
        // 同时兼容旧字段 name / type 以防历史调用方破坏。
        var typeLabelMap = { scale: '智能秤', camera: '摄像头', esl: '价签', printer: '打印机' };
        var rawType = d.device_type || d.type || 'device';
        return {
          name: d.device_name || d.name || rawType || '设备',
          type: typeLabelMap[rawType] || rawType,
          status: status,
          heartbeat: minsAgo !== null ? (minsAgo < 1 ? '刚刚' : minsAgo + ' 分钟前') : '—',
        };
      });
      self.setData({ devices: devices, deviceError: false });
    });
  },

  triggerSync: function () {
    var self = this;
    if (this._syncing && this._syncPromise) return this._syncPromise;
    this._syncing = true;
    wx.showLoading({ title: '正在同步…', mask: true });
    // 同步是 Promise，必须链式 catch；try/catch 只能捕获同步抛错。
    var legacy = Promise.resolve(null);
    try {
      legacy = require('../../utils/offline-sync').getQueue().sync().catch(function () { return null; });
    } catch (e) {}
    var pos = posOffline.sync({
      merchantId: app.getMerchantId() || null,
      request: function (options) { return app.request(options); },
    }).catch(function (err) {
      console.warn('[POS离线同步] 异常', err);
      return { _rejected: true, failed: 1 };
    });

    // 盘点离线队列同步 (BUG-M06)
    var stocktakeSync = (function () {
      try {
        var stkRaw = wx.getStorageSync('qt_stocktake_queue');
        var stkQueue = Array.isArray(stkRaw) ? stkRaw : [];
        if (!stkQueue.length) return Promise.resolve({ synced: 0, failed: 0, error: '' });
        var mid = app.getMerchantId();
        var myItems = stkQueue.filter(function (it) { return it && (!it.merchant_id || it.merchant_id === mid); });
        if (!myItems.length) return Promise.resolve({ synced: 0, failed: 0, error: '' });
        var stkStats = { synced: 0, failed: 0, error: '' };
        return myItems.reduce(function (chain, item) {
          return chain.then(function () {
            return app.request({
              url: '/inventory/stocktake/' + item.session_id + '/submit',
              method: 'POST',
              silentError: true,
              data: {
                product_id: item.product_id,
                actual_qty: item.actual_qty,
                variance_reason: item.variance_reason,
              }
            }).then(function () {
              stkStats.synced += 1;
              var cur = wx.getStorageSync('qt_stocktake_queue') || [];
              var next = cur.filter(function (it) {
                return !(it.session_id === item.session_id && String(it.product_id) === String(item.product_id));
              });
              wx.setStorageSync('qt_stocktake_queue', next);
            }).catch(function (err) {
              stkStats.failed += 1;
              if (!stkStats.error) {
                stkStats.error = (err && (err.message || (err.body && (err.body.detail || err.body.message)))) || '盘点提交失败';
              }
              console.warn('[盘点离线同步] 单条失败', item && item.session_id, item && item.product_id, err);
            });
          });
        }, Promise.resolve()).then(function () { return stkStats; });
      } catch (e) {
        return Promise.resolve({ synced: 0, failed: 1, error: (e && e.message) || '盘点队列读取失败' });
      }
    })();

    this._syncPromise = Promise.all([legacy, pos, stocktakeSync]).then(function (res) {
      self._syncing = false;
      self._syncPromise = null;
      wx.hideLoading();
      self.loadDevices();
      // A1-08：区分「待同步」与「失败单」，并区分盘点队列与收银台队列错误提示
      var totals = self._offlineQueueTotal();
      var mid = app.getMerchantId();
      var stkRawAfter = wx.getStorageSync('qt_stocktake_queue');
      var stkAfter = Array.isArray(stkRawAfter) ? stkRawAfter : [];
      var stkMyPending = stkAfter.filter(function (it) { return it && (!it.merchant_id || it.merchant_id === mid); }).length;
      var stkRes = (res && res[2]) || {};
      var stkHasIssue = (stkRes.failed || 0) > 0 || stkMyPending > 0;
      var posPendingAfter = Math.max(0, totals.pending - stkMyPending);
      var posFailedAfter = Math.max(0, totals.failed - (stkAfter.length - stkMyPending));
      var posRes = (res && res[1]) || {};
      var posHasIssue = posPendingAfter > 0 || posFailedAfter > 0 || !!posRes._rejected;

      if (stkHasIssue && posHasIssue) {
        wx.showToast({
          title: '还有 ' + totals.pending + ' 笔待同步/' + totals.failed + ' 笔失败，请分别到盘点页与收银台处理',
          icon: 'none',
          duration: 2800
        });
      } else if (stkHasIssue) {
        var stkCount = stkMyPending || stkRes.failed || 0;
        wx.showToast({
          title: '盘点还有 ' + stkCount + ' 条未同步' + (stkRes.error ? '（' + String(stkRes.error).slice(0, 12) + '）' : '') + '，请到盘点页重试',
          icon: 'none',
          duration: 2800
        });
      } else if (totals.pending > 0) {
        wx.showToast({ title: '还有 ' + totals.pending + ' 笔待同步，请到收银台重试', icon: 'none', duration: 2500 });
      } else if (totals.failed > 0) {
        wx.showToast({ title: '同步完成，另有 ' + totals.failed + ' 笔失败单请到收银台处理', icon: 'none', duration: 2500 });
      } else {
        wx.showToast({ title: '同步完成', icon: 'success' });
      }
      return res;
    }).catch(function (err) {
      self._syncing = false;
      self._syncPromise = null;
      wx.hideLoading();
      console.warn('[全量同步] 异常终止', err);
      wx.showToast({ title: '同步异常，请稍后重试', icon: 'none' });
      return null;
    });
    return this._syncPromise;
  },

  // ── ⑤ 摊位设置入口 ──────────────────────────
  /** 仅读取摊位名称用于入口卡片展示；完整设置在独立页面 */
  _loadMerchantName: function () {
    this.setData({
      merchantName: app.globalData.merchantName || wx.getStorageSync('merchantName') || '',
      // 登录账号（登录页 admin/admin123 写入）—— 与登录页展示同一身份信息
      loginAccount: wx.getStorageSync('loginAccount') || '',
    });
  },

  /** 入口副标题展示当前真实设置值（与 stall-settings 页的键/映射保持一致），替代静态字段罗列 */
  _loadStallSummary: function () {
    var DIALECTS = { mandarin: '普通话', sichuan: '四川话', cantonese: '粤语', henan: '河南话', shandong: '山东话' };
    var HOURS = { morning: '早市', noon: '午市', evening: '晚市', all: '全天' };
    var city = '';
    try { city = app.getCity() || ''; } catch (e) {}
    var dialect = DIALECTS[wx.getStorageSync('voiceDialect')] || '普通话';
    var hours = HOURS[wx.getStorageSync('businessHours')] || '早市';
    this.setData({ stallSummary: [city, dialect, hours].filter(Boolean).join(' · ') });
  },

  // ── 经营提醒开关（PRD R5）─────────────────────────────
  /** 进页从 GET /push/status 读开关状态（失败默认开，静默不打扰） */
  _loadPushSetting: function () {
    var self = this;
    push.fetchStatus().then(function (st) {
      self.setData({ pushEnabled: st.enabled });
    });
  },

  /**
   * 开关切换 → PUT /push/settings {enabled}。
   * 关闭后：后端不再推送，utils/push.requestPushConsent 的 status.enabled
   * 前置也会拦住后续授权弹窗；首页日报卡片不依赖授权，不受影响（PRD R5 验收）。
   * 接口失败静默容错：UI 回滚为后端真实值，不弹错、不阻塞页面。
   */
  onPushToggle: function (e) {
    if (!app.canManageSettings()) {
      wx.showToast({ title: '当前身份无权限修改摊位提醒', icon: 'none' });
      this.setData({ pushEnabled: !e.detail.value });
      return;
    }
    var self = this;
    var enabled = !!(e && e.detail && e.detail.value);
    this.setData({ pushEnabled: enabled });
    push.setEnabled(enabled).catch(function () {
      self.setData({ pushEnabled: !enabled });
    });
  },

  /** 退出登录 — 调用后端 logout 吊销 token + 清理本地状态 */
  logout: function () {
    ui.danger({
      title: '退出登录',
      content: '确定要退出当前账号吗？退出后需要重新登录。',
      consequence: '退出后本次登录状态会被清除，需要重新输入账号密码才能继续记账。',
      confirmText: '确定',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok) return;
      // 先调后端吊销 token（失败也继续清理本地）
      app.request({ url: '/auth/logout', method: 'POST' })
        .catch(function () { /* token 已无效或网络错误，仍继续清理本地状态 */ })
        .then(function () {
          app.clearLogin();
          wx.showToast({ title: '已退出登录', icon: 'success' });
          // 回登录页重新登录（账号密码登录确定性回到原摊位数据）
          wx.reLaunch({ url: '/pages/login/login' });
        });
    });
  },

  // ── 导航 ─────────────────────────────────────
  goQuick: function (e) {
    var page = e.currentTarget.dataset.page;
    if (!page) return;
    if (page === 'dashboard') { try { wx.setStorageSync('qt_inventory_view', 'board'); } catch (e) {} wx.switchTab({ url: '/pages/inventory/inventory' }); return; }
    var clean = String(page).split('?')[0];
    if (clean === 'index' || clean === 'voice' || clean === 'inventory' || clean === 'advisor' || clean === 'profile') {
      wx.switchTab({ url: '/pages/' + clean + '/' + clean });
    } else {
      wx.navigateTo({ url: '/pages/' + page + '/' + page });
    }
  },

  goDeep: function (e) {
    var page = e.currentTarget.dataset.page;
    var url = e.currentTarget.dataset.url;
    if (!page && !url) return;
    // 带 url 的入口（如报损/清货/导出直达 ops 对应 tab）直接使用完整地址
    if (url) { wx.navigateTo({ url: url }); return; }
    // tabBar 页必须用 switchTab，否则 navigateTo 会失败
    var clean = String(page).split('?')[0];
    if (clean === 'index' || clean === 'voice' || clean === 'inventory' || clean === 'advisor' || clean === 'profile') {
      wx.switchTab({ url: '/pages/' + clean + '/' + clean });
      return;
    }
    wx.navigateTo({ url: '/pages/' + page + '/' + page });
  },

  goDevices: function () { wx.navigateTo({ url: '/pkg-settings/devices/devices' }); },
  // 经营镜像已并入库存页看板视图（2026-10-24 拆页并仓）：switchTab 不能带参，借 storage 传视图书签
  goDashboard: function () {
    try { wx.setStorageSync('qt_inventory_view', 'board'); } catch (e) {}
    wx.switchTab({ url: '/pages/inventory/inventory' });
  },
  /** 订阅方案状态（只读展示；AI 版售卖走运营台/后续自助升级端点） */
  _loadPlanStatus: function () {
    var self = this;
    app.request({ url: '/tenant/subscription', silentError: true })
      .then(function (d) {
        self.setData({
          planName: (d && d.plan_name) || '',
          planIsAi: !!(d && d.plan_code === 'stall_ai'),
        });
      })
      .catch(function () { self.setData({ planName: '', planIsAi: false }); });
  },

  goStallSettings: function () {
    if (!app.canManageSettings()) {
      wx.showToast({ title: '当前身份无权限修改摊位设置', icon: 'none' });
      return;
    }
    wx.navigateTo({ url: '/pkg-settings/stall-settings/stall-settings' });
  },

  // BUG-022：组件总览页（含减少动效开关）入口，设计文档 §七 要求可达
  goStyleguide: function () {
    wx.navigateTo({ url: '/pages/styleguide/styleguide' });
  },

  // ── ⑥ 帮助与反馈 ─────────────────────────────
  showFeedback: function () {
    var self = this;
    ui.prompt({
      title: '意见反馈', placeholder: '描述你的建议或遇到的问题...', value: '',
    }).then(function (text) {
      if (text && text.trim()) {
        app.request({
          url: '/feedback', method: 'POST',
          data: { content: text.trim(), page: 'pages/profile/profile', app_version: self.data.appVersion },
        }).then(function () { wx.showToast({ title: '感谢反馈！', icon: 'success' }); })
          .catch(function () { wx.showToast({ title: '提交失败，请稍后重试', icon: 'none' }); });
      }
    });
  },

  showGuide: function () { wx.navigateTo({ url: '/pkg-settings/doc/doc?type=guide' }); },
  showFAQ: function () { wx.navigateTo({ url: '/pkg-settings/doc/doc?type=faq' }); },
  contactService: function () {
    var phone = (app.globalData && app.globalData.servicePhone) || '';
    if (!phone) {
      ui.alert({
        title: '联系客服',
        content: '客服电话尚未配置，请在千摊智脑微信群反馈，或稍后再试。',
        confirmText: '知道了',
      });
      return;
    }
    ui.confirm({
      title: '联系客服',
      content: '客服电话：' + phone + '\n工作时间 9:00-21:00',
      confirmText: '拨打',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok) return;
      var digits = phone.replace(/[^\d]/g, '');
      if (!digits) return;
      wx.makePhoneCall({ phoneNumber: digits }).catch(function () {});
    });
  },
  showPrivacy: function () { wx.navigateTo({ url: '/pkg-settings/doc/doc?type=privacy' }); },
  showTerms: function () { wx.navigateTo({ url: '/pkg-settings/doc/doc?type=terms' }); },

  // ── ★ 竞赛答辩与演示模式 ────────────────────────
  // 修复（MOD-50）：演示数据会写入真实商户的首页缓存并覆盖快照显示——
  // ① 仅摊主可用（员工误触会把假营收当成真实台账看板）；
  // ② 注入前二次确认并明确告知影响与撤销方式。
  openCompetitionDemo: function () {
    var self = this;
    if (!(app.isDevBuild && app.isDevBuild())) {
      // 入口已按环境隐藏；这里再兜一层，防止旧页面实例或深链直达
      wx.showToast({ title: '演示模式仅在开发版可用', icon: 'none' });
      return;
    }
    if (app.isStaffMode && app.isStaffMode()) {
      wx.showToast({ title: '演示模式仅摊主可用', icon: 'none' });
      return;
    }
    var haptic = require('../../utils/haptic');
    haptic.light();
    ui.choose({
      title: '大赛演示',
      items: [
        { label: '注入大赛高光全景演示数据', value: 'seed' },
        { label: '查看 3 分钟评委路演剧本路线', value: 'guide' },
        { label: '清空演示缓存恢复默认', value: 'clear', danger: true },
      ],
    }).then(function (r) {
      if (!r) return;
      if (r.index === 0) {
        self.seedCompetitionData();
      } else if (r.index === 1) {
        self.showCompetitionPitchGuide();
      } else if (r.index === 2) {
        wx.removeStorageSync('homeCache'); // 清理历史全局键
        wx.removeStorageSync(storage.homeCacheKey(app.getMerchantId()));
        wx.showToast({ title: '已恢复初始状态', icon: 'success' });
        self.loadSnapshot();
      }
    });
  },

  seedCompetitionData: function () {
    var self = this;
    var haptic = require('../../utils/haptic');
    haptic.medium();
    // 二次确认：演示数据写入真实商户缓存，误触后首页即展示假营收
    ui.confirm({
      title: '注入演示数据？',
      content: '将把虚构经营数据（¥2,468.50 等）写入本摊位首页缓存并立即覆盖显示，非真实台账。可在本页「清空演示缓存恢复默认」撤销。',
      confirmText: '确认注入',
      cancelText: '取消',
    }).then(function (ok) { if (ok) self._seedCompetitionDataInner(); });
  },

  _seedCompetitionDataInner: function () {
    var demoHomeCache = {
      ts: Date.now(),
      todayRevenue: 2468.50,
      todayCost: 1680.00,
      todayProfit: 788.50,
      todayPurchaseCost: 1250.00,
      riskScore: 28,
      expiringCount: 2,
      inventoryCategoryCount: 18,
      inStockCount: 16,
      lowStockCount: 3,
      recentRecords: [
        { id: 1, display_text: '卖了番茄 15 斤 45 元 · 微信收款' },
        { id: 2, display_text: '进了大葱 50 斤 75 元 · 已关联今日采购单' },
        { id: 3, display_text: '老王赊账 20 元番茄 · 记入赊账台账' }
      ],
      todayTasks: [
        { id: 'weather_rain', tone: 'warn', glyph: '雨', title: '下午暴雨预警', desc: '预计降雨导致客流减少，叶菜类建议提前降价促销清库。', action: '看策略', route: 'advisor' },
        { id: 'low_stock', tone: 'normal', glyph: '购', title: '3 项商品库存见底', desc: '土豆、大葱、青椒低于安全阈值，请尽快生成采购单。', action: '去采购', route: 'purchase' }
      ]
    };
    wx.setStorageSync(storage.homeCacheKey(app.getMerchantId()), demoHomeCache);
    this.setData({
      todayRevenueDisplay: '2,468.50',
      todayOrders: 42,
      todayAov: '58.8',
      dayChangePct: 18.5,
      dayChangeDir: 'up',
      trendLabel: '经营向好',
      purchasePending: 3
    });
    ui.alert({
      title: '【演示数据】已注入',
      content: '以下为虚构演示数据（非真实台账）：\n• 今日营收 ¥2,468.50 · 毛利 ¥788.50\n• 42 单 · 客单价 ¥58.8\n• 2 批次临期预警 + 3 种缺货商品\n\n可用本页「清空演示缓存恢复默认」撤销。',
      confirmText: '去经营台查看'
    });
  },

  showCompetitionPitchGuide: function () {
    ui.alert({
      title: '大赛路演 3 分钟黄金答辩路线',
      content: '1. 痛点：菜市场摊主算账慢、记账烦、烂菜损耗高达20%。\n2. 亮点1：语音流式多意图记账（一句话自动拆分进销存与赊账）。\n3. 亮点2：虚拟/BLE电子秤直连 + 一键抹零收银。\n4. 亮点3：气象动力学与报童模型AI进货定价决策。\n5. 亮点4：微信采购单1秒发群与晚市打烊复盘三件事。\n6. 架构：端云协同 + 离线高可用（极端菜市断网不瘫痪）。',
      confirmText: '收到'
    });
  },

  onUnload: function () {
    require('../../utils/page-cleanup').cleanup(this);
  },
});
